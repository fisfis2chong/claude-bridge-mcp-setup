#!/usr/bin/env python3
"""Notification hook: fires when claude wants input or a permission decision.

Round-2 rule: permission/approval prompts are silent and never move the task
to Waiting. Only a real decision — a numbered-options question posted by the
assistant itself — beeps and goes to Waiting. Bare "?" doesn't count.
"""
import os
import re
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import _bridge as b

if not b.is_bridge_session():
    sys.exit(0)

evt = b.read_stdin_json()
msg = (evt.get("message") or evt.get("notification") or "Claude Code is waiting for input").strip()
low = msg.lower()

PERMISSION_MARKERS = ("permission", "approve", "approval", "allow this", "bash command")
IDLE_MARKERS = (
    "waiting for your input",
    "waiting for input",
    "idle",
    "task completed",
    "finished",
)

# A real question has at least two numbered options (1) ... 2) ...).
has_numbered_options = len(re.findall(r"(?m)^\s*\d+[\.\)]\s", msg)) >= 2

is_real_question = (
    has_numbered_options
    and not any(m in low for m in IDLE_MARKERS)
    and not any(p in low for p in PERMISSION_MARKERS)
)

transcript = evt.get("transcript_path") or evt.get("transcript") or evt.get("session_file")
session_id = evt.get("session_id") or evt.get("sessionId")
ctx = b.last_assistant_text(transcript, max_chars=800, session_id=session_id)

if is_real_question:
    headline = msg.strip()
    MAX = 300
    if len(headline) > MAX:
        headline = headline[: MAX - 1] + "…"
    b.comment(f"[QUESTION] {headline}")
    if ctx:
        b.comment(f"[STATUS] context for the question above:\n{ctx}")
    b.move_to_section(os.environ.get("ASANA_SECTION_WAITING", "Waiting for OWNER"))
    b.jira_add_needs_input_label()         # triggers automation rule → push notification
    b.jira_mention("question", headline)   # fallback in-app mention (no push if same account)
    b.ping("question", b.task_name(), msg[:200])
else:
    # Silent breadcrumb — no ping, no section move. Covers permission prompts
    # (auto mode will decide), idle notifications, and anything else.
    kind = "permission prompt" if any(p in low for p in PERMISSION_MARKERS) else "idle notification"
    b.comment(f"[STATUS] {kind}: {msg[:280]}")
