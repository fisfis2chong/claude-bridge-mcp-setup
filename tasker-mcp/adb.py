"""ADB transport for the Tasker MCP server.

The phone is reached over wireless debugging, so the endpoint (ip:port) changes
whenever Wireless Debugging is toggled. Every call therefore goes through
`sh()`, which transparently re-runs ~/bin/phone-connect.sh and retries once when
the transport has gone away.
"""

from __future__ import annotations

import os
import re
import subprocess
from dataclasses import asdict, dataclass
from pathlib import Path

HOME = Path(os.path.expanduser("~"))
ADB = os.environ.get("ADB", str(HOME / "bin" / "adb"))
PHONE_CONNECT = str(HOME / "bin" / "phone-connect.sh")

TASKER_PKG = "net.dinglisch.android.taskerm"
TASKER_MAIN = f"{TASKER_PKG}/{TASKER_PKG}.Tasker"
IMPORT_ACT = "com.joaomgcd.taskerm.datashare.import.ActivityImportTaskerDataFromXml"
RUNLOG = "/sdcard/Tasker/log/runlog.txt"
PUSH_DIR = "/sdcard/Download/tasker"
MCP_DIR = "/sdcard/Tasker/mcp"

# Transport-level failures worth one reconnect attempt.
_DEAD = (
    "device offline",
    "device not found",
    "no devices/emulators found",
    "device unauthorized",
    "closed",
    "protocol fault",
)


class AdbError(RuntimeError):
    pass


@dataclass
class Run:
    rc: int
    out: str
    err: str

    @property
    def ok(self) -> bool:
        return self.rc == 0


def _raw(args: list[str], timeout: float = 30.0) -> Run:
    try:
        p = subprocess.run(
            [ADB, *args],
            capture_output=True,
            text=True,
            timeout=timeout,
            errors="replace",
            check=False,  # a non-zero rc is normal (grep miss, dead transport)
        )
    except subprocess.TimeoutExpired:
        return Run(124, "", f"adb timeout after {timeout}s: {' '.join(args)}")
    except FileNotFoundError:
        raise AdbError(f"adb binary not found at {ADB}")
    return Run(p.returncode, p.stdout or "", p.stderr or "")


def reconnect(timeout: float = 60.0) -> str:
    """Re-run phone-connect.sh (avahi/mDNS rediscovery + Tailscale fallback)."""
    try:
        p = subprocess.run(
            [PHONE_CONNECT], capture_output=True, text=True, timeout=timeout,
            errors="replace", check=False,
        )
    except subprocess.TimeoutExpired:
        return "phone-connect.sh timed out"
    return ((p.stdout or "") + (p.stderr or "")).strip()


def _looks_dead(r: Run) -> bool:
    blob = (r.out + r.err).lower()
    return r.rc != 0 and any(s in blob for s in _DEAD)


def sh(cmd: str, timeout: float = 30.0, retry: bool = True) -> str:
    """Run a shell command on the device, reconnecting once if the link died."""
    r = _raw(["shell", cmd], timeout=timeout)
    if _looks_dead(r) and retry:
        reconnect()
        r = _raw(["shell", cmd], timeout=timeout)
    if not r.ok and _looks_dead(r):
        raise AdbError(f"adb unreachable: {(r.err or r.out).strip()[:300]}")
    # A non-zero rc from the remote command itself is normal (e.g. grep miss);
    # surface stdout and let callers decide.
    return r.out


def push(local: str, remote: str, timeout: float = 120.0) -> str:
    r = _raw(["push", local, remote], timeout=timeout)
    if _looks_dead(r):
        reconnect()
        r = _raw(["push", local, remote], timeout=timeout)
    if not r.ok:
        raise AdbError(f"push failed: {(r.err or r.out).strip()[:300]}")
    return r.out.strip()


def serial() -> str | None:
    r = _raw(["devices"], timeout=15)
    for line in r.out.splitlines()[1:]:
        line = line.strip()
        if line.endswith("\tdevice") or re.search(r"\sdevice$", line):
            return line.split()[0]
    return None


def ensure_connected() -> dict:
    """Idempotent connect. Returns {connected, serial, note}."""
    s = serial()
    if s:
        return {"connected": True, "serial": s, "note": "already connected"}
    note = reconnect()
    s = serial()
    return {
        "connected": bool(s),
        "serial": s,
        "note": note[-600:] if note else "reconnect produced no output",
    }


# --------------------------------------------------------------------------
# Activity / focus / wake state  -- all purely passive reads
# --------------------------------------------------------------------------

@dataclass
class Activity:
    reachable: bool
    serial: str | None
    wakefulness: str | None          # Awake / Asleep / Dozing / Dreaming
    screen_on: bool | None
    focus_window: str | None         # raw mCurrentFocus value
    focus_package: str | None
    idle_ms: int | None              # ms since last user input, None if unknown
    tasker_foreground: bool
    locked: bool | None              # keyguard showing
    in_use: bool                     # the safety verdict
    reason: str

    def as_dict(self) -> dict:
        return asdict(self)


# Screen-on with recent touch input is the strongest "owner is looking" signal.
# 120s is deliberately generous: the phone's own screen-off timeout is 30s, so
# anything under two minutes means the owner is almost certainly still there.
IDLE_GRACE_MS = 120_000


def _elapsed_realtime_and_idle(power: str) -> tuple[int | None, int | None]:
    """Derive device elapsedRealtime and idle-ms from a single `dumpsys power`.

    /proc/uptime is NOT elapsedRealtime on this device (verified: 30186s vs
    24492s), so comparing it against mLastUserActivityTime under-reports
    activity by ~95 minutes and would wrongly mark a phone in active use as
    idle. dumpsys prints `mLastWakeTime=<t> (<n> ms ago)`, which pins the
    current clock exactly: now = t + n.
    """
    now = None
    m = re.search(r"mLast(?:Wake|Sleep)Time=(\d+)\s+\((\d+) ms ago\)", power)
    if m:
        now = int(m.group(1)) + int(m.group(2))
    m = re.search(r"mLastUserActivityTime(?:\(excludingAttention\))?=(\d+)", power)
    if not (m and now is not None):
        return now, None
    idle = now - int(m.group(1))
    return now, max(0, idle)


def activity() -> Activity:
    conn = ensure_connected()
    if not conn["connected"]:
        return Activity(
            reachable=False, serial=None, wakefulness=None, screen_on=None,
            focus_window=None, focus_package=None, idle_ms=None,
            tasker_foreground=False, locked=None, in_use=True,
            reason=f"phone unreachable, failing closed. {conn['note']}",
        )

    power = sh("dumpsys power", timeout=25)
    win = sh("dumpsys window", timeout=25)

    m = re.search(r"mWakefulness=(\w+)", power)
    wake = m.group(1) if m else None

    screen_on = None
    m = re.search(r"mScreenState=(\w+)", sh("dumpsys display", timeout=25))
    if m:
        screen_on = m.group(1).upper() == "ON"
    elif wake:
        screen_on = wake == "Awake"

    focus_window = None
    m = re.search(r"mCurrentFocus=Window\{[^}]*?\s(\S+)\}", win)
    if m:
        focus_window = m.group(1)
    focus_pkg = focus_window.split("/")[0] if focus_window else None

    _, idle_ms = _elapsed_realtime_and_idle(power)
    tasker_fg = focus_pkg == TASKER_PKG

    locked = None
    m = re.search(r"isKeyguardShowing=(\w+)", win)
    if m:
        locked = m.group(1) == "true"

    # ---- the verdict -----------------------------------------------------
    if screen_on is False and wake in ("Asleep", "Dozing", None):
        in_use, reason = False, "screen off and device asleep: nobody is looking"
    elif idle_ms is not None and idle_ms < IDLE_GRACE_MS:
        in_use = True
        reason = (
            f"last user input {idle_ms/1000:.0f}s ago (< {IDLE_GRACE_MS//1000}s) "
            f"with screen on, foreground={focus_pkg}"
        )
    elif screen_on:
        if tasker_fg:
            in_use = False
            reason = (
                f"screen on but idle {(idle_ms or 0)/1000:.0f}s and Tasker is already "
                "foreground: GUI work here cannot land in another app"
            )
        else:
            in_use = True
            reason = (
                f"screen on with {focus_pkg} in front (not Tasker); injected input "
                "would land in the owner's app"
            )
    else:
        in_use = False
        reason = f"screen off (wakefulness={wake})"

    if idle_ms is None and in_use is False:
        in_use = True
        reason = "could not determine idle time, failing closed. " + reason

    return Activity(
        reachable=True, serial=conn["serial"], wakefulness=wake,
        screen_on=screen_on, focus_window=focus_window, focus_package=focus_pkg,
        idle_ms=idle_ms, tasker_foreground=tasker_fg, locked=locked,
        in_use=in_use, reason=reason,
    )
