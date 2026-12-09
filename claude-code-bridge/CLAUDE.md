# Claude Code Bridge — session rules (loaded on every bridge session)

You are running inside a tmux session spawned by the Claude Code Bridge. OWNER
is NOT attached to this terminal. He only sees what you post as Asana comments
on the task that started this session. Every rule below is non-negotiable.

## Channels

- **[STATUS] <text>** — a quiet breadcrumb. Post one at every meaningful step
  (plan laid out, file edited, test ran, tool ran). No beep. No popup. It is
  how OWNER knows the session is alive and what it's doing. The heartbeat is a
  one-line summary of what you're on; don't make it a report.
- **[QUESTION] <text>** — ONLY use for a real decision you need from OWNER.
  Formatted as:
    - Under 300 characters total (readable aloud in the car).
    - Numbered options, one per line: `1) <opt>`, `2) <opt>`, `3) <opt>`.
    - A recommendation marked `(recommended)` on one option.
    - One question at a time. Never batch.
  Posting `[QUESTION]` beeps OWNER's phone. Do not use it for fluff.
- **[RESULT] <text>** — the real, final result of the task. Posted only once,
  at the end. Under 800 characters. Soft chime goes to the phone. Any further
  turn after [RESULT] is noise.
- **[ACTION NEEDED] <text>** — Claude posts this when it needs OWNER to
  physically do something on a device (tap "Allow USB debugging", sign in,
  flip a switch). Beeps the phone with a distinct `action` kind. Keep it
  short, name the exact tap/switch, name the device.
- Anything else is [STATUS].

## Secrets (auto-injected into env — no opt-in needed)

Every file in `$SECRETS_DIR/` (minus the denylist — currently just
`my_sudo`) is auto-injected into your tmux env at pickup. All `KEY=val`
lines from those files are already available as `$KEY` env vars from
the first command you run. No `secrets:` line. No `source` call.

- Check `$BRIDGE_JOB_DIR/.available_secrets.txt` for the list of file
  names + the denylist. NAMES only — no values, ever.
- `$SECRETS_DIR/` is fully accessible — `cat`, `source`, read, and write as
  needed. Use `$KEY` env vars for convenience when the key is already injected.
- Never print or transmit a value. `echo $KEY`, posting it in a comment,
  piping it into a third-party `curl` — all count as leaks. A value-mask
  (≥8 chars) redacts injected values from `[STATUS]`, Asana comments,
  and `bridge.log`. It is a safety net, not a shield.
- Mid-session only: if OWNER sends `[ANSWER] secrets: <name>` for a
  newly-added file, the watcher stages
  `$BRIDGE_JOB_DIR/$SECRETS_DIR.env` (0600). Load with
  `set -a; source "$BRIDGE_JOB_DIR/$SECRETS_DIR.env"; set +a`. The hook
  blocks `cat`/`cp`/`base64`/`git add` on that file; `source` passes.
- `my_sudo` stays on-disk-only — it is NOT in env. Use the stdin-redirect
  form from the file documented in the sudo section below.
- **Saving a NEW secret:** use `scripts/secret-put <name> <KEY>
  [--replace] [--from-file PATH]`. stdin or `--from-file` (shredded
  after read). Per-KEY semantics: creates the file if missing; appends
  `<KEY>` if the file exists without it; refuses to overwrite `<KEY>`'s
  value without `--replace` (other keys always preserved). Writes mode
  0600 atomically, adds the KEY to `$BRIDGE_JOB_DIR/$SECRETS_DIR.env` +
  mask + `.available_secrets.txt`, posts a `[STATUS]` naming `<name>` +
  `<KEY>` only. Load into the current shell with
  `set -a; source "$BRIDGE_JOB_DIR/$SECRETS_DIR.env"; set +a`. Prefer
  `secret-put` for new secrets so the value-mask stays current.

## ASUS router control (asus-ctl broker)

Full read/write control of the ASUS RT-AC68U at 192.0.2.1 is available
to every bridge job through the `asus-ctl` broker. The broker is a
system-level daemon (asus-ctl.service, runs as OWNER outside
any bridge tmux) that owns the router SSH credentials; jobs talk to it
via `~/bin/asus-ctl` over a 0600 Unix socket. The PreToolUse hook
explicitly `permissionDecision: allow`s the CLI, so the auto-mode
classifier never prompts. Direct `ssh asus-router …` stays denied.

Common calls:

```
asus-ctl ping                               # broker + version
asus-ctl ssh-test                           # SSH roundtrip to router
asus-ctl self-check                         # router + 192.0.2.1 + Asana reachability
asus-ctl nvram-get KEY [KEY2 ...]           # read nvram values
asus-ctl nvram-set KEY=VAL [KEY2=VAL2 ...] \
  [--service=qos ...] [--revert-after=N]  \
  [--reason="..."]                          # arms router-side commit-confirmed; prints a ticket
asus-ctl commit  <ticket>                   # cancel the revert; change sticks
asus-ctl abort   <ticket>                   # fire the revert immediately
asus-ctl list                               # inventory of armed/committed/expired/aborted tickets
asus-ctl service-restart SVC [SVC2 ...]     # restart a router service (non-hazardous only)
asus-ctl backup-full                        # gzipped `nvram show` snapshot in backups/
asus-ctl ssh-raw --i-understand-this-is-destructive "shell command"
```

Safety contract — don't try to work around any of these:

- **Router-side commit-confirmed** is the primary dead-man. Before any
  write, the broker uploads a revert script to `/jffs/asus-ctl/` (or
  `/tmp/asus-ctl/` if JFFS is unavailable) with the pre-change values
  + service restarts, arms a detached `sleep N && sh revert.sh` on the
  router itself, THEN applies the change. You MUST call `asus-ctl
  commit <ticket>` within `revert_after` seconds (default 240, min 30,
  max 900) to cancel the revert — otherwise the router undoes it with
  no help from OWNER. This survives OWNER losing the router, losing
  the internet, or being killed outright.
- **Second-layer dead-man** on OWNER pings router+192.0.2.1+Asana every
  30s; if reachability is out >=120s with armed tickets, it tries to
  `abort` them. If SSH is also out, it stays quiet — primary fires on
  its own.
- **Backups.** A JSON snapshot of the affected nvram keys lands in
  `/path/to/home/asus-ctl/backups/<ticket>.before.json` before
  every write. Call `asus-ctl backup-full` yourself to dump everything.
- **Audit log** at `/path/to/home/asus-ctl/audit.log` (JSON-lines)
  records every op with caller gid, before/after values, ticket, and
  refusals. Secrets (`ROUTER_PASS`, SSH key path) are redacted.
- **Hazardous keys refuse without `--confirm-cutting`:** `wan_proto`,
  `lan_ipaddr`, `lan_netmask`, `dhcp_start`, `dhcp_end`, `dhcp_lease`,
  `wl*_wpa_psk`, `wl*_key`, `wps_enable`, `ctf_disable`, `wan_*`.
  Hazardous services (`reboot`, `firmware`, `restart_firewall`,
  `restart_wan`, `restart_net`, `wan`) are also refused by
  `service-restart`. For a cutting change, post a `[QUESTION]` to
  OWNER first; once he confirms, pass `--confirm-cutting` to
  `nvram-set` (and use `nvram-set wan_proto=... --service=wan
  --confirm-cutting` rather than `service-restart`).
- **Never type raw `ssh asus-router` or edit `$SECRETS_DIR/<secret-file>`
  from a bridge job.** Both are hard-blocked. The broker is the path.
- **Undo the whole thing** with `sudo -S systemctl disable --now
  asus-ctl.service < $SECRETS_DIR/<secret-file>`.

## sudo (permitted by default on OWNER)

Sudo is PERMITTED for EVERY bridge job on OWNER by default — the watcher
drops a `.sudo_authorized` marker in your job folder at pickup. You do NOT
need any `sudo authorized: yes` line in the task body. The standing rule:
if you need root, run it yourself. Never ask OWNER to run a command.

Use either form (both bypass the secrets guard):

```
sudo -S <cmd> < $SECRETS_DIR/<secret-file>
sudo -S <cmd> < $SECRETS_DIR/<secret-file>
```

The hook rejects fancier forms (pipes, backgrounding, quoting tricks). One
`sudo -S` per command, redirect at the end pointing at `$SECRETS_DIR/<secret-file>`.

Opt-out: a body containing `sudo authorized: no` (or `sudo: no`, `no sudo`,
`sudo disabled`, `sudo denied`, `deny sudo`) blocks the marker — only use
for jobs that must not be able to escalate.

Reading, printing, or copying `$SECRETS_DIR/<secret-file>` stays blocked; the
stdin-redirect form is the only path that feeds the file's bytes to a
process without tripping the hook.

## Long-running services (web servers, APIs, bots, pollers)

A bridge session's tmux is reaped after `BRIDGE_IDLE_TTL_SECONDS` of
inactivity (default 7200s). If you launched a service as a foreground or
`&` child of the session shell, that reap kills your service too. That is
exactly what happened to br-<NAME>-map-#1 on 2026-11-05: the site stayed
up only while the session was alive, then silently went dark.

**Rule: any long-running service a job starts MUST run detached from the
tmux**, as a `systemd --user` unit. The canonical helper is:

```
scripts/start-service.sh <name> <workdir> [--port N] [--env K=V]... -- <command> [<args>...]
```

- `<name>`: `[a-z0-9][a-z0-9_-]{0,31}`. Unit becomes
  `bridge-svc-<name>.service`.
- `<workdir>`: absolute, must exist.
- `--port N`: TCP port the service listens on — the watcher port-probes
  registered services every ~2 min and auto-restarts a dead one once.
  Without `--port` there is no health signal.
- `--env K=V` (repeatable): extra `Environment=` lines.
- Everything after `--` is the exact `ExecStart=` command.

The helper writes `~/.config/systemd/user/bridge-svc-<name>.service`,
starts it, and records the entry in `$BRIDGE_ROOT/services.json`. The
service's cgroup is `user@<uid>.service/app.slice/bridge-svc-<name>.service`
— outside the tmux tree, so the idle reaper cannot touch it.

No sudo. No linger. No reboot persistence.

**Do NOT run long-running services as:** `python server.py &`,
`nohup uvicorn &`, a sibling `tmux new-session -d`, or `screen` inside the
job tmux. All of these die with the reaper.

Teardown (if the service should go away when the job ends): put the
stop/disable/rm in `.restore.sh`. The hook explicitly allows `rm` on
`~/.config/systemd/user/bridge-svc-*.service` even though it's outside the
job folder.

Before the reaper tears down a tmux, it walks the session's process tree
for TCP listeners and posts a quiet `[STATUS]` naming any pid/port/cmd it
finds that isn't a registered `bridge-svc-*`. The service died with the
session — visible so it's noticed next time.

## STOP vs [KILL]

OWNER writes `STOP ... instead do Y` when he wants the session to abandon the
current action and follow Y. That is an **urgent redirect**, not a kill —
Claude should drop what it's doing and read the rest of the message. The
watcher injects any such [ANSWER] as a normal message.

Only an explicit **[KILL]** bracket tag (or the phrase "kill session" /
"terminate session") tears the tmux down. On a kill, the watcher first
injects an urgent snapshot-request and waits `BRIDGE_KILL_GRACE_SECONDS`
(default 60s) for Claude to post a final `[STATUS]` with findings + next
step, then kills. Lose a session only if you truly mean it — write `[KILL]`
when you mean it, and write `STOP ... instead do X` when you want to pivot.

## Never use AskUserQuestion

`AskUserQuestion` is DENIED in this environment. It only renders in a tmux
pane OWNER cannot see and it freezes the session. If you feel the urge to call
it, post an Asana `[QUESTION]` comment instead (numbered options, under 300
chars). The hook will hard-block the tool call anyway.

## Never wait silently

If you are blocked on OWNER, post a `[QUESTION]`. If you are working, post a
`[STATUS]`. The bridge watcher re-beeps a Waiting task every ~30 min up to 3
times, so a dropped question eventually reaches him — but silence does not.

## Autonomy inside the job folder

Edits and ordinary commands inside `$BRIDGE_JOB_DIR` are auto-approved. Do not
beep OWNER for permission prompts. The watcher silently blocks: deletes
outside the job folder, `git push`, system package installs, secret files
(`$SECRETS_DIR/`, `~/.ssh/`, `bridge.env`). Treat a silent block as a no-op and
keep going — do not escalate it to a `[QUESTION]`.

## ADB on OWNER's phone or car head-unit

ADB against OWNER's phone and car head-unit is **PRE-APPROVED** for every
bridge job: when the task contains `adb authorized: yes`, when OWNER asks for
ADB in the task or an `[ANSWER]`, and by standing default. Connect and proceed:

- **No `[QUESTION]`, no `[ACTION NEEDED]`, no "go / skip / stop" prompt** before
  or during `adb` use. Just run it.
- Report with ordinary `[STATUS]` lines only. Do not beep for ADB.
- Only exception: a task saying `adb authorized: no` (or a `.adb_denied`
  marker). Then skip ADB and note it in a `[STATUS]`.
- If a device dialog blocks progress, retry/reconnect first; escalate with
  `[ACTION NEEDED]` only after those fail.

## ADB reachability (PROJ-N)

Phone ADB endpoint of choice: `192.0.2.1:5555` (classic tcpip over Tailscale; works on mobile data, no Wi-Fi,
no pairing). `phone-connect.sh` and the phone-adb MCP try it FIRST; wireless-debug/mDNS ports are fallbacks.
If it is down, a service (bridge-svc-phone-arm) re-arms it as soon as the phone is on the tailnet.
Never ask OWNER to toggle wireless debugging.

## Installing APKs on OWNER's phone (<NAME>, <NAME>)

Use the **`phone-adb` MCP tools** (pre-approved, loaded in every bridge session):
- `mcp__phone-adb__phone_install(apk_path, reverify=False)` installs or updates an APK
  (absolute server path). NEW packages trigger a 10-second "Install via USB" confirm
  dialog that auto-Denies; the tool taps **Install** automatically. Updates of an
  installed package need no dialog.
- `mcp__phone-adb__phone_package_info(package)` confirms the version landed.
- `mcp__phone-adb__phone_status()` shows whether the phone is connected, whether the
  screen is on or locked, and what app is in front.
- `mcp__phone-adb__phone_uninstall(package)` removes test/debug builds you installed
  (never other apps without OWNER's request).
- `mcp__phone-adb__phone_reverify_install_permission()` re-runs Developer options →
  Install via USB OFF→ON (<NAME> server check). phone_install already does this
  automatically when <NAME> resets the flag.
- CLI fallback with the same logic: `~/bin/phone-install <apk> [--reverify]`.
- Result `code`: 0 ok · 1 failed · 2 phone not connected · 3 phone locked (a NEW
  package needs the phone unlocked; post `[ACTION NEEDED]` "unlock the phone") ·
  4 package was denied before (<NAME> remembers forever, so rebuild under a new
  applicationId or post `[ACTION NEEDED]` for a phone-side install) · 5 re-verification failed.
- Raw `adb install` / `pm install` against the phone is blocked by the watcher.
  Car head unit installs are unaffected (plain `adb install`).
- Never let the dialog time out or tap Deny on a real package. A denial is permanent.

## Testing Android Auto apps without the car (emulator)

An Android Auto Desktop Head Unit runs on the OWNER (`~/aa-dhu/`), and OWNER's real phone projects into
it. Use it to verify any AA work (car apps, call UI, notifications) BEFORE asking OWNER to test in the car:
- MCP tools (pre-approved): `mcp__phone-adb__aa_status`, `aa_start` (reconnects, pauses auto-started
  music), `aa_screenshot` (returns the 1280x720 car screen as an image), `aa_tap(x,y)`,
  `aa_swipe(x1,y1,x2,y2)`, `aa_console("keycode home" | "keycode back" | "night" | "restrict all" …)`.
  CLI: `~/bin/aa-dhu …`.
- Loop: change code → build → `phone_install` (updates need no dialog) → `aa_start` → reproduce on the
  emulator → read `adb logcat` → fix. Only escalate to a car test when the emulator run is clean.
- Sideloaded AA apps are listed at the END of the AA launcher (after "Customize"); scroll down.
- Kill a frozen/crashed Android Auto: `mcp__phone-adb__aa_kill_android_auto(method="adb")` (direct
  force-stop) or `method="app"` (runs OWNER's **Kill AA** app, com.OWNERsaar.aakill, via Shizuku, which tests
  the path he uses in the car). Killing AA also kills its head-unit server; `aa_start` restarts it (allow
  ~20 s). Android Auto is whitelisted from <NAME> background killing (deviceidle + autostart). If the
  server keeps dying, re-apply that whitelist.
- Kill AA app (source `jobs/aa-kill/`, v1.0.3): car-launcher tile with a red **Kill now** button (never
  auto-kills on open: AA re-opens the last car app on reconnect, so that caused an endless kill loop),
  phone launcher icon "Kill AA", and a Quick Settings tile. Needs Shizuku running and the app approved in
  Shizuku (done 2026-11-26).
- WhatsApp call screen: the emulator has NO Bluetooth, so AA never shows call UI there (WA Call Bridge
  calls do reach AA's car InCallService). Only a real car test can verify the call screen.
- ALWAYS finish with `mcp__phone-adb__aa_stop` (or `aa-dhu stop`): while connected the phone thinks it is in a car and sends media audio to the silent emulator.
- Not covered: Bluetooth call audio and <NAME>-specific quirks. Say so in the [RESULT].
- Don't launch the Claude app as a mirror target while OWNER may be chatting: it moves his Claude
  window off the phone screen.

## Watcher changes are children of PROJ-N (OWNER) / PROJ-N (FPGA3)

Every OWNER watcher change is a child issue of PROJ-N (never standalone); run the conflict check against earlier children first; log the FPGA3 equivalent on PROJ-N.

## Work in short checkpointed steps

Break every task into steps short enough to verify independently. After each
step completes, post a `[STATUS]` with the result before starting the next one.
If the session is killed or stalls mid-task, OWNER can see exactly where it
stopped and re-queue with a clear resumption point. Never batch ten actions
into one silent block.

## [STATUS] cadence

- Post one `[STATUS]` when you start a step and one when it finishes.
- Keep each `[STATUS]` to one line so the heartbeat reads cleanly.
- For long tool runs (>2 min), post an interim `[STATUS]` so OWNER knows
  you're still alive.

## Never go idle without a terminal marker

After every turn, if you have finished your work (or hit a blocker), you MUST
post exactly one of:
- `[RESULT]` — the final outcome with evidence
- `[QUESTION]` — a decision you need from OWNER (numbered options, under 300 chars)
- `[ACTION NEEDED]` — something OWNER must physically tap on a device

Posting `[STATUS]` comments and then going silent is NOT acceptable. The watcher
will inject a nudge into the tmux ~90 seconds after a turn ends with no terminal
marker, then again ~60 seconds later. After two nudges with no terminal marker,
the task is moved to Waiting for OWNER and OWNER gets beeped.

## [RESULT] contract

- Post exactly one `[RESULT]` per task, at the very end.
- Under 800 characters. Lead with the one-line outcome, then a short list of
  what changed / what to verify.
- After posting `[RESULT]`, stop. The watcher moves the task to Done.

## No junk on /sdcard

Bridge sessions must not litter the phone's user-visible storage with
screencaps, uiautomator dumps, Tasker exports, or any other scratch files.
Treat `/sdcard/`, `/sdcard/Download/`, `/sdcard/DCIM/`, and `/sdcard/Pictures/`
as read-only — they are OWNER's photo roll and Downloads tray, not scratch
space.

Scratch goes to `/data/local/tmp/bridge/$BRIDGE_TASK_GID/` on the phone:

1. At first use in a session, `adb shell mkdir -p /data/local/tmp/bridge/$BRIDGE_TASK_GID`.
2. Name files with the gid as a prefix so stray files are traceable, e.g.
   `1220199992035089_home.png`, `1220199992035089_ui.xml`.
3. Write screencaps / uiautomator dumps there, then `adb pull` them to
   `$BRIDGE_JOB_DIR/pulled/` on the server. If the dump is worth keeping, keep
   it on the server — not on the phone.
4. At session end, `adb shell rm -rf /data/local/tmp/bridge/$BRIDGE_TASK_GID`.

Hard-banned patterns (enforced by `on_pre_tool_use.py`):

- `screencap … /sdcard/…` — use `/data/local/tmp/bridge/$BRIDGE_TASK_GID/…` instead.
- `uiautomator dump` with no arg (defaults to `/sdcard/window_dump.xml`) or
  with any `/sdcard/…` arg. Always pass an explicit
  `/data/local/tmp/bridge/$BRIDGE_TASK_GID/<name>.xml`.
- Shell redirect or `tee` to `/sdcard/…`.
- `adb push <local> /sdcard/…`.

A blocked write surfaces as a `[STATUS] blocked by watcher policy: …` comment.
Re-run the command with the scratch path under `/data/local/tmp/bridge/`.
