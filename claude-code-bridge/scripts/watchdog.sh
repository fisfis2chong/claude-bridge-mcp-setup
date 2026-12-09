#!/usr/bin/env bash
# External watchdog for claude-code-bridge.service.
#
# Fired every 2 minutes by claude-code-bridge-watchdog.timer. Two jobs:
#   1. If the main unit is not active -> systemctl start it. Ensures the
#      watcher comes back after an unclean stop, a start-limit hit, a
#      network-outage-induced exit, etc. Restart=always already covers most
#      of these; this is the outside safety net.
#   2. If the main unit's heartbeat file is older than STALE_SECS (default
#      300s), ping AutoRemote with an ACTION-NEEDED level beep so OWNER's
#      phone wakes him up. Cooldown file prevents beep spam during a long
#      outage.
#
# Runs as root. Reads AUTOREMOTE_KEY_FILE from the env file.
set -u

SERVICE="claude-code-bridge.service"
ROOT="/path/to/home/claude-code-bridge"
HEARTBEAT="$ROOT/bridge.heartbeat"
COOLDOWN="$ROOT/.watchdog_beep_cooldown"
# Owner-created (via `touch`) trigger file: the next watchdog tick will
# systemctl restart the main unit and remove the file. Scoped to a single
# service, so this is strictly narrower than a broad sudoers grant.
RESTART_TRIGGER="$ROOT/restart.trigger"
STALE_SECS=300             # heartbeat age that triggers a beep
COOLDOWN_SECS=1200         # min seconds between beeps (20 min)
NOW=$(date +%s)

log() {
    printf '%s watchdog: %s\n' "$(date -Is)" "$*"
}

# ---- (0) Owner-requested restart ------------------------------------------
# Owner of $ROOT drops $RESTART_TRIGGER when they need the running watcher to
# pick up a new bridge.py / hooks / settings file. Only acts on files owned
# by $ROOT's owner (prevents accidental escalation if anything else writes
# into this path). Delete-then-restart ordering: if restart fails we don't
# loop retrying the same bad deploy forever.
if [ -f "$RESTART_TRIGGER" ]; then
    ROOT_OWNER=$(stat -c %U "$ROOT" 2>/dev/null || true)
    TRIG_OWNER=$(stat -c %U "$RESTART_TRIGGER" 2>/dev/null || true)
    if [ -n "$ROOT_OWNER" ] && [ "$TRIG_OWNER" = "$ROOT_OWNER" ]; then
        log "restart trigger present (owner=$TRIG_OWNER); restarting $SERVICE"
        rm -f "$RESTART_TRIGGER"
        systemctl reset-failed "$SERVICE" 2>/dev/null || true
        systemctl restart "$SERVICE" || log "systemctl restart failed: $?"
    else
        log "restart trigger IGNORED (owner=$TRIG_OWNER, expected=$ROOT_OWNER)"
        rm -f "$RESTART_TRIGGER" 2>/dev/null || true
    fi
fi

# ---- (1) Resurrect if inactive --------------------------------------------
STATE=$(systemctl is-active "$SERVICE" 2>/dev/null || true)
if [ "$STATE" != "active" ]; then
    log "service state=$STATE -> starting"
    systemctl start "$SERVICE" || log "systemctl start failed: $?"
    # Reset any start-limit state too, defensively.
    systemctl reset-failed "$SERVICE" 2>/dev/null || true
fi

# ---- (2) Heartbeat-staleness beep -----------------------------------------
maybe_beep() {
    local reason="$1"
    # Respect cooldown.
    if [ -f "$COOLDOWN" ]; then
        local last
        last=$(cat "$COOLDOWN" 2>/dev/null || echo 0)
        if [ $((NOW - last)) -lt "$COOLDOWN_SECS" ]; then
            log "beep suppressed (cooldown): $reason"
            return 0
        fi
    fi
    local key_file="${AUTOREMOTE_KEY_FILE:-$SECRETS_DIR/<secret-file>}"
    if [ ! -r "$key_file" ]; then
        log "beep skipped (no readable key file at $key_file): $reason"
        return 0
    fi
    local base
    base=$(tr -d '[:space:]' < "$key_file")
    [ -n "$base" ] || { log "beep skipped (empty key): $reason"; return 0; }
    local sep="?"
    [[ "$base" == *\?* ]] && sep="&"
    local msg="claude_bridge=::=action=::=ACTION NEEDED=::=watchdog: watcher down ($reason)"
    local url
    url=$(printf '%s%smessage=%s&ttl=600' "$base" "$sep" "$(python3 -c 'import sys,urllib.parse;print(urllib.parse.quote(sys.argv[1],safe=""))' "$msg")")
    if curl -fsS --max-time 10 "$url" >/dev/null 2>&1; then
        echo "$NOW" > "$COOLDOWN"
        log "beep sent: $reason"
    else
        log "beep curl failed: $reason"
    fi
}

if [ ! -f "$HEARTBEAT" ]; then
    # No heartbeat at all — watcher has never written one in this install.
    # Only beep once the service has been expected to be running for a bit;
    # systemd's OnBootSec gives it a head start.
    if [ "$STATE" != "active" ]; then
        maybe_beep "no heartbeat file and service inactive"
    fi
else
    MTIME=$(stat -c %Y "$HEARTBEAT" 2>/dev/null || echo 0)
    AGE=$((NOW - MTIME))
    if [ "$AGE" -gt "$STALE_SECS" ]; then
        maybe_beep "heartbeat ${AGE}s old (>${STALE_SECS}s); service=$STATE"
    else
        # Heartbeat is fresh -> watcher is alive. Drop the cooldown so the
        # NEXT outage gets an immediate beep instead of waiting for it to
        # expire from a previous event.
        rm -f "$COOLDOWN" 2>/dev/null || true
    fi
fi

exit 0
