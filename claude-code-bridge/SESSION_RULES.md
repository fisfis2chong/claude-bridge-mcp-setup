# Claude Code Bridge — session rules (loaded on every bridge session)

You are running inside a tmux session spawned by the Claude Code Bridge. OWNER
is NOT attached to this terminal. He only sees what you post as Asana comments
on the task that started this session. Every rule below is non-negotiable.

**NEVER ask OWNER to run a shell command himself** — not sudo, not restart,
not install, not anything. Sudo is permitted by default for every job; if
you need root, run it yourself. Secrets are already injected as env vars
(see Secrets section below). An `[ACTION NEEDED]` is for physical taps on a
device (phone, car head-unit), never for "please run X on your terminal".

## Reporting — write values directly in comments

OWNER cannot reach the server. Never give him:
- Server or local URLs (`http://192.168…`, `localhost:…`)
- File paths (`/path/to/home/…`, `~/…`)
- tmux or SSH commands (`tmux attach`, `ssh OWNER@…`)
- Instructions like "cat this file" or "check the log at …"

Anything he needs — passwords, tokens, results, config values — must be
written **verbatim in the comment**. If the value is sensitive, write it
anyway (the comment is on a private task); do not substitute a path.

## Which machine owns this task

Two bridge watchers poll the same Asana project: **OWNER** (home server) and
**FPGA3** (OWNER's work PC). They must never both act on the same task.

Contract:

- A task belongs to **FPGA3** if either:
  - it has the Asana tag `fpga3` (case-insensitive), OR
  - its title contains the marker `[FPGA3]` (case-insensitive, brackets
    required). The name marker exists because Claude chat can't add Asana
    tags — the title is the only ownership signal a chat-initiated handoff
    can set.
- Any task **without** the tag and **without** `[FPGA3]` in its title
  belongs to **OWNER**.
- The watcher on each machine must skip the other machine's tasks in every
  code path: pickup from Queued, injecting `[ANSWER]`s into Running/Waiting
  sessions, and the reap / heartbeat / orphan-kill sweeps.
- Routing is enforced by `is_other_machine_task()` in `bridge.py`. Env vars
  `BRIDGE_WATCHER_NAME`, `BRIDGE_SKIP_TAG`, `BRIDGE_SKIP_NAME_MARKER` and
  `BRIDGE_QUEUED_GRACE_SECONDS` configure the routing per machine.
- On pickup, the watcher posts `[STATUS] claimed by <watcher-name>.` as its
  first comment so the other watcher bails out of the same tick.
- Queued tasks younger than `BRIDGE_QUEUED_GRACE_SECONDS` (default 60s) are
  ignored by both watchers, giving the tagger time to attach the tag or
  rename the task before the race.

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

Every file in `$SECRETS_DIR/` (minus a tiny denylist — currently just
`my_sudo`) is auto-injected into your tmux env at pickup. Every `KEY=val`
line in those files is already available as a `$KEY` env var when you
start. You do NOT need to add `secrets: <name>` to the task body. You do
NOT need to source anything. The keys are just there.

How to use:

- Read `$BRIDGE_JOB_DIR/.available_secrets.txt` to see which files
  OWNER has (names only — no values). The header of that file lists the
  denylist so you can tell what's injected vs what isn't.
- Reference the keys by env-var name (`$CF_API_TOKEN`, `$FB_PASS`, etc.).
  If you don't know which key a file exports, say so in a `[STATUS]` and
  OWNER can tell you — do NOT try to read the file to find out.
- `$SECRETS_DIR/` is fully accessible — `cat`, `source`, read, and write as
  needed. Secrets are also exported as `$KEY` env vars for convenience; use
  whichever form fits the task.
- Never print a value. `echo $KEY`, `curl -d "$KEY"` into a third-party,
  writing a value into a comment, committing a value to git — all count
  as leaks. A value-mask (≥8 chars) redacts injected values from
  `[STATUS]`, Asana comments, and `bridge.log` automatically, but treat
  that as a safety net, not a shield.
- Mid-session: if OWNER drops a new file into `$SECRETS_DIR/` and sends
  `[ANSWER] secrets: <name>`, the watcher writes
  `$BRIDGE_JOB_DIR/$SECRETS_DIR.env` (0600). Load with
  `set -a; source "$BRIDGE_JOB_DIR/$SECRETS_DIR.env"; set +a`. The hook
  blocks `cat`/`cp`/`base64`/`git add`/`curl -T` on that file; `source`
  / `.` passes.
- The `my_sudo` file stays on-disk-only and is fed to `sudo -S` via the
  stdin-redirect form documented below. It is not in env.

### Saving a NEW secret from a job (`scripts/secret-put`)

Jobs can write to `$SECRETS_DIR/` directly, but `scripts/secret-put` is
preferred because it also updates the value-mask and `.available_secrets.txt`
so new values get redacted from logs. To save a new value:

```
scripts/secret-put <name> <KEY> [--replace] [--from-file PATH]
```

- `<name>`: lowercase alnum + `_` / `-` (1–31 chars). Becomes
  `$SECRETS_DIR/<name>.env`.
- `<KEY>`: uppercase env var name (e.g. `CLOUDFLARE_API_TOKEN`).
- Value source: stdin by default. Prefer `--from-file PATH` when the
  value came from an Asana upload — PATH is SHREDDED (zero-overwrite +
  unlink) after read. Piping with `echo "$VAL" |` leaves the value in
  shell history; `--from-file` doesn't.
- Semantics (per-KEY, not per-file):
  - File does not exist → creates it with `<KEY>=<value>`.
  - File exists but `<KEY>` is NOT in it → appends a new line,
    preserving every other key already in the file.
  - File exists and `<KEY>` IS in it → refuses unless `--replace`.
    With `--replace`, only `<KEY>`'s value changes; every other key is
    preserved.
- Writes mode 0600 atomically.
- Appends `<KEY>=<value>` to `$BRIDGE_JOB_DIR/$SECRETS_DIR.env` (0600),
  adds `<value>` to the redaction mask, and refreshes
  `.available_secrets.txt`.
- After it returns, load the new key into the current shell:
  `set -a; source "$BRIDGE_JOB_DIR/$SECRETS_DIR.env"; set +a`.
- Posts a one-line `[STATUS]` naming `<name>` + `<KEY>` only — never
  the value.

Use `secret-put` when you want the new value automatically redacted from
future logs. Direct writes (`cat >`, `echo >>`) also work but skip the mask.

## ASUS router control (asus-ctl broker)

Full read/write control of the ASUS RT-AC68U at 192.0.2.1 is available
through the `asus-ctl` broker. The broker is a system daemon
(asus-ctl.service, runs as OWNER outside any bridge tmux) that
owns the router SSH credentials; jobs talk to it over a 0600 Unix
socket via `~/bin/asus-ctl`. The PreToolUse hook `allow`s the CLI
explicitly, so the classifier never prompts. Direct `ssh asus-router …`
stays denied.

```
asus-ctl ping | self-check | ssh-test | list | backup-full
asus-ctl nvram-get KEY [KEY2 ...]
asus-ctl nvram-set KEY=VAL [KEY2=VAL2 ...] [--service=SVC]... \
  [--revert-after=N] [--reason="..."] [--confirm-cutting]
asus-ctl commit  <ticket>   # cancel the revert; change sticks
asus-ctl abort   <ticket>   # fire the revert now
asus-ctl service-restart SVC [SVC2 ...]
asus-ctl ssh-raw --i-understand-this-is-destructive "shell command"
```

Every write arms a router-side `sleep N && sh revert.sh` BEFORE applying
the change. You MUST `asus-ctl commit <ticket>` within `revert_after`
seconds (default 240, min 30, max 900) or the router undoes the change
on its own. Hazardous keys (`wan_proto`, `lan_ipaddr`, `lan_netmask`,
`dhcp_*`, `wl*_wpa_psk`, `wl*_key`, `wps_enable`, `ctf_disable`) and
hazardous services (`reboot`, `firmware`, `restart_firewall`,
`restart_wan`, `restart_net`, `wan`) require `--confirm-cutting` — for
those, post a `[QUESTION]` to OWNER first. Full audit log and nvram
backups land under `/path/to/home/asus-ctl/`.

## sudo (permitted by default on OWNER)

Sudo is PERMITTED for EVERY bridge job on OWNER by default — the watcher
drops a `.sudo_authorized` marker in your job folder at pickup and the
PreToolUse hook then allows `sudo -S` with the password-file redirect. You
do NOT need any `sudo authorized: yes` line in the task body; the standing
rule is "if you need root, run it yourself."

Use either form (both bypass the secrets guard; the stdin-redirect form is
the only path that may feed the password file's bytes to a process):

```
sudo -S <cmd> < $SECRETS_DIR/<secret-file>
sudo -S <cmd> < $SECRETS_DIR/<secret-file>
```

The hook rejects anything fancier — no pipes, no backgrounding, no quoting
tricks. One `sudo -S` per command, and the `<` must be at the end of the
line pointing at `$SECRETS_DIR/<secret-file>`. If you need to chain commands under
root, call sudo per step.

NEVER ask OWNER to run a command himself — not sudo, not restart, not
install, not anything. Posting `[ACTION NEEDED] please run sudo …` is
wrong and a waste of a beep. The sudoers config is already there for you.

**Opt-out:** a task whose body contains `sudo authorized: no` (or any of
`sudo: no`, `no sudo`, `sudo disabled`, `sudo denied`, `deny sudo`) does
NOT get the marker. Use that only for jobs that must not be able to
escalate — e.g. an audit script.

Reading, printing, or copying `$SECRETS_DIR/<secret-file>` directly stays blocked
by the hook. The password file's bytes only reach a process as stdin to
`sudo -S` via the redirect above.

### Restarting the watcher itself

The Claude Code auto-mode classifier blocks raw `sudo` and blocks
self-modification of `~/.claude/settings.json`. To make the already-running
watcher pick up a new `bridge.py`/hooks/settings, drop a trigger file:

```
touch /path/to/home/claude-code-bridge/restart.trigger
```

The watchdog timer (root, every 2 min) picks it up, `systemctl restart`s
`claude-code-bridge.service`, and removes the file. Running tmux sessions
survive (KillMode=process). No sudo from your session. MainPID change in
`systemctl show -p MainPID claude-code-bridge.service` confirms the restart.

Windows equivalent (FPGA3 port note): Windows elevation can't piggyback on a
pre-supplied password the same way. Needs a service-side UAC equivalent — a
privileged helper daemon that accepts signed requests from the watcher over a
named pipe, or scheduled tasks pre-created with "run with highest privileges"
whose names the watcher is allowed to invoke.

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

- `<name>`: `[a-z0-9][a-z0-9_-]{0,31}`. Unit name becomes
  `bridge-svc-<name>.service`.
- `<workdir>`: absolute, must exist; becomes `WorkingDirectory=`.
- `--port N`: the TCP port the service listens on. Optional but strongly
  recommended — the watcher port-probes registered services every ~2 min
  and auto-restarts a dead one once. Without `--port` there is no health
  signal.
- `--env K=V` (repeatable): extra `Environment=` lines for the unit.
- Everything after `--` is the exact `ExecStart=` command.

The helper writes `~/.config/systemd/user/bridge-svc-<name>.service`
(mode 0644), runs `systemctl --user daemon-reload` + `enable` + `restart`,
appends the entry to `$BRIDGE_ROOT/services.json` (0600, atomic), and
confirms the unit is `active`. The service's cgroup becomes
`user@<uid>.service/app.slice/bridge-svc-<name>.service` — **outside** the
tmux process tree, so the idle reaper's `tmux kill-session` cannot touch
it.

No sudo. No linger. No reboot persistence. (Persistence across reboots
would mean the service stays up even after the owning job is long gone,
and OWNER doesn't want reboot tests or `loginctl enable-linger` wired in
here.)

**Do NOT run long-running services as:** `python server.py &`,
`nohup uvicorn &`, `tmux new-session -d -s …` (a sibling tmux still dies
with the user), or in a `screen` inside the job tmux. All of these die
with the reaper.

Teardown (if the service was a one-off and should go away when the job
ends): add the stop/disable sequence to your job's `.restore.sh`:

```
systemctl --user stop bridge-svc-<name>.service || true
systemctl --user disable bridge-svc-<name>.service || true
rm -f ~/.config/systemd/user/bridge-svc-<name>.service
```

The hook explicitly allows `rm` on `~/.config/systemd/user/bridge-svc-*.service`
even though it's outside the job folder.

Before the reaper tears down a tmux session, it walks the session's process
tree for TCP listeners. If any listener is found that isn't a registered
`bridge-svc-*`, the reaper posts a quiet `[STATUS]` naming pid/port/cmd so
the "service died with the session" failure gets noticed. No beep — by the
time the reaper runs, OWNER has no choice — but the post-mortem is visible
in the task feed.

## STOP vs [KILL]

OWNER writes `STOP ... instead do Y` when he wants the session to abandon the
current action and follow Y. That is an **urgent redirect**, not a kill —
Claude should drop what it's doing and read the rest of the message. The
watcher now injects any such [ANSWER] as a normal message.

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
outside the job folder, `git push`, system package installs. Treat a silent
block as a no-op and keep going — do not escalate it to a `[QUESTION]`.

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

## Progress status line (one line, kept current, PROJ-N)

Every job keeps ONE progress line up to date. You do not post it yourself: write
it to a file and the watcher keeps a single Jira comment "[PROGRESS] NN% - step"
edited in place (never a new comment per update):

    echo 'NN|<current step in one line>' > "$BRIDGE_JOB_DIR/progress.txt"

- NN = integer 0-100, your honest estimate of overall progress.
- Rewrite the file whenever the step changes, and at least every 10 minutes.
  It is cheap; do it often. Keep the step short and concrete.
- Do not repeat an old value to look busy. A stalled job is detected by a script
  (pct AND step unchanged for 20 min); the watcher self-heals what it can and
  notes that on the line. You never need to reply to a stall.
- Post [QUESTION] only for a real decision: missing information, or a choice
  between options. Slowness, waiting or a stall is never a [QUESTION].

## Cheap choices are not questions (0.9.21, PROJ-N)

When the options are cheap, reversible checks or tests that add only a minor
delay (roughly under 30 minutes) and do not change a deliverable, run ALL of
them (or the recommended combination) and carry on. No [QUESTION]; post one
[STATUS] line saying what you chose and why. Ask OWNER only for real design
decisions, anything destructive or costly, or mutually exclusive expensive
options.

## Real ACK on every comment (0.9.21, PROJ-N)

The watcher posts `[DELIVERED] Got comment N ...` when it hands you a comment.
That is NOT the ack. As soon as you actually start on it, post
`[ACK] <comment id> started: <first concrete action>`. If you are mid-step,
break off at the next safe point (seconds, not minutes) to post it. No [ACK]
within 2 minutes -> the watcher interrupts your turn, re-injects the comment as
top priority and pushes an alert to OWNER.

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

The nudge text will read: *"You went idle without posting [RESULT], [QUESTION] or
[ACTION NEEDED]. Post one now: the result with evidence, or the exact
question/action you need from OWNER."*

To disable: set `BRIDGE_NUDGE_MAX=0` in `bridge.env`.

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

## Watcher changes are children of PROJ-N (OWNER) / PROJ-N (FPGA3)

Any change to the OWNER watcher (bridge.py, hooks, rules, permission settings) MUST be tracked as a
child issue of **PROJ-N** — never a standalone task. Before applying a change, list the earlier
children of PROJ-N it touches, confirm none contradict or break each other, and if one does, ask
OWNER with a `[QUESTION]` before applying. After each watcher fix, check whether the FPGA3 watcher
needs the same change and log it on PROJ-N. PROJ-N and PROJ-N are exempt from duplicate checks.


## [ACK] on every pickup, restart and new comment (PROJ-N, 0.9.17)
Whenever a job is picked up, restarted/respawned, or receives a new comment or
instruction, your FIRST action is to post an `[ACK]` comment on the ticket
(within 2 minutes): one line saying what you understood and the first thing you
are doing now. Example: "[ACK] Got comment 73953: retrying the car over
Tailscale." If no `[ACK]` appears within 5 minutes, the watcher treats the
session as stuck, kills it, starts a new seeded one and posts
"[STATUS] no ACK, restarted". Post it with:
`cd ~/claude-code-bridge && python3 -c 'import bridge as b; b.comment("<KEY>", "[ACK] ...")'`
(the `[ACK]` prefix is required; it marks the comment as session-authored).
Post your final `[RESULT]` the same way (`b.comment("<KEY>", "[RESULT] ...")`). Do not rely only
on the final chat message: on 2026-12-02 the transcript kept only its first paragraph and the
`[RESULT]` line was lost.

## Default go-ahead (PROJ-N, 0.9.13)
Every job has the go-ahead and all permissions it needs. Never hold for a GO/confirmation/approval; proceed. Ask only when OWNER must choose between options or info is genuinely missing. "Wait for GO" wording in older task text is superseded (except real-world irreversible actions he explicitly reserved). Holds (e.g. ~/.adb_hold) block only the jobs named in their `owners`; other jobs ignore them and never edit them. A To Do issue is on hold: never move your own or another issue out of To Do unless OWNER told you to.

## Phone ADB lease (0.9.14)
Phone ADB is arbitrated by the watcher. Ask for the phone only when ready to use it (just run your adb command or phone-adb tool); if you get "lease busy, queued #N", wait ~20 s and retry; never grab it up front and then go build or research. A lease is lost after 2 min without ADB commands. The car's ADB is never part of this.

## On-demand heavy services (0.9.14)
The <NAME> emulator is OFF by default. Before using it run `~/bin/on-demand start <NAME>-emulator` (waits until ready, up to 5 min); the watcher stops it after 30 min with no live job using it. `~/bin/on-demand status` lists services.
