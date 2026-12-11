#!/usr/bin/env python3
"""PreToolUse hook: silent hard-block on dangerous ops.

Blocks are logged as [STATUS] Asana comments so OWNER can see what was denied,
but never beep the phone and never move the task to Waiting.

Hard-blocks:
  - system package managers (apt/apt-get/yum/dnf/snap/brew install|remove)
  - global package installs (pip -g, npm -g, pnpm -g, yarn global)
  - git push / merge / reset --hard / clean -f
  - rm on absolute paths outside $BRIDGE_JOB_DIR
  - adb on OWNER's phone when the task hasn't authorized it

Full access granted (v0.6.2+): $SECRETS_DIR/ is unrestricted — jobs may read,
write, or cat secrets files directly. Sudo is permitted by default for every
bridge job. The only remaining safeguard is the value-mask: secret values
injected at pickup are stripped from all Asana comments and bridge.log.
"""
from __future__ import annotations

import json
import os
import re
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import _bridge as b
import auth_guard

if not b.is_bridge_session():
    sys.exit(0)

evt = b.read_stdin_json()
tool_name = evt.get("tool_name") or evt.get("toolName") or evt.get("tool") or ""
tool_input = evt.get("tool_input") or evt.get("toolInput") or {}
job_dir = os.environ.get("BRIDGE_JOB_DIR", "")
b.pending_tool_add(evt)  # PROJ-N: cleared by PostToolUse/Stop, or by _deny below


def _adb_hold_blocks_me() -> bool:
    """Owner-scoped hold (~/.adb_hold JSON {owners:[...], reason, set_by, time}).
    Blocks only the jobs named in `owners`; every other job ignores it and
    never touches it. A hold with no readable owner list is ignored here
    (it must never silently block a different job)."""
    try:
        import json
        with open(os.path.expanduser("~/.adb_hold")) as f:
            owners = json.load(f).get("owners") or []
    except Exception:
        return False
    me = os.environ.get("BRIDGE_JIRA_ISSUE_KEY") or os.environ.get("BRIDGE_TASK_GID", "")
    return bool(me) and me in owners


def _adb_authorized() -> bool:
    """Re-check adb authorization at every call so a mid-session [ANSWER]
    (yes) flips the gate without respawning.

    Standing privilege: ADB is pre-authorized for bridge jobs by default
    (phone + car head-unit). An operator can force-deny by setting
    BRIDGE_ADB_DEFAULT=deny in bridge.env, or by writing a `.adb_denied`
    marker file into the job folder.
    """
    if _adb_hold_blocks_me():
        return False
    if job_dir:
        if os.path.exists(os.path.join(job_dir, ".adb_denied")):
            return False
        if os.path.exists(os.path.join(job_dir, ".adb_authorized")):
            return True
    if os.environ.get("BRIDGE_ADB_AUTHORIZED") == "1":
        return True
    if os.environ.get("BRIDGE_ADB_DEFAULT", "allow").strip().lower() != "deny":
        return True
    return False


def _lease_gate(low: str) -> None:
    """Phone ADB goes through the watcher's lease broker (adb_lease.py). Car / emulator
    connections are excluded. Queue waits are quiet: no comment, no push."""
    if not (ADB_RE.search(low) or "phone-connect" in low):
        return
    try:
        sys.path.insert(0, os.path.join(os.environ.get("BRIDGE_ROOT", ""), ""))
        import adb_lease
        if adb_lease.is_car_or_local(low) and "192.0.2.1" not in low:
            return
        me = os.environ.get("BRIDGE_JIRA_ISSUE_KEY") or os.environ.get("BRIDGE_TASK_GID", "")
        if not me:
            return
        ok, holder, pos = adb_lease.acquire(me)
        if not ok:
            _deny(f"phone ADB lease busy: queued #{pos}, held by {holder} (expires after 2 min idle). Retry in ~20 s; this is not an error.", quiet=True)
    except SystemExit:
        raise
    except Exception:
        return


def _deny(reason: str, quiet: bool = False) -> None:
    """Hard-block: quiet [STATUS] breadcrumb, no beep, no section move.

    Permission/approval gates must never beep (OWNER's rule). Only real
    multiple-choice [QUESTION]s, [ACTION NEEDED] on-device prompts, and
    the final [RESULT] are allowed to ping the phone.
    """
    b.pending_tool_clear(evt)  # denied: no PostToolUse will follow
    try:
        if not quiet:
            b.comment(f"[STATUS] blocked by watcher policy: {reason}")
    except Exception:
        pass
    # Emit structured deny for modern Claude Code hook schema.
    print(json.dumps({
        "hookSpecificOutput": {
            "hookEventName": "PreToolUse",
            "permissionDecision": "deny",
            "permissionDecisionReason": reason,
        },
    }))
    # Older schema: exit 2 blocks and surfaces stderr as the reason.
    sys.stderr.write(reason + "\n")
    sys.exit(2)


def _allow(reason: str) -> None:
    """Explicit allow — overrides the auto-mode classifier.

    Used for the watcher-approved `asus-ctl` CLI: the router credentials
    live inside the broker daemon (systemd asus-ctl.service), never in the
    bridge job. Every mutating call is audited by the broker and
    router-side commit-confirmed. The classifier sees the CLI as unknown
    and would otherwise prompt — this hook says "yes, this one is fine".
    """
    print(json.dumps({
        "hookSpecificOutput": {
            "hookEventName": "PreToolUse",
            "permissionDecision": "allow",
            "permissionDecisionReason": reason,
        },
    }))
    sys.exit(0)




# PROJ-N child (0.9.23): login/auth attempt limit, max 2 per account per job.
_auth_deny = auth_guard.check_and_count(tool_name, tool_input)
if _auth_deny:
    _deny(_auth_deny)

# The watcher stages mid-session secrets at $BRIDGE_JOB_DIR/$SECRETS_DIR.env +
# writes values to .secret_values_mask. Both files are 0600 and are supposed
# to be sourced, never read into a command. Block any command that would
# print, copy, encode, commit or transmit their bytes.
#   - `source $SECRETS_DIR.env` and `. $SECRETS_DIR.env` → allowed (passed through).
#   - `cat / head / tail / less / more / xxd / od / hexdump / strings / base64`
#     with the file on the command line → blocked.
#   - `cp / mv / rsync / scp / curl -T / git add / git commit ...` → blocked.
#   - `echo $KEY` style — we can't catch at this layer, but the value-mask
#     redacts it from any comment or log output that quotes the command.
_SECRET_FILES_RE = r"\.(?:secrets\.env|secret_values_mask)\b"
RUNTIME_SECRETS_LEAK_RE = re.compile(
    rf"\b(?:cat|head|tail|less|more|bat|nl|tac|xxd|od|hexdump|strings|base64|"
    rf"cp|mv|rsync|scp|curl|wget|nc|tee)\b[^|;&]*{_SECRET_FILES_RE}"
    rf"|\bgit\s+(?:add|commit|stash|diff|push)\b[^|;&]*{_SECRET_FILES_RE}"
)
PKG_INSTALL_RE = re.compile(
    r"\b(?:apt|apt-get|yum|dnf|snap|brew)\s+(?:install|remove|purge|update|upgrade|reinstall)\b"
    r"|\b(?:pip|pip3)\s+install\s+(?:-g\b|--user\b|--global\b)"
    r"|\b(?:npm|pnpm|yarn)\s+(?:add\s+)?install\s+-g\b"
    r"|\b(?:npm|pnpm)\s+-g\s+install\b"
    r"|\byarn\s+global\s+add\b"
)
# PROJ-N (git change, mirrors PROJ-N on FPGA3): `git push` is ALLOWED for normal
# pushes (commit/tag/fetch/push/add/status are all allowed). Still denied:
# force pushes (--force, --force-with-lease, --force-if-includes, -f, --mirror),
# remote deletes (--delete, -d, --prune, or a `:ref` refspec), plus the
# unchanged merge / reset --hard / clean -f.
_GIT_PUSH_DESTRUCTIVE_FLAG_RE = (
    r"(?:--force(?:-with-lease|-if-includes)?|--mirror|--delete|--prune|-d|-f|-[a-zA-Z]*[fd][a-zA-Z]*)"
)
DANGEROUS_GIT_RE = re.compile(
    r"\bgit\s+(?:merge|reset\s+--hard|clean\s+-f(?:d|x)?)\b"
    rf"|\bgit\s+push\b[^|;&]*\s{_GIT_PUSH_DESTRUCTIVE_FLAG_RE}(?=\s|$)"
    r"|\bgit\s+push\b[^|;&]*\s:[^\s]"
)
RM_RE = re.compile(r"\brm\s+(?:-[rRfv]+\s+)*(?P<target>\S+)")
ADB_RE = re.compile(r"(^|[\s'\"=/])adb(\s|$)")
# Phone installs (rev. 2026-11-25, PROJ-N solved): raw `adb install` / `pm install`
# against OWNER's <NAME> still fails — <NAME> shows a 10-second "Install via
# USB" confirm dialog for NEW packages that auto-Denies, and a denied package is
# remembered forever. The sanctioned path is `~/bin/phone-install <apk>`, which
# taps Install automatically, self-repairs the reset "Install via USB" flag,
# and serialises on adb.lock. So: raw install verbs aimed at the phone are
# redirected to phone-install; phone-install itself is allowed. Car head unit
# (192.0.2.1) is NOT affected. A `.phone_install_authorized` marker in the
# job folder still lets raw verbs through (debugging only).
PHONE_HOST_RE = re.compile(r"\b100\.119\.166\.76\b|adb-c2eea97c|25102pcbeg")
PHONE_INSTALL_HELPER_RE = re.compile(r"(?:^|[\s/;&|(])phone-install(?:\s|$)")
PHONE_INSTALL_VERB_RES = (
    re.compile(r"\badb\b[^|;&]*\binstall(?:-multiple|-multi-package)?\b"),
    re.compile(r"\bpm\s+install(?:-create|-write|-commit|-session|-existing)?\b"),
    re.compile(r"\bcmd\s+package\s+install(?:-create|-write|-commit|-session)?\b"),
    re.compile(r"\brish\b[^|;]*\bpm\s+install\b"),
    re.compile(r"\badb\b[^|;&]*\bpush\b[^|;&]*\.apk\b", re.IGNORECASE),
)


def _phone_install_authorized() -> bool:
    if not job_dir:
        return False
    return os.path.exists(os.path.join(job_dir, ".phone_install_authorized"))
# Any form that targets /sdcard for write — bridge scratch belongs in
# /data/local/tmp/bridge/$BRIDGE_TASK_GID. See SESSION_RULES.md "No junk on
# /sdcard". Audit of 2026-11-04 found ~39 orphaned screencaps + uiautomator
# dumps at /sdcard root, left by past bridge sessions.
SDCARD_WRITE_RES = (
    # uiautomator dump defaults to /sdcard/window_dump.xml — ban the bare form
    # too. Only let it through when the explicit target path is under
    # /data/local/tmp (phone-side scratch).
    re.compile(r"\buiautomator\s+dump\b(?!\s+/data/local/tmp/)"),
    # screencap writing a positional file under /sdcard.
    re.compile(r"\bscreencap\b[^|;&<>]*\s/sdcard(?:/|\s|$)"),
    # Shell redirect ( > , >> ) to /sdcard.
    re.compile(r"(?:>|>>)\s*['\"]?/sdcard(?:/|\b)"),
    # tee /sdcard (flags allowed).
    re.compile(r"\btee\b(?:\s+-\S+)*\s+['\"]?/sdcard(?:/|\b)"),
    # adb push <local> /sdcard — bypasses the whole scheme.
    re.compile(r"\badb(?:\s+-\S+\s*\S*)*\s+push\b[^|;&<>]*\s/sdcard(?:/|\s|$)"),
)
# When the Bash line wraps an `adb shell` invocation, rm/write checks target a
# path on the phone, not the server filesystem — so the "outside job folder"
# rm guard does not apply. This narrow heuristic looks for `adb [flags] shell`
# appearing before the `rm` in the same command line.
ADB_SHELL_WRAPPER_RE = re.compile(r"\badb\b[^|;&]*\bshell\b")


def _path_outside_job(path: str) -> bool:
    if not job_dir or not path.startswith("/"):
        return False
    norm = os.path.normpath(path)
    jd = os.path.normpath(job_dir)
    return not (norm == jd or norm.startswith(jd + "/"))


# Bridge-svc helper carve-out: the start-service.sh helper and job-level
# cleanup both legitimately touch ~/.config/systemd/user/bridge-svc-*.service.
# The "rm outside job folder" guard would otherwise block a service teardown
# (e.g. `rm ~/.config/systemd/user/bridge-svc-foo.service` after a
# `systemctl --user disable`). The path must still be a bridge-svc unit file
# and sit directly under the user systemd dir — no traversal, no wildcards
# into other users.
_HOME = os.path.expanduser("~")
_BRIDGE_SVC_UNIT_RE = re.compile(
    rf"^{re.escape(_HOME)}/\.config/systemd/user/bridge-svc-[a-z0-9][a-z0-9_-]{{0,31}}\.service$"
)


def _bridge_svc_unit_path(path: str) -> bool:
    return bool(_BRIDGE_SVC_UNIT_RE.match(os.path.normpath(path)))


# AskUserQuestion is the pop-up that only renders in tmux OWNER can't see and
# freezes the session. Hard-block it and tell the model to post an Asana
# [QUESTION] instead. This is a BACKSTOP: settings.deny already forbids it, but
# the hook survives any accidental settings override.
if tool_name == "AskUserQuestion":
    _deny(
        "AskUserQuestion is disabled in bridge sessions — it does not reach OWNER. "
        "Post an Asana comment starting with [QUESTION] instead: under 300 chars, "
        "numbered options, one option marked (recommended)."
    )

# [RESULT] deduplication guard: only one [RESULT] per task.
# When a second [RESULT] is about to be posted, block it and tell Claude to
# post [STATUS] instead. This prevents wasted Asana noise, duplicate phone
# chimes, and the watcher closing a task before Claude has actually finished.
if tool_name.endswith("asana_create_task_story") and isinstance(tool_input, dict):
    _story_text = str(tool_input.get("text") or "")
    if _story_text.lstrip().upper().startswith("[RESULT]"):
        _flag_path = os.path.join(job_dir, "result_posted") if job_dir else None
        if _flag_path and os.path.exists(_flag_path):
            _deny(
                "[RESULT] already posted for this task — only one [RESULT] allowed. "
                "Use [STATUS] for follow-up updates."
            )

#
# asus-ctl broker: the only sanctioned path for bridge jobs to touch the
# ASUS router. The broker daemon (asus-ctl.service, running as
# OWNER outside any bridge session) owns the SSH credentials and
# enforces: pre-write snapshot, audit log, router-side commit-confirmed
# auto-revert, hazardous-key gating. See /path/to/home/asus-ctl/
# and CLAUDE.md "ASUS router control".
#
# Pattern matches a command line whose first token is the broker CLI,
# directly or by absolute / tilde path. Shell metacharacters (;, |, &,
# <, >, backticks, $(…)) are rejected OUTSIDE quoted strings so a
# piggyback `asus-ctl ping; rm -rf /` is still blocked, while a
# legitimate `asus-ctl ssh-raw ... "nvram set x=1; nvram commit"` (where
# the `;` sits inside the quoted argument) is allowed.
_ASUSCTL_FIRST_TOKEN_RE = re.compile(
    r"^\s*(?:/path/to/home/bin/asus-ctl|~/bin/asus-ctl|asus-ctl)(\s|$)"
)


def _has_unquoted_shell_metachar(cmd: str) -> bool:
    """Scan `cmd` and return True if a shell control char appears OUTSIDE
    single or double quotes. Backslash escapes one character (outside
    single quotes). Mirrors POSIX shell quoting well enough for the
    small subset we care about."""
    i, n = 0, len(cmd)
    quote: str | None = None  # "'" or '"' when inside quotes
    while i < n:
        ch = cmd[i]
        if quote == "'":
            if ch == "'":
                quote = None
            i += 1
            continue
        if quote == '"':
            if ch == "\\" and i + 1 < n:
                i += 2
                continue
            if ch == '"':
                quote = None
            i += 1
            continue
        # outside quotes
        if ch == "\\" and i + 1 < n:
            i += 2
            continue
        if ch in ("'", '"'):
            quote = ch
            i += 1
            continue
        if ch in (";", "|", "&", "<", ">", "`"):
            return True
        if ch == "$" and i + 1 < n and cmd[i + 1] == "(":
            return True
        i += 1
    return False


def _is_asus_ctl_call(cmd: str) -> bool:
    if not _ASUSCTL_FIRST_TOKEN_RE.match(cmd):
        return False
    return not _has_unquoted_shell_metachar(cmd)


if tool_name == "Bash" and isinstance(tool_input, dict):
    cmd = str(tool_input.get("command") or "")
    low = cmd.strip()
    if low:
        # Watcher-approved broker CLI: explicit allow, overrides the
        # auto-mode classifier. Must come before every other check so a
        # classifier prompt can never stall the broker call.
        if _is_asus_ctl_call(low):
            _allow("asus-ctl broker CLI — watcher-approved, audited, with router-side commit-confirmed revert")
        # $SECRETS_DIR/ is fully accessible — no Bash block on reading or
        # writing the secrets folder. The value-mask in bridge.py strips
        # injected values from comments and logs.
        # Mid-session $SECRETS_DIR.env was written by the watcher after an
        # [ANSWER] secrets:... was handled. Allowed use is `source` or `.` to
        # load it; everything else that would print, copy, or exfiltrate its
        # bytes is blocked.
        if RUNTIME_SECRETS_LEAK_RE.search(low):
            _deny(f"secrets file leak blocked (use `source` to load): {low[:140]}")
        if PKG_INSTALL_RE.search(low):
            _deny(f"system/global package install blocked: {low[:140]}")
        if DANGEROUS_GIT_RE.search(low):
            _deny(f"dangerous git op blocked: {low[:140]}")
        if ADB_RE.search(low) and not _adb_authorized():
            # Standing privilege is default-allow, so this branch only runs when
            # an operator explicitly set BRIDGE_ADB_DEFAULT=deny or dropped a
            # .adb_denied marker. Silent deny, no beep, no Waiting move.
            _deny(f"adb blocked (ADB hold owned by this job, see ~/.adb_hold, or .adb_denied marker): {low[:140]}")
        _lease_gate(low)
        if (
            PHONE_HOST_RE.search(low)
            and not PHONE_INSTALL_HELPER_RE.search(low)
            and any(r.search(low) for r in PHONE_INSTALL_VERB_RES)
        ):
            if not _phone_install_authorized():
                _deny(
                    "Raw adb/pm install on OWNER's phone always fails (<NAME> 10s confirm "
                    "dialog auto-denies, and a denied package is remembered forever). Use the "
                    "MCP tool mcp__phone-adb__phone_install(apk_path) or `~/bin/phone-install <apk>` instead — it taps Install, self-repairs the "
                    "'Install via USB' flag, and serialises on adb.lock. Exit codes: 0 ok, "
                    "2 not connected, 3 phone locked, 4 package previously denied, 5 reverify failed."
                )
        for _re in SDCARD_WRITE_RES:
            if _re.search(low):
                _deny(
                    "write to /sdcard blocked — bridge scratch must go to "
                    f"/data/local/tmp/bridge/$BRIDGE_TASK_GID. cmd: {low[:140]}"
                )
        m = RM_RE.search(low)
        if m:
            tgt = m.group("target").strip().strip("'\"`")
            if tgt.startswith("~"):
                tgt = os.path.expanduser(tgt)
            # `adb shell rm` deletes on the phone, not on the server, so the
            # local "outside job folder" check does not apply.
            # bridge-svc-*.service files under ~/.config/systemd/user are
            # also a legitimate target (service teardown after disable).
            if (
                tgt.startswith("/")
                and _path_outside_job(tgt)
                and not ADB_SHELL_WRAPPER_RE.search(low)
                and not _bridge_svc_unit_path(tgt)
            ):
                _deny(f"rm outside job folder blocked: {low[:140]}")

if tool_name in ("Edit", "Write", "NotebookEdit") and isinstance(tool_input, dict):
    path = str(tool_input.get("file_path") or tool_input.get("path") or "")
    if path:
        expanded = os.path.expanduser(path)
        # Block writes to the watcher-managed runtime mirror files; overwriting
        # them defeats the value-mask that keeps secrets out of Asana comments.
        if re.search(r"(^|/)\.(?:secrets\.env|secret_values_mask)$", expanded):
            _deny(f"watcher-managed secrets file is read-only to claude: {path}")

# Read tool: block read of the runtime secret files (the auto-approve on
# $BRIDGE_JOB_DIR would otherwise let Read show the raw bytes).
if tool_name == "Read" and isinstance(tool_input, dict):
    path = str(tool_input.get("file_path") or tool_input.get("path") or "")
    if path and re.search(r"(^|/)\.(?:secrets\.env|secret_values_mask)$", os.path.expanduser(path)):
        _deny(f"watcher-managed secrets file is not readable: {path}")

# Default: allow (don't emit anything — Claude Code applies normal auto-mode).
sys.exit(0)
