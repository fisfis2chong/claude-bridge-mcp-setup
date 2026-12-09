# Claude Code Bridge + MCP setup (sanitized snapshot)

A home-server setup that lets a task tracker drive Claude Code sessions (one tmux session per task), plus a handful of
MCP servers and a config-backup pipeline. This repository is **auto-generated** from a private repo; all personal data
(hostnames, device/entity names, emails, IDs, secret-folder paths) is replaced by placeholders, so some commands will not run as-is.

- `claude-code-bridge/` - the watcher (`bridge.py`), Claude Code hooks, helper scripts, systemd units, tests, session rules
- `phone-mcp-proxy/`, `phone-adb-mcp/`, `tasker-mcp/`, `github-mcp/`, `asus-ctl/` - MCP servers / brokers
- `.mcp-backup/` - the backup pipeline: auto-commit to a local git repo, AES-256-GCM encrypted bundle mirror, one-time key hand-over page, this sanitizer

Placeholders: `$SECRETS_DIR/<secret-file>` (credentials folder), `/path/to/home`, `app.example.com`, `OWNER`, `<NAME>`, `entity.example`, `PROJ-N`, `192.0.2.1`.
