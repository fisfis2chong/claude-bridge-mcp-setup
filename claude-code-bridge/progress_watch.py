"""Progress status line + script-based stall check (PROJ-N).

Pure logic only — no Jira, tmux or LLM calls — so it is unit-testable.
bridge.py does the I/O around these helpers.

Contract:
  * The job writes "NN|<current step>" to $BRIDGE_JOB_DIR/progress.txt.
  * The watcher publishes it as ONE Jira comment "[PROGRESS] NN% - <step>"
    and edits that comment in place (never a new comment per update).
  * A job is stalled only if BOTH the percentage and the step have been
    unchanged for STALL_SECONDS (20 min). The check runs every CHECK_SECONDS.
"""
from __future__ import annotations

import re
from typing import Any

STALL_SECONDS = 20 * 60
CHECK_SECONDS = 15 * 60
PROGRESS_PREFIX = "[PROGRESS]"

_PROGRESS_RE = re.compile(r"^\s*(\d{1,3})\s*\|\s*(.+?)\s*$")


def parse_progress(text: str) -> tuple[int, str] | None:
    """Parse 'NN|step' (first non-empty line). Returns (pct, step) or None."""
    for line in (text or "").splitlines():
        if not line.strip():
            continue
        m = _PROGRESS_RE.match(line)
        if not m:
            return None
        pct = max(0, min(100, int(m.group(1))))
        step = " ".join(m.group(2).split())[:200]
        return pct, step
    return None


def format_line(pct: int, step: str, note: str | None = None) -> str:
    """The single status line the watcher keeps in Jira."""
    line = f"{PROGRESS_PREFIX} {pct}% - {step}"
    if note:
        line += f" · self-heal: {note}"
    return line


def step_state(state: dict[str, Any] | None, pct: int, step: str, now: float) -> dict[str, Any]:
    """Return updated tracking state. changed_ts moves only when pct or step changes."""
    st = dict(state or {})
    if st.get("pct") != pct or st.get("step") != step or "changed_ts" not in st:
        st["pct"] = pct
        st["step"] = step
        st["changed_ts"] = now
    return st


def is_stalled(state: dict[str, Any], now: float) -> bool:
    """True only when pct+step have been unchanged for STALL_SECONDS."""
    changed = state.get("changed_ts")
    if changed is None:
        return False
    return (now - float(changed)) >= STALL_SECONDS


def due_for_check(last_check_ts: float, now: float) -> bool:
    return (now - last_check_ts) >= CHECK_SECONDS
