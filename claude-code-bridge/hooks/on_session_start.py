#!/usr/bin/env python3
"""SessionStart hook: post a [STATUS] comment, no ping (too noisy)."""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import _bridge as b

if not b.is_bridge_session():
    sys.exit(0)

evt = b.read_stdin_json()
sid = evt.get("session_id") or "unknown"
b.comment(f"[STATUS] session started. session_id={sid}")
