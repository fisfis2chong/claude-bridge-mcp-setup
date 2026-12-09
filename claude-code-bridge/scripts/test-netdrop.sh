#!/usr/bin/env bash
# Blackhole Asana for ~30s so the bridge watcher sees network failure but
# must NOT exit. Invoked by the test sweep. Runs as root (requires /etc/hosts
# write). Always restores /etc/hosts on exit, even on error.
set -u

DURATION="${1:-30}"
HOSTS=/etc/hosts
BACKUP="/etc/hosts.bridge-netdrop.$$"
cp -a "$HOSTS" "$BACKUP"

restore() {
    cp -a "$BACKUP" "$HOSTS"
    rm -f "$BACKUP"
    echo "$(date -Is) test-netdrop: /etc/hosts restored"
}
trap restore EXIT INT TERM

# Blackhole tracker.example.net to an unroutable address.
{
    echo ""
    echo "# bridge test-netdrop (auto-removed in ${DURATION}s)"
    echo "0.0.0.0 tracker.example.net"
} >> "$HOSTS"
echo "$(date -Is) test-netdrop: tracker.example.net -> 0.0.0.0 injected"

sleep "$DURATION"
# trap handles restore.
