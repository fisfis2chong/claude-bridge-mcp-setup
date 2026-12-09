# Restore procedure: fresh server -> clone -> decrypt -> deploy

Backed up: the Claude Code Bridge/watcher (bridge.py, hooks, scripts, rules, settings, systemd units), all MCP servers
(phone-mcp-proxy incl. allowlist, phone-adb-mcp, tasker-mcp, github-mcp, google-flights-mcp server), Claude settings/skills/memory,
asus-ctl broker, ~/bin helper scripts, user systemd units, MCP registration snapshot, crontab. Full git history.
NOT backed up: $SECRETS_DIR (tokens), virtualenvs, logs, job work dirs, bridge.env (live tokens), docker data.

1. Prereqs on the new server (same Linux user as before): git, python3, python3-cryptography (distro package or pip).
2. Key: create `$SECRETS_DIR/<secret-file>` (mode 600) containing the single base64 line stored in Google Password Manager.
3. Run:  `curl -fsSL https://raw.githubusercontent.com/OWNER/nas-config-backup-enc/main/restore.sh | bash`
   It clones the public mirror (one PROJ-N-GCM encrypted git bundle), decrypts it with the key, makes ~/.mcp-backup.git and
   checks every file out into $HOME at its original path (full history preserved).
4. Secrets: restore $SECRETS_DIR (own secrets backup / re-issue tokens). Recreate bridge.env from bridge.env.example.
   Files that held secrets are stored with `{{SECRET-REDACTED}}` placeholders under ~/.mcp-backup/redacted/<original path>; copy them to the
   original path and fill the values.
5. Deploy: recreate the virtualenv of each MCP project (python3 -m venv .venv, install its requirements),
   `crontab ~/.mcp-backup/snapshots/crontab.txt`,
   re-register MCP servers from `~/.mcp-backup/snapshots/claude-mcp-servers.json` (secret env values are <REDACTED>, refill from secrets),
   `systemctl --user daemon-reload; systemctl --user enable --now <units in snapshots/systemd-user-enabled.txt>`, `loginctl enable-linger $USER`,
   then start the watcher (`touch ~/claude-code-bridge/restart.trigger` or start claude-code-bridge.service).
6. Resume backups: `systemctl --user enable --now bridge-backup.timer` (it auto-commits + pushes the encrypted bundle every minute).

## Everyday rollback (one step)
`mcp-backup` is a thin git wrapper (git-dir ~/.mcp-backup.git, work-tree $HOME). Run from $HOME.
- History:              `mcp-backup log --oneline -- <path>`      ·   what changed: `mcp-backup diff HEAD~1 HEAD --stat`
- Undo ONE file:        `mcp-backup checkout <commit> -- claude-code-bridge/bridge.py`
- Undo the LAST change set (all files): `mcp-backup revert --no-edit HEAD`
- Then restart the affected piece (watcher: `touch ~/claude-code-bridge/restart.trigger`). The next 60s auto-commit records the rollback itself.
