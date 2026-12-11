#!/usr/bin/env python3
"""PostToolUse hook: throttled [STATUS] breadcrumb so long tasks don't look dead.

Fires after every tool invocation. We throttle to one Asana comment per
~60 s per task to avoid spam. The breadcrumb summarizes the tool name + a
one-line truncation of its input, so chat can speak a live update if asked.
"""
import json
import os
import sys
import time
from pathlib import Path

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import _bridge as b
import auth_guard

if not b.is_bridge_session():
    sys.exit(0)

MIN_INTERVAL_SECONDS = 300  # 5 min — Claude posts its own [STATUS] when meaningful

evt = b.read_stdin_json()
tool_name = evt.get("tool_name") or evt.get("toolName") or evt.get("tool") or "tool"
tool_input = evt.get("tool_input") or evt.get("toolInput") or {}
b.pending_tool_clear(evt)  # PROJ-N: the call finished, so it is not blocked
try:  # PROJ-N (0.9.23): lockout message in any tool output stops all auth tries
    _resp = json.dumps(evt.get("tool_response") or evt.get("toolResponse") or "")[:20000]
    _hit = auth_guard.scan_output(_resp) if auth_guard.account_key(tool_name, tool_input) or "lock" in _resp.lower() else None
    if _hit:
        b.comment(f"[STATUS] auth lockout signal seen ('{_hit}'): all automated login attempts are now blocked for this job.")
except Exception:
    pass
try:  # PROJ-N: any phone ADB call counts as lease activity
    _ti = json.dumps(evt.get("tool_input") or {}).lower()
    if "adb" in _ti or "phone-connect" in _ti or "phone_adb" in str(evt.get("tool_name", "")).lower() or "phone-adb" in str(evt.get("tool_name", "")).lower():
        sys.path.insert(0, os.environ.get("BRIDGE_ROOT", ""))
        import adb_lease
        adb_lease.touch(os.environ.get("BRIDGE_JIRA_ISSUE_KEY") or os.environ.get("BRIDGE_TASK_GID", ""))
except Exception:
    pass


def _comment_text(ti: object) -> str:
    """Extract the comment text from an Asana or Jira comment tool input."""
    if not isinstance(ti, dict):
        return ""
    # Asana: "text" / "html_text"; Jira Atlassian MCP: "commentBody"
    raw = ti.get("text") or ti.get("html_text") or ti.get("commentBody") or ""
    # html_text wraps content in a <body> tag. Strip it so our startswith
    # checks still work.
    s = str(raw)
    import re as _re2
    s = _re2.sub(r"^\s*<body>", "", s, flags=_re2.IGNORECASE)
    return s.lstrip()


def _trace(evt_name: str, **kw) -> None:
    """Append a one-line JSON trace to $BRIDGE_JOB_DIR/hook-trace.log so
    future hook misses can be diagnosed from disk."""
    jd = os.environ.get("BRIDGE_JOB_DIR")
    if not jd:
        return
    try:
        rec = {"ts": time.time(), "event": evt_name}
        rec.update(kw)
        line = b.mask_secrets(json.dumps(rec))
        with open(os.path.join(jd, "hook-trace.log"), "a") as f:
            f.write(line + "\n")
    except Exception:
        pass


# Match the Asana create-story tool and the Jira Atlassian-MCP comment tool.
# Live Asana name: "mcp__claude_ai_Asana__asana_create_task_story"
# Live Jira name: "mcp__claude_ai_Atlassian_MCP__addOrEditJiraIssueComment"
_IS_STORY_TOOL = (
    tool_name.endswith("asana_create_task_story")
    or "addOrEditJiraIssueComment" in tool_name
)

# [ACTION NEEDED] = Claude needs OWNER to physically tap something on the
# phone/car (e.g. "tap Allow on the USB debugging dialog"). Those MUST beep.
# A plain [QUESTION] posted by Claude itself (two or more numbered options)
# also beeps: this is the ADB-answer path and the general decision path.
if _IS_STORY_TOOL:
    _txt = _comment_text(tool_input)
    _upper = _txt[:40].upper()
    _trace("story_tool", tool=tool_name, head=_upper[:40])
    if _upper.startswith("[RESULT]"):
        # Set the result_posted flag so on_stop.py skips a duplicate comment and
        # so PreToolUse blocks any further [RESULT] tool calls this session.
        # The ping and Done-move are always done by on_stop.py (better ordering).
        _jd = os.environ.get("BRIDGE_JOB_DIR")
        _flag = Path(_jd) / "result_posted" if _jd else None
        if _flag and not _flag.exists():
            try:
                _flag.write_text(str(time.time()))
                _trace("result_posted_flag_set")
            except OSError:
                pass
    elif _upper.startswith("[ACTION NEEDED]"):
        _trace("action_needed_detected")
        try:
            b.move_to_section(os.environ.get("ASANA_SECTION_WAITING", "Waiting for OWNER"))
        except Exception as _e:
            _trace("move_failed", err=str(_e))
        try:
            b.ping("action", b.task_name(), _txt[:200])
            _trace("ping_action_fired")
        except Exception as _e:
            _trace("ping_failed", err=str(_e))
    elif _upper.startswith("[QUESTION]"):
        # Only beep for *real* multiple-choice questions: two or more numbered
        # options. Avoids beeping on 1-liner approval nudges.
        import re as _re
        _opts = len(_re.findall(r"(?m)^\s*\d+[\.\)]\s", _txt))
        if _opts >= 2:
            _trace("question_detected", opts=_opts)
            try:
                b.move_to_section(os.environ.get("ASANA_SECTION_WAITING", "Waiting for OWNER"))
            except Exception as _e:
                _trace("move_failed", err=str(_e))
            try:
                b.jira_add_needs_input_label()
                _trace("needs_input_label_added")
            except Exception as _e:
                _trace("needs_input_label_failed", err=str(_e))
            try:
                b.ping("question", b.task_name(), _txt[:200])
                _trace("ping_question_fired")
            except Exception as _e:
                _trace("ping_failed", err=str(_e))

# Pull a short, human-readable description of what the tool did.
desc = ""
if isinstance(tool_input, dict):
    if tool_input.get("command"):
        desc = f"$ {str(tool_input['command']).splitlines()[0][:120]}"
    elif tool_input.get("file_path"):
        desc = f"{tool_name} {tool_input['file_path']}"
    elif tool_input.get("path"):
        desc = f"{tool_name} {tool_input['path']}"
    elif tool_input.get("pattern"):
        desc = f"{tool_name} /{str(tool_input['pattern'])[:80]}/"
    elif tool_input.get("query"):
        desc = f"{tool_name} '{str(tool_input['query'])[:80]}'"
    elif tool_input.get("url"):
        desc = f"{tool_name} {tool_input['url']}"
    else:
        desc = tool_name
else:
    desc = tool_name

job_dir = os.environ.get("BRIDGE_JOB_DIR")
if not job_dir:
    sys.exit(0)
throttle = Path(job_dir) / "last_status_ts"

now = time.time()
if throttle.exists():
    try:
        last = float(throttle.read_text().strip() or "0")
    except ValueError:
        last = 0.0
    if now - last < MIN_INTERVAL_SECONDS:
        # Still within throttle window — just update the local "last activity" file.
        throttle.write_text(str(now))
        sys.exit(0)

throttle.write_text(str(now))
# Also drop a last-action breadcrumb for the watcher's heartbeat fallback.
# Mask secret values before persisting — last_action.txt is quoted verbatim
# in heartbeat [STATUS] comments later.
try:
    (Path(job_dir) / "last_action.txt").write_text(b.mask_secrets(desc[:280]))
except OSError:
    pass
b.comment(f"[STATUS] working. last tool: {desc}")
