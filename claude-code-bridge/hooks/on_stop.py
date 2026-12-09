#!/usr/bin/env python3
"""Stop hook: a turn completed.

Ordinary turns are breadcrumbs → [STATUS] (no ping, no section move).
Only a real final result — detected as a line that starts with [RESULT] in
the assistant's last message — posts a [RESULT] comment, soft-chimes the
phone, and moves the task to Done.
"""
import os
import re
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import _bridge as b

if not b.is_bridge_session():
    sys.exit(0)

evt = b.read_stdin_json()
b.pending_tools_clear_all()  # PROJ-N: turn over, nothing can be pending

# Debug log (kept small: appended ndjson per turn).
_job_dir = os.environ.get("BRIDGE_JOB_DIR")
if _job_dir:
    try:
        from pathlib import Path as _P
        import json as _json
        _p = _P(_job_dir, "stop-events.ndjson")
        _p.write_text(
            (_p.read_text() if _p.exists() else "") + _json.dumps(evt) + "\n"
        )
    except Exception:
        pass

transcript = evt.get("transcript_path") or evt.get("transcript") or evt.get("session_file")
session_id = evt.get("session_id") or evt.get("sessionId")
reply = b.last_assistant_text(transcript, max_chars=4000, session_id=session_id)

RESULT_LINE = re.compile(r"(?m)^\s*\[RESULT\]\s*", re.IGNORECASE)
has_result_tag = bool(reply) and bool(RESULT_LINE.search(reply))


def _post_cost_comment(transcript_path: str | None, sid: str | None) -> None:
    """Post a [COST] one-liner with model + token counts for this turn."""
    try:
        model, usage = b.last_assistant_usage(transcript_path, session_id=sid)
        if not usage:
            return
        tin = usage.get("input_tokens", 0)
        tout = usage.get("output_tokens", 0)
        cr = usage.get("cache_read_input_tokens", 0)
        cc = usage.get("cache_creation_input_tokens", 0)
        parts = [f"[COST] model={model or '?'}, tokens in/out={tin}/{tout}"]
        if cr or cc:
            parts.append(f"cache_read={cr}, cache_write={cc}")
        b.comment(", ".join(parts))
    except Exception:
        pass


# Spend / usage limit detection. Mirrors bridge.py's SPEND_LIMIT_RE so the
# Stop hook and the watcher agree on what counts as a parkable stop.
SPEND_LIMIT_RE = re.compile(
    r"(?:(?:spend|usage|rate)\s+limit"
    r"|(?:reached|hit|exceeded)\s+(?:the\s+|your\s+)?(?:spend|usage|rate|quota|daily)"
    r"|your\s+(?:usage|spend|quota)\s+(?:will\s+)?reset"
    r"|claude\s+(?:ai\s+)?(?:usage|rate)\s+limit)",
    re.IGNORECASE,
)


def _parse_reset_epoch(text: str) -> float | None:
    """Mirror of bridge.py's _parse_reset_epoch — kept in sync with that one."""
    if not text:
        return None
    import time as _t
    base = _t.time()
    low = text.lower()
    m = re.search(r"\b(?:resets?|resumes?|back)\s+in\s+(\d+)\s*(minute|min|hour|hr|h|m)s?\b", low)
    if m:
        n = int(m.group(1))
        unit = m.group(2)
        secs = n * 60 if unit.startswith(("minute", "min", "m")) else n * 3600
        return base + secs
    m = re.search(r"\b(?:resets?|resumes?)\s+at\s+(\d{1,2})(?::(\d{2}))?\s*(am|pm|utc)?", low)
    if m:
        hour = int(m.group(1))
        minute = int(m.group(2) or 0)
        suf = m.group(3) or ""
        if suf == "pm" and hour < 12:
            hour += 12
        elif suf == "am" and hour == 12:
            hour = 0
        target_time_of_day = (hour % 24) * 3600 + minute * 60
        day_start_utc = int(base // 86400) * 86400
        target_epoch = day_start_utc + target_time_of_day
        if target_epoch <= base:
            target_epoch += 86400
        return float(target_epoch)
    return None


def _park_for_limit(reply_text: str, sid: str) -> bool:
    """Write $BRIDGE_JOB_DIR/.parked.json and post `[STATUS] Paused - usage
    limit ...`. Returns True iff we parked, so the caller skips the normal
    Done/Result flow. Does NOT fail the task — the watcher's reaper treats
    a parked task as still-Running, and _try_resume_parked respawns the
    same session via `claude --resume <session_id>` at the reset time + a
    3-minute buffer."""
    if not reply_text or not SPEND_LIMIT_RE.search(reply_text):
        return False
    jd = os.environ.get("BRIDGE_JOB_DIR")
    if not jd:
        return False
    import time as _t, json as _json
    # +3 min buffer so we don't race the reset and immediately hit the
    # limit again on the first tool call.
    reset_epoch = (_parse_reset_epoch(reply_text) or (_t.time() + 3600)) + 180
    try:
        with open(os.path.join(jd, ".parked.json"), "w") as f:
            _json.dump({
                "session_id": sid or "",
                "reset_epoch": reset_epoch,
                "excerpt": reply_text[:400],
                "kind": "usage_limit",
                "parked_at": _t.time(),
                "attempt": 1,
            }, f, indent=2)
    except OSError:
        return False
    try:
        import time as _t2
        human = _t2.strftime("%Y-%m-%dT%H:%M:%SZ", _t2.gmtime(reset_epoch))
        minutes = int(max(0, reset_epoch - _t2.time()) / 60)
        b.comment(
            f"[STATUS] Paused - usage limit. Auto-resume at {human} "
            f"(~{minutes} min, +3 min buffer). Tmux stays alive; "
            "post any comment to resume immediately."
        )
    except Exception:
        pass
    return True


if _park_for_limit(reply, session_id or ""):
    sys.exit(0)


if has_result_tag:
    # Check if [RESULT] was already posted this turn via the story tool call.
    # on_post_tool_use.py sets result_posted when the tool fires; if the flag
    # is already there, skip the duplicate comment but still move to Done.
    _jd = os.environ.get("BRIDGE_JOB_DIR")
    _already_posted = bool(_jd and os.path.exists(os.path.join(_jd, "result_posted")))
    if not _already_posted:
        body = reply.strip()
        if not body.lstrip().upper().startswith("[RESULT]"):
            body = f"[RESULT] {body}"
        # cap at 4K to stay comfortably within Asana's comment render budget
        if len(body) > 4000:
            body = body[:3999] + "…"
        b.comment(body)
        # Mark as posted so re-entry of this hook doesn't double-post.
        try:
            if _jd:
                from pathlib import Path as _P3
                import time as _t3
                _P3(_jd, "result_posted").write_text(str(_t3.time()))
        except Exception:
            pass
    _post_cost_comment(transcript, session_id)
    b.move_to_section(os.environ.get("ASANA_SECTION_DONE", "Done"))
    # Always fire the soft chime once — either the tool path or the text path
    # brought us here; the phone gets exactly one "result" ping per task.
    b.jira_mention("result", reply[:200])  # Jira mobile push via @mention
    b.ping("result", b.task_name(), reply[:200])
    # Reset the unexpected-end strike counter on a real [RESULT]. The
    # watcher's reaper uses this to fail a job after 4 consecutive
    # crashes/reboots without progress; a real result wipes the slate.
    try:
        if _jd:
            from pathlib import Path as _P2
            _P2(_jd, ".unexpected_ends").unlink(missing_ok=True)
    except Exception:
        pass
else:
    # Trim the STATUS echo to the first line only — the full reply was
    # previously appended here but created very long Jira comments.
    text = "[STATUS] turn complete."
    if reply:
        first_line = next((ln.strip() for ln in reply.splitlines() if ln.strip()), "")
        if first_line:
            text = f"[STATUS] turn complete — {first_line[:280]}"
    b.comment(text)
    _post_cost_comment(transcript, session_id)
