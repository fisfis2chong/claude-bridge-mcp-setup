#!/bin/bash
# Disaster-recovery restore for the encrypted config backup.
#   1) put the key (from Google Password Manager) in $SECRETS_DIR/<secret-file>  (chmod 600)
#   2) curl -fsSL https://raw.githubusercontent.com/OWNER/nas-config-backup-enc/main/restore.sh | bash
set -euo pipefail
REPO=${REPO:-https://github.com/OWNER/nas-config-backup-enc.git}
GD="$HOME/.mcp-backup.git"
KEY="$SECRETS_DIR/<secret-file>"
[ -s "$KEY" ] || { echo "Missing $KEY - create it first (mkdir -p $SECRETS_DIR; chmod 700 $SECRETS_DIR; paste key; chmod 600 it)"; exit 1; }
command -v git >/dev/null || { echo "git is required"; exit 1; }
python3 -c 'import cryptography' 2>/dev/null || { echo "python3 'cryptography' package is required (distro package python3-cryptography, or pip)"; exit 1; }
[ -e "$GD" ] && { echo "$GD already exists - move it away first"; exit 1; }
T=$(mktemp -d); trap 'rm -rf "$T"' EXIT
git clone -q --depth 1 "$REPO" "$T/off"
python3 "$T/off/bundlecrypt.py" dec "$T/off/backup.bundle.enc" "$T/backup.bundle" "$KEY"
git clone --bare -q "$T/backup.bundle" "$GD"
G="git --git-dir=$GD --work-tree=$HOME"
$G config core.bare false
$G config status.showUntrackedFiles no
$G config user.name config-backup; $G config user.email user@example.com
$G checkout -f main            # writes every backed-up file back into $HOME at its original path
# nested git projects are stored as plain mirrors; copy them back
if [ -d "$HOME/.mcp-backup/mirror" ]; then
  for d in "$HOME/.mcp-backup/mirror"/*/; do n=$(basename "$d"); mkdir -p "$HOME/$n"; cp -a "$d." "$HOME/$n/"; done
fi
echo "decrypt + checkout OK: $($G rev-list --count HEAD) commits restored"
export XDG_RUNTIME_DIR=/run/user/$(id -u)
systemctl --user daemon-reload || true
echo "Next: follow ~/.mcp-backup/RESTORE.md step 4 onward (secrets, venvs, units)."
