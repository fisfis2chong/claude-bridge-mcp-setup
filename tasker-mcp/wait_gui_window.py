#!/usr/bin/env python3
"""Block until the phone is in a state where GUI automation is allowed.

Exit 0 when gui_gate() opens (reachable, screen on, unlocked, owner idle),
exit 1 on timeout. Used to schedule the one-time dispatcher import without
ever waking the phone ourselves.
"""

import sys
import time

import server as S

timeout = float(sys.argv[1]) if len(sys.argv) > 1 else 600.0
deadline = time.time() + timeout
last = None

while time.time() < deadline:
    blocked = S.gui_gate()
    if blocked is None:
        act = S.adb.activity()
        print(f"WINDOW OPEN: {act.reason} | focus={act.focus_package}", flush=True)
        sys.exit(0)
    reason = blocked.get("reason", "")[:70]
    if reason != last:
        act = blocked.get("phone", {})
        print(
            f"waiting: screen_on={act.get('screen_on')} locked={act.get('locked')} "
            f"idle_ms={act.get('idle_ms')} focus={act.get('focus_package')}",
            flush=True,
        )
        last = reason
    time.sleep(15)

print("TIMEOUT: no safe GUI window", flush=True)
sys.exit(1)
