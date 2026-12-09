#!/usr/bin/env bash
# install-self-heal.sh — OWNER runs this ONCE with sudo.
#
# Installs the self-healing changes end-to-end:
#   1. Main unit: Restart=always, RestartSec=5, KillMode=process,
#      StartLimitIntervalSec=0 (survives SIGTERM / start-limit windows).
#   2. Narrow sudoers rule allowing OWNER NOPASSWD only for
#      `systemctl start|restart claude-code-bridge.service`. Validated with
#      `visudo -c`.
#   3. External watchdog: a systemd timer that fires every 2 minutes and
#      runs scripts/watchdog.sh. The watchdog starts the main unit if it's
#      inactive and beeps AutoRemote if the watcher heartbeat is stale.
#   4. Both units enabled at boot (survive reboot / power-cycle).
#
# Idempotent: safe to re-run after a pull. Does NOT touch bridge.env or
# anything else owned by OWNER.
set -euo pipefail

if [ "$(id -u)" -ne 0 ]; then
    echo "This script must be run as root: sudo bash $0" >&2
    exit 2
fi

ROOT="/path/to/home/claude-code-bridge"
UNIT_DIR="/etc/systemd/system"
MAIN_UNIT="claude-code-bridge.service"
WDOG_UNIT="claude-code-bridge-watchdog.service"
WDOG_TIMER="claude-code-bridge-watchdog.timer"
SUDOERS_FILE="/etc/sudoers.d/claude-code-bridge"

say() { printf '==> %s\n' "$*"; }

# ---- sanity ---------------------------------------------------------------
for f in \
    "$ROOT/systemd/$MAIN_UNIT" \
    "$ROOT/systemd/$WDOG_UNIT" \
    "$ROOT/systemd/$WDOG_TIMER" \
    "$ROOT/scripts/watchdog.sh" \
    "$ROOT/bridge.py"; do
    if [ ! -f "$f" ]; then
        echo "missing required file: $f" >&2
        exit 3
    fi
done
chmod +x "$ROOT/scripts/watchdog.sh"

# ---- (1) install unit files ----------------------------------------------
say "installing $MAIN_UNIT, $WDOG_UNIT, $WDOG_TIMER into $UNIT_DIR"
install -m 0644 "$ROOT/systemd/$MAIN_UNIT"  "$UNIT_DIR/$MAIN_UNIT"
install -m 0644 "$ROOT/systemd/$WDOG_UNIT"  "$UNIT_DIR/$WDOG_UNIT"
install -m 0644 "$ROOT/systemd/$WDOG_TIMER" "$UNIT_DIR/$WDOG_TIMER"

# ---- (2) sudoers rule -----------------------------------------------------
say "installing sudoers rule at $SUDOERS_FILE"
TMP_SUDO=$(mktemp)
trap 'rm -f "$TMP_SUDO"' EXIT
cat > "$TMP_SUDO" <<'EOF'
# claude-code-bridge: allow the watcher user to restart its own service
# without a password. Explicit paths; no wildcards; no other commands.
OWNER ALL=(root) NOPASSWD: /usr/bin/systemctl restart claude-code-bridge.service
OWNER ALL=(root) NOPASSWD: /usr/bin/systemctl start claude-code-bridge.service
EOF
chmod 0440 "$TMP_SUDO"

# Validate with visudo -c (fall back to visudo path probing on exotic PATH).
VISUDO_BIN=$(command -v visudo || true)
if [ -z "$VISUDO_BIN" ] && [ -x /usr/sbin/visudo ]; then VISUDO_BIN=/usr/sbin/visudo; fi
if [ -z "$VISUDO_BIN" ] && [ -x /sbin/visudo ]; then VISUDO_BIN=/sbin/visudo; fi
if [ -z "$VISUDO_BIN" ]; then
    echo "visudo not found; cannot validate sudoers. Aborting rather than risk a broken sudoers." >&2
    exit 4
fi
if ! "$VISUDO_BIN" -c -f "$TMP_SUDO" >/dev/null; then
    echo "visudo rejected the generated sudoers snippet. NOT installing." >&2
    exit 5
fi
install -m 0440 -o root -g root "$TMP_SUDO" "$SUDOERS_FILE"

# ---- (3) reload + enable + start -----------------------------------------
say "daemon-reload"
systemctl daemon-reload

say "enable $MAIN_UNIT (boot) + restart it now"
systemctl enable "$MAIN_UNIT" >/dev/null
# Clear any lingering failed-state from the old on-failure policy.
systemctl reset-failed "$MAIN_UNIT" 2>/dev/null || true
systemctl restart "$MAIN_UNIT"

say "enable $WDOG_TIMER (boot) + start it now"
systemctl enable "$WDOG_TIMER" >/dev/null
systemctl restart "$WDOG_TIMER"

# ---- (4) report -----------------------------------------------------------
say "status summary:"
systemctl --no-pager --lines=0 status "$MAIN_UNIT" || true
systemctl --no-pager --lines=0 status "$WDOG_TIMER" || true
echo
say "done. Recovery coverage:"
cat <<'EOF'
  * reboot / power-cycle    -> enabled at boot, After=network-online.target
  * network drop            -> bridge.py retries with backoff, never exits for good;
                               loop catches Asana errors and keeps polling
  * SIGTERM / systemctl stop/restart -> Restart=always respawns within ~5s
  * crash / kill -9         -> Restart=always respawns within ~5s
  * start-limit hit         -> StartLimitIntervalSec=0 disables the rate-limit
  * anything else (inactive for any reason) -> watchdog timer (every 2 min)
                               runs `systemctl start claude-code-bridge.service`
  * watcher silently wedged -> heartbeat >5 min triggers AutoRemote ACTION beep
                               (independent of the watcher process)
  * in-flight tmux sessions -> KillMode=process keeps the tmux server alive
                               across restarts of the python main PID
EOF
