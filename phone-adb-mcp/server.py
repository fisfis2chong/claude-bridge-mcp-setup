#!/usr/bin/env python3
"""phone-adb MCP server — unattended APK install/update/uninstall on OWNER's
<NAME> (<NAME>) over wireless ADB, using the method proven on 2026-11-25.

Registered at user scope, so it is available in interactive Claude sessions AND
in Claude Code Bridge (Jira watcher) job sessions. In a bridge session it honours
the watcher's ADB-deny controls (.adb_denied marker / BRIDGE_ADB_DEFAULT=deny).
"""
from __future__ import annotations

import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from mcp.server.mcpserver import MCPServer  # noqa: E402
from mcp.types import ToolAnnotations      # noqa: E402

import phoneinstall as pi                  # noqa: E402
import aadhu                               # noqa: E402
from mcp.server.mcpserver import Image     # noqa: E402

VERSION = open(os.path.join(os.path.dirname(os.path.abspath(__file__)), "VERSION")).read().strip()

server = MCPServer(
    name="phone-adb",
    version=VERSION,
    instructions=(
        "Installs APKs on OWNER's <NAME> phone (<NAME> 3, model 25102PCBEG) over wireless ADB, "
        "unattended. ALWAYS use phone_install instead of raw `adb install` / `pm install` — raw "
        "installs of NEW packages hit a 10-second <NAME> confirm dialog that auto-denies, and a "
        "denied package is then rejected forever. phone_install taps Install automatically, "
        "re-verifies 'Install via USB' if <NAME> reset it, and serialises with other ADB users.\n"
        "A NEW package needs the phone unlocked (code 3 = locked). Updates need nothing.\n"
        "Codes: 0 ok, 1 failed, 2 not connected, 3 locked, 4 package denied before, 5 reverify failed.\n"
        "Android Auto testing WITHOUT the car: aa_* tools drive a Desktop Head Unit emulator on the "
        "server that OWNER's real phone projects into (aa_start, aa_screenshot, aa_tap, aa_swipe, "
        "aa_console). Car coordinates are 1280x720. Use it to verify AA apps before a car test."
    ),
)

RO = ToolAnnotations(readOnlyHint=True, destructiveHint=False, openWorldHint=True)
ACTIVE = ToolAnnotations(readOnlyHint=False, destructiveHint=False, openWorldHint=True)
DESTRUCTIVE = ToolAnnotations(readOnlyHint=False, destructiveHint=True, openWorldHint=True)


def _bridge_denied() -> str | None:
    """Mirror the Jira watcher's ADB gate (hooks/on_pre_tool_use.py) for MCP calls,
    which the Bash PreToolUse hook does not see."""
    if not os.environ.get("BRIDGE_TASK_GID"):
        return None
    jd = os.environ.get("BRIDGE_JOB_DIR", "")
    try:
        import json
        owners = json.load(open(os.path.expanduser("~/.adb_hold"))).get("owners") or []
        me = os.environ.get("BRIDGE_JIRA_ISSUE_KEY") or os.environ.get("BRIDGE_TASK_GID", "")
        if me and me in owners:
            return "ADB hold owned by this job (~/.adb_hold)"
    except Exception:
        pass
    if jd and os.path.exists(os.path.join(jd, ".adb_denied")):
        return "ADB denied for this bridge job (.adb_denied marker)"
    if jd and os.path.exists(os.path.join(jd, ".adb_authorized")):
        return None
    if os.environ.get("BRIDGE_ADB_AUTHORIZED") == "1":
        return None
    if os.environ.get("BRIDGE_ADB_DEFAULT", "allow").strip().lower() == "deny":
        return "ADB denied by operator (BRIDGE_ADB_DEFAULT=deny)"
    return None


def _lease_why():
    me = os.environ.get("BRIDGE_JIRA_ISSUE_KEY") or os.environ.get("BRIDGE_TASK_GID", "")
    if not me:
        return None
    try:
        import sys as _s
        _s.path.insert(0, os.path.join(os.path.expanduser("~"), "claude-code-bridge"))
        import adb_lease
        ok, holder, pos = adb_lease.acquire(me)
        if not ok:
            return f"phone ADB lease busy: queued #{pos}, held by {holder} (expires after 2 min idle). Retry in ~20 s."
    except Exception:
        return None
    return None


def _gate():
    why = _bridge_denied() or _lease_why()
    return {"ok": False, "code": -1, "meaning": why} if why else None


@server.tool(annotations=RO)
def phone_status(serial: str | None = None) -> dict:
    """PASSIVE. Is the phone connected over ADB, is the screen on/locked, what is in
    front, and the install-related system properties. Reconnects via
    phone-connect.sh if the cached wireless endpoint went stale. Changes nothing."""
    return pi.status(serial)


@server.tool(annotations=RO)
def phone_package_info(package: str, serial: str | None = None) -> dict:
    """PASSIVE. Whether `package` is installed, plus versionName/versionCode,
    targetSdk, lastUpdateTime and installer. Use before/after phone_install to
    confirm the new version landed."""
    return pi.package_info(package, serial)


@server.tool(annotations=ACTIVE)
def phone_install(apk_path: str, reverify: bool = False, serial: str | None = None) -> dict:
    """Install or update an APK (absolute path on the OWNER server) on the phone.

    - Update of an installed package: plain `adb install -r`, no dialog.
    - NEW package: <NAME> shows "Install this app via USB?" with a 10 s auto-Deny
      countdown; this tool taps Install within ~1 s. The phone must be UNLOCKED
      (screen is woken automatically). Briefly takes over the screen.
    - If <NAME> silently reset its "Install via USB" flag (instant cancel), it re-runs
      Developer options → Install via USB OFF→ON (<NAME> server check) and retries.
      `reverify=True` forces that step first.
    Returns {code, ok, meaning, package, mode, output, log}. Code 4 means <NAME>
    remembers an earlier Deny for this package — do NOT retry; rebuild under a new
    applicationId or ask OWNER to install from the phone UI."""
    g = _gate()
    if g:
        return g
    return pi.install(apk_path, serial=serial, force_reverify=reverify)


@server.tool(annotations=ACTIVE)
def phone_reverify_install_permission(serial: str | None = None) -> dict:
    """Re-run Settings → Developer options → "Install via USB" OFF→ON so <NAME>'s
    server re-approves ADB installs for the signed-in Mi account. Only needed if
    installs are cancelled instantly; phone_install already does this
    automatically. Takes over the Settings screen for ~15 s, then returns home."""
    g = _gate()
    if g:
        return g
    return pi.reverify_only(serial)


@server.tool(annotations=DESTRUCTIVE)
def phone_uninstall(package: str, serial: str | None = None) -> dict:
    """Uninstall `package` from the phone (removes the app AND its data). Use to
    clean up test/debug builds you installed. Never uninstall apps you did not
    install in this task without OWNER's explicit request."""
    g = _gate()
    if g:
        return g
    return pi.uninstall(package, serial)


# ---------------------------------------------------------------------------
# Android Auto emulator (Desktop Head Unit in the aa-dhu container)
# ---------------------------------------------------------------------------

@server.tool(annotations=RO)
def aa_status() -> dict:
    """PASSIVE. State of the Android Auto emulator chain: container running, phone
    connected, adb forward 5277, AA head-unit server listening on the phone, and
    whether a DHU session is currently up. Also returns the browser viewer URL."""
    return aadhu.status()


@server.tool(annotations=ACTIVE)
def aa_start() -> dict:
    """(Re)connect OWNER's phone to the Android Auto emulator: starts the AA head
    unit server on the phone if needed (UI taps in AA settings), sets the adb forward,
    (re)starts the DHU and pauses the auto-started music. Run this before aa_screenshot
    if aa_status shows dhu_session_up=false."""
    g = _gate()
    if g:
        return g
    return aadhu.start()


@server.tool(annotations=ACTIVE)
def aa_stop() -> dict:
    """Disconnect the phone from the Android Auto emulator (stops the aa-dhu container).
    ALWAYS call this when you finish testing: while connected, the phone believes it is in
    a car and routes media audio to the (silent) emulator."""
    return aadhu.stop()


@server.tool(annotations=DESTRUCTIVE)
def aa_kill_android_auto(method: str = "adb") -> dict:
    """Force-stop Android Auto (com.google.android.projection.gearhead) on OWNER's phone,
    e.g. when AA froze or crashed while casting. method="adb" (default): direct
    `am force-stop`. method="app": launch OWNER's Kill AA app (com.OWNERsaar.aakill),
    which kills AA via Shizuku on the phone; use it to verify the app works.
    Returns pids before/after and the app's AAKill log. This also kills the head-unit
    server, so call aa_start afterwards if you need the emulator again."""
    g = _gate()
    if g:
        return g
    return aadhu.kill_android_auto(method)


@server.tool(annotations=RO)
def aa_screenshot() -> Image:
    """Screenshot of the emulated car screen (1280x720). Coordinates in this image
    are the ones aa_tap / aa_swipe expect."""
    return Image(path=aadhu.screenshot())


@server.tool(annotations=ACTIVE)
def aa_tap(x: int, y: int) -> dict:
    """Tap the emulated car touchscreen at car coordinates (0..1279, 0..719)."""
    g = _gate()
    if g:
        return g
    aadhu.tap(x, y)
    return {"ok": True}


@server.tool(annotations=ACTIVE)
def aa_swipe(x1: int, y1: int, x2: int, y2: int) -> dict:
    """Swipe/drag on the emulated car touchscreen (car coordinates), e.g. to scroll
    the app launcher: aa_swipe(450, 600, 450, 150)."""
    g = _gate()
    if g:
        return g
    aadhu.swipe(x1, y1, x2, y2)
    return {"ok": True}


@server.tool(annotations=ACTIVE)
def aa_console(command: str) -> dict:
    """Send a DHU console command: 'keycode home', 'keycode back', 'keycode call',
    'keycode endcall', 'day', 'night', 'restrict all', 'restrict none',
    'keycode media_play_pause', 'dpad …'. Returns the DHU log tail."""
    g = _gate()
    if g:
        return g
    try:
        return {"ok": True, "log_tail": aadhu.console(command)}
    except ValueError as e:
        return {"ok": False, "meaning": str(e)}


if __name__ == "__main__":
    server.run("stdio")
