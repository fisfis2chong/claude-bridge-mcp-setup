#!/usr/bin/env python3
"""Tasker MCP server — remote control of Tasker without injecting taps.

Three control channels, in descending order of preference:

  1. dispatcher JS   — broadcast a custom intent that an "Intent Received"
                       profile catches, running one generic JavaScriptlet that
                       eval()s a pushed JS payload. Fully programmatic: no
                       focus change, no input injection, works while the owner
                       is using the phone. Covers task running, profile
                       enable/disable, inventory and variables.
  2. ACTION_TASK     — Tasker's official external-access broadcast API. Gated
                       by Tasker's own "Allow External Access" preference.
  3. GUI automation  — only for XML import, which is a chain of confirmation
                       Activities with no programmatic equivalent. Every such
                       tool is hard-gated behind the in-use check and locates
                       dialog buttons by text, never by coordinate.

Tool descriptions state PASSIVE / ACTIVE / INTRUSIVE explicitly. PASSIVE tools
never touch the gate. INTRUSIVE tools refuse with "deferred: phone in use"
rather than risk landing input in the owner's app.
"""

from __future__ import annotations

import json
import os
import re
import secrets
import shlex
import time
from pathlib import Path

from mcp.server.mcpserver import MCPServer
from mcp.types import ToolAnnotations

import adb
from adb import (
    IMPORT_ACT,
    MCP_DIR,
    PUSH_DIR,
    RUNLOG,
    TASKER_MAIN,
    TASKER_PKG,
)

VERSION = "1.0.0"

HOME = Path(os.path.expanduser("~"))
LOCAL_XML_DIR = HOME / "tasker-imports"

DISPATCH_ACTION = "com.OWNER.MCP_DISPATCH"
DISPATCH_TASK = "MCP Dispatch"
DISPATCH_PROFILE = "MCP Dispatch - Intent"
DISPATCH_XML = "MCP-Bridge.prj.xml"

server = MCPServer(
    name="tasker",
    version=VERSION,
    instructions=(
        "Controls the Tasker app on OWNER's <NAME> phone over wireless ADB.\n"
        "Prefer programmatic tools (tasker_js, profile_set, run_task_*) — they "
        "never touch the screen and work while the phone is in use.\n"
        "Tools marked INTRUSIVE inject input or steal focus and will refuse "
        "while the owner is using the phone; call phone_status first if you "
        "want to know in advance.\n"
        "Read tool descriptions for the PASSIVE / ACTIVE / INTRUSIVE marker."
    ),
)

RO = ToolAnnotations(readOnlyHint=True, destructiveHint=False, openWorldHint=True)
ACTIVE = ToolAnnotations(readOnlyHint=False, destructiveHint=False, openWorldHint=True)
INTRUSIVE = ToolAnnotations(readOnlyHint=False, destructiveHint=True, openWorldHint=True)


# ---------------------------------------------------------------------------
# safety gate
# ---------------------------------------------------------------------------

GATE_MSG = (
    "deferred: phone in use — refused before touching the screen. "
    "This tool injects input or changes what is on the display, and the owner "
    "is actively using the phone; proceeding could land taps in their app. "
    "Retry when phone_status reports in_use=false."
)


def gate(owner_says_phone_is_free: bool = False) -> dict | None:
    """Return an error payload if an intrusive op must not run, else None."""
    act = adb.activity()
    if not act.reachable:
        return {
            "ok": False,
            "deferred": True,
            "reason": "phone unreachable",
            "detail": act.reason,
        }
    if not act.in_use:
        return None
    if owner_says_phone_is_free:
        return None  # explicit human override, recorded in the result below
    return {
        "ok": False,
        "deferred": True,
        "reason": GATE_MSG,
        "phone": act.as_dict(),
    }


def gui_gate(owner_says_phone_is_free: bool = False) -> dict | None:
    """Gate for tools that need Tasker's own UI on screen.

    Beyond the in-use check these need the display already on and unlocked.
    Waking or unlocking the phone to make room for our own dialog would itself
    put something on the owner's screen, so a dark or locked phone is a refusal
    and never something to "fix" by pressing power.
    """
    blocked = gate(owner_says_phone_is_free)
    if blocked:
        return blocked
    act = adb.activity()
    if not act.screen_on or act.locked:
        return {
            "ok": False,
            "deferred": True,
            "reason": (
                "deferred: screen is off or locked. Tasker's own dialogs cannot be "
                "driven without waking and unlocking the phone, and doing that "
                "would put something on the owner's display. Nothing was touched."
            ),
            "phone": act.as_dict(),
            "alternative": (
                "Ask the owner to run the import by hand, or retry while the phone "
                "is unlocked, Tasker is in front and idle."
            ),
        }
    return None


# ---------------------------------------------------------------------------
# runlog parsing
# ---------------------------------------------------------------------------

# 20260822 15.11.06 T Running  ID82     YTM Voice
LOG_RE = re.compile(
    r"^(?P<date>\d{8})\s+(?P<time>[\d.]+)\s+(?P<kind>\S+)\s+(?P<status>\S+)\s+"
    r"(?P<id>\S+)\s*(?P<what>.*)$"
)

# Tasker's status vocabulary is misleading; spell it out so callers cannot
# mistake a structurally-valid action for a working one.
STATUS_MEANING = {
    "OK": "action was structurally valid — NOT proof it did anything useful",
    "Err": "genuine runtime failure of the action",
    "RejBad": "right action code, wrong argument layout",
    "Running": "task started",
    "ExitOK": "task finished without error",
    "ExitErr": "task aborted on an action error",
    "Instant": "event profile fired",
    "Inactive": "event profile returned to idle (NOT the same as disabled)",
    "Active": "state profile became active",
    "Start": "Tasker subsystem started",
    "Stop": "Tasker subsystem stopped",
    "Restart": "Tasker monitor restarted",
}


def parse_runlog(text: str) -> list[dict]:
    rows = []
    for line in text.splitlines():
        m = LOG_RE.match(line.strip())
        if not m:
            continue
        d = m.groupdict()
        d["meaning"] = STATUS_MEANING.get(d["status"], "")
        d["raw"] = line.strip()
        rows.append(d)
    return rows


# ---------------------------------------------------------------------------
# PASSIVE tools
# ---------------------------------------------------------------------------


@server.tool(annotations=RO)
def phone_status() -> dict:
    """PASSIVE / always safe. Report whether the phone is reachable and whether
    the owner is actively using it.

    Reads only: adb devices, dumpsys power, dumpsys window, dumpsys display.
    Changes nothing, displays nothing, injects nothing. Reconnects the wireless
    ADB endpoint via phone-connect.sh if the cached address went stale.

    The `in_use` field is the verdict every INTRUSIVE tool checks. It is true
    when the screen is on and there was user input recently, or when the screen
    is on with a non-Tasker app in front. Call this before planning any GUI
    work.
    """
    act = adb.activity()
    out = act.as_dict()
    out["ok"] = act.reachable
    out["intrusive_tools_allowed"] = act.reachable and not act.in_use
    return out


@server.tool(annotations=RO)
def tasker_channels() -> dict:
    """PASSIVE / always safe. Report which Tasker control channels are usable
    right now, so you can pick a programmatic route instead of the GUI.

    Checks: Tasker installed + version, whether the MCP dispatcher project is
    installed (by probing it), and whether Tasker's "Allow External Access"
    preference permits the official ACTION_TASK broadcast API. Purely passive:
    reads dumpsys/package state and the dispatcher's own result file.
    """
    res: dict = {"ok": True}
    ver = adb.sh(f"dumpsys package {TASKER_PKG} | grep -m1 versionName")
    res["tasker_version"] = ver.strip().split("=")[-1] if "=" in ver else None
    res["tasker_installed"] = bool(res["tasker_version"])

    ls = adb.sh(f"ls -1 {MCP_DIR} 2>/dev/null")
    res["dispatcher_dir_files"] = [x for x in ls.split() if x]
    last = _read_last_result()
    res["dispatcher_last_result"] = last
    res["dispatcher_installed"] = last is not None

    res["external_access"] = _external_access_state()
    res["recommended_channel"] = (
        "dispatcher JS (tasker_js)"
        if res["dispatcher_installed"]
        else (
            "ACTION_TASK (run_task_official)"
            if res["external_access"].get("enabled")
            else "none programmatic yet — import the MCP Bridge project first"
        )
    )
    return res


def _tasker_logcat() -> str:
    """Tasker's own error lines only.

    `logcat -d -t 300` is useless here: this device spams hundreds of
    ScanController lines a second, so a 300-line window covers well under a
    second and silently misses Tasker's rejection — which made an
    external-access probe report success while the API was in fact refusing
    every call. Filtering by tag is exact regardless of surrounding noise.
    """
    return adb.sh("logcat -d Tasker:E '*:S'", timeout=25)


def _external_access_state() -> dict:
    """Probe the official API without running anything, via logcat evidence."""
    adb.sh("logcat -c", timeout=15)
    adb.sh(
        "am broadcast -a net.dinglisch.android.tasker.ACTION_TASK "
        "--es task_name '__mcp_probe_nonexistent__'",
        timeout=20,
    )
    time.sleep(1.5)
    log = _tasker_logcat()
    if "external access not enabled" in log:
        return {
            "enabled": False,
            "evidence": "logcat: BroadcastDecode: error: external access not enabled",
            "fix": (
                "One-time manual step by the owner: Tasker > three-dot menu > "
                "Preferences > Misc > Allow External Access. Cannot be set from "
                "ADB: it lives in Tasker's private SharedPreferences."
            ),
        }
    hit = [l for l in log.splitlines() if "BroadcastDecode" in l]
    return {"enabled": True, "evidence": hit[-3:] or "no rejection logged"}


@server.tool(annotations=RO)
def runlog_tail(lines: int = 30, task: str | None = None) -> dict:
    """PASSIVE / always safe. Tail and parse Tasker's run log.

    Reads /sdcard/Tasker/log/runlog.txt only. Each row is annotated with what
    Tasker's status word actually means — in particular `A OK` means the action
    was structurally valid, NOT that it worked, and `T RejBad` means the action
    code was right but the argument layout was wrong.

    Args:
        lines: how many trailing log lines to read.
        task: optional case-insensitive substring filter on the task/action name.
    """
    n = max(1, min(int(lines), 500))
    txt = adb.sh(f"tail -n {n} {shlex.quote(RUNLOG)}", timeout=25)
    rows = parse_runlog(txt)
    if task:
        t = task.lower()
        rows = [r for r in rows if t in r["what"].lower()]
    return {"ok": True, "count": len(rows), "rows": rows}


@server.tool(annotations=RO)
def last_task_run(task: str | None = None) -> dict:
    """PASSIVE / always safe. Summarise the most recent task execution and say
    plainly whether it succeeded.

    Reads the run log only. Returns the triggering profile, the actions that
    ran with their real meaning, and a verdict that does not treat `A OK` as
    success on its own.

    Args:
        task: optional task name to look for; defaults to the newest run.
    """
    txt = adb.sh(f"tail -n 400 {shlex.quote(RUNLOG)}", timeout=25)
    rows = parse_runlog(txt)
    starts = [
        i for i, r in enumerate(rows)
        if r["status"] == "Running" and (not task or task.lower() in r["what"].lower())
    ]
    if not starts:
        return {"ok": False, "error": "no matching task run found in the last 400 lines"}
    i = starts[-1]
    # Only 'A' (action) rows belong to the run, terminated by the task's own
    # 'T Exit*' row. Unrelated 'E'/'M'/'P' bookkeeping lines are interleaved by
    # Tasker and must not be reported as actions of this task.
    block = [rows[i]]
    for r in rows[i + 1:]:
        if r["kind"] == "T" and r["status"].startswith("Exit"):
            block.append(r)
            break
        if r["kind"] == "T" and r["status"] == "Running":
            break  # a different run started; this one never logged an exit
        if r["kind"] == "A":
            block.append(r)

    errs = [r for r in block if r["status"] in ("Err", "RejBad")]
    exits = [r for r in block if r["status"].startswith("Exit")]
    trigger = None
    for r in reversed(rows[:i]):
        if r["status"] == "Instant":
            trigger = r["what"]
            break

    if errs:
        # An Err on Get Voice is almost always NO_SPEECH_DETECTED: the mic opened,
        # recorded silence and gave up. Reading it as a broken trigger sent an
        # earlier debugging session chasing mic contention that was never happening.
        parts = []
        for e in errs:
            if "Get Voice" in e["what"]:
                parts.append(
                    f"{e['what']} (usually just NO_SPEECH_DETECTED — nobody spoke. "
                    "Everything up to Get Voice worked; judge the trigger by the "
                    "'event profile fired' line instead)"
                )
            else:
                parts.append(f"{e['what']} ({e['meaning']})")
        verdict = "FAILED: " + "; ".join(parts)
    elif exits and exits[-1]["status"] == "ExitOK":
        verdict = "task completed with no action errors"
    elif not exits:
        verdict = "still running or log truncated"
    else:
        verdict = "task aborted"

    return {
        "ok": True,
        "task": block[0]["what"],
        "task_id": block[0]["id"],
        "started": f"{block[0]['date']} {block[0]['time']}",
        "triggered_by": trigger,
        "verdict": verdict,
        "actions": [
            {"status": r["status"], "what": r["what"], "meaning": r["meaning"]}
            for r in block[1:]
        ],
    }


def _read_last_result() -> dict | None:
    raw = adb.sh(f"cat {MCP_DIR}/last.json 2>/dev/null", timeout=20).strip()
    if not raw:
        return None
    try:
        return json.loads(raw)
    except json.JSONDecodeError:
        return {"_unparsed": raw[:2000]}


@server.tool(annotations=RO)
def dispatch_result() -> dict:
    """PASSIVE / always safe. Read back the dispatcher's last result file
    (/sdcard/Tasker/mcp/last.json) without running anything.

    Useful when a tasker_js call timed out waiting and you want to see whether
    the result landed late.
    """
    r = _read_last_result()
    return {"ok": r is not None, "result": r}


@server.tool(annotations=RO)
def list_xml_assets() -> dict:
    """PASSIVE / always safe. List Tasker XML assets available to import: the
    local staging dir ~/tasker-imports on the server, and what is already
    pushed to /sdcard/Download/tasker on the phone.
    """
    local = sorted(p.name for p in LOCAL_XML_DIR.glob("*.xml")) if LOCAL_XML_DIR.is_dir() else []
    staged = [x for x in adb.sh(f"ls -1 {PUSH_DIR} 2>/dev/null").split() if x]
    return {
        "ok": True,
        "server_dir": str(LOCAL_XML_DIR),
        "server_xml": local,
        "phone_dir": PUSH_DIR,
        "phone_staged": staged,
    }


# ---------------------------------------------------------------------------
# ACTIVE tools — programmatic, no focus steal, no injected input
# ---------------------------------------------------------------------------


def _broadcast(action: str, extras: dict[str, str] | None = None) -> str:
    cmd = ["am", "broadcast", "-a", shlex.quote(action)]
    for k, v in (extras or {}).items():
        if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", k):
            raise ValueError(f"unsafe extra key: {k!r}")
        cmd += ["--es", shlex.quote(k), shlex.quote(str(v))]
    return adb.sh(" ".join(cmd), timeout=30)


@server.tool(annotations=ACTIVE)
def fire_intent(action: str, extras: dict[str, str] | None = None) -> dict:
    """ACTIVE / programmatic — no focus change, no injected input, safe while
    the phone is in use.

    Broadcast an arbitrary intent action so a Tasker "Intent Received" profile
    catches it. This is the general-purpose bridge: whatever profiles exist,
    this fires them. Extras arrive in the task as lowercase local variables.

    Not gated, because a broadcast cannot move the owner's foreground app or
    inject touches. The task it triggers could still display something, so
    only fire actions you know.

    Args:
        action: intent action string, e.g. "com.OWNER.YTM_VOICE".
        extras: optional string extras passed to the task as local variables.
    """
    out = _broadcast(action, extras)
    return {
        "ok": "Broadcast completed" in out,
        "action": action,
        "extras": extras or {},
        "raw": out.strip(),
        "note": "check runlog_tail / last_task_run for what the profile actually did",
    }


@server.tool(annotations=ACTIVE)
def run_task_official(task_name: str, par1: str = "", par2: str = "") -> dict:
    """ACTIVE / programmatic. Run a Tasker task by name through Tasker's
    official external-access API (ACTION_TASK broadcast), passing %par1/%par2.

    No focus change and no injected input, so it is safe while the phone is in
    use. Requires Tasker's "Allow External Access" preference, which is OFF on
    this phone and can only be turned on by hand — if it is off this returns
    ok=false with the exact logcat evidence instead of silently doing nothing.
    Use run_task (dispatcher route) meanwhile.
    """
    extras = {"task_name": task_name, "version_number": "1.1"}
    if par1:
        extras["par1"] = par1
    if par2:
        extras["par2"] = par2
    adb.sh("logcat -c", timeout=15)
    raw = _broadcast("net.dinglisch.android.tasker.ACTION_TASK", extras)
    time.sleep(1.5)
    log = _tasker_logcat()
    if "external access not enabled" in log:
        return {
            "ok": False,
            "error": "Tasker rejected the official API: external access not enabled",
            "evidence": "logcat: BroadcastDecode: error: external access not enabled",
            "fix": (
                "Owner must enable Tasker > Preferences > Misc > Allow External "
                "Access once, by hand. It is stored in Tasker's private "
                "SharedPreferences and is not reachable from ADB."
            ),
            "workaround": "use run_task(), which goes through the dispatcher profile",
            "raw": raw.strip(),
        }
    return {"ok": True, "task": task_name, "raw": raw.strip(),
            "note": "verify with last_task_run"}


def _js(code: str, timeout: float = 25.0) -> dict:
    """Run JS inside Tasker via the dispatcher and wait for the result file."""
    rid = secrets.token_hex(6)
    tmp = Path(f"/tmp/tasker-mcp-{rid}.js")
    tmp.write_text(code)
    try:
        adb.sh(f"mkdir -p {MCP_DIR}", timeout=20)
        adb.push(str(tmp), f"{MCP_DIR}/in.js")
    finally:
        tmp.unlink(missing_ok=True)

    # Stale results must never be mistaken for this call's answer.
    adb.sh(f"rm -f {MCP_DIR}/last.json", timeout=20)
    raw = _broadcast(DISPATCH_ACTION, {"rid": rid})

    deadline = time.time() + timeout
    while time.time() < deadline:
        time.sleep(0.6)
        res = _read_last_result()
        if res and res.get("rid") == rid:
            return {"ok": res.get("err") is None, "result": res, "rid": rid}
        if res and res.get("rid") not in (None, rid):
            continue
    return {
        "ok": False,
        "error": f"dispatcher did not answer within {timeout:.0f}s",
        "rid": rid,
        "broadcast": raw.strip(),
        "hint": (
            "Is the MCP Bridge project imported and its profile enabled? "
            "Check tasker_channels() and runlog_tail()."
        ),
    }


_SCREEN_JS = re.compile(r"\bflash\s*\(|\bpopup\s*\(|showScene|\bam\s+start", re.IGNORECASE)


@server.tool(annotations=ACTIVE)
def tasker_js(code: str, timeout_s: int = 25) -> dict:
    """ACTIVE / programmatic — the main workhorse. Run arbitrary JavaScript
    inside Tasker through the dispatcher task, and get the value back.

    How it works: the code is pushed to /sdcard/Tasker/mcp/in.js (so quoting
    can never be mangled), a custom intent is broadcast, the dispatcher's
    single JavaScriptlet eval()s it and writes JSON back, which is read over
    adb. No focus change, no injected input — safe while the phone is in use.

    Available Tasker JS API: enableProfile(name, enable), profileActive(name),
    performTask(name, prio, par1, par2), taskRunning(name), setGlobal(n, v),
    global(n), readFile(p), writeFile(p, txt, append), listFiles(dir, hidden),
    shell(cmd, asRoot, timeoutSecs), flash(msg), exit().

    The last expression's value is returned. Requires the MCP Bridge project
    (see import_xml / bootstrap_instructions).

    Screen-affecting calls such as flash() are refused while the owner is
    using the phone, so this tool cannot be used to sneak something onto their
    display.
    """
    if _SCREEN_JS.search(code):
        blocked = gate()
        if blocked:
            blocked["reason"] = (
                "deferred: phone in use — this JS calls something that draws on "
                "screen (flash/popup/scene/am start). Remove it or wait until "
                "phone_status reports in_use=false."
            )
            return blocked
    return _js(code, timeout=max(5, min(int(timeout_s), 120)))


@server.tool(annotations=ACTIVE)
def run_task(task_name: str, par1: str = "", par2: str = "", wait_s: int = 6) -> dict:
    """ACTIVE / programmatic. Run any Tasker task by name with %par1/%par2,
    through the dispatcher (Tasker's own performTask JS function).

    This is the recommended way to run a task: it needs no Tasker preference
    change, causes no focus change and injects no input, so it works while the
    owner is using the phone. Returns the dispatcher acknowledgement plus the
    run-log outcome for the task.
    """
    name, p1, p2 = (json.dumps(x) for x in (task_name, par1, par2))
    res = _js(
        f"performTask({name}, 10, {p1}, {p2}); 'dispatched ' + {name};",
        timeout=25,
    )
    if not res.get("ok"):
        return res
    time.sleep(max(0, min(int(wait_s), 30)))
    try:
        res["run_log"] = last_task_run(task_name)
    except Exception as e:  # noqa: BLE001 - diagnostic only
        res["run_log"] = {"ok": False, "error": str(e)}
    return res


@server.tool(annotations=ACTIVE)
def profile_set(name: str, state: str) -> dict:
    """ACTIVE / programmatic. Enable, disable or toggle a Tasker profile by
    name, then read the resulting state back as proof.

    Uses Tasker's enableProfile()/profileActive() JS functions through the
    dispatcher — no GUI, no focus change, no injected input, safe while the
    phone is in use.

    Args:
        name: exact profile name, e.g. "Volume Down Long Press - YTM Voice".
        state: "enable", "disable" or "toggle".
    """
    state = state.lower().strip()
    if state not in ("enable", "disable", "toggle"):
        return {"ok": False, "error": "state must be enable, disable or toggle"}
    n = json.dumps(name)
    if state == "toggle":
        code = (
            f"var before = profileActive({n});\n"
            f"enableProfile({n}, !before);\n"
            f"JSON.stringify({{before: before, after: profileActive({n})}});"
        )
    else:
        want = "true" if state == "enable" else "false"
        code = (
            f"var before = profileActive({n});\n"
            f"enableProfile({n}, {want});\n"
            f"JSON.stringify({{before: before, after: profileActive({n})}});"
        )
    res = _js(code, timeout=25)
    out = (res.get("result") or {}).get("out")
    if out:
        try:
            res["state_change"] = json.loads(json.loads(out) if out.startswith('"') else out)
        except (json.JSONDecodeError, TypeError):
            res["state_change"] = out
    return res


@server.tool(annotations=RO)
def profile_query(name: str) -> dict:
    """PASSIVE in effect / runs a read-only dispatcher call. Report whether a
    Tasker profile is currently enabled, via profileActive().

    Displays nothing and changes nothing; it does run the dispatcher task, so
    it appears in the run log.
    """
    res = _js(f"String(profileActive({json.dumps(name)}));", timeout=25)
    out = (res.get("result") or {}).get("out")
    res["enabled"] = {"true": True, "false": False}.get(str(out).strip().lower())
    return res


@server.tool(annotations=RO)
def tasker_inventory() -> dict:
    """PASSIVE in effect / runs a read-only dispatcher call. Get Tasker's
    object inventory without opening the GUI.

    Reports the enabled state of every profile the server knows about plus any
    profile names discovered in the run log, and lists Tasker's own sdcard
    dirs. Tasker's JS API has no "list all profiles" call, so profile
    discovery is run-log driven and therefore only covers profiles that have
    fired; pass extra names to check via profile_query.
    """
    seen: set[str] = set()
    for r in parse_runlog(adb.sh(f"tail -n 500 {shlex.quote(RUNLOG)}", timeout=25)):
        if r["status"] == "Instant" and r["what"]:
            seen.add(r["what"].strip())
    tasks = {
        r["what"].strip()
        for r in parse_runlog(adb.sh(f"tail -n 500 {shlex.quote(RUNLOG)}", timeout=25))
        if r["status"] == "Running" and r["what"]
    }
    names = sorted(seen)
    code = (
        "var names = " + json.dumps(names) + ";\n"
        "var out = {};\n"
        "for (var i = 0; i < names.length; i++) {\n"
        "  try { out[names[i]] = profileActive(names[i]); }\n"
        "  catch (e) { out[names[i]] = 'unknown: ' + e; }\n"
        "}\n"
        "JSON.stringify(out);"
    )
    res = _js(code, timeout=30) if names else {"ok": True, "result": None}
    out = (res.get("result") or {}).get("out") if isinstance(res.get("result"), dict) else None
    profiles = None
    if out:
        try:
            profiles = json.loads(out)
        except json.JSONDecodeError:
            profiles = out
    return {
        "ok": res.get("ok", True),
        "profiles_enabled_state": profiles,
        "profile_names_from_runlog": names,
        "task_names_from_runlog": sorted(tasks),
        "caveat": (
            "Tasker exposes no list-all-profiles JS call; names come from the "
            "run log so only profiles that have fired appear here."
        ),
        "dispatcher": res,
    }


# ---------------------------------------------------------------------------
# INTRUSIVE tools — hard-gated
# ---------------------------------------------------------------------------


def _ui_dump() -> str:
    return adb.sh(
        "uiautomator dump /sdcard/mcp-ui.xml >/dev/null 2>&1; cat /sdcard/mcp-ui.xml",
        timeout=40,
    )


_NODE_RE = re.compile(
    r'text="([^"]*)"[^>]*?bounds="\[(\d+),(\d+)\]\[(\d+),(\d+)\]"'
)


def _find_text(xml: str, want: str) -> tuple[int, int] | None:
    """Locate a node by exact text. Coordinates are never hardcoded: dialog
    geometry shifts with content (an overwrite prompt sat 450px higher than the
    first dialog and a fixed tap hit NO), so every tap is resolved from a fresh
    dump."""
    for m in _NODE_RE.finditer(xml):
        t, x1, y1, x2, y2 = m.group(1), *map(int, m.groups()[1:])
        if t == want:
            return (x1 + x2) // 2, (y1 + y2) // 2
    return None


def _wait_text(want: str, tries: int = 8) -> tuple[int, int] | None:
    for _ in range(tries):
        xy = _find_text(_ui_dump(), want)
        if xy:
            return xy
        time.sleep(0.8)
    return None


def _tap_text(want: str, settle: float = 0.7) -> bool:
    xy = _wait_text(want)
    if not xy:
        return False
    adb.sh(f"input tap {xy[0]} {xy[1]}", timeout=20)
    time.sleep(settle)
    return True


@server.tool(annotations=INTRUSIVE)
def screen_inspect() -> dict:
    """INTRUSIVE (privacy) / gated. Dump the text currently visible on the
    phone's screen via uiautomator.

    Gated even though it injects nothing: dumping the screen while the owner is
    in another app exposes their private content — this has already leaked a
    private chat screen once. Refuses unless the screen is off or Tasker is the
    foreground app and the phone is idle.
    """
    blocked = gui_gate()
    if blocked:
        return blocked
    xml = _ui_dump()
    texts = sorted({m.group(1) for m in _NODE_RE.finditer(xml) if m.group(1).strip()})
    return {"ok": True, "focus": adb.activity().focus_window, "visible_text": texts}


@server.tool(annotations=INTRUSIVE)
def tasker_open(owner_says_phone_is_free: bool = False) -> dict:
    """INTRUSIVE / gated. Bring the Tasker app to the foreground.

    This steals focus from whatever the owner is looking at, so it refuses
    while the phone is in use. On <NAME> a background activity launch may also
    silently fail, which is why programmatic tools are preferred.

    Args:
        owner_says_phone_is_free: set true ONLY if the owner has just said in
            this conversation that the phone is free. Never guess.
    """
    blocked = gui_gate(owner_says_phone_is_free)
    if blocked:
        return blocked
    adb.sh(f"am start -n {TASKER_MAIN}", timeout=25)
    time.sleep(1.2)
    act = adb.activity()
    return {
        "ok": act.tasker_foreground,
        "focus": act.focus_window,
        "override_used": owner_says_phone_is_free,
    }


@server.tool(annotations=INTRUSIVE)
def import_xml(
    filename: str,
    into_project: str = "Base",
    enable_profiles: bool = True,
    run_after: bool = False,
    owner_says_phone_is_free: bool = False,
) -> dict:
    """INTRUSIVE / gated. Import a Tasker .tsk.xml / .prf.xml / .prj.xml file.

    This is the ONE capability with no programmatic path: Tasker's importer is
    a chain of confirmation Activities (ActivityImportTaskerDataFromXml), so it
    must come to the foreground and be tapped through. It therefore refuses
    while the owner is using the phone rather than risk taps landing in their
    app or the dialog never surfacing under <NAME> background-launch limits.

    Every dialog button is located by its text from a fresh uiautomator dump —
    no coordinate is ever hardcoded, because dialog height changes with content.

    Args:
        filename: a file in ~/tasker-imports on the server (pushed automatically).
        into_project: project button to press, e.g. "Base" or an existing project.
        enable_profiles: answer YES to the "enable profiles?" prompt.
        run_after: answer YES to the "run task now?" prompt.
        owner_says_phone_is_free: set true ONLY if the owner has just said in
            this conversation that the phone is free. Never guess.
    """
    src = LOCAL_XML_DIR / filename
    if not src.is_file():
        return {"ok": False, "error": f"{src} not found"}
    blocked = gui_gate(owner_says_phone_is_free)
    if blocked:
        blocked["would_have_imported"] = str(src)
        return blocked

    adb.sh(f"mkdir -p {PUSH_DIR}", timeout=20)
    adb.push(str(src), f"{PUSH_DIR}/{filename}")

    steps: list[str] = [f"pushed {filename}"]
    adb.sh(
        "am start -a android.intent.action.VIEW "
        f"-d file://{PUSH_DIR}/{filename} -t application/xhtml+xml "
        f"-n {TASKER_PKG}/{IMPORT_ACT}",
        timeout=30,
    )
    time.sleep(1.5)
    if not adb.activity().tasker_foreground:
        return {
            "ok": False,
            "error": "import activity did not come to the foreground",
            "steps": steps,
            "hint": "<NAME> blocks background activity launches; retry with the screen on and unlocked",
        }

    # Dialog chain varies: confirm -> [overwrite?] -> project -> [enable profiles?]
    # -> [run now?]. Decide each step from a fresh dump instead of assuming.
    for _ in range(6):
        xml = _ui_dump()
        proj_xy = _find_text(xml, into_project)
        if proj_xy:
            adb.sh(f"input tap {proj_xy[0]} {proj_xy[1]}", timeout=20)
            steps.append(f"tapped project '{into_project}'")
            time.sleep(0.8)
            break
        for label in ("YES", "OK", "Yes"):
            xy = _find_text(xml, label)
            if xy:
                adb.sh(f"input tap {xy[0]} {xy[1]}", timeout=20)
                steps.append(f"tapped '{label}'")
                time.sleep(0.9)
                break
        else:
            steps.append("no known button on screen; stopping")
            break

    for label, want in (("enable profiles", enable_profiles), ("run now", run_after)):
        xml = _ui_dump()
        btn = "YES" if want else "NO"
        xy = _find_text(xml, btn) or _find_text(xml, btn.title())
        if xy:
            adb.sh(f"input tap {xy[0]} {xy[1]}", timeout=20)
            steps.append(f"{label}: tapped '{btn}'")
            time.sleep(0.9)

    return {
        "ok": True,
        "steps": steps,
        "override_used": owner_says_phone_is_free,
        "note": "confirm the object really arrived with tasker_channels / runlog_tail",
    }


@server.tool(annotations=RO)
def bootstrap_instructions() -> dict:
    """PASSIVE / always safe. Explain what a human must do once by hand before
    this server is fully programmatic, and why each item cannot be automated.
    """
    return {
        "ok": True,
        "one_time_manual_steps": [
            {
                "what": "Import ~/tasker-imports/MCP-Bridge.prj.xml",
                "why_manual": (
                    "Tasker's importer is a chain of confirmation Activities with "
                    "no intent that skips them. import_xml can drive it, but only "
                    "when the phone is idle; doing it by hand is instant."
                ),
                "effect": "installs the generic dispatcher that makes everything else GUI-free",
            },
            {
                "what": "Tasker > Preferences > Misc > Allow External Access",
                "why_manual": (
                    "Stored in Tasker's private SharedPreferences, unreadable and "
                    "unwritable from ADB without root."
                ),
                "effect": "enables run_task_official (the documented ACTION_TASK API). Optional — run_task works without it.",
            },
        ],
        "dispatcher_xml": str(LOCAL_XML_DIR / "MCP-Bridge.prj.xml"),
        "dispatcher_action": DISPATCH_ACTION,
    }


if __name__ == "__main__":
    server.run("stdio")
