#!/usr/bin/env bash
# One-shot installer: copy env example if needed, install + enable systemd unit.
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"

[ -f "$ROOT/bridge.env" ] || {
  cp "$ROOT/bridge.env.example" "$ROOT/bridge.env"
  chmod 600 "$ROOT/bridge.env"
  echo "Created $ROOT/bridge.env — fill in ASANA_TOKEN before starting."
}

sudo -S cp "$ROOT/systemd/claude-code-bridge.service" /etc/systemd/system/claude-code-bridge.service < "$SECRETS_DIR/<secret-file>"
sudo -S systemctl daemon-reload < "$SECRETS_DIR/<secret-file>"
sudo -S systemctl enable claude-code-bridge.service < "$SECRETS_DIR/<secret-file>"
echo
echo "Installed. Start with:"
echo "  sudo systemctl start claude-code-bridge"
echo "Tail:"
echo "  tail -f $ROOT/bridge.log"
