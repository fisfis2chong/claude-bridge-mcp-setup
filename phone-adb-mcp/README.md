# phone-adb MCP

Unattended APK install/update/uninstall on OWNER's <NAME> (<NAME> 3, 25102PCBEG) over wireless ADB.

- `phoneinstall.py`: the logic (auto-taps <NAME>'s 10 s "Install via USB" dialog, self-repairs the
  reset `security_adb_install_enable` flag via Developer options OFF→ON, detects remembered denials,
  locks `~/claude-code-bridge/adb.lock`, scratch in /data/local/tmp).
- `server.py`: MCP server (stdio, mcp 2.0.0, own `.venv`). Tools: phone_status, phone_package_info,
  phone_install, phone_reverify_install_permission, phone_uninstall. Honours the bridge's
  `.adb_denied` / `BRIDGE_ADB_DEFAULT=deny`.
- `~/bin/phone-install`: CLI over the same library.
- Registered at user scope in `~/.claude.json` → `mcpServers.phone-adb`; pre-approved for bridge jobs via
  `mcp__phone-adb` in `~/claude-code-bridge/claude-session-settings.json`.

Result codes: 0 ok · 1 failed · 2 not connected · 3 phone locked · 4 package denied before · 5 reverify failed.
