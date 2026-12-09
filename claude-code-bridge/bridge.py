#!/usr/bin/env python3
"""Claude Code Bridge watcher — tmux + remote-control edition.

Each queued Asana task becomes its own tmux session named `bridge-<gid>`
running interactive `claude` with remote-control enabled. OWNER can take over
from the Claude mobile app or app.example.com by tapping the session URL
posted as the first [STATUS] comment.

Chat side talks to the task via Asana comments:
  [ANSWER] <text>    → injected into the running tmux session via send-keys
  [STATUS] ...       → posted by hooks (SessionStart / Notification / Stop)
  [QUESTION] ...     → posted by the Notification hook when claude waits for input
  [RESULT] ...       → posted by the Stop hook when the turn ends

State per job lives in $BRIDGE_WORK/<task_gid>/:
  job.json       — the Asana task snapshot we booted from
  prompt.txt     — initial prompt (from task notes)
  last_comment   — Asana story GID of the newest comment we've processed
  tmux.log       — tmux pipe-pane capture of the session
"""
from __future__ import annotations

import json
import os
import re
import shlex
import signal
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any

ROOT = Path(os.environ.get("BRIDGE_ROOT", "/path/to/home/claude-code-bridge"))
WORK = Path(os.environ.get("BRIDGE_WORK", ROOT / "work"))
POLL = int(os.environ.get("BRIDGE_POLL_SECONDS", "5"))
IDLE_TTL = int(os.environ.get("BRIDGE_IDLE_TTL_SECONDS", "7200"))
DEFAULT_CWD = os.environ.get("BRIDGE_DEFAULT_CWD", "/path/to/home")

# Tasks that have hit Asana's 1000-comment limit — permanently skip to avoid
# flooding the loop with HTTP 403 errors every tick.
_comment_limit_gids: set[str] = set()

# Tracks when we last started a Jira job, for the 10-min unclaimed watchdog.
_last_jira_job_start: float = 0.0
_JIRA_NO_CLAIM_WATCHDOG = 600  # seconds
CLAUDE_BIN = os.environ.get("CLAUDE_BIN", "/path/to/data/claude-code/claude")
ANNOUNCER_SESSION = "bridge-announcer"


def _read_version() -> str:
    try:
        return (ROOT / "VERSION").read_text().strip()
    except OSError:
        return "0.0.0"


def _read_changelog_for(version: str) -> str:
    """Return the changelog entries under the `## {version}` header, up to
    the next `## ` heading. Empty string if missing. Used to post a one-time
    "what changed" block the first job a new watcher version picks up."""
    try:
        src = (ROOT / "CHANGELOG.md").read_text()
    except OSError:
        return ""
    import re as _re
    m = _re.search(rf"(?m)^## {_re.escape(version)}\b[^\n]*\n(.*?)(?=^## |\Z)", src, _re.DOTALL)
    return m.group(1).strip() if m else ""


VERSION = _read_version()
VERSION_MARKER = WORK / f".posted_version_{VERSION}"

ASANA_TOKEN = os.environ["ASANA_TOKEN"]
PROJECT_GID = os.environ["ASANA_PROJECT_GID"]
SECTIONS = {
    "queued": os.environ.get("ASANA_SECTION_QUEUED", "Queued"),
    "running": os.environ.get("ASANA_SECTION_RUNNING", "Running"),
    "waiting": os.environ.get("ASANA_SECTION_WAITING", "Waiting for OWNER"),
    "done": os.environ.get("ASANA_SECTION_DONE", "Done"),
    "failed": os.environ.get("ASANA_SECTION_FAILED", "Failed"),
    # Parked handoffs awaiting OWNER's go. Watcher never auto-starts these; a
    # manual move to Queued starts the task normally.
    "suspended": os.environ.get("ASANA_SECTION_SUSPENDED", "Suspended"),
}

ASANA_BASE = "https://tracker.example.net/api/1.0"

# ---------------- Jira backend (optional, parallel to Asana) ----------------
# Loaded only when JIRA_API_TOKEN is present in env. When active, the watcher
# also polls the Jira AR project for new issues and mirrors comments/status
# to Jira for Jira-originated tasks (identified by issue key like "PROJ-N").
_jira: Any = None
_jira_enabled = False

try:
    if os.environ.get("JIRA_API_TOKEN"):
        import jira_backend as _jira_mod  # type: ignore
        _jira = _jira_mod
        _jira_enabled = True
except Exception as _jira_import_err:
    pass  # Jira unavailable — Asana-only mode


def _is_jira_key(gid: str) -> bool:
    import re as _re
    return bool(_re.match(r"^[A-Z][A-Z0-9]+-\d+$", gid or ""))


# ---------------- logging ----------------
# Cheap all-jobs secret mask cache. Rebuilt at most once per 30s so log lines
# from any job get injected-secret values stripped even if the caller forgets
# to pass a gid. Keyed by file mtime so adding a new injection refreshes
# automatically on the next tick after it lands.
_LOG_MASK_CACHE: dict[str, Any] = {"ts": 0.0, "values": [], "mtimes": {}}


def _global_log_mask_values() -> list[str]:
    now = time.time()
    if now - float(_LOG_MASK_CACHE.get("ts", 0.0)) < 30 and _LOG_MASK_CACHE.get("values"):
        return _LOG_MASK_CACHE["values"]  # type: ignore[return-value]
    vals: set[str] = set()
    mtimes: dict[str, float] = {}
    try:
        for job in WORK.iterdir():
            mask = job / ".secret_values_mask"
            if not mask.exists():
                continue
            try:
                mtimes[str(mask)] = mask.stat().st_mtime
                for line in mask.read_text().splitlines():
                    if len(line) >= 8:  # mirror _MIN_MASK_LEN
                        vals.add(line)
            except OSError:
                continue
    except OSError:
        pass
    _LOG_MASK_CACHE["ts"] = now
    _LOG_MASK_CACHE["values"] = sorted(vals, key=len, reverse=True)
    _LOG_MASK_CACHE["mtimes"] = mtimes
    return _LOG_MASK_CACHE["values"]  # type: ignore[return-value]


def log(*args: Any) -> None:
    line = " ".join(str(a) for a in args)
    for v in _global_log_mask_values():
        if v in line:
            line = line.replace(v, "***SECRET***")
    print(time.strftime("%Y-%m-%dT%H:%M:%S"), line, flush=True)


# ---------------- http helpers ----------------
def _http(method: str, url: str, headers: dict[str, str], body: bytes | None = None, timeout: int = 30) -> dict[str, Any]:
    req = urllib.request.Request(url, data=body, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            data = r.read()
            if not data:
                return {}
            try:
                return json.loads(data.decode())
            except json.JSONDecodeError:
                return {"_raw": data.decode(errors="replace")}
    except urllib.error.HTTPError as e:
        body_text = e.read().decode(errors="replace")[:500]
        raise RuntimeError(f"HTTP {e.code} {method} {url}: {body_text}") from e


def asana(method: str, path: str, **kwargs: Any) -> dict[str, Any]:
    url = f"{ASANA_BASE}{path}"
    headers = {"Authorization": f"Bearer {ASANA_TOKEN}", "Accept": "application/json"}
    body = None
    if "params" in kwargs:
        url = f"{url}?{urllib.parse.urlencode(kwargs['params'], doseq=True)}"
    if "data" in kwargs:
        headers["Content-Type"] = "application/json"
        body = json.dumps({"data": kwargs["data"]}).encode()
    return _http(method, url, headers, body)


# ---------------- Asana domain helpers ----------------
_section_cache: dict[str, str] = {}


def refresh_sections() -> dict[str, str]:
    resp = asana("GET", f"/projects/{PROJECT_GID}/sections", params={"opt_fields": "gid,name"})
    by_name = {s["name"]: s["gid"] for s in resp.get("data", [])}
    missing = [name for _, name in SECTIONS.items() if name not in by_name]
    if missing:
        raise RuntimeError(
            f"Asana sections missing in project {PROJECT_GID}: {missing}. "
            f"Create them as board columns in the Asana UI: {list(SECTIONS.values())}"
        )
    _section_cache.clear()
    _section_cache.update({k: by_name[v] for k, v in SECTIONS.items()})
    return dict(_section_cache)


def sections() -> dict[str, str]:
    if not _section_cache:
        refresh_sections()
    return _section_cache


_TASK_OPT_FIELDS = (
    "gid,name,notes,completed,memberships.section.gid,memberships.section.name,"
    "modified_at,created_at,tags.name,tags.gid"
)


def list_tasks_in_section(key: str) -> list[dict[str, Any]]:
    gid = sections()[key]
    resp = asana("GET", f"/sections/{gid}/tasks", params={
        "opt_fields": _TASK_OPT_FIELDS,
        "limit": 100,
    })
    return resp.get("data", [])


def get_task(gid: str) -> dict[str, Any]:
    return asana("GET", f"/tasks/{gid}", params={
        "opt_fields": _TASK_OPT_FIELDS,
    })["data"]


def move_task(task_gid: str, section_key: str) -> None:
    if _jira_enabled and _is_jira_key(task_gid):
        try:
            _jira.move_task(task_gid, section_key)
        except Exception as e:
            log(f"jira move_task({task_gid}, {section_key}) failed: {e}")
        if section_key == "done":
            _write_done_anchor(task_gid)
        return
    asana("POST", f"/sections/{sections()[section_key]}/addTask", data={"task": task_gid})


def comment(task_gid: str, text: str) -> str:
    # Last-mile redaction: if this job has injected secret values, strip them
    # from the comment body before it leaves the process. Covers the case
    # where a status/heartbeat/kill message quotes something that happens to
    # contain a secret substring (unlikely, but cheap insurance).
    try:
        text = _redact(task_gid, text)
    except Exception:
        pass
    if _jira_enabled and _is_jira_key(task_gid):
        try:
            return _jira.comment(task_gid, text)
        except Exception as e:
            log(f"jira comment({task_gid}) failed: {e}")
            return ""
    try:
        return asana("POST", f"/tasks/{task_gid}/stories", data={"text": text})["data"]["gid"]
    except RuntimeError as e:
        if "task_comment_limit" in str(e):
            _comment_limit_gids.add(task_gid)
            log(f"task {task_gid}: Asana comment limit reached — marking broken, skipping permanently")
            try:
                move_task(task_gid, "failed")
            except Exception:
                pass
        raise


def list_comments(task_gid: str) -> list[dict[str, Any]]:
    if _jira_enabled and _is_jira_key(task_gid):
        try:
            return _jira.list_comments(task_gid)
        except Exception as e:
            log(f"jira list_comments({task_gid}) failed: {e}")
            return []
    # Asana caps /stories at 100 per page. Long-lived tasks (status + heartbeat
    # + reminder spam) blow past 100 easily; without following next_page,
    # [ANSWER] comments posted past that threshold stay invisible to the
    # watcher forever and never get injected (incident 2026-11-05: 06:01-06:09
    # UTC [ANSWER]s silently dropped on task <ID>).
    comments: list[dict[str, Any]] = []
    path = f"/tasks/{task_gid}/stories"
    params: dict[str, Any] = {
        "opt_fields": "gid,created_at,text,type,created_by.name",
        "limit": 100,
    }
    while True:
        resp = asana("GET", path, params=params)
        for s in resp.get("data") or []:
            if s.get("type") == "comment":
                comments.append(s)
        offset = (resp.get("next_page") or {}).get("offset")
        if not offset:
            return comments
        params = dict(params, offset=offset)


# ---------------- ownership contract (fpga3 vs OWNER) ----------------
# Two watchers (OWNER and OWNER's work PC "FPGA3") poll the same Asana
# project. Contract: a task carrying the BRIDGE_SKIP_TAG tag belongs to the
# *other* machine. The local watcher must not pick it up, inject answers into
# it, or touch its tmux / Asana state.
#
# BRIDGE_WATCHER_NAME — identifier used in "[STATUS] claimed by <name>" comments.
#   OWNER: "OWNER" (default). FPGA3 must set BRIDGE_WATCHER_NAME=fpga3.
# BRIDGE_SKIP_TAG — lowercase tag name that marks a task as not-mine.
#   OWNER defaults to "fpga3". FPGA3 would set BRIDGE_SKIP_TAG=OWNER.
# BRIDGE_SKIP_NAME_MARKER — bracketed uppercase marker that, if present in the
#   task name, also marks it as not-mine. Claude chat can't add Asana tags, so
#   the task name is the user-friendly way to hand a task to the other machine.
#   OWNER defaults to "FPGA3" → matches "[FPGA3]" / "[fpga3]" anywhere in the
#   task title, case-insensitive.
# BRIDGE_QUEUED_GRACE_SECONDS — ignore Queued tasks younger than this, so the
#   tagger has time to attach the fpga3 tag or rename before we race.
WATCHER_NAME = os.environ.get("BRIDGE_WATCHER_NAME", "OWNER").strip().lower()
SKIP_TAG_NAME = os.environ.get("BRIDGE_SKIP_TAG", "fpga3").strip().lower()
SKIP_NAME_MARKER = os.environ.get("BRIDGE_SKIP_NAME_MARKER", "FPGA3").strip().lower()
QUEUED_GRACE_SECONDS = int(os.environ.get("BRIDGE_QUEUED_GRACE_SECONDS", "60"))

_CLAIM_COMMENT_RE = re.compile(
    r"\[STATUS\]\s*claimed by\s+([a-z0-9_-]+)", re.IGNORECASE
)
_SKIP_NAME_MARKER_RE = (
    re.compile(rf"\[{re.escape(SKIP_NAME_MARKER)}\]", re.IGNORECASE)
    if SKIP_NAME_MARKER
    else None
)


def _task_tag_names(task: dict[str, Any]) -> set[str]:
    return {
        (t.get("name") or "").strip().lower()
        for t in (task.get("tags") or [])
        if t
    }


def _task_created_ts(task: dict[str, Any]) -> float:
    raw = task.get("created_at") or ""
    if not raw:
        return 0.0
    try:
        import datetime

        return datetime.datetime.fromisoformat(
            raw.replace("Z", "+00:00")
        ).timestamp()
    except ValueError:
        return 0.0


def _other_watcher_already_claimed(task_gid: str) -> bool:
    """Return True if any [STATUS] claimed by <other> comment is present."""
    try:
        for c in list_comments(task_gid):
            m = _CLAIM_COMMENT_RE.search(c.get("text") or "")
            if m and m.group(1).strip().lower() != WATCHER_NAME:
                return True
    except Exception as e:
        log(f"claim-check: list_comments failed for {task_gid}: {e}")
    return False


def is_other_machine_task(task: dict[str, Any], section_key: str | None = None) -> bool:
    """Gate on every task action. Returns True if the task belongs to the
    other machine and the local watcher must ignore it.

    Rules:
      1) Tag check — any lowercase tag equals SKIP_TAG_NAME → skip.
      2) Name marker — "[FPGA3]" (case-insensitive) anywhere in the task name
         → skip. Needed because Claude chat can't add Asana tags, so the task
         name is the only ownership signal a chat-initiated handoff can set.
      3) (Queued only) Grace — if the task was created less than
         QUEUED_GRACE_SECONDS ago, skip until the tag/rename has had time to land.
      4) (Queued only) Claim marker — if some other watcher already posted a
         "[STATUS] claimed by <other>" comment, skip.
    """
    if SKIP_TAG_NAME and SKIP_TAG_NAME in _task_tag_names(task):
        return True
    if _SKIP_NAME_MARKER_RE and _SKIP_NAME_MARKER_RE.search(task.get("name") or ""):
        return True
    if section_key == "queued":
        created = _task_created_ts(task)
        if created and (time.time() - created) < QUEUED_GRACE_SECONDS:
            return True
        if _other_watcher_already_claimed(task["gid"]):
            return True
    return False


# ---------------- session naming ----------------
SESSION_NAME_LINE_RE = re.compile(r"(?mi)^\s*session\s+name\s*:\s*(\S.*?)\s*$")
SESSION_NAME_VALID_RE = re.compile(r"^br-[a-z0-9]+(?:-[a-z0-9]+)*-#\d+$")

_NON_ALNUM_RE = re.compile(r"[^a-z0-9]+")


def _slugify(text: str) -> str:
    return _NON_ALNUM_RE.sub("-", (text or "").lower()).strip("-")


def derive_display_name(notes: str, title: str) -> str:
    """Return br-<project>-<action>-#<attempt>. Prefer an explicit
    'Session name: ...' line; otherwise build a slug from the task title."""
    text = _strip_md_emphasis(notes or "")
    m = SESSION_NAME_LINE_RE.search(text)
    if m:
        cand = m.group(1).strip().strip("`\"'")
        # Take first whitespace token
        cand = cand.split()[0] if cand.split() else cand
        if cand.startswith("br-"):
            return cand
    # Build from title
    slug = _slugify(title) or "task"
    # Trim overlong slugs: keep first 4 dashed segments max
    parts = slug.split("-")
    if len(parts) > 5:
        parts = parts[:5]
    slug = "-".join(parts)
    return f"br-{slug}-#1"


def tmux_safe_name(display: str) -> str:
    """tmux session names can't contain ':' or '.'; '#' is awkward. Replace
    '#' with 'n' so 'br-job-#1' -> 'br-dashcast-install-n3'."""
    return display.replace("#", "n")


# ---------------- tmux helpers ----------------
def tmux_session_name(task_gid: str) -> str:
    """Resolve the tmux session name for a task. Prefers a persisted name
    written at spawn time; falls back to the legacy 'bridge-<gid>' format
    so sessions spawned before this change are still findable."""
    f = WORK / task_gid / "tmux_name"
    if f.exists():
        try:
            n = f.read_text().strip()
            if n:
                return n
        except OSError:
            pass
    return f"bridge-{task_gid}"


def tmux_session_exists(name: str) -> bool:
    rc = subprocess.call(
        ["tmux", "has-session", "-t", name],
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
    )
    return rc == 0


def _build_fresh_seed(gid: str) -> Path | None:
    """Write work/<gid>/respawn_seed.md: ticket description + full comment
    history, for a brand-new session that cannot --resume (missing/empty
    session id). Returns the path, or None if nothing could be built."""
    try:
        d = WORK / gid
        d.mkdir(parents=True, exist_ok=True)
        parts = ["# Respawn seed for " + gid,
                 "The previous session could not be resumed (no session id). "
                 "You are a brand-new session on this same ticket. Read the "
                 "description and comment history below, then continue the "
                 "pending work. Post a [STATUS] within 3 minutes.\n"]
        pf = d / "prompt.txt"
        if pf.exists():
            parts.append("## Ticket description\n" + pf.read_text(errors="replace"))
        try:
            cs = list_comments(gid)
        except Exception:
            cs = []
        parts.append("## Comment history (oldest first)")
        for c in cs:
            who = ((c.get("created_by") or {}).get("name")
                   if isinstance(c.get("created_by"), dict) else c.get("author")) or "?"
            parts.append(f"- [{c.get('created_at') or c.get('created') or ''}] {who}: {c.get('text') or c.get('body') or ''}")
        out = d / "respawn_seed.md"
        out.write_text("\n".join(parts))
        return out
    except Exception as e:
        log(f"fresh seed build for {gid} failed: {e}")
        return None


def _mark_respawn(gid: str, window: int = 180) -> None:
    try:
        (WORK / gid / "respawn_ts").write_text(str(time.time()))
        (WORK / gid / "respawn_window").write_text(str(window))
    except OSError:
        pass


import progress_watch as _pw  # PROJ-N: progress line + script stall check

RESPAWN_STUCK_SECONDS = 180
# 0.9.17 (PROJ-N, 2026-12-02): after pickup, restart, respawn or injected
# comment the SESSION must post an [ACK] comment (understood + first step).
# No [ACK] within ACK_TIMEOUT_SECONDS -> kill + fresh seeded session,
# "[STATUS] no ACK, restarted".
ACK_TIMEOUT_SECONDS = int(os.environ.get("BRIDGE_ACK_TIMEOUT_SECONDS", "300"))
ACK_REQUEST = (
    "Break off at the next safe point (seconds, not minutes) and within 2 "
    "minutes post: [ACK] <comment id> started: <first concrete action> "
    "(one line). Without it the watcher interrupts this turn, re-injects the "
    "comment as top priority and pushes an alert to OWNER; after 5 minutes "
    "it restarts this session."
)
ACK_INTERRUPT_SECONDS = int(os.environ.get("BRIDGE_ACK_INTERRUPT_SECONDS", "120"))


def _comment_ts(c: dict) -> float:
    from datetime import datetime
    try:
        return datetime.fromisoformat((c.get("created_at") or "").replace("Z", "+00:00")).timestamp()
    except Exception:
        return 0.0


def _note_delivery(gid: str, cids: list, body: str, how: str) -> None:
    """0.9.21: post [DELIVERED] and arm the real-ACK timer for these comments."""
    if not cids:
        return
    try:
        (WORK / gid / "ack_pending.json").write_text(json.dumps(
            {"cid": cids[-1], "cids": cids, "ts": time.time(), "body": body[:3000], "interrupted": False}))
    except OSError:
        pass
    try:
        comment(gid, f"[DELIVERED] Got comment {', '.join(str(x) for x in cids)} - delivered {how}. Waiting for the job's [ACK].")
    except Exception as e:
        log(f"task {gid}: DELIVERED post failed: {e}")


def _check_ack_pending(gid: str) -> None:
    """0.9.21: no job [ACK] within ACK_INTERRUPT_SECONDS of [DELIVERED] ->
    interrupt the turn, re-inject the comment as top priority, push alert."""
    f = WORK / gid / "ack_pending.json"
    if not f.exists():
        return
    try:
        st = json.loads(f.read_text())
    except Exception:
        f.unlink(missing_ok=True)
        return
    if st.get("interrupted") or time.time() - st["ts"] < ACK_INTERRUPT_SECONDS:
        return
    if _ack_since(gid, st["ts"]):
        f.unlink(missing_ok=True)
        return
    sname = tmux_session_name(gid)
    st["interrupted"] = True
    f.write_text(json.dumps(st))
    log(f"task {gid}: no [ACK] for comment {st['cid']} after {ACK_INTERRUPT_SECONDS}s - interrupting")
    if tmux_session_exists(sname):
        try:
            subprocess.call(["tmux", "send-keys", "-t", sname, "Escape"])
            time.sleep(1.5)
            tmux_send(sname, f"TOP PRIORITY - stop what you are doing. OWNER's comment {st['cid']} has not been "
                      f"acknowledged:\n\n{st.get('body','')}\n\nPost now: [ACK] {st['cid']} started: <first action>.",
                      press_enter=True)
        except Exception as e:
            log(f"task {gid}: ack interrupt failed: {e}")
    try:
        comment(gid, f"[STATUS] {gid}: no ACK for comment {st['cid']} - interrupted the turn and re-injected it as top priority.")
    except Exception:
        pass
    _push_alert(gid, f"{gid}: no ACK for comment {st['cid']}")


def _push_alert(gid: str, why: str) -> None:
    """Jira push = needs-input label (automation rule), plus a quiet log line."""
    log(f"push-alert {why}")
    if _jira_enabled and _jira and _is_jira_key(gid):
        try:
            _jira.add_needs_input_label(gid)
        except Exception as e:
            log(f"task {gid}: push alert label failed: {e}")


def _check_unanswered_human_comment(gid: str) -> None:
    """0.9.21 safety net: In Progress issue whose newest OWNER comment has had
    no [DELIVERED] / [ACK] / injection notice for 2 min -> Jira push alert."""
    mf = WORK / gid / ".unanswered_check_ts"
    try:
        if time.time() - mf.stat().st_mtime < 60:
            return
    except OSError:
        pass
    try:
        mf.write_text(str(time.time()))
        cs = list_comments(gid)
    except Exception:
        return
    human = [c for c in cs if not (_is_watcher_comment(c.get("text") or "") or _is_self_applied(c))]
    if not human:
        return
    last = human[-1]
    t0 = _comment_ts(last)
    if not t0 or time.time() - t0 < 120:
        return
    for c in cs:
        head = (c.get("text") or "").lstrip().upper()
        if c is not last and _comment_ts(c) >= t0 - 1 and head.startswith(("[DELIVERED]", "[ACK]")):
            return
    flag = WORK / gid / f".noack_alert_{last['gid']}"
    if flag.exists():
        return
    flag.write_text("1")
    try:
        comment(gid, f"[STATUS] {gid}: OWNER's comment {last['gid']} has no [DELIVERED] after 2 min - raising a push alert.")
    except Exception:
        pass
    _push_alert(gid, f"{gid}: comment {last['gid']} undelivered after 2 min")


def _ack_since(gid: str, ts: float) -> bool:
    """True if an [ACK] comment was posted on the ticket at/after ts."""
    from datetime import datetime
    try:
        for c in reversed(list_comments(gid)):
            if not (c.get("text") or "").lstrip()[:5].upper().startswith("[ACK]"):
                continue
            ca = c.get("created_at") or ""
            try:
                cts = datetime.fromisoformat(ca.replace("Z", "+00:00")).timestamp()
            except Exception:
                continue
            if cts >= ts - 5:
                return True
            return False
    except Exception as e:
        log(f"ack check failed for {gid}: {e}")
        return True  # fail safe: never kill on an API error
    return False


def _check_respawn_stuck(gid: str) -> None:
    """After any injection/respawn: no tool/output within ~3 min -> respawn fresh
    automatically (status line only, no alert). Max 2 auto-respawns per hour."""
    try:
        _check_ack_pending(gid)
        _check_unanswered_human_comment(gid)
    except Exception as e:
        log(f"task {gid}: ack/unanswered check failed: {e}")
    f = WORK / gid / "respawn_ts"
    if not f.exists():
        return
    try:
        ts = float(f.read_text().strip())
    except Exception:
        f.unlink(missing_ok=True)
        return
    newest = 0.0
    for n in ("last_action.txt", "stop-events.ndjson", "last_status_ts"):
        try:
            newest = max(newest, (WORK / gid / n).stat().st_mtime)
        except OSError:
            pass
    try:
        newest = max(newest, float((WORK / gid / "last_status_ts").read_text().strip()))
    except Exception:
        pass
    # 0.9.17: tool activity alone is not enough; the session must post [ACK].
    # Only hit the API once there is activity or the window has run out.
    elapsed = time.time() - ts
    if (newest > ts or elapsed >= ACK_TIMEOUT_SECONDS) and _ack_since(gid, ts):
        f.unlink(missing_ok=True)  # session acknowledged
        return
    window = ACK_TIMEOUT_SECONDS
    if elapsed < window:
        return
    f.unlink(missing_ok=True)
    log(f"task {gid}: no [ACK] {window}s after pickup/injection/respawn")
    hist = WORK / gid / "auto_respawns.json"
    try:
        h = [x for x in json.loads(hist.read_text()) if time.time() - x < 3600]
    except Exception:
        h = []
    if len(h) >= 4:
        try:
            comment(gid, "[STATUS] no reaction after respawn again; auto-respawn limit (4/h) reached, leaving as is.")
        except Exception:
            pass
        return
    h.append(time.time())
    hist.write_text(json.dumps(h))
    _respawn_fresh(gid, f"no [ACK] within {window//60} min, treated as stuck")
    try:
        comment(gid, f"[STATUS] no ACK, restarted: the session posted no [ACK] within {window//60} min, so it was killed and a new remote-controllable session resumes from the ticket.")
    except Exception:
        pass


def tmux_spawn(name: str, cwd: str, env: dict[str, str], settings_path: Path | None = None, display_name: str | None = None, task_gid: str | None = None) -> None:
    """Create a detached tmux session with `claude` running in it."""
    if settings_path is None:
        settings_path = ROOT / "claude-session-settings.json"
    claude_args = [
        shlex.quote(CLAUDE_BIN),
        "--settings", shlex.quote(str(settings_path)),
        "--permission-mode", "auto",
    ]
    # --resume path: set by _try_resume_parked when a spend/usage park expires
    # and the original tmux is gone. Picks up the same transcript, so Claude
    # keeps its working memory of the task.
    resume_sid = env.get("BRIDGE_RESUME_SESSION_ID") or ""
    if resume_sid:
        claude_args += ["--resume", shlex.quote(resume_sid)]
    _seed_arg = None
    if not resume_sid and env.get("BRIDGE_RESPAWN") == "1" and task_gid:
        _seed = _build_fresh_seed(task_gid)
        if _seed:
            _seed_arg = f"Read {_seed} (ticket description + full comment history) and continue the pending work on this ticket."
    # --model pass-through: BRIDGE_MODEL is set by start_job (and by the
    # park-resume path from work/<gid>/model) to the model this job should
    # run on. Omitted when empty so legacy jobs keep their default.
    model_name = (env.get("BRIDGE_MODEL") or "").strip()
    if model_name:
        claude_args += ["--model", shlex.quote(model_name)]
    if display_name:
        claude_args += ["--name", shlex.quote(display_name)]
    # Enable Remote Control so the session appears in the Claude mobile app.
    rc_name = display_name or name
    claude_args += ["--remote-control", shlex.quote(rc_name)]
    # Inject the bridge session rules into the system prompt on every spawn,
    # so sessions get the rules even if the task text forgets to repeat them.
    rules_path = ROOT / "SESSION_RULES.md"
    if rules_path.exists():
        claude_args += ["--append-system-prompt-file", shlex.quote(str(rules_path))]
    if _seed_arg:
        claude_args += [shlex.quote(_seed_arg)]
    prefix = " ".join(f"{k}={shlex.quote(v)}" for k, v in env.items())
    cmd = f"{prefix} exec " + " ".join(claude_args)
    try:
        _lp = WORK / (task_gid or name.split("bridge-", 1)[-1]) / "tmux.log"
        _lp.parent.mkdir(parents=True, exist_ok=True)
        (_lp.parent / "rc_offset").write_text(str(len(_lp.read_text(errors="replace")) if _lp.exists() else 0))
    except Exception:
        pass
    subprocess.check_call([
        "tmux", "new-session", "-d",
        "-s", name,
        "-c", cwd,
        "bash", "-lc", cmd,
    ])
    # Capture output to a log file for debugging.
    gid_for_log = task_gid or name.split("bridge-", 1)[-1]
    log_path = WORK / gid_for_log / "tmux.log"
    log_path.parent.mkdir(parents=True, exist_ok=True)
    subprocess.call([
        "tmux", "pipe-pane", "-t", name, "-o",
        f"cat >> {shlex.quote(str(log_path))}",
    ])


def _wait_for_rc_url(log_path: Path, timeout: float = 15.0) -> str | None:
    """Poll the tmux log for the remote-control URL Claude prints on startup.

    Returns the URL (https://<session-link> if found within
    `timeout` seconds, or None on timeout. Used to include a tappable link
    in the initial [STATUS] comment so OWNER can open the session on his phone.
    """
    _rc_url_re = re.compile(r"https://claude\.ai/code/session_[A-Za-z0-9]+")
    deadline = time.time() + timeout
    while time.time() < deadline:
        try:
            content = log_path.read_text(errors="replace")
            try:  # only look at output after the latest spawn (log is append-only)
                content = content[int((log_path.parent / "rc_offset").read_text().strip()):]
            except Exception:
                pass
            m = _rc_url_re.search(content)
            if m:
                return m.group(0)
        except FileNotFoundError:
            pass
        time.sleep(0.5)
    return None


def tmux_send(name: str, text: str, press_enter: bool = True) -> None:
    """Paste `text` into the tmux session and optionally press Enter."""
    # Use load-buffer + paste-buffer to safely handle newlines and special chars.
    subprocess.run(
        ["tmux", "load-buffer", "-b", f"{name}-buf", "-"],
        input=text.encode(), check=True,
    )
    subprocess.check_call(["tmux", "paste-buffer", "-d", "-b", f"{name}-buf", "-t", name])
    if press_enter:
        time.sleep(0.4)  # let claude ingest the paste
        subprocess.check_call(["tmux", "send-keys", "-t", name, "Enter"])


def tmux_kill(name: str) -> None:
    subprocess.call(["tmux", "kill-session", "-t", name],
                    stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


def tmux_list_bridge_sessions() -> list[str]:
    try:
        out = subprocess.check_output(
            ["tmux", "list-sessions", "-F", "#{session_name}"],
            stderr=subprocess.DEVNULL, text=True,
        )
    except (subprocess.CalledProcessError, FileNotFoundError):
        return []
    return [
        s for s in out.splitlines()
        if (s.startswith("bridge-") or s.startswith("br-"))
        and s != ANNOUNCER_SESSION
    ]


def ensure_announcer() -> None:
    """Idempotent: spawn (or re-spawn) the long-lived announcer session."""
    if tmux_session_exists(ANNOUNCER_SESSION):
        return
    script = ROOT / "scripts" / "announce.sh"
    if not entity.example():
        return
    log(f"announcer: session missing — spawning via {script} (no-op message)")
    # Fire a hello message to force the spawn path.
    subprocess.call(["bash", str(script), "bridge announcer ready."])


# ---------------- job dir ----------------
def job_dir(task_gid: str) -> Path:
    d = WORK / task_gid
    d.mkdir(parents=True, exist_ok=True)
    return d


CWD_LINE_RE = re.compile(
    r"(?mi)^\s*(?:target\s+)?(?:cwd|working\s+(?:dir(?:ectory)?|folder|path)|target\s+(?:dir(?:ectory)?|folder|path))\s*:\s*(\S.*?)\s*$"
)


def _strip_md_emphasis(text: str) -> str:
    """Strip markdown emphasis (** and __) at word boundaries so
    '**Target cwd:** ...' still matches, without mangling underscores inside
    identifiers. Asana rich-text doubles single underscores on the wire
    (/path/to/home → /path/to/home), and the earlier `__+`
    pattern ate those too, silently redirecting every job tied to
    OWNER's home dir to $HOME. The lookarounds here match markdown
    emphasis semantics: __ only strips when it's adjacent to whitespace,
    punctuation, or a string boundary — not between alphanumerics."""
    return re.sub(r"\*+|(?<![A-Za-z0-9])__+|__+(?![A-Za-z0-9])", "", text or "")


def _cwd_candidates(token: str) -> list[str]:
    """Generate retry variants of a cwd token. Asana rich-text doubles
    single underscores on the wire ('_' → '__') so a user-typed
    /path/to/home/… arrives as /path/to/home/… at this layer.
    After the word-boundary emphasis strip, the doubled form survives, so we
    try collapsing __ → _ as a final fallback before giving up."""
    out = [token]
    collapsed = re.sub(r"__+", "_", token)
    if collapsed != token:
        out.append(collapsed)
    return out


def extract_cwd(notes: str) -> str:
    # Try with emphasis stripped first (so "**Target cwd:** /path" matches).
    # If no candidate resolves to a real directory, retry against the raw
    # notes — gives a second-chance resolution if the stripper over-reached.
    for text in (_strip_md_emphasis(notes or ""), notes or ""):
        for m in CWD_LINE_RE.finditer(text):
            raw = m.group(1).strip().strip("`\"'")
            # Take the first whitespace token so "/path (comment)" -> "/path"
            token = raw.split()[0].strip().strip("`\"'") if raw.split() else raw
            if token.startswith("~"):
                token = os.path.expanduser(token)
            for cand in _cwd_candidates(token):
                if os.path.isdir(cand):
                    return cand
                # Auto-create under $HOME so "Target cwd: ~/claude-code-bridge/jobs/foo" works
                home = os.path.expanduser("~")
                if cand.startswith(home + "/") or cand == home:
                    try:
                        os.makedirs(cand, exist_ok=True)
                        log(f"created cwd '{cand}'")
                        return cand
                    except OSError as e:
                        log(f"warning: couldn't create '{cand}': {e}")
            log(f"warning: cwd '{token}' not usable — trying next / default")
    return DEFAULT_CWD


PROMPT_META_RE = re.compile(
    r"(?mi)^\s*(?:target\s+)?(?:cwd|working\s+(?:dir(?:ectory)?|folder|path)|target\s+(?:dir(?:ectory)?|folder|path)|session(?:\s+name)?|bridge-[a-z-]+|model|wait\s+for)\s*:.*$"
)


def extract_prompt(notes: str) -> str:
    stripped = PROMPT_META_RE.sub("", notes or "")
    return stripped.strip()


# ---------------- lifecycle ----------------
def _todo_is_held(task_gid: str) -> bool:
    """To Do means HOLD for any issue that already had a session (PROJ-N child, 0.9.13).

    A To Do issue that has been claimed before (job.json / job_started.txt exist)
    is never claimed or resumed again until OWNER (or a job told to) moves it to
    In Progress. Only brand-new issues with no prior job folder are picked up
    from To Do. A human HOLD comment never triggers a claim.
    """
    d = WORK / str(task_gid)
    return (d / "job.json").exists() or (d / "job_started.txt").exists() or (d / ".hold_by_OWNER").exists()


STALE_SESSION_SECONDS = int(os.environ.get("BRIDGE_STALE_SESSION_SECONDS", "1800"))


def _session_idle_secs(gid: str) -> float:
    """Seconds since the session's last tool call / Stop event / status post.
    (tmux.log is ignored: the spinner keeps it fresh even when nothing happens.)"""
    d = WORK / gid
    newest = 0.0
    for n in ("last_action.txt", "stop-events.ndjson", "last_status_ts"):
        try:
            newest = max(newest, (d / n).stat().st_mtime)
        except OSError:
            pass
    if newest == 0.0:
        try:
            newest = (d / "job_started.txt").stat().st_mtime
        except OSError:
            return 0.0
    return time.time() - newest


def _respawn_fresh(gid: str, reason: str, name: str | None = None) -> bool:
    """Kill the old session (if any) and start a FRESH remote-controllable one,
    seeded with the ticket description + full comment history (0.9.13)."""
    sname = tmux_session_name(gid)
    d = job_dir(gid)
    if tmux_session_exists(sname):
        try:
            _warn_tmux_listeners_before_kill(gid, sname, reason)
        except Exception:
            pass
        tmux_kill(sname)
        time.sleep(1)
    try:
        cwd = extract_cwd((d / "prompt.txt").read_text() if (d / "prompt.txt").exists() else "")
    except Exception:
        cwd = DEFAULT_CWD
    try:
        saved_model = (d / "model").read_text().strip() if (d / "model").exists() else ""
    except OSError:
        saved_model = ""
    disp = (d / "display_name").read_text().strip() if (d / "display_name").exists() else gid
    env = {
        "BRIDGE_TASK_GID": gid,
        "BRIDGE_TASK_NAME": name or disp,
        "BRIDGE_PROJECT_GID": PROJECT_GID,
        "BRIDGE_JOB_DIR": str(d),
        "BRIDGE_ROOT": str(ROOT),
        "BRIDGE_ASANA_TOKEN": ASANA_TOKEN,
        "ANTHROPIC_API_KEY": "",
        "BRIDGE_ADB_AUTHORIZED": "1" if (d / ".adb_authorized").exists() else "0",
        "BRIDGE_DISPLAY_NAME": disp,
        "BRIDGE_MODEL": saved_model,
        "BRIDGE_BACKEND": "jira",
        "BRIDGE_JIRA_ISSUE_KEY": gid,
        "BRIDGE_JIRA_PROJECT_KEY": os.environ.get("BRIDGE_JIRA_PROJECT_KEY", "AR"),
        "JIRA_PUSH_ENABLED": "1",
        "BRIDGE_RESPAWN": "1",
    }
    try:
        _apply_secrets_at_pickup(gid, (d / "prompt.txt").read_text() if (d / "prompt.txt").exists() else "", env)
    except Exception as e:
        log(f"task {gid}: secrets at respawn failed: {e}")
    try:
        tmux_spawn(sname, cwd, env, display_name=disp, task_gid=gid)
    except Exception as e:
        log(f"task {gid}: fresh respawn failed: {e}")
        try:
            comment(gid, f"[STATUS] fresh respawn failed ({reason}): {e}")
        except Exception:
            pass
        return False
    try:
        (d / "job_started.txt").write_text(str(time.time()))
        _mark_respawn(gid)
        for n in ("health_check_done.txt", "max_turn_state.json", "max_turn_cap_state.json", ".processing"):
            (d / n).unlink(missing_ok=True)
        cs = list_comments(gid)
        if cs:
            seen_marker(gid).write_text(cs[-1]["gid"])
    except Exception:
        pass
    time.sleep(3)
    url_part = ""
    rc_url = None
    try:
        rc_url = _wait_for_rc_url(d / "tmux.log", timeout=60)
        if not rc_url:
            # Remote Control did not register within 60 s: retry once with a new spawn.
            log(f"task {gid}: no Remote Control URL in 60s, retrying spawn once")
            tmux_kill(sname); time.sleep(1)
            tmux_spawn(sname, cwd, env, display_name=disp, task_gid=gid)
            rc_url = _wait_for_rc_url(d / "tmux.log", timeout=60)
    except Exception as e:
        log(f"task {gid}: rc verify error: {e}")
    if rc_url:
        url_part = f" — open on your phone: {rc_url}"
    else:
        err = "no https://<session-link> URL in the session output after 2 spawns (60 s each)"
        try:
            comment(gid, f"[STATUS] Remote Control did NOT register: {err}. Session is running hidden; needs your input.")
            if _jira_enabled and _is_jira_key(gid):
                _jira.add_needs_input_label(gid)
        except Exception:
            pass
    log(f"task {gid}: fresh session started ({reason})")
    try:
        comment(gid, f"[STATUS] fresh session started ({reason}), seeded with ticket description + comment history.{url_part}")
    except Exception:
        pass
    return True


def _finished_or_waiting_on_OWNER(gid: str) -> bool:
    """True if, ignoring watcher/session noise ([STATUS]/[COST]/[PROGRESS]/[ACK]/Job done),
    the newest real comment is a [RESULT], [QUESTION] or [ACTION NEEDED]: the job is
    finished or waiting on OWNER and stays parked until a human comment arrives."""
    try:
        for c in reversed(list_comments(gid)):
            t = (c.get("text") or "").lstrip()
            if t[:16].upper().startswith(("[RESULT]", "[QUESTION]", "[ACTION NEEDED]", "[ACTION_NEEDED]")):
                return True  # finished, or waiting on OWNER: keep parked until he replies
            if _is_watcher_comment(t) or ((c.get("created_by") or {}).get("account_type") == "app"):
                continue
            return False
    except Exception:
        return False
    return False


def _startup_wake_sweep() -> None:
    """After a (re)start: every In Progress issue of this watcher whose session is
    missing, silent > 30 min, or has an unseen human comment gets a fresh seeded
    session. To Do issues are never touched."""
    if not (_jira_enabled and _jira):
        return
    # Stale per-job locks from before a crash/reboot must not block jobs. (.adb_hold
    # is owner-scoped and ordered by OWNER, so it is left alone.)
    try:
        for _lk in WORK.glob("*/.processing"):
            if not tmux_session_exists(tmux_session_name(_lk.parent.name)):
                _lk.unlink(missing_ok=True)
    except Exception:
        pass
    try:
        running = _jira.list_issues_in_section("running")
    except Exception as e:
        log(f"startup sweep: list failed: {e}")
        return
    woken = []
    for t in running:
        gid = t["gid"]
        if t.get("completed") or _jira.is_other_machine_task(t) or is_taken_over(gid):
            continue
        if not (WORK / gid / "job.json").exists():
            continue  # orphan path in the normal tick starts it
        if _finished_or_waiting_on_OWNER(gid):
            continue  # 0.9.19: finished ([RESULT]) or waiting on OWNER ([QUESTION]/[ACTION NEEDED])
        sname = tmux_session_name(gid)
        alive = tmux_session_exists(sname)
        why = None
        if not alive:
            why = "session gone (host/watcher restart)"
        elif _session_idle_secs(gid) > STALE_SESSION_SECONDS:
            why = f"session silent for {int(_session_idle_secs(gid)/60)} min"
        elif _has_unseen_human_comment(gid):
            why = "unanswered human comment"
        if why:
            try:
                _jira.remove_needs_input_label(gid)
            except Exception:
                pass
            if _respawn_fresh(gid, f"resumed after restart: {why}", t.get("name")):
                woken.append(gid)
    log(f"startup sweep: woke {woken}")
    try:
        (WORK / ".startup_sweep_result").write_text(json.dumps(woken))
    except OSError:
        pass


def claim(task_gid: str) -> bool:
    """Return True if we got the claim, False if another iteration is handling it."""
    d = job_dir(task_gid)
    lock = d / ".processing"
    if entity.example():
        return False
    entity.example(str(os.getpid()))
    return True


def release(task_gid: str) -> None:
    (job_dir(task_gid) / ".processing").unlink(missing_ok=True)


def is_taken_over(task_gid: str) -> bool:
    """Skip-watcher marker: if work/<gid>/.taken_over exists, the task is being
    handled by a human in a separate Claude session and the watcher must not
    inject, spawn, reap, or heartbeat it."""
    return (WORK / task_gid / ".taken_over").exists()


# Natural-language signals that a task body is asking ADB to run against the
# car/phone. We treat any of these as explicit authorization even if the task
# never uses the word "authorize" — e.g. "Car ADB over Tailscale, known IP
# 192.0.2.1:5555" is clearly a go-ahead.
ADB_AUTH_RE = re.compile(
    r"(authorize[sd]?|allow[sed]*|permit[sed]*|green[- ]light[sed]*)\s+adb"
    r"|adb\s+(is\s+)?authoriz(ed|ation)"
    r"|OWNER\s+authorizes\s+adb"
    r"|\b(car|phone|head[- ]?unit|wireless)\s+adb\b"
    r"|\badb\s+(?:over|via|on|against|to)\s+(?:tailscale|wi-?fi|the\s+(?:car|phone|head[- ]?unit))"
    r"|\badb\b[^\n]{0,120}?\b\d{1,3}(?:\.\d{1,3}){3}:\d{2,5}"
    r"|\brun\s+adb\b"
    r"|\buse\s+adb\b",
    re.IGNORECASE,
)

# Matches an OWNER [ANSWER] that authorizes adb mid-session. The earlier
# version only matched the START of the body ("yes", "1)", etc.) and missed
# natural phrasings like "OWNER: car is ready now ... Go ahead with car ADB"
# or "allow adb". Match anywhere in the body for approval verbs *and* require a
# positive polarity (no "don't" / "do not" immediately before).
ADB_ANSWER_AUTH_RE = re.compile(
    # 1) bare-yes at start of body, optionally prefixed by "1)".
    r"^\s*(?:1\)?[\s.:-]*)?(?:yes|y|go(?:\s+ahead)?|allow(?:\s+adb)?|ok(?:ay)?|sure|authoriz(?:e|ed)|approve[sd]?|grant(?:ed)?)\b"
    # 2) anywhere in body: a clear go-signal phrase.
    r"|\b(?:go\s+ahead|green[- ]?lit?|green[- ]light(?:ed)?)\s+(?:with\s+)?(?:car|phone|head[- ]?unit|wireless)?\s*adb\b"
    r"|\badb\s+authoriz(?:e|ed|ation)\b"
    r"|\b(?:car|phone|head[- ]?unit)\s+is\s+ready\b"
    r"|\b(?:allow|permit|authorize)\s+adb\b",
    re.IGNORECASE,
)

# Operator opt-out. The default is "allow", i.e. bridge jobs have standing
# privilege to call adb against OWNER's phone and car head-unit. Setting
# BRIDGE_ADB_DEFAULT=deny in bridge.env returns to the old explicit-only mode.
ADB_DEFAULT = os.environ.get("BRIDGE_ADB_DEFAULT", "allow").strip().lower()


def task_authorizes_adb(notes: str) -> bool:
    if ADB_DEFAULT != "deny":
        return True
    return bool(ADB_AUTH_RE.search(notes or ""))


# Sudo is ON by default for every bridge job on OWNER — OWNER's standing
# rule is "jobs must run sudo themselves; never ask me to type a command."
# On pickup, bridge.py drops a .sudo_authorized marker in the job folder and
# the PreToolUse hook then allows `sudo -S <cmd> < $SECRETS_DIR/<secret-file>`
# invocations. Reading, printing or copying the secret itself stays blocked.
#
# A task can OPT OUT by writing one of:
#   "sudo authorized: no", "sudo: no", "no sudo", "sudo disabled",
#   "sudo denied", or "deny sudo"
# in its body. The opt-out exists so one-off sensitive jobs (e.g. an audit
# script that should never be able to escalate) can suppress the marker.
SUDO_OPTOUT_RE = re.compile(
    r"\bsudo\s*(?:is\s+)?(?:disabled|denied|forbidden|off|no)\b"
    r"|\bsudo\s*(?:authoriz(?:e|ed|ation))?\s*:\s*(?:no|off|denied|disabled)\b"
    r"|\bno\s+sudo\b"
    r"|\bdeny\s+sudo\b",
    re.IGNORECASE,
)


def task_authorizes_sudo(notes: str) -> bool:
    """Default-on: every job gets sudo unless the body explicitly opts out."""
    return not bool(SUDO_OPTOUT_RE.search(notes or ""))


# ---------------- model picker (default-on, per-task choice) ----------------
# Every pickup picks the cheapest Claude model that can do the job well, so
# OWNER's subscription credits last longer. A `model: opus|sonnet|haiku` line
# in the task body (or in a non-bridge comment) wins. Otherwise a fast
# `claude -p --model haiku` classifier picks: Haiku for trivial jobs
# (status checks, file moves, simple restarts); Opus only for hard
# design/debug/planning work; Sonnet for everything in between (the default).
_MODEL_RE = re.compile(r"(?mi)^\s*model\s*:\s*(opus|sonnet|haiku)\s*$")
MODEL_PICKER_TIMEOUT = int(os.environ.get("BRIDGE_MODEL_PICKER_TIMEOUT", "45"))
DEFAULT_MODEL = os.environ.get("BRIDGE_DEFAULT_MODEL", "sonnet").strip().lower()


def extract_model_override(text: str) -> str | None:
    m = _MODEL_RE.search(text or "")
    return m.group(1).lower() if m else None


def _OWNER_comment_model_override(gid: str) -> str | None:
    """Scan non-bridge comments for `model: ...`. Lets OWNER change the model
    for a task after queueing by posting a quick comment."""
    try:
        for c in list_comments(gid):
            body = (c.get("text") or "").lstrip()
            upper = body[:20].upper()
            if _is_watcher_comment(body):
                continue
            picked = extract_model_override(body)
            if picked:
                return picked
    except Exception:
        pass
    return None


def pick_model_for_job(prompt_text: str) -> str:
    """Quick classifier via `claude -p --model haiku`. Returns one of
    'haiku' | 'sonnet' | 'opus'. Falls back to DEFAULT_MODEL on any error or
    ambiguous output so a classifier crash never delays a pickup."""
    if not prompt_text or not prompt_text.strip():
        return DEFAULT_MODEL
    classify_prompt = (
        "You are picking the cheapest Claude model that can do a Claude Code "
        "task well. Reply with EXACTLY one word on one line: haiku, sonnet, "
        "or opus. Nothing else.\n"
        "- haiku: trivial / mechanical (status checks, file moves, simple "
        "restarts, obvious one-line edits, quick info lookups, closing or "
        "moving tasks, reading files and reporting back, one-step installs).\n"
        "- sonnet: default. Use for essentially everything else: coding, debug, "
        "multi-step refactors, UI work, infrastructure builds, diagnosis "
        "chains, security review, architecture implementation. Even large or "
        "complex tasks almost always belong here.\n"
        "- opus: RARE. Only when the task requires genuinely novel algorithmic "
        "or architectural reasoning that sonnet demonstrably cannot handle — "
        "e.g. novel algorithm design, unprecedented system design with no "
        "established pattern, or a task body that explicitly says model: opus. "
        "If in doubt, pick sonnet. The job can escalate itself when it hits a "
        "judgment call it cannot make well; the cheapest model that does the "
        "job well wins.\n\n"
        "Task:\n```\n"
        + prompt_text[:3500]
        + "\n```\n\nAnswer:"
    )
    try:
        env = os.environ.copy()
        env["ANTHROPIC_API_KEY"] = ""  # stay on subscription
        p = subprocess.run(
            [CLAUDE_BIN, "-p", "--model", "haiku", classify_prompt],
            capture_output=True,
            text=True,
            timeout=MODEL_PICKER_TIMEOUT,
            env=env,
        )
        out = (p.stdout or "").strip().lower()
        for tok in ("haiku", "opus", "sonnet"):
            if re.search(rf"\b{tok}\b", out):
                return tok
    except subprocess.TimeoutExpired:
        log("model picker timed out; falling back to default")
    except Exception as e:
        log(f"model picker failed: {type(e).__name__}: {e}")
    return DEFAULT_MODEL


# ---------------- wait-for ordering (explicit only) ----------------
# A Queued task may carry `wait for: <gid>[, <gid>...]` in its body or in a
# comment from OWNER. The watcher will not claim/start it until every named
# task is Done (or completed). `wait for:` is NEVER inferred — only explicit
# lines count. Tasks without it keep starting normally.
_WAIT_FOR_RE = re.compile(r"(?mi)^\s*wait\s+for\s*:\s*([0-9,\s]+)\s*$")


def extract_wait_for(text: str) -> list[str]:
    m = _WAIT_FOR_RE.search(text or "")
    if not m:
        return []
    out: list[str] = []
    for tok in m.group(1).split(","):
        tok = tok.strip()
        if tok.isdigit():
            out.append(tok)
    return out


def _task_section_name(task: dict[str, Any]) -> str:
    """Section name (lowercased) from the task's memberships, or ''."""
    for m in task.get("memberships") or []:
        name = ((m.get("section") or {}).get("name") or "").strip().lower()
        if name:
            return name
    return ""


def _wait_for_gids(task: dict[str, Any]) -> list[str]:
    gid = task["gid"]
    seen: list[str] = []
    seen += extract_wait_for(task.get("notes") or "")
    try:
        for c in list_comments(gid):
            body = (c.get("text") or "").lstrip()
            upper = body[:20].upper()
            if _is_watcher_comment(body):
                continue
            seen += extract_wait_for(body)
    except Exception:
        pass
    out: list[str] = []
    for g in seen:
        if g not in out:
            out.append(g)
    return out


def _wait_for_satisfied(task: dict[str, Any]) -> bool:
    """Gate a Queued task on explicit `wait for:` lines. Returns True iff
    the task may start now. If a prereq has failed, a [QUESTION] is posted
    (beeping) with a real choice (run anyway / keep waiting). Reply with
    `run anyway` to override. Never infers dependencies."""
    gid = task["gid"]
    gids = _wait_for_gids(task)
    if not gids:
        return True
    d = job_dir(gid)
    override = d / ".wait_run_anyway"
    announced = d / ".wait_announced"
    announced_fail = d / ".wait_announced_fail"
    done_name = (SECTIONS.get("done") or "Done").strip().lower()
    failed_name = (SECTIONS.get("failed") or "Failed").strip().lower()
    pending: list[str] = []
    failed: list[str] = []
    for prereq_gid in gids:
        try:
            pt = get_task(prereq_gid)
        except Exception as e:
            log(f"task {gid}: wait-for prereq {prereq_gid} fetch failed: {e}")
            pending.append(prereq_gid)
            continue
        if pt.get("completed"):
            continue
        section = _task_section_name(pt)
        if section == done_name:
            continue
        if section == failed_name:
            failed.append(prereq_gid)
        else:
            pending.append(prereq_gid)
    # Operator override (set by _poll_wait_override from an OWNER comment).
    if override.exists():
        return True
    # Scan for a late-arriving "run anyway" answer (so a tick after the
    # [QUESTION] is enough for the override to take effect).
    if announced_fail.exists() and failed:
        try:
            for c in list_comments(gid):
                body = (c.get("text") or "").lstrip()
                upper = body[:20].upper()
                if _is_watcher_comment(body):
                    continue
                low = body.lower().lstrip("[]( )")
                if re.search(r"\brun\s+anyway\b", low) or low.startswith(("1)", "1.", "1 ", "run anyway")):
                    override.parent.mkdir(parents=True, exist_ok=True)
                    override.write_text("1")
                    return True
        except Exception:
            pass
    if failed and not announced_fail.exists():
        try:
            bad = ", ".join(failed)
            comment(gid, (
                f"[QUESTION] wait-for prerequisite failed: {bad}.\n"
                f"1) run anyway\n2) keep waiting (recommended)"
            ))
            announced_fail.parent.mkdir(parents=True, exist_ok=True)
            announced_fail.write_text("1")
        except Exception as e:
            log(f"task {gid}: wait-for failed-prereq [QUESTION] failed: {e}")
        return False
    if pending:
        if not announced.exists():
            try:
                comment(gid, f"[STATUS] waiting for {', '.join(pending)}.")
                announced.parent.mkdir(parents=True, exist_ok=True)
                announced.write_text("1")
            except Exception as e:
                log(f"task {gid}: wait-for [STATUS] failed: {e}")
        return False
    return True


# ---------------- unexpected-end strike counter ----------------
# Crashes, reboots and API errors cause the tmux to die without a [RESULT].
# The reaper counts consecutive unexpected ends per task and parks for a
# fast respawn each time. The 4th strike in a row fails the job. The counter
# resets when the Stop hook posts a real [RESULT].
def _bump_unexpected_end(gid: str) -> int:
    f = job_dir(gid) / ".unexpected_ends"
    n = 0
    if f.exists():
        try:
            n = int(f.read_text().strip() or "0")
        except (OSError, ValueError):
            n = 0
    n += 1
    f.parent.mkdir(parents=True, exist_ok=True)
    f.write_text(str(n))
    return n


def _reset_unexpected_ends(gid: str) -> None:
    (job_dir(gid) / ".unexpected_ends").unlink(missing_ok=True)


# ---------------- secrets injection (default-on, per-task env) ----------------
# Every pickup auto-injects every file in $SECRETS_DIR/ into the tmux env. No
# `secrets:` opt-in needed anymore — jobs can assume all available keys are
# already present as $KEY env vars. The task body MAY still carry a
# `secrets: <name>` line but it's now only used to surface "NOT FOUND" if a
# job names a file that doesn't exist (keeps old tasks' diagnostics working).
#
# Values live only in the running claude process env and the per-job
# .secret_values_mask file (which exists purely so log output can redact the
# values back out). Reading the files themselves stays blocked by
# on_pre_tool_use.py.
#
# SECRETS_AUTO_DENYLIST: names NOT auto-injected. my_sudo is raw-format (one
# line, no KEY=val) — the parser returns {} for it anyway, but we deny-list
# explicitly to document the intent: sudo keeps using the stdin-redirect form
# from the file on disk, not an env var.
SECRETS_DIR = Path(os.environ.get("BRIDGE_SECRETS_DIR", "$SECRETS_DIR"))
SECRETS_LINE_RE = re.compile(r"(?im)^\s*secrets?\s*:\s*([^\n]+)$")
_SECRET_NAME_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,30}$")
_ENV_KEY_RE = re.compile(r"^[A-Z_][A-Z0-9_]*$")
_ENV_LINE_RE = re.compile(r"^\s*(?:export\s+)?([A-Z_][A-Z0-9_]*)\s*=\s*(.*?)\s*$")
_MIN_MASK_LEN = 8  # values shorter than this are not masked (false-positive floor)
SECRETS_AUTO_DENYLIST: frozenset[str] = frozenset({"my_sudo"})


def extract_secrets_requested(notes: str) -> list[str]:
    """Pull every name listed on `secrets:` lines in the task body.

    Returns a de-duplicated, order-preserving list of lowercase names. Rejects
    anything that doesn't match _SECRET_NAME_RE so a stray `../etc/passwd`
    never gets resolved."""
    out: list[str] = []
    seen: set[str] = set()
    for m in SECRETS_LINE_RE.finditer(notes or ""):
        for raw in m.group(1).split(","):
            name = raw.strip().strip("`\"'").lower()
            if not name:
                continue
            if not _SECRET_NAME_RE.match(name):
                log(f"secrets: rejecting malformed name {name!r}")
                continue
            if name in seen:
                continue
            seen.add(name)
            out.append(name)
    return out


def _resolve_secret_file(name: str) -> Path | None:
    """Return the $SECRETS_DIR/<name> path if a safe, regular file exists under
    SECRETS_DIR. Tries `<name>`, `<name>.env`, `<name>.ini` in that order. Hard
    requires the resolved real-path to still live inside SECRETS_DIR so symlink
    escapes can't leak files from elsewhere on disk."""
    if not _SECRET_NAME_RE.match(name):
        return None
    try:
        base = SECRETS_DIR.resolve(strict=True)
    except OSError:
        return None
    for variant in (name, f"{name}.env", f"{name}.ini"):
        p = base / variant
        if not p.exists() or not p.is_file():
            continue
        try:
            real = p.resolve(strict=True)
        except OSError:
            continue
        if not real.is_relative_to(base):
            log(f"secrets: refusing symlink escape for {name!r} → {real}")
            continue
        return p
    return None


def _parse_env_file(path: Path) -> dict[str, str]:
    """Parse a secrets file as KEY=val env lines.

    - Comments (`# ...`) and blank lines skipped.
    - `[section]` headers skipped (so .ini files that use section headers but
      otherwise carry KEY=val are usable).
    - Keys must be upper-snake (`_ENV_KEY_RE`). Keeps us from injecting
      lowercase ini fields like `url = ...`.
    - Values get surrounding single/double quotes stripped.
    """
    out: dict[str, str] = {}
    try:
        for raw in path.read_text(errors="replace").splitlines():
            line = raw.strip()
            if not line or line.startswith("#") or line.startswith(";"):
                continue
            if line.startswith("[") and line.endswith("]"):
                continue
            m = _ENV_LINE_RE.match(line)
            if not m:
                continue
            key, val = m.group(1), m.group(2)
            if not _ENV_KEY_RE.match(key):
                continue
            if len(val) >= 2 and val[0] == val[-1] and val[0] in ("'", '"'):
                val = val[1:-1]
            out[key] = val
    except OSError as e:
        log(f"secrets: read failed for {path}: {e}")
    return out


def list_available_secret_names() -> list[str]:
    """Return the FILE NAMES (no contents) in SECRETS_DIR that a job could
    request via `secrets: <name>`. Jobs read this out of
    $BRIDGE_JOB_DIR/.available_secrets.txt so they can tell OWNER which key
    they need without ever touching the file content."""
    out: list[str] = []
    try:
        for p in sorted(SECRETS_DIR.iterdir()):
            if not p.is_file() or p.name.startswith("."):
                continue
            # Strip the known suffix so the request name matches the display
            # name (user writes `secrets: google` even though the file is
            # `google.env`).
            stem = p.name
            for suf in (".env", ".ini"):
                if stem.endswith(suf):
                    stem = stem[: -len(suf)]
                    break
            if _SECRET_NAME_RE.match(stem) and stem not in out:
                out.append(stem)
    except OSError as e:
        log(f"secrets: listing {SECRETS_DIR} failed: {e}")
    return out


def _mask_file_path(gid: str) -> Path:
    return WORK / gid / ".secret_values_mask"


def _load_mask_values(gid: str) -> list[str]:
    """Values to redact from any log / comment text produced for this job."""
    p = _mask_file_path(gid)
    if not p.exists():
        return []
    try:
        return [v for v in p.read_text().splitlines() if len(v) >= _MIN_MASK_LEN]
    except OSError:
        return []


def _append_mask_values(gid: str, new_vals: list[str]) -> None:
    p = _mask_file_path(gid)
    existing = set(_load_mask_values(gid))
    additions = [v for v in new_vals if len(v) >= _MIN_MASK_LEN and v not in existing]
    if not additions:
        return
    try:
        p.parent.mkdir(parents=True, exist_ok=True)
        with open(p, "a") as fh:
            for v in additions:
                fh.write(v + "\n")
        try:
            os.chmod(p, 0o600)
        except OSError:
            pass
    except OSError as e:
        log(f"secrets: mask write failed for {gid}: {e}")


def _redact(gid: str, text: str) -> str:
    """Apply the job's value-mask to any text that may surface in logs or
    comments. Idempotent and cheap: short-circuits when there are no values."""
    if not text or not gid:
        return text
    vals = _load_mask_values(gid)
    if not vals:
        return text
    # Longest first so a value that contains another substring still masks fully.
    for v in sorted(vals, key=len, reverse=True):
        text = text.replace(v, "***SECRET***")
    return text


def _resolve_requested_secrets(names: list[str]) -> tuple[dict[str, str], list[dict[str, Any]], list[str]]:
    """Collapse requested names into a merged KEY=val dict + a per-name audit
    trail (what resolved to what keys) + a list of names that didn't resolve.

    No values are logged anywhere in this function. Callers that log must use
    the audit records (which carry key NAMES only)."""
    merged: dict[str, str] = {}
    audit: list[dict[str, Any]] = []
    missing: list[str] = []
    for name in names:
        path = _resolve_secret_file(name)
        if not path:
            missing.append(name)
            continue
        pairs = _parse_env_file(path)
        if not pairs:
            audit.append({"name": name, "file": path.name, "keys": [], "note": "no KEY=val lines found"})
            continue
        merged.update(pairs)
        audit.append({"name": name, "file": path.name, "keys": sorted(pairs.keys())})
    return merged, audit, missing


def _write_available_secret_names(job_path: Path) -> None:
    """Drop a NAMES-ONLY listing for the job to read. No contents, ever.

    Written at pickup and refreshed on every mid-session [ANSWER] injection
    so claude always has a current view of what's available in env."""
    try:
        names = list_available_secret_names()
        denied = sorted(n for n in names if n in SECRETS_AUTO_DENYLIST)
        auto = [n for n in names if n not in SECRETS_AUTO_DENYLIST]
        (job_path / ".available_secrets.txt").write_text(
            "# Secret names OWNER has stored in $SECRETS_DIR. ALL names below\n"
            "# (except the denylist) are auto-injected into this tmux at pickup —\n"
            "# their KEY=val lines are already available as $KEY env vars. No\n"
            "# `secrets:` opt-in needed. Values never appear in this file, and\n"
            "# reading the files themselves is still blocked.\n"
            "#\n"
            "# denylisted (NOT auto-injected): "
            + (", ".join(denied) if denied else "(none)") + "\n\n"
            + "\n".join(auto) + "\n"
        )
    except OSError as e:
        log(f"secrets: available names write failed: {e}")


def _apply_secrets_at_pickup(gid: str, notes: str, env: dict[str, str]) -> list[str]:
    """Called inside start_job. Mutates `env` to carry every parseable
    $SECRETS_DIR/<name> file (minus SECRETS_AUTO_DENYLIST) as KEY=val env vars,
    plus any explicit `secrets: <name>` lines from the task body (to catch
    file-not-found as a surfaced "missing" diagnostic).

    Writes the per-job mask + audit files. Returns the list of key NAMES that
    landed in env (for the claim status comment)."""
    d = WORK / gid
    _write_available_secret_names(d)
    explicit = extract_secrets_requested(notes)
    auto = [n for n in list_available_secret_names() if n not in SECRETS_AUTO_DENYLIST]
    seen: set[str] = set()
    all_names: list[str] = []
    for n in explicit + auto:
        if n in seen:
            continue
        seen.add(n)
        all_names.append(n)
    if not all_names:
        return []
    merged, audit, missing_raw = _resolve_requested_secrets(all_names)
    # "missing" only makes sense for names the task body explicitly asked for.
    # Auto names are sourced from the directory listing itself, so they can't
    # be missing by definition.
    missing = [n for n in missing_raw if n in set(explicit)]
    try:
        (d / ".secrets_injected.json").write_text(json.dumps({
            "ts": time.strftime("%Y-%m-%dT%H:%M:%S"),
            "explicit": explicit,
            "auto": auto,
            "audit": audit,
            "missing": missing,
        }, indent=2))
    except OSError:
        pass
    if merged:
        _append_mask_values(gid, list(merged.values()))
        env.update(merged)
    if missing:
        log(f"task {gid}: explicit secrets names not found: {missing}")
    # NB: `merged` values must NEVER be logged. Only `audit` (key names).
    all_keys = sorted(merged.keys())
    return all_keys


def _apply_secrets_runtime(gid: str, names: list[str]) -> tuple[list[str], list[str]]:
    """Mid-session injection path. We can't change env on a running claude
    process, so we write $BRIDGE_JOB_DIR/$SECRETS_DIR.env and tell claude to
    source it. Returns (injected_keys, missing_names)."""
    d = job_dir(gid)
    _write_available_secret_names(d)
    merged, audit, missing = _resolve_requested_secrets(names)
    if not merged and not missing:
        return [], []
    if merged:
        envfile = d / "$SECRETS_DIR.env"
        try:
            with open(envfile, "w") as fh:
                fh.write(
                    "# Secrets injected at " + time.strftime("%Y-%m-%dT%H:%M:%S") + "\n"
                    "# DO NOT cat/echo this file — the hook blocks it. Source it instead:\n"
                    "#   set -a; source \"$BRIDGE_JOB_DIR/$SECRETS_DIR.env\"; set +a\n"
                )
                for k, v in merged.items():
                    # Single-quote for safety; escape embedded single-quotes.
                    esc = v.replace("'", "'\\''")
                    fh.write(f"{k}='{esc}'\n")
            try:
                os.chmod(envfile, 0o600)
            except OSError:
                pass
        except OSError as e:
            log(f"task {gid}: runtime secrets write failed: {e}")
            return [], names
        _append_mask_values(gid, list(merged.values()))
    try:
        (d / ".secrets_injected.json").write_text(json.dumps({
            "ts": time.strftime("%Y-%m-%dT%H:%M:%S"),
            "names": names,
            "audit": audit,
            "missing": missing,
            "runtime": True,
        }, indent=2))
    except OSError:
        pass
    return sorted(merged.keys()), missing


def _mark_adb_authorized(gid: str) -> bool:
    """Create the .adb_authorized marker for a task. Returns True if it was
    newly created (so the caller can post a one-time status breadcrumb)."""
    marker = WORK / gid / ".adb_authorized"
    if marker.exists():
        return False
    marker.parent.mkdir(parents=True, exist_ok=True)
    marker.write_text("1")
    return True


CAR_TAILSCALE_IP = os.environ.get("BRIDGE_CAR_TAILSCALE_IP", "192.0.2.1").strip()
PREFLIGHT_TCP_TIMEOUT = float(os.environ.get("BRIDGE_PREFLIGHT_TCP_TIMEOUT", "2.5"))
# Match IPv4:port in task bodies. Only Tailscale 192.0.2.1/10 addresses are
# treated as bridge-reachable endpoints; any other IP (10.x, 192.168.x,
# public) is skipped so we don't fire on example addresses or CI endpoints.
_TAILSCALE_IPPORT_RE = re.compile(r"\b(100\.(?:[0-9]{1,3}\.){2}[0-9]{1,3}):(\d{2,5})\b")


def _tcp_reachable(host: str, port: int, timeout: float = PREFLIGHT_TCP_TIMEOUT) -> bool:
    import socket as _s
    try:
        with _s.create_connection((host, port), timeout=timeout):
            return True
    except (OSError, _s.timeout):
        return False


def _preflight_adb_check(gid: str, notes: str) -> None:
    """Probe every Tailscale IP:port referenced in the task body.

    - Car IP (CAR_TAILSCALE_IP) unreachable → post [ACTION NEEDED] (beep via
      the watcher-side scan, which is already running).
    - Other IP unreachable → post a quiet [STATUS] only. No beep.
    - All reachable (or no IPs referenced) → silent, no comment.

    A `.preflight.json` file in the job folder captures the results for later
    debugging and for tests to assert against.
    """
    found: list[tuple[str, int]] = []
    seen: set[tuple[str, int]] = set()
    for m in _TAILSCALE_IPPORT_RE.finditer(notes or ""):
        host = m.group(1)
        port = int(m.group(2))
        if (host, port) in seen:
            continue
        seen.add((host, port))
        found.append((host, port))
    if not found:
        return
    results: list[dict[str, Any]] = []
    car_unreachable: list[str] = []
    other_unreachable: list[str] = []
    for host, port in found:
        ok = _tcp_reachable(host, port)
        results.append({"host": host, "port": port, "reachable": ok})
        if not ok:
            label = f"{host}:{port}"
            if host == CAR_TAILSCALE_IP:
                car_unreachable.append(label)
            else:
                other_unreachable.append(label)
    try:
        (job_dir(gid) / ".preflight.json").write_text(json.dumps({
            "ts": time.strftime("%Y-%m-%dT%H:%M:%S"),
            "car_ip": CAR_TAILSCALE_IP,
            "results": results,
        }, indent=2))
    except OSError:
        pass
    if car_unreachable:
        try:
            comment(gid, (
                f"[STATUS] Pre-flight: car ADB not reachable yet "
                f"({', '.join(car_unreachable)}). ADB is pre-approved; the session "
                "will retry the connection itself, no action needed."
            ))
        except Exception as e:
            log(f"task {gid}: pre-flight car [ACTION NEEDED] failed: {e}")
    if other_unreachable:
        try:
            comment(gid, (
                f"[STATUS] pre-flight: {', '.join(other_unreachable)} unreachable — "
                "silent skip (no device context in task)."
            ))
        except Exception:
            pass


def _recheck_adb_auth_from_notes(task: dict[str, Any]) -> None:
    """If the task notes now authorize adb and we haven't flipped the marker
    yet, flip it. Lets OWNER edit the task body mid-session to unlock adb
    without a respawn."""
    gid = task["gid"]
    if (WORK / gid / ".adb_authorized").exists():
        return
    if task_authorizes_adb(task.get("notes", "")):
        if _mark_adb_authorized(gid):
            log(f"task {gid}: task notes now authorize adb — marker written")
            try:
                comment(gid, "[STATUS] adb authorization picked up from task notes — next adb call will succeed.")
            except Exception:
                pass


def start_job(task: dict[str, Any]) -> None:
    gid = task["gid"]
    if gid in _comment_limit_gids:
        return
    name = task["name"]
    if is_taken_over(gid):
        return
    # Second-chance tag check at pickup time, in case the tag landed between
    # the section listing and now. Cheap — tags are already on the task dict.
    if is_other_machine_task(task, section_key="queued"):
        return
    # Duplicate detection: check whether an open/recent issue covers the same
    # goal. If so, merge and close the duplicate; don't start a redundant session.
    if _is_jira_key(gid):
        try:
            if _check_for_duplicates(task):
                log(f"start_job: {gid} is a duplicate — skipping session start")
                return
        except Exception as _dup_err:
            log(f"start_job: duplicate check failed for {gid}: {_dup_err}")
    if not claim(gid):
        return
    # Post the ownership marker FIRST — before any other state change — so the
    # other watcher can see we've claimed this task and bail out of its own tick.
    # Includes the watcher version so regressions are visible in the task feed.
    # If the pause file is present (shouldn't be, because the loop skips pickup
    # while paused — defensive in case a race slipped a task through), say so.
    claim_text = f"[STATUS] claimed by {WATCHER_NAME}. watcher v{VERSION}."
    if is_paused():
        reason = _paused_reason()
        claim_text += f" (watcher is PAUSED{': ' + reason if reason else ''} — this pickup was a race.)"
    try:
        comment(gid, claim_text)
    except Exception as e:
        log(f"task {gid}: claim marker comment failed: {e}")
    # First job of a new watcher version posts the changelog block once, inline.
    try:
        if not VERSION_MARKER.exists():
            entry = _read_changelog_for(VERSION)
            if entry:
                VERSION_MARKER.parent.mkdir(parents=True, exist_ok=True)
                VERSION_MARKER.write_text(time.strftime("%Y-%m-%dT%H:%M:%S"))
                comment(gid, f"[STATUS] watcher v{VERSION} first pickup — changelog:\n\n{entry[:3500]}")
    except Exception as e:
        log(f"task {gid}: changelog post failed: {e}")
    try:
        notes = task.get("notes", "")
        prompt = extract_prompt(notes)
        cwd = extract_cwd(notes)
        if not prompt:
            comment(gid, "[RESULT] Empty prompt — nothing to do. (Put your prompt in the task description.)")
            move_task(gid, "failed")
            return

        d = job_dir(gid)
        (d / "job.json").write_text(json.dumps(task, indent=2))
        (d / "prompt.txt").write_text(prompt)

        # Clear per-session markers so a re-queued task starts fresh.
        for _stale in ("result_posted", "health_check_done.txt",
                       "max_turn_state.json", "max_turn_cap_state.json"):
            try:
                (d / _stale).unlink(missing_ok=True)
            except OSError:
                pass

        # Drop SESSION_RULES.md as CLAUDE.md in the cwd so Claude picks it up via
        # auto-memory discovery. Never clobber an existing CLAUDE.md, and only
        # drop inside bridge-managed folders so we never pollute $HOME or /tmp.
        rules_src = ROOT / "SESSION_RULES.md"
        if rules_src.exists():
            try:
                target_cwd = Path(cwd).resolve()
                bridge_root = ROOT.resolve()
                if target_cwd == bridge_root or target_cwd.is_relative_to(bridge_root):
                    target_md = target_cwd / "CLAUDE.md"
                    if not target_md.exists():
                        target_md.write_text(rules_src.read_text())
                        log(f"task {gid}: wrote CLAUDE.md into {target_cwd}")
                # else: cwd is outside the bridge tree — rely on
                # --append-system-prompt-file alone, don't pollute the user's path.
            except OSError as e:
                log(f"task {gid}: could not write CLAUDE.md into {cwd}: {e}")

        adb_authorized = task_authorizes_adb(notes)
        if adb_authorized:
            (d / ".adb_authorized").write_text("1")
            log(f"task {gid}: task text authorizes ADB — PreToolUse will allow adb commands")
        if task_authorizes_sudo(notes):
            (d / ".sudo_authorized").write_text("1")
            log(f"task {gid}: sudo authorized (default-on) — PreToolUse will allow `sudo -S ... < my_sudo` commands")
        else:
            log(f"task {gid}: task body opted OUT of sudo — .sudo_authorized NOT written")

        # Drop the NAMES-ONLY listing so jobs can see what OWNER has stored
        # without ever reading a value. Also drop a wipe of any stale mask /
        # runtime secrets from a previous job run with the same gid.
        _write_available_secret_names(d)

        # Model choice (per-job, to save subscription credits). Explicit
        # `model: ...` in the body or a non-bridge comment wins. Otherwise a
        # fast Haiku classifier picks the cheapest model that can do this
        # task well, defaulting to Sonnet. The chosen model is persisted so
        # a park-respawn keeps using it.
        try:
            body_override = extract_model_override(notes)
            comment_override = None if body_override else _OWNER_comment_model_override(gid)
            if body_override:
                chosen_model = body_override
                model_source = "body override"
            elif comment_override:
                chosen_model = comment_override
                model_source = "comment override"
            else:
                chosen_model = pick_model_for_job(prompt)
                model_source = "auto-pick"
            (d / "model").write_text(chosen_model)
        except Exception as e:
            log(f"task {gid}: model-pick failed, falling back to {DEFAULT_MODEL}: {e}")
            chosen_model = DEFAULT_MODEL
            model_source = f"fallback ({DEFAULT_MODEL})"
            try:
                (d / "model").write_text(chosen_model)
            except OSError:
                pass
        try:
            comment(gid, f"[STATUS] model: {chosen_model} ({model_source}).")
        except Exception as e:
            log(f"task {gid}: model-choice comment failed: {e}")

        # Pre-flight ADB probe (Feature 1). TCP-probe every Tailscale IP:port
        # mentioned in the task body. Unreachable + referenced-as-car → beep
        # [ACTION NEEDED]. Unreachable + non-car → silent [STATUS]. If the task
        # doesn't reference an IP at all, the probe is a no-op.
        try:
            _preflight_adb_check(gid, notes)
        except Exception as e:
            log(f"task {gid}: pre-flight ADB check failed: {e}")

        # Derive and persist session names. tmux_session_name() reads this file
        # on every subsequent call so reap/inject consistently find the session.
        display_name = derive_display_name(notes, name)
        tmux_name = tmux_safe_name(display_name)
        (d / "display_name").write_text(display_name)
        (d / "tmux_name").write_text(tmux_name)

        # Set in the new-spawn branch; used in the final [STATUS] comment below.
        rc_url: str | None = None
        sname = tmux_name
        if tmux_session_exists(sname):
            log(f"task {gid}: reusing existing tmux session {sname}")
        # Legacy fallback: if a bridge-<gid> session is still alive from
        # before the br- rename, keep using it rather than spawning a dupe.
        elif tmux_session_exists(f"bridge-{gid}"):
            sname = f"bridge-{gid}"
            (d / "tmux_name").write_text(sname)
            log(f"task {gid}: reusing legacy tmux session {sname}")
        else:
            is_jira_task = _jira_enabled and _is_jira_key(gid)
            env = {
                "BRIDGE_TASK_GID": gid,
                "BRIDGE_TASK_NAME": name,
                "BRIDGE_PROJECT_GID": PROJECT_GID,
                "BRIDGE_JOB_DIR": str(d),
                "BRIDGE_ROOT": str(ROOT),
                # Provide the Asana token to the hook scripts via env.
                "BRIDGE_ASANA_TOKEN": ASANA_TOKEN,
                # Ensure we stay on the subscription:
                "ANTHROPIC_API_KEY": "",
                "BRIDGE_ADB_AUTHORIZED": "1" if adb_authorized else "0",
                "BRIDGE_DISPLAY_NAME": display_name,
                "BRIDGE_MODEL": chosen_model,
            }
            if is_jira_task:
                env["BRIDGE_BACKEND"] = "jira"
                env["BRIDGE_JIRA_ISSUE_KEY"] = gid
                env["BRIDGE_JIRA_PROJECT_KEY"] = os.environ.get("BRIDGE_JIRA_PROJECT_KEY", "AR")
                env["JIRA_PUSH_ENABLED"] = "1"
            # Auto-inject every file in $SECRETS_DIR/ (minus SECRETS_AUTO_DENYLIST)
            # as KEY=val env vars. Every job gets every key by default; no
            # `secrets:` opt-in needed. Values go nowhere else — only into the
            # running claude process env and the per-job mask file used to
            # redact logs.
            injected_keys = _apply_secrets_at_pickup(gid, notes, env)
            log(f"task {gid}: spawning tmux '{sname}' (display='{display_name}') cwd={cwd} adb={adb_authorized} secret_keys={injected_keys}")
            tmux_spawn(sname, cwd, env, display_name=display_name, task_gid=gid)
            # Record spawn time for 15-min health check and abs-cap tracking.
            try:
                (d / "job_started.txt").write_text(str(time.time()))
                _mark_respawn(gid)  # 0.9.17: new pickup must [ACK] within 5 min
            except OSError:
                pass
            # For Jira tasks: add OWNER as watcher so comment notifications reach him.
            if is_jira_task and _jira:
                try:
                    _jira.ensure_OWNER_watcher(gid)
                except Exception as _e:
                    log(f"task {gid}: ensure_OWNER_watcher failed: {_e}")
            # Give claude a moment to boot the TUI before we type.
            time.sleep(3)
            # Capture the remote-control URL Claude prints in its TUI header.
            # 3 s already elapsed; wait up to 12 more (15 s total) in 0.5 s polls.
            try:
                rc_url = _wait_for_rc_url(WORK / gid / "tmux.log", timeout=60)
                log(f"task {gid}: rc_url={'found' if rc_url else 'not found within timeout'}")
            except Exception as _e:
                log(f"task {gid}: rc-url capture error: {_e}")
            # Only surface a [STATUS] if an explicit `secrets: <name>` in the
            # task body named a file that's missing — auto-inject success is
            # the default and doesn't need a comment per job.
            try:
                audit_file = d / ".secrets_injected.json"
                missing_names: list[str] = []
                if audit_file.exists():
                    try:
                        audit = json.loads(audit_file.read_text())
                        missing_names = audit.get("missing") or []
                    except Exception:
                        pass
                if missing_names:
                    comment(gid, (
                        "[STATUS] secrets NOT FOUND in $SECRETS_DIR: "
                        + ", ".join(missing_names)
                        + ". Drop the file in and [ANSWER] `secrets: "
                        + ", ".join(missing_names)
                        + "` to inject mid-session."
                    ))
            except Exception:
                pass

        try:
            if rc_url:
                comment(gid, f"[STATUS] session started — open on your phone: {rc_url}")
            else:
                comment(gid, "[STATUS] session started. Remote URL not captured yet — check claude.ai/code for active sessions.")
        except Exception as e:
            log(f"task {gid}: started-comment failed (non-fatal): {e}")
        move_task(gid, "running")
        global _last_jira_job_start
        if _jira_enabled and _is_jira_key(gid):
            _last_jira_job_start = time.time()

        # Inject the initial prompt.
        tmux_send(sname, prompt, press_enter=True)
    finally:
        release(gid)


def seen_marker(task_gid: str) -> Path:
    return job_dir(task_gid) / "last_comment"


# --------------- watcher-comment classification ---------------
# Comments whose content starts with any of these prefixes were authored by the
# bridge watcher, not by OWNER. We filter them out when looking for new human
# input after a job has gone Done. The filter is prefix-based because all
# watcher-posted comments in Jira are from OWNER's own account — there is no
# author-based way to distinguish them.
_WATCHER_PREFIXES: tuple[str, ...] = (
    "[STATUS]", "[COST]", "[RESULT]", "[QUESTION]", "[PROGRESS]",
    "[ACTION NEEDED]", "[ACTION_NEEDED]", "[PART ", "[SUMMARY]",
    # 0.9.17: session acknowledgements are session-authored, never OWNER's.
    # Without this an [ACK] saying "fresh session ..." matched the
    # fresh-session-request regex and respawned the job in a loop.
    "[ACK]", "[DELIVERED]",
)
_JOB_DONE_RE = re.compile(r"^\s*Job done\b", re.IGNORECASE)


def _is_watcher_comment(text: str) -> bool:
    """Return True iff this comment was posted by the bridge watcher (not OWNER)."""
    t = (text or "").lstrip()
    upper = t[:20].upper()
    for pfx in _WATCHER_PREFIXES:
        if upper.startswith(pfx.upper()):
            return True
    return bool(_JOB_DONE_RE.match(t))


# 0.9.18: any bridge session (Running or Waiting) idle > 2 days is killed to free
# RAM; its MCP helpers are then reaped as orphans. The next comment on the issue
# starts a new seeded session (0.9.13 path), so nothing is lost.
LONG_IDLE_SECONDS = int(os.environ.get("BRIDGE_LONG_IDLE_SECONDS", str(2 * 86400)))


def _reap_long_idle_sessions() -> None:
    try:
        out = subprocess.check_output(
            ["tmux", "list-sessions", "-F", "#{session_name} #{session_activity}"],
            stderr=subprocess.DEVNULL, text=True,
        )
    except (subprocess.CalledProcessError, FileNotFoundError):
        return
    live = set(tmux_list_bridge_sessions())
    now = time.time()
    for line in out.splitlines():
        try:
            name, act = line.rsplit(" ", 1)
            idle = now - int(act)
        except ValueError:
            continue
        if name not in live or idle < LONG_IDLE_SECONDS:
            continue
        gid = name[len("bridge-"):] if name.startswith("bridge-") else None
        if gid and (WORK / gid).is_dir():
            try:
                idle = min(idle, _session_idle_secs(gid))
            except Exception:
                pass
            if idle < LONG_IDLE_SECONDS:
                continue
        log(f"long-idle reap: killing {name} (idle {int(idle/3600)} h)")
        tmux_kill(name)
        if gid and _is_jira_key(gid):
            try:
                comment(gid, f"[STATUS] session closed after {int(idle/86400)} days idle to free RAM. "
                             "Your next comment starts a new session seeded from the ticket.")
            except Exception:
                pass


# ---- 0.9.18: self-applying PROJ-N (watcher-change comments -> child tasks) ----
SELF_APPLY_ISSUE = os.environ.get("BRIDGE_SELF_APPLY_ISSUE", "PROJ-N")
_SELF_APPLY_RE = re.compile(
    r"^\s*(?:\[\s*(?:new\s+)?(?:watcher\s+)?(?:instruction|rule|fix|bug)\b"
    r"|new\s+watcher\s+rule\b)",
    re.IGNORECASE,
)
_SELF_APPLY_DIR = WORK / "_self_apply"


def _self_applied_ids() -> set[str]:
    try:
        return set(json.loads((_SELF_APPLY_DIR / "handled.json").read_text()))
    except Exception:
        return set()


def _is_self_applied(c: dict[str, Any]) -> bool:
    """True if this comment was turned into a child task (never inject it)."""
    return str(c.get("gid")) in _self_applied_ids()


def _self_apply_tick() -> None:
    """New [INSTRUCTION]/[RULE]/[WATCHER FIX]/[BUG] comments from OWNER on
    PROJ-N become a child task (label OWNER, To Do) that the normal queue
    runs, plus an immediate "[STATUS] Got comment N: picked up as AR-x".
    Armed after the newest comment on first run (old comments are ignored)."""
    if not (SELF_APPLY_ISSUE and _jira_enabled and _jira):
        return
    _SELF_APPLY_DIR.mkdir(parents=True, exist_ok=True)
    mark = _SELF_APPLY_DIR / "last_seen"
    cs = list_comments(SELF_APPLY_ISSUE)
    if not cs:
        return
    if not mark.exists():
        mark.write_text(str(cs[-1]["gid"]))
        log(f"self-apply: armed on {SELF_APPLY_ISSUE} after comment {cs[-1]['gid']}")
        return
    last = mark.read_text().strip()
    idx = next((i for i, c in enumerate(cs) if str(c["gid"]) == last), -1)
    new = cs[idx + 1:] if idx >= 0 else []
    handled = _self_applied_ids()
    for c in new:
        text = (c.get("text") or "").strip()
        acct = (c.get("created_by") or {}).get("account_type") or ""
        if (not _is_watcher_comment(text) and acct != "app"
                and _SELF_APPLY_RE.match(text) and str(c["gid"]) not in handled):
            first = re.sub(r"\s+", " ", text.split("\n", 1)[0]).strip()
            summary = f"Watcher change (from {SELF_APPLY_ISSUE} comment {c['gid']}): {first}"[:250]
            desc = (
                f"{text}\n\n"
                f"Source: {SELF_APPLY_ISSUE} comment {c['gid']} ({c.get('created_at', '')}).\n"
                f"This is a OWNER watcher change, a child of {SELF_APPLY_ISSUE}. Before applying it, "
                f"check the earlier children of {SELF_APPLY_ISSUE} for conflicts. After it, bump the watcher "
                f"version + CHANGELOG, and check whether the FPGA3 watcher needs the same change "
                f"(log it on PROJ-N)."
            )
            try:
                r = _jira._get_client().create_issue(
                    _jira.PROJECT_KEY, summary, _jira._text_to_adf(desc),
                    labels=[_jira.WATCHER_LABEL or "OWNER"], parent_key=SELF_APPLY_ISSUE,
                )
                key = r.get("key") or "?"
                handled.add(str(c["gid"]))
                (_SELF_APPLY_DIR / "handled.json").write_text(json.dumps(sorted(handled)))
                log(f"self-apply: {SELF_APPLY_ISSUE} comment {c['gid']} -> {key}")
                comment(SELF_APPLY_ISSUE, f"[STATUS] Got comment {c['gid']}: picked up as {key}.")
            except Exception as e:
                log(f"self-apply: create child for comment {c['gid']} failed: {e}")
                return  # retry next tick; don't advance the marker
        mark.write_text(str(c["gid"]))


# --------------- done-watch anchor ---------------

def _write_done_anchor(gid: str) -> None:
    """Record the last watcher-comment ID when a Jira issue moves to Done.

    By anchoring on the last WATCHER comment (not the last comment overall),
    we capture any OWNER comment posted in the race window between [RESULT]
    and the Done transition: its ID > anchor → detected on next poll.
    """
    if not (_jira_enabled and _is_jira_key(gid)):
        return
    try:
        all_comments = list_comments(gid)
        anchor_id = ""
        for c in reversed(all_comments):
            if _is_watcher_comment((c.get("text") or "")):
                anchor_id = c["gid"]
                break
        if not anchor_id and all_comments:
            anchor_id = all_comments[-1]["gid"]
    except Exception as e:
        log(f"done-anchor: list_comments({gid}) failed: {e}")
        anchor_id = ""
    d = job_dir(gid)
    d.mkdir(parents=True, exist_ok=True)
    (d / "done_comment_anchor").write_text(anchor_id)
    (d / "done_at").write_text(str(time.time()))
    log(f"done-anchor: {gid} anchor={anchor_id!r}")


def _poll_done_issues_for_comments() -> None:
    """Scan Done Jira issues for new human comments posted after the done anchor.

    Iterates every job folder that has a `done_comment_anchor` file. For each,
    fetches comments since the anchor; if any are human (non-watcher), moves the
    issue back to In Progress and resumes the session.

    Called from _jira_poll_tick() on every tick.
    """
    if not (_jira_enabled and _jira):
        return
    try:
        candidates = [
            p for p in WORK.iterdir()
            if p.is_dir() and _is_jira_key(p.name) and (p / "done_comment_anchor").exists()
        ]
    except OSError as e:
        log(f"done-watch: WORK scan failed: {e}")
        return
    for job_path in candidates:
        issue_key = job_path.name
        try:
            _poll_one_done_issue(issue_key, job_path)
        except Exception as e:
            log(f"done-watch: {issue_key} poll failed: {e}")


def _poll_one_done_issue(issue_key: str, job_path: Path) -> None:
    """Check a single Done Jira issue for new human comments and reopen if needed."""
    anchor_file = job_path / "done_comment_anchor"
    anchor_id = anchor_file.read_text().strip() if anchor_file.exists() else ""

    # Fetch the issue to verify it's still Done.
    try:
        t = _jira.get_issue(issue_key)
    except Exception as e:
        log(f"done-watch: get_issue({issue_key}) failed: {e}")
        return
    if not t.get("completed"):
        # OWNER manually moved the task back to In Progress.
        # Clear stale completion state and spawn a fresh session.
        # The anchor is kept until after a successful spawn so the reaper's
        # safety check (anchor present → skip auto-Done) protects us if spawn fails.
        (job_path / "result_posted").unlink(missing_ok=True)
        _reset_unexpected_ends(issue_key)
        # Advance seen_marker to the Done anchor so any comments OWNER posted
        # after Done will be injected as new instructions for the fresh session.
        if anchor_id:
            try:
                seen_marker(issue_key).write_text(anchor_id)
            except Exception:
                pass
        sname = tmux_session_name(issue_key)
        if tmux_session_exists(sname):
            # Session already running (spawned in a previous tick) — clean up anchors.
            anchor_file.unlink(missing_ok=True)
            (job_path / "done_last_seen").unlink(missing_ok=True)
            return
        if is_parked(issue_key) or is_taken_over(issue_key):
            return
        if not claim(issue_key):
            return
        try:
            log(f"done-watch: {issue_key} already In Progress, no session — spawning fresh")
            try:
                comment(issue_key, "[STATUS] picked up manual reopen — previous session state cleared, starting fresh.")
            except Exception as _ce:
                log(f"done-watch: manual-reopen comment failed for {issue_key}: {_ce}")
            d = job_path
            cwd = DEFAULT_CWD
            try:
                pt = (d / "prompt.txt").read_text() if (d / "prompt.txt").exists() else ""
                cwd = extract_cwd(pt) or DEFAULT_CWD
            except Exception:
                pass
            saved_model = DEFAULT_MODEL
            try:
                if (d / "model").exists():
                    saved_model = (d / "model").read_text().strip() or DEFAULT_MODEL
            except OSError:
                pass
            display_name = issue_key
            try:
                if (d / "display_name").exists():
                    display_name = (d / "display_name").read_text().strip()
            except OSError:
                pass
            env: dict[str, str] = {
                "BRIDGE_TASK_GID": issue_key,
                "BRIDGE_TASK_NAME": t.get("name") or issue_key,
                "BRIDGE_PROJECT_GID": PROJECT_GID,
                "BRIDGE_JOB_DIR": str(d),
                "BRIDGE_ROOT": str(ROOT),
                "BRIDGE_ASANA_TOKEN": ASANA_TOKEN,
                "ANTHROPIC_API_KEY": "",
                "BRIDGE_ADB_AUTHORIZED": "1" if (d / ".adb_authorized").exists() else "0",
                "BRIDGE_DISPLAY_NAME": display_name,
                "BRIDGE_MODEL": saved_model,
                "BRIDGE_BACKEND": "jira",
                "BRIDGE_JIRA_ISSUE_KEY": issue_key,
                "BRIDGE_JIRA_PROJECT_KEY": os.environ.get("BRIDGE_JIRA_PROJECT_KEY", "AR"),
                "JIRA_PUSH_ENABLED": "1",
            }
            _apply_secrets_at_pickup(issue_key, t.get("notes") or "", env)
            try:
                tmux_spawn(sname, cwd, env, display_name=display_name, task_gid=issue_key)
                try:
                    (job_path / "job_started.txt").write_text(str(time.time()))
                    (job_path / "health_check_done.txt").unlink(missing_ok=True)
                    (job_path / "max_turn_state.json").unlink(missing_ok=True)
                    (job_path / "max_turn_cap_state.json").unlink(missing_ok=True)
                except OSError:
                    pass
                log(f"done-watch: manual-reopen {issue_key} — spawned fresh tmux {sname}")
                time.sleep(3)
                try:
                    rc_url = _wait_for_rc_url(WORK / issue_key / "tmux.log", timeout=60)
                    log(f"done-watch: manual-reopen {issue_key} rc_url={'found' if rc_url else 'not found within timeout'}")
                    if rc_url:
                        comment(issue_key, f"[STATUS] session started — open on your phone: {rc_url}")
                    else:
                        comment(issue_key, "[STATUS] session started. Remote URL not captured — check claude.ai/code for active sessions.")
                except Exception as _re:
                    log(f"done-watch: manual-reopen {issue_key} rc-url capture error: {_re}")
                # Session is now live; reaper skips via 'sname in live'.
                anchor_file.unlink(missing_ok=True)
                (job_path / "done_last_seen").unlink(missing_ok=True)
            except Exception as _se:
                log(f"done-watch: manual-reopen {issue_key} spawn failed: {_se}")
                try:
                    comment(issue_key, f"[STATUS] spawn failed: {_se}. Re-queue to continue.")
                except Exception:
                    pass
                # Anchor left in place so reaper's safety check prevents auto-Done.
        finally:
            release(issue_key)
        return
    if _jira.is_other_machine_task(t):
        return

    # Track last-seen within the done-watch phase separately from last_comment.
    done_last_seen_file = job_path / "done_last_seen"
    last_seen = done_last_seen_file.read_text().strip() if done_last_seen_file.exists() else anchor_id

    try:
        all_comments = list_comments(issue_key)
    except Exception as e:
        log(f"done-watch: list_comments({issue_key}) failed: {e}")
        return

    # Slice to comments AFTER last_seen.
    if last_seen:
        idx = next((i for i, c in enumerate(all_comments) if c["gid"] == last_seen), -1)
        if idx < 0:
            # Anchor comment not found — might have been deleted or list truncated.
            # Use the anchor_id as a fallback; if that too isn't found, skip to
            # avoid a potentially massive re-trigger of old comments.
            if anchor_id and not any(c["gid"] == anchor_id for c in all_comments):
                log(f"done-watch: {issue_key} anchor {anchor_id!r} not in {len(all_comments)} comments — skipping")
                return
            new_comments = all_comments
        else:
            new_comments = all_comments[idx + 1:]
    else:
        new_comments = all_comments

    if not new_comments:
        return

    # Advance the last-seen tracker before any action so a concurrent tick
    # doesn't double-process even if _reopen_done_issue raises.
    done_last_seen_file.write_text(new_comments[-1]["gid"])

    # Filter for human comments: exclude watcher prefixes AND Jira automation
    # (accountType='app') comments such as the "job finished" @mention that Jira
    # automation rules post when an issue transitions to Done.
    def _is_human(c: dict[str, Any]) -> bool:
        if _is_watcher_comment((c.get("text") or "")) or _is_self_applied(c):
            return False
        account_type = (c.get("created_by") or {}).get("account_type") or ""
        if account_type == "app":
            return False
        return True

    human: list[tuple[str, str]] = [
        (c["gid"], (c.get("text") or "").lstrip())
        for c in new_comments
        if _is_human(c)
    ]
    if not human:
        return

    log(f"done-watch: {issue_key} — {len(human)} human comment(s) after Done → reopening")
    _reopen_done_issue(issue_key, t, human)


def _reopen_done_issue(gid: str, task: dict[str, Any], human_comments: list[tuple[str, str]]) -> None:
    """Move a Done Jira issue back to Running and inject the new human comments."""
    d = job_dir(gid)
    if not claim(gid):
        log(f"done-watch: {gid} claim lost (already processing) — skipping")
        return
    try:
        n = len(human_comments)
        comment(gid, f"[STATUS] reopening: {n} follow-up comment{'s' if n > 1 else ''} received after Done.")

        # Update last_comment to point at the done_comment_anchor so
        # _inject_new_comments only sees the follow-up human comments.
        anchor_id = (d / "done_comment_anchor").read_text().strip() if (d / "done_comment_anchor").exists() else ""
        marker = seen_marker(gid)
        if anchor_id:
            marker.parent.mkdir(parents=True, exist_ok=True)
            marker.write_text(anchor_id)

        # Remove the anchor so the done-watch stops monitoring this issue.
        (d / "done_comment_anchor").unlink(missing_ok=True)
        (d / "done_last_seen").unlink(missing_ok=True)
        # Clear the result_posted flag so the Stop hook can post a fresh [RESULT].
        (d / "result_posted").unlink(missing_ok=True)

        move_task(gid, "running")

        # Write job.json so the orphan-detection in _jira_poll_tick() doesn't
        # see this In Progress task as unclaimed and start a competing session.
        # Use the current task dict (may differ from the original pickup).
        (d / "job.json").write_text(json.dumps(task, indent=2))

        # Resume or start a tmux session.
        sname = tmux_session_name(gid)
        if not tmux_session_exists(sname):
            session_id = ""
            sid_path = d / "session_id"
            if sid_path.exists():
                try:
                    session_id = sid_path.read_text().strip()
                except OSError:
                    pass

            cwd = DEFAULT_CWD
            try:
                prompt_txt = (d / "prompt.txt").read_text() if (d / "prompt.txt").exists() else ""
                cwd = extract_cwd(prompt_txt) or DEFAULT_CWD
            except Exception:
                pass

            saved_model = DEFAULT_MODEL
            try:
                if (d / "model").exists():
                    saved_model = (d / "model").read_text().strip() or DEFAULT_MODEL
            except OSError:
                pass

            display_name = gid
            try:
                if (d / "display_name").exists():
                    display_name = (d / "display_name").read_text().strip()
            except OSError:
                pass

            env: dict[str, str] = {
                "BRIDGE_TASK_GID": gid,
                "BRIDGE_TASK_NAME": task.get("name") or gid,
                "BRIDGE_PROJECT_GID": PROJECT_GID,
                "BRIDGE_JOB_DIR": str(d),
                "BRIDGE_ROOT": str(ROOT),
                "BRIDGE_ASANA_TOKEN": ASANA_TOKEN,
                "ANTHROPIC_API_KEY": "",
                "BRIDGE_ADB_AUTHORIZED": "1" if (d / ".adb_authorized").exists() else "0",
                "BRIDGE_DISPLAY_NAME": display_name,
                "BRIDGE_MODEL": saved_model,
                "BRIDGE_BACKEND": "jira",
                "BRIDGE_JIRA_ISSUE_KEY": gid,
                "BRIDGE_JIRA_PROJECT_KEY": os.environ.get("BRIDGE_JIRA_PROJECT_KEY", "AR"),
                "JIRA_PUSH_ENABLED": "1",
            }
            if session_id:
                env["BRIDGE_RESUME_SESSION_ID"] = session_id
            else:
                env["BRIDGE_RESPAWN"] = "1"  # fresh session seeded with ticket history

            _apply_secrets_at_pickup(gid, task.get("notes") or "", env)

            try:
                tmux_spawn(sname, cwd, env, display_name=display_name, task_gid=gid)
                try:
                    (WORK / gid / "job_started.txt").write_text(str(time.time()))
                    _mark_respawn(gid)
                    (WORK / gid / "health_check_done.txt").unlink(missing_ok=True)
                    (WORK / gid / "max_turn_state.json").unlink(missing_ok=True)
                    (WORK / gid / "max_turn_cap_state.json").unlink(missing_ok=True)
                except OSError:
                    pass
                log(f"done-watch: {gid} respawned tmux {sname} (--resume={session_id!r})")
                time.sleep(3)
                try:
                    rc_url = _wait_for_rc_url(WORK / gid / "tmux.log", timeout=60)
                    log(f"done-watch: {gid} rc_url={'found' if rc_url else 'not found within timeout'}")
                    if rc_url:
                        comment(gid, f"[STATUS] session resumed — open on your phone: {rc_url}")
                    else:
                        comment(gid, "[STATUS] session resumed. Remote URL not captured — check claude.ai/code for active sessions.")
                except Exception as _re:
                    log(f"done-watch: {gid} rc-url capture error: {_re}")
            except Exception as e:
                log(f"done-watch: {gid} tmux spawn failed: {e}")
                try:
                    comment(gid, f"[STATUS] reopened but session respawn failed: {e}. Re-queue to continue.")
                    move_task(gid, "failed")
                except Exception:
                    pass
                return

        # Inject follow-up comments into the session.
        for cid, body in human_comments:
            if _looks_like_kill(body):
                _request_kill(gid, f"user comment after Done: {body[:80]!r}", cid, sname)
                return
            log(f"done-watch: {gid} injecting: {body[:80]!r}")
            tmux_send(sname, f"{body}\n\n{ACK_REQUEST}", press_enter=True)
            marker.write_text(cid)

        _note_delivery(gid, [c for c, _ in human_comments], "\n\n".join(b for _, b in human_comments), "to the resumed session")
        _mark_respawn(gid, 300)
    finally:
        release(gid)


# --------------- duplicate detection ---------------
# Before starting any Jira job, check whether an open (or recently Done) issue
# in the same project, for the same watcher, describes the same goal/target.
#
# Classification:
#   DUPLICATE   — same goal on the same system: close the duplicate, merge info,
#                 continue work in the operative task.
#   RELATED     — same system, different goal: add a "Relates" link; keep both.
#   UNRELATED   — no significant overlap: ignore.
#
# Detection uses token overlap (URLs, hostnames, project keywords) to find
# candidates, then a Haiku call to classify borderline cases.

_TASK_KEYWORDS: frozenset[str] = frozenset({
    "door", "gym", "solar", "punch", "presence", "eink", "voice", "camera",
    "<NAME>", "deals", "ali", "whatsapp", "planning", "email",
    "asus", "<NAME>", "zigbee", "homeassistant", "tasker", "telegram",
    "forms", "hermes", "ytm", "revanced", "<NAME>", "vacuum",
    "slideshow", "street", "filebrowser", "stirling",
})
# Deliberately NOT keywords: "bridge", "phone", "car", "router" — they appear in
# nearly every task here and produced false 1.00 matches (0.9.8). Tasks that
# track the watcher itself are exempted outright via DEDUP_EXEMPT.
DEDUP_EXEMPT: frozenset[str] = frozenset(
    x.strip().upper() for x in os.environ.get("BRIDGE_DEDUP_EXEMPT", "PROJ-N,PROJ-N").split(",") if x.strip()
)
DEDUP_MIN_SHARED_TOKENS = 2
DEDUP_DISMISSED_FILE = ROOT / "dedup_dismissed.json"


def _dedup_pair_key(a: str, b: str) -> str:
    return "|".join(sorted((a.upper(), b.upper())))


def _dedup_dismissed_pairs() -> set[str]:
    try:
        return set(json.loads(DEDUP_DISMISSED_FILE.read_text()))
    except Exception:
        return set()


def _dedup_remember_dismissed(a: str, b: str) -> None:
    pairs = _dedup_dismissed_pairs()
    pairs.add(_dedup_pair_key(a, b))
    try:
        tmp = DEDUP_DISMISSED_FILE.with_suffix(".tmp")
        tmp.write_text(json.dumps(sorted(pairs)))
        tmp.replace(DEDUP_DISMISSED_FILE)
    except Exception as e:
        log(f"dedup: could not persist dismissed pair {a}/{b}: {e}")


def _extract_task_tokens(text: str) -> frozenset[str]:
    """Extract discriminating tokens: subdomains, known keywords, port numbers."""
    lower = (text or "").lower()
    tokens: set[str] = set()
    for m in re.finditer(r"\b([\w-]+\.OWNER\.xyz)\b", lower):
        tokens.add(m.group(1))
    for m in re.finditer(r"https?://[\w./-]+", lower):
        tokens.add(m.group(0))
    for kw in _TASK_KEYWORDS:
        if re.search(r"\b" + re.escape(kw) + r"\b", lower):
            tokens.add(kw)
    for m in re.finditer(r"\bport[:\s]+(\d{4,5})\b", lower):
        p = m.group(1)
        if p and 1024 <= int(p) <= 65535:
            tokens.add(f"port:{p}")
    return frozenset(tokens)


def _task_jaccard(a: dict[str, Any], b: dict[str, Any]) -> float:
    """Jaccard similarity of token sets extracted from two task dicts."""
    ta = _extract_task_tokens(f"{a.get('name','')} {a.get('notes','')[:600]}")
    tb = _extract_task_tokens(f"{b.get('name','')} {b.get('notes','')[:600]}")
    if not ta and not tb:
        return 0.0
    shared = ta & tb
    if len(shared) < DEDUP_MIN_SHARED_TOKENS:
        return 0.0
    return len(shared) / len(ta | tb)


def _classify_duplicate_with_haiku(task_a: dict[str, Any], task_b: dict[str, Any]) -> str:
    """Ask Claude Haiku whether two tasks are DUPLICATE, RELATED, or UNRELATED.

    Returns one of 'duplicate', 'related', 'unrelated'.
    Falls back to 'unrelated' on any error.
    """
    prompt = (
        "You are classifying two Jira issue summaries to decide if they describe "
        "the same work goal.\n\n"
        f"Issue A: {task_a.get('name','')}\n"
        f"Issue B: {task_b.get('name','')}\n\n"
        "Reply with EXACTLY one word:\n"
        "  DUPLICATE — same goal / same fix on the same system (one is redundant)\n"
        "  RELATED   — same system/component, different goal\n"
        "  UNRELATED — different systems or no significant overlap\n\n"
        "One word only, no explanation."
    )
    try:
        result = subprocess.run(
            [CLAUDE_BIN, "--model", "haiku", "-p", prompt],
            capture_output=True, text=True, timeout=30,
        )
        answer = (result.stdout or "").strip().split()[0].lower() if result.stdout else ""
        if answer in ("duplicate", "related", "unrelated"):
            return answer
    except Exception as e:
        log(f"dedup: haiku classify failed: {e}")
    return "unrelated"


def _check_for_duplicates(task: dict[str, Any]) -> bool:
    """Check if a Jira task duplicates an existing open or recently-Done issue.

    Returns True if the task was identified as a duplicate and handled
    (caller should abort start_job). Returns False if the task is new/unique.

    Actions taken:
    - DUPLICATE: close the duplicate with a comment, link it to the operative
      task, copy any new info into a comment on the operative task. If the
      operative task was Done, reopen it.
    - RELATED: add a 'Relates' link between both; keep both open.
    - UNRELATED / ambiguous: do nothing.
    """
    if not (_jira_enabled and _jira):
        return False
    gid = task["gid"]
    if not _is_jira_key(gid):
        return False
    if gid.upper() in DEDUP_EXEMPT:
        log(f"dedup: {gid} is exempt — skipping")
        return False

    # Build candidate list: open issues + Done in last 14 days (same project, same watcher).
    from jira_backend import PROJECT_KEY, WATCHER_LABEL
    c_client = _jira._get_client()
    watcher_clause = f' AND labels = "{WATCHER_LABEL}"' if WATCHER_LABEL else ""
    fields = ["summary", "description", "status", "labels", "created", "updated"]
    # 12-09 rule: search the ENTIRE AR history, no time limit (incl. old Done).
    jql = (
        f'project = {PROJECT_KEY}'
        f'{watcher_clause}'
        f' AND issue != {gid}'
        f' ORDER BY created ASC'
    )
    try:
        raw_issues = c_client.search_all(jql, fields=fields)
    except Exception as e:
        log(f"dedup: candidate search failed: {e}")
        return False

    from jira_backend import issue_to_task as _i2t
    dismissed = _dedup_dismissed_pairs()
    candidates = [
        _i2t(i) for i in raw_issues
        if not _jira.is_other_machine_task(_i2t(i))
        and _i2t(i)["gid"].upper() not in DEDUP_EXEMPT
        and _dedup_pair_key(gid, _i2t(i)["gid"]) not in dismissed
    ]

    best_score = 0.0
    best_candidate: dict[str, Any] | None = None
    for cand in candidates:
        score = _task_jaccard(task, cand)
        if score > best_score:
            best_score = score
            best_candidate = cand

    if best_candidate is None or best_score < 0.15:
        return False

    # Classify.
    if best_score >= 0.25:
        classification = _classify_duplicate_with_haiku(task, best_candidate)
    else:
        classification = "related"

    log(f"dedup: {gid} vs {best_candidate['gid']} score={best_score:.2f} → {classification}")

    if classification == "unrelated":
        return False

    if classification == "related":
        try:
            _jira.create_issue_link(gid, best_candidate["gid"], "Relates")
            _jira.create_issue_link(best_candidate["gid"], gid, "Relates")
            comment(gid, f"[STATUS] related issue found: {best_candidate['gid']} ({best_candidate.get('name','')[:60]}). Linked as Relates; both tasks kept open.")
        except Exception as e:
            log(f"dedup: Relates link failed: {e}")
        return False

    # classification == "duplicate"
    # Never auto-close: ask OWNER first. PROJ-N: auto-close was wrong for
    # PROJ-N which was distinct work merged under PROJ-N by mistake.
    dup_pending = job_dir(gid) / ".dedup_pending"
    if dup_pending.exists():
        # Already asked; still waiting for OWNER's answer.
        log(f"dedup: {gid} already has .dedup_pending — still waiting for OWNER")
        return True

    # Determine operative/duplicate for the question text.
    # Prefer: already In Progress > has session history > older.
    operative = best_candidate
    duplicate = task

    cand_memberships = best_candidate.get("memberships") or []
    cand_status_name = ""
    if cand_memberships:
        cand_status_name = (cand_memberships[0].get("section") or {}).get("name") or ""
    cand_is_running = cand_status_name.lower() in ("in progress",)

    task_has_session = (job_dir(gid) / "job.json").exists()
    cand_has_session = (job_dir(best_candidate["gid"]) / "job.json").exists()
    if cand_is_running and not task_has_session:
        operative, duplicate = best_candidate, task
    elif task_has_session and not cand_has_session:
        operative, duplicate = task, best_candidate

    op_gid = operative["gid"]
    dup_gid = duplicate["gid"]
    op_name = (operative.get("name") or "")[:60]

    # 12-09 rule: confirmed duplicate of an EXISTING (older) job -> reopen the
    # original, copy the new instructions there, close the new one as Duplicate.
    if operative is best_candidate and not task_has_session and best_score >= 0.25:
        try:
            body = (task.get("notes") or "").strip()[:3000]
            comment(op_gid, f"[INSTRUCTION from OWNER, via {gid}] (duplicate-job safety net: {gid} matched this job)\n{body}")
            move_task(op_gid, "running")
            try:
                _jira.create_issue_link(gid, op_gid, "Duplicate")
                _jira._get_client().add_label(gid, "duplicate")
            except Exception as e:
                log(f"dedup: link/label failed: {e}")
            comment(gid, f"[STATUS] closed as duplicate of {op_gid}; instructions copied there and {op_gid} reopened. Work continues in {op_gid}.")
            move_task(gid, "done")
            log(f"dedup: AUTO-MERGED {gid} into {op_gid} (score={best_score:.2f})")
            return True
        except Exception as e:
            log(f"dedup: auto-merge failed, falling back to question: {e}")

    log(f"dedup: asking OWNER — operative={op_gid}, candidate-dup={dup_gid}, score={best_score:.2f}")

    q = (
        f"[QUESTION] Dup-check: {dup_gid} looks like duplicate of {op_gid} ({op_name}). score={best_score:.2f}.\n"
        f"1) approve close (recommended)\n"
        f"2) keep both open (dismiss)"
    )
    try:
        comment(gid, q)
        try:
            _jira.add_needs_input_label(gid)
        except Exception as _e:
            log(f"dedup: add_needs_input_label for {gid} failed: {_e}")
        move_task(gid, "waiting")
    except Exception as e:
        log(f"dedup: failed to post question for {gid}: {e}")
        return False

    # Marker stores "op_gid:dup_gid" so _handle_dedup_pending can act on approval.
    dup_pending.write_text(f"{op_gid}:{dup_gid}")
    return True


# Kill signals are intentionally narrow. The previous version matched bare
# STOP/ABORT at the start of any [ANSWER], which destroyed a job on
# 2026-11-04T18:33 when OWNER wrote "STOP all install attempts NOW" meaning
# "switch approach" — the message would have made the job pivot cleanly if
# only it had been injected. Now: a kill fires only on an explicit [KILL]
# bracket tag, a bare [KILL] token, or the phrase "kill (the) session".
# Anything else — STOP, ABORT, don't do X — is injected as an urgent message.
_KILL_RE = re.compile(
    r"^\s*(?:\[KILL\]|KILL\b)"
    r"|^\s*kill\s+(?:the\s+)?session\b"
    r"|^\s*terminate\s+(?:the\s+)?session\b",
    re.IGNORECASE,
)

# Grace window between a kill request and the actual tmux teardown, to give
# Claude a tick or two to flush a final [STATUS] with findings + next step.
KILL_GRACE_SECONDS = int(os.environ.get("BRIDGE_KILL_GRACE_SECONDS", "60"))


def _looks_like_kill(body: str) -> bool:
    return bool(_KILL_RE.search(body or ""))


def _request_kill(gid: str, reason: str, cid: str, sname: str) -> None:
    """Start a graceful kill: inject a snapshot request now, actually tear down
    the tmux after KILL_GRACE_SECONDS. Idempotent per cid."""
    d = job_dir(gid)
    state_file = d / ".pending_kill"
    if state_file.exists():
        return
    deadline = time.time() + KILL_GRACE_SECONDS
    d.mkdir(parents=True, exist_ok=True)
    state_file.write_text(json.dumps({"cid": cid, "reason": reason, "deadline": deadline}))
    log(f"task {gid}: KILL REQUESTED (grace {KILL_GRACE_SECONDS}s) — reason={reason!r}")
    try:
        comment(
            gid,
            f"[STATUS] kill requested — session will terminate in {KILL_GRACE_SECONDS}s. "
            "Post [STATUS] now with current findings + next step so no work is lost.",
        )
    except Exception:
        pass
    if tmux_session_exists(sname):
        try:
            tmux_send(
                sname,
                "URGENT: kill requested. Stop whatever you're doing and immediately post ONE "
                "[STATUS] Asana comment with (a) what you'd just found, (b) the next step you "
                f"were about to take, (c) any state OWNER will need. Session ends in {KILL_GRACE_SECONDS}s.",
                press_enter=True,
            )
        except Exception as e:
            log(f"task {gid}: snapshot request send failed: {e}")


def _poll_pending_kill(task: dict[str, Any]) -> None:
    """If a pending kill has passed its deadline, execute it."""
    gid = task["gid"]
    state_file = job_dir(gid) / ".pending_kill"
    if not state_file.exists():
        return
    try:
        state = json.loads(state_file.read_text())
    except Exception:
        state_file.unlink(missing_ok=True)
        return
    if time.time() < float(state.get("deadline", 0)):
        return
    state_file.unlink(missing_ok=True)
    _kill_task(gid, state.get("reason", "kill grace window expired"))


RESTORE_TIMEOUT_SECONDS = int(os.environ.get("BRIDGE_RESTORE_TIMEOUT", "120"))


def _run_restore_script(gid: str, reason: str) -> None:
    """Execute $BRIDGE_JOB_DIR/.restore.sh (if present) so any temporary
    system state Claude changed — SAW overlays, pm disable-user, settings put
    — is reverted even if the session died. Idempotent per teardown: a
    `.restore_done` marker prevents re-runs on repeated reap passes."""
    d = job_dir(gid)
    script = d / ".restore.sh"
    done_marker = d / ".restore_done"
    if done_marker.exists():
        return
    if not entity.example():
        return
    done_marker.write_text(time.strftime("%Y-%m-%dT%H:%M:%S"))
    log(f"task {gid}: running .restore.sh ({reason})")
    try:
        proc = subprocess.run(
            ["bash", str(script)],
            cwd=str(d),
            timeout=RESTORE_TIMEOUT_SECONDS,
            capture_output=True,
            text=True,
        )
        out = (proc.stdout or "")[-1500:]
        err = (proc.stderr or "")[-1500:]
        status_text = (
            f"[STATUS] restore script ran ({reason}). rc={proc.returncode}."
        )
        if out:
            status_text += f"\n--- stdout ---\n{out}"
        if err:
            status_text += f"\n--- stderr ---\n{err}"
        try:
            comment(gid, status_text[:3500])
        except Exception:
            pass
    except subprocess.TimeoutExpired:
        log(f"task {gid}: .restore.sh timed out after {RESTORE_TIMEOUT_SECONDS}s")
        try:
            comment(gid, f"[STATUS] restore script timed out after {RESTORE_TIMEOUT_SECONDS}s.")
        except Exception:
            pass
    except Exception as e:
        log(f"task {gid}: .restore.sh exec failed: {e}")


def _kill_task(gid: str, reason: str) -> None:
    sname = tmux_session_name(gid)
    if tmux_session_exists(sname):
        log(f"task {gid}: KILL — tmux kill-session {sname} ({reason})")
        _warn_tmux_listeners_before_kill(gid, sname, reason)
        tmux_kill(sname)
    _run_restore_script(gid, f"kill: {reason}")
    try:
        comment(gid, f"[RESULT] session killed: {reason}")
        move_task(gid, "failed")
    except Exception as e:
        log(f"task {gid}: kill cleanup failed: {e}")


def _touch_idle_clock(gid: str) -> None:
    """Reset the idle-TTL clock (tmux.log mtime) — a new instruction means the job is live."""
    try:
        p = WORK / gid / "tmux.log"
        if p.exists():
            os.utime(p, None)
    except OSError:
        pass


def _has_unseen_human_comment(gid: str) -> bool:
    """True if a non-watcher comment is newer than the seen marker."""
    try:
        marker = seen_marker(gid)
        last_seen = marker.read_text().strip() if marker.exists() else ""
        cs = list_comments(gid)
        if last_seen:
            idx = next((i for i, c in enumerate(cs) if c["gid"] == last_seen), -1)
            cs = cs[idx + 1:] if idx >= 0 else cs
        return any(not (_is_watcher_comment(c.get("text") or "") or _is_self_applied(c)) for c in cs)
    except Exception as e:
        log(f"reap: unseen-comment check failed for {gid}: {e}")
        return True  # fail safe: don't kill when unsure


def _inject_new_comments(task: dict[str, Any], move_back_to_running: bool) -> bool:
    """Scan for new user comments on this task and paste each into the tmux session.

    Returns True if anything was injected. If `move_back_to_running` is True, the
    task is moved to Running after injection (used for the Waiting-section case).
    """
    gid = task["gid"]
    sname = tmux_session_name(gid)
    marker = seen_marker(gid)
    last_seen = marker.read_text().strip() if marker.exists() else ""
    all_comments = list_comments(gid)
    if last_seen:
        idx = next((i for i, c in enumerate(all_comments) if c["gid"] == last_seen), -1)
        new = all_comments[idx + 1 :] if idx >= 0 else all_comments
    else:
        new = all_comments
    # Force-resume shortcut: any new non-bridge comment on a parked task
    # pops the park immediately so the comment lands in a live session.
    if is_parked(gid) and any(
        not (_is_watcher_comment(c.get("text") or "") or _is_self_applied(c))
        for c in new
    ):
        log(f"task {gid}: new OWNER comment while parked — forcing resume")
        _try_resume_parked(task, force=True)
        sname = tmux_session_name(gid)
    answers: list[tuple[str, str]] = []
    for c in new:
        text = (c.get("text") or "").lstrip()
        upper = text[:20].upper()
        # Skip our own bridge-authored comments by prefix, regardless of author.
        # [ACTION NEEDED] is Claude-posted too; injecting it back into Claude
        # just makes Claude think OWNER asked for the thing it just announced.
        if _is_watcher_comment(text) or _is_self_applied(c):
            continue
        if upper.startswith("[ANSWER]"):
            answers.append((c["gid"], text.split("]", 1)[1].strip()))
        else:
            # untagged comment from OWNER — treat as free-text answer too
            answers.append((c["gid"], text))
    if not answers:
        if new:
            marker.write_text(new[-1]["gid"])
        return False

    # KILL short-circuit: if any pending answer looks like an EXPLICIT kill
    # ([KILL] tag or "kill the session"), start a graceful teardown — inject a
    # snapshot request, then let _poll_pending_kill tear it down after the
    # grace window. A bare "STOP" / "ABORT" at the start of an [ANSWER] is NOT
    # a kill (see 2026-11-04T18:33 lesson): it falls through to normal
    # injection so Claude halts the current action and reads the rest of the
    # message.
    for cid, body in answers:
        if _looks_like_kill(body):
            marker.write_text(cid)
            _request_kill(gid, f"user comment: {body[:80]!r}", cid, sname)
            return True

    # 0.9.13: never inject into a dead or stale session. A reply must never sit
    # unseen: respawn fresh, seeded with description + full comment history.
    _fresh_req = any(
        re.search(r"fresh session|new session|start (?:a )?fresh|stop the old", b or "", re.I)
        or (re.match(r"\s*(?:2\b|stop\b)", b or "", re.I) and (WORK / gid / "max_turn_cap_state.json").exists())
        for _, b in answers
    )
    _alive = tmux_session_exists(sname)
    _stale = _alive and _session_idle_secs(gid) > STALE_SESSION_SECONDS
    if (not _alive) or _stale or _fresh_req:
        _why = ("no live session" if not _alive else
                "fresh session requested" if _fresh_req else
                f"session silent {int(_session_idle_secs(gid)/60)} min")
        log(f"task {gid}: new comment -> fresh respawn instead of injection ({_why})")
        if _respawn_fresh(gid, f"new comment, {_why}", task.get("name")):
            if _jira_enabled and _is_jira_key(gid):
                for _fn in ("remove_needs_input_label", "remove_claude_input_label"):
                    try:
                        getattr(_jira, _fn)(gid)
                    except Exception:
                        pass
            if move_back_to_running:
                move_task(gid, "running")
                (job_dir(gid) / "wait_state.json").unlink(missing_ok=True)
            for cid, _ in answers:
                marker.write_text(cid)
            _note_delivery(gid, [cid for cid, _ in answers], "\n\n".join(b for _, b in answers), "to a new session (history as context)")
            return True
        for cid, _ in answers:
            marker.write_text(cid)
        return False

    pending_adb = WORK / gid / ".pending_adb_question"
    for cid, body in answers:
        # Case C: an [ANSWER] can also inject secrets mid-session. We can't
        # rewrite the running claude's env, so write $BRIDGE_JOB_DIR/$SECRETS_DIR.env
        # and tell claude to source it. Keeps the user-facing opt-in symmetric
        # with the task-body `secrets:` header.
        req_names = extract_secrets_requested(body or "")
        if req_names:
            try:
                injected, missing = _apply_secrets_runtime(gid, req_names)
                bits: list[str] = []
                if injected:
                    bits.append(f"keys available via $BRIDGE_JOB_DIR/$SECRETS_DIR.env: {', '.join(injected)}")
                if missing:
                    bits.append(f"missing: {', '.join(missing)}")
                comment(gid, (
                    "[STATUS] runtime secrets injected. "
                    + "; ".join(bits)
                    + ". Source with `set -a; source \"$BRIDGE_JOB_DIR/$SECRETS_DIR.env\"; set +a` then retry."
                ))
                if tmux_session_exists(sname):
                    tmux_send(sname, (
                        "Secrets just got injected at $BRIDGE_JOB_DIR/$SECRETS_DIR.env "
                        f"(keys: {', '.join(injected) or 'none'}). "
                        "Do NOT cat/echo or copy the file. Source it with "
                        "`set -a; source \"$BRIDGE_JOB_DIR/$SECRETS_DIR.env\"; set +a` "
                        "before the command that needs them."
                    ), press_enter=True)
            except Exception as e:
                log(f"task {gid}: runtime secrets inject failed: {e}")
            marker.write_text(cid)
            continue
        # Case A: an ADB-auth question was pending and the answer starts with
        # "1" / "y" / "yes" → authorize.
        # Case B: no pending question but body still says "allow adb" / "yes adb"
        # etc → authorize anyway.
        body_l = (body or "").lstrip().lower()
        pending = pending_adb.exists()
        bare_yes = pending and (body_l.startswith("1") or body_l.startswith("y"))
        if bare_yes or ADB_ANSWER_AUTH_RE.search(body or ""):
            if _mark_adb_authorized(gid):
                log(f"task {gid}: [ANSWER] authorizes adb — marker written")
                try:
                    comment(gid, "[STATUS] adb authorized for this job by your answer — retry the adb call.")
                except Exception:
                    pass
            pending_adb.unlink(missing_ok=True)
        elif pending and (body_l.startswith("2") or body_l.startswith("n")):
            # Explicit no → clear the pending flag so a later "1" doesn't flip us.
            pending_adb.unlink(missing_ok=True)
        log(f"task {gid}: injecting comment ({len(body)} chars): {body[:80]!r}")
        tmux_send(sname, f"{body}\n\n{ACK_REQUEST}", press_enter=True)
        marker.write_text(cid)
    if move_back_to_running:
        move_task(gid, "running")
        # Reset the wait-reminder counter so a future Waiting re-beeps fresh.
        (job_dir(gid) / "wait_state.json").unlink(missing_ok=True)
        # Remove needs-input / claude-input labels so the automation rule and
        # label-poll don't re-fire (automation may have already swapped them,
        # but harmless to try both).
        if _jira_enabled and _is_jira_key(gid):
            try:
                _jira.remove_needs_input_label(gid)
            except Exception as _e:
                log(f"task {gid}: remove needs-input label failed: {_e}")
            try:
                _jira.remove_claude_input_label(gid)
            except Exception as _e:
                log(f"task {gid}: remove claude-input label failed: {_e}")
    _touch_idle_clock(gid)
    _mark_respawn(gid, 300)  # 0.9.16: injected message must get a reaction within 5 min
    _note_delivery(gid, [cid for cid, _ in answers], "\n\n".join(b for _, b in answers), "to the live session")
    return True


def _beep_action_needed(gid: str, text: str, story_gid: str) -> None:
    """Ping the phone with kind='action' and move the task to Waiting.

    Idempotent per story_gid via the `.action_beeped_<gid>` marker, so we do not
    double-beep if the watcher scans the same comment twice.
    """
    marker = job_dir(gid) / f".action_beeped_{story_gid}"
    if marker.exists():
        return
    marker.parent.mkdir(parents=True, exist_ok=True)
    marker.write_text("1")
    try:
        move_task(gid, "waiting")
    except Exception as e:
        log(f"action-needed: section move failed for {gid}: {e}")
    if _jira_enabled and _jira and _is_jira_key(gid):
        try:
            _jira.add_needs_input_label(gid)  # 0.9.14: label (= Jira push) in the same pass
        except Exception as e:
            log(f"action-needed: needs-input label failed for {gid}: {e}")
    if os.environ.get("BRIDGE_AUTOREMOTE_ENABLED", "0") == "1":
        try:
            import urllib.parse as _up
            import urllib.request as _ur
            key_file = os.environ.get("AUTOREMOTE_KEY_FILE", "$SECRETS_DIR/<secret-file>")
            if os.path.exists(key_file):
                base = Path(key_file).read_text().strip()
                if base:
                    sep = "&" if "?" in base else "?"
                    payload = f"claude_bridge=::=action=::=ACTION NEEDED=::={text[:200]}"
                    url = f"{base}{sep}" + _up.urlencode({"message": payload, "ttl": "600"})
                    _ur.urlopen(url, timeout=10).read()
                    log(f"action-needed: beeped {gid} (story={story_gid})")
        except Exception as e:
            log(f"action-needed: autoremote ping failed for {gid}: {e}")


_ACTION_NEEDED_RE = re.compile(r"^\s*\[ACTION\s*NEEDED\]", re.IGNORECASE)


def _scan_action_needed(task: dict[str, Any]) -> None:
    """Belt-and-suspenders: scan comments for Claude-posted [ACTION NEEDED]
    and beep. Independent of the PostToolUse hook (which can silently fail
    for MCP tools on older Claude Code versions)."""
    gid = task["gid"]
    try:
        comments = list_comments(gid)
    except Exception as e:
        log(f"action-needed: list_comments failed for {gid}: {e}")
        return
    for c in comments:
        text = (c.get("text") or "").lstrip()
        if _ACTION_NEEDED_RE.match(text):
            _beep_action_needed(gid, text, c["gid"])


# ---------------- spend / usage-limit parking ----------------
# Claude Code emits a message that names a spend or usage limit when it stops
# mid-task. Rather than failing, we park the task: write a resume deadline into
# the job folder, keep the tmux alive, and nudge Claude to continue once the
# reset time has passed. FPGA3 runs a mirror of this logic on the same project.
SPEND_LIMIT_RE = re.compile(
    r"(?:(?:spend|usage|rate)\s+limit"
    r"|(?:reached|hit|exceeded)\s+(?:the\s+|your\s+)?(?:spend|usage|rate|quota|daily)"
    r"|your\s+(?:usage|spend|quota)\s+(?:will\s+)?reset"
    r"|claude\s+(?:ai\s+)?(?:usage|rate)\s+limit)",
    re.IGNORECASE,
)
# Default park duration when we can't parse an explicit reset time. Picked so
# the watcher at least tries once per hour instead of sitting forever.
PARK_DEFAULT_SECONDS = int(os.environ.get("BRIDGE_PARK_DEFAULT_SECONDS", "3600"))


def _parse_reset_epoch(text: str, now: float | None = None) -> float | None:
    """Extract a UTC epoch from phrases like "resets at 3pm", "resets at
    15:00 UTC", "resumes in 45 minutes". Returns None if nothing parseable
    is found. Arithmetic is done in epoch space so aware-vs-naive-datetime
    bugs don't creep in across tz boundaries."""
    if not text:
        return None
    base = now if now is not None else time.time()
    low = text.lower()
    # "resets in N (minute|hour)s" — trailing 's' optional.
    m = re.search(r"\b(?:resets?|resumes?|back)\s+in\s+(\d+)\s*(minute|min|hour|hr|h|m)s?\b", low)
    if m:
        n = int(m.group(1))
        unit = m.group(2)
        secs = n * 60 if unit.startswith(("minute", "min", "m")) else n * 3600
        return base + secs
    # "resets at HH[:MM] [am|pm|utc]" — assume UTC if no tz said, pick next
    # occurrence of that wall-clock time.
    m = re.search(
        r"\b(?:resets?|resumes?)\s+at\s+(\d{1,2})(?::(\d{2}))?\s*(am|pm|utc)?",
        low,
    )
    if m:
        hour = int(m.group(1))
        minute = int(m.group(2) or 0)
        suf = m.group(3) or ""
        if suf == "pm" and hour < 12:
            hour += 12
        elif suf == "am" and hour == 12:
            hour = 0
        target_time_of_day = (hour % 24) * 3600 + minute * 60
        day_start_utc = int(base // 86400) * 86400
        target_epoch = day_start_utc + target_time_of_day
        if target_epoch <= base:
            target_epoch += 86400
        return float(target_epoch)
    return None


def _park_file(gid: str) -> Path:
    return job_dir(gid) / ".parked.json"


def is_parked(gid: str) -> bool:
    return _park_file(gid).exists()


def park_for_limit(gid: str, session_id: str, reset_epoch: float, excerpt: str, kind: str = "limit") -> None:
    """Write the park state file so the reaper skips this job (no Fail) and
    `_try_resume_parked` respawns the session at `reset_epoch`. Does NOT post
    a status comment — the caller chooses the user-facing wording (usage
    limit vs stalled turn vs unexpected end). Idempotent per park cycle."""
    f = _park_file(gid)
    if f.exists():
        return
    f.parent.mkdir(parents=True, exist_ok=True)
    f.write_text(json.dumps({
        "session_id": session_id,
        "reset_epoch": reset_epoch,
        "excerpt": (excerpt or "")[:400],
        "kind": kind,
        "parked_at": time.time(),
        "attempt": 1,
    }, indent=2))


def _quota_backoff_seconds(attempt: int) -> int:
    """Park duration for quota-exhaustion attempts 1, 2, 3+: 15 → 30 → 60 min."""
    return [15 * 60, 30 * 60, 60 * 60][min(attempt - 1, 2)]


def _bump_quota_attempt(gid: str) -> int:
    """Increment and return the quota-hit attempt counter for this job.

    Stored in .quota_attempts (not .parked.json) so it survives across
    park/resume cycles and accumulates across consecutive quota hits."""
    f = job_dir(gid) / ".quota_attempts"
    n = 0
    if f.exists():
        try:
            n = int(f.read_text().strip() or "0")
        except (OSError, ValueError):
            n = 0
    n += 1
    try:
        f.write_text(str(n))
    except OSError:
        pass
    return n


def _quota_scan_offset_file(gid: str) -> Path:
    return job_dir(gid) / ".quota_scan_offset"


def _reset_quota_scan_offset(gid: str) -> None:
    """Advance the scan offset to end-of-file so a resumed session does not
    re-detect the old quota message and immediately re-park."""
    log_path = job_dir(gid) / "tmux.log"
    offset_file = _quota_scan_offset_file(gid)
    try:
        size = log_path.stat().st_size if log_path.exists() else 0
        offset_file.write_text(str(size))
    except OSError:
        pass


def _apply_quota_park(gid: str, text: str) -> None:
    """Park `gid` for quota exhaustion after detecting SPEND_LIMIT_RE in `text`.

    Parses reset time (+5 min buffer); falls back to exponential backoff
    (15 → 30 → 60 min) on consecutive hits with no parseable time.
    Posts one [STATUS] comment. Idempotent — park_for_limit bails if
    .parked.json already exists."""
    if is_parked(gid):
        return
    import datetime as _dt
    reset_epoch = _parse_reset_epoch(text)
    if reset_epoch is not None:
        reset_epoch += 5 * 60  # +5 min buffer past the stated reset time
        reset_label = _dt.datetime.utcfromtimestamp(reset_epoch).strftime("%H:%M UTC")
    else:
        attempt = _bump_quota_attempt(gid)
        delay = _quota_backoff_seconds(attempt)
        reset_epoch = time.time() + delay
        reset_label = f"~{delay // 60}m (attempt {attempt})"
    try:
        sid = (job_dir(gid) / "session_id").read_text().strip()
    except OSError:
        sid = ""
    park_for_limit(gid, sid, reset_epoch, text[:200], kind="usage_limit")
    try:
        comment(gid, f"[STATUS] paused: quota exhausted, resuming after {reset_label}.")
    except Exception as e:
        log(f"task {gid}: quota park comment failed: {e}")
    log(f"task {gid}: quota park — reset at epoch {int(reset_epoch)} ({reset_label})")


def _scan_tmux_for_quota(task: dict[str, Any]) -> None:
    """Scan new bytes in tmux.log for usage-limit messages. If found, park
    the job without failing it.

    Tracks the last scanned file offset in .quota_scan_offset so each
    poll tick (5 s) only reads bytes appended since the last check.
    _reset_quota_scan_offset() is called after a resume so the old quota
    message does not retrigger parking on the next session."""
    gid = task["gid"]
    if is_parked(gid):
        return
    log_path = job_dir(gid) / "tmux.log"
    if not log_path.exists():
        return
    try:
        size = log_path.stat().st_size
    except OSError:
        return
    offset_file = _quota_scan_offset_file(gid)
    # On first check, seed from near the end so we don't scan historical
    # output from before the current session.
    try:
        last_offset = int(offset_file.read_text().strip())
    except (OSError, ValueError):
        last_offset = max(0, size - 8192)
    if size <= last_offset:
        # File unchanged (or truncated — reset offset to current size).
        try:
            offset_file.write_text(str(size))
        except OSError:
            pass
        return
    try:
        with log_path.open("rb") as f:
            f.seek(last_offset)
            chunk = f.read(8192).decode("utf-8", errors="replace")
    except OSError:
        return
    new_offset = min(size, last_offset + 8192)
    try:
        offset_file.write_text(str(new_offset))
    except OSError:
        pass
    if SPEND_LIMIT_RE.search(chunk):
        log(f"task {gid}: quota error detected in tmux.log at offset {last_offset}")
        _apply_quota_park(gid, chunk)


def _try_resume_parked(task: dict[str, Any], force: bool = False) -> None:
    """If the park window has expired (or `force=True`), resume the same
    session. Live tmux gets a simple 'continue' message; a dead tmux is
    respawned with `claude --resume <session_id>` so Claude keeps its
    working memory. `force=True` is used when a new OWNER comment arrives
    on a parked task (comment-arrival = immediate resume).

    Task stays in Running the whole time — the reaper's `is_parked()` check
    is what keeps it from being Failed."""
    gid = task["gid"]
    f = _park_file(gid)
    if not f.exists():
        return
    try:
        state = json.loads(f.read_text())
    except Exception:
        f.unlink(missing_ok=True)
        return
    if not force and time.time() < float(state.get("reset_epoch", 0)):
        return
    sname = tmux_session_name(gid)
    session_id = state.get("session_id") or ""
    park_kind = state.get("kind") or "limit"
    label = {
        "usage_limit": "usage-limit park",
        "limit": "usage-limit park",
        "max_turn": "stalled-turn park",
        "unexpected_end": "unexpected-end park",
    }.get(park_kind, "park")
    reason = "forced by new comment" if force else "window expired"
    if tmux_session_exists(sname):
        log(f"task {gid}: {label} {reason}; nudging live tmux {sname}")
        try:
            tmux_send(sname, "continue the previous task", press_enter=True)
        except Exception as e:
            log(f"task {gid}: resume nudge failed: {e}")
        try:
            comment(gid, f"[STATUS] Resumed - {label} {reason}; nudged live session to continue.")
        except Exception:
            pass
    else:
        log(f"task {gid}: {label} {reason}, tmux gone; respawning with --resume {session_id}")
        d = job_dir(gid)
        try:
            cwd = extract_cwd((d / "prompt.txt").read_text() if (d / "prompt.txt").exists() else "")
        except Exception:
            cwd = DEFAULT_CWD
        try:
            saved_model = (d / "model").read_text().strip() if (d / "model").exists() else ""
        except OSError:
            saved_model = ""
        env = {
            "BRIDGE_TASK_GID": gid,
            "BRIDGE_TASK_NAME": task.get("name") or gid,
            "BRIDGE_PROJECT_GID": PROJECT_GID,
            "BRIDGE_JOB_DIR": str(d),
            "BRIDGE_ROOT": str(ROOT),
            "BRIDGE_ASANA_TOKEN": ASANA_TOKEN,
            "ANTHROPIC_API_KEY": "",
            "BRIDGE_ADB_AUTHORIZED": "1" if (d / ".adb_authorized").exists() else "0",
            "BRIDGE_DISPLAY_NAME": (d / "display_name").read_text() if (d / "display_name").exists() else gid,
            "BRIDGE_RESUME_SESSION_ID": session_id,
            "BRIDGE_MODEL": saved_model,
        }
        if not session_id:
            env["BRIDGE_RESPAWN"] = "1"  # fresh session seeded with ticket history
        try:
            tmux_spawn(sname, cwd, env, display_name=env["BRIDGE_DISPLAY_NAME"], task_gid=gid)
            # Reset health-check and stall timers for the fresh session window.
            try:
                (d / "job_started.txt").write_text(str(time.time()))
                _mark_respawn(gid)
                (d / "health_check_done.txt").unlink(missing_ok=True)
                (d / "max_turn_state.json").unlink(missing_ok=True)
                (d / "max_turn_cap_state.json").unlink(missing_ok=True)
            except OSError:
                pass
            time.sleep(3)
            try:
                rc_url = _wait_for_rc_url(WORK / gid / "tmux.log", timeout=60)
                log(f"task {gid}: park-resume rc_url={'found' if rc_url else 'not found within timeout'}")
                url_part = f" — open on your phone: {rc_url}" if rc_url else ""
            except Exception as _re:
                log(f"task {gid}: park-resume rc-url capture error: {_re}")
                url_part = ""
            comment(gid, f"[STATUS] Resumed - {label} {reason}; respawned tmux {'with --resume ' + session_id if session_id else 'as a fresh session seeded with ticket history'}.{url_part}")
        except Exception as e:
            log(f"task {gid}: respawn after park failed: {e}")
            try:
                comment(gid, f"[STATUS] {label} {reason} but respawn failed: {e}. Re-queue to continue.")
            except Exception:
                pass
    # Advance the quota scan offset past the old tmux output so the
    # resumed session does not immediately re-detect the old quota message.
    _reset_quota_scan_offset(gid)
    f.unlink(missing_ok=True)


# ------------------------------------------------------------------
# Progress-aware idle detection
#
# BRIDGE_IDLE_WINDOW_MINUTES (default 50): how long without any progress
#   signal before we first warn, and then again before we park.
# BRIDGE_ABS_CAP_MINUTES (default 720 = 12 h): upper bound — post a
#   [QUESTION] "extend / stop" once and move to Waiting instead of
#   silently killing.
# BRIDGE_MAX_TURN_MINUTES: kept as a backward-compat alias for
#   BRIDGE_IDLE_WINDOW_MINUTES (used if BRIDGE_IDLE_WINDOW_MINUTES is not set).
# BRIDGE_HEALTH_CHECK_MINUTES (default 15): one-shot initial health check.
# ------------------------------------------------------------------
MAX_TURN_MINUTES = int(os.environ.get("BRIDGE_MAX_TURN_MINUTES", "240"))
IDLE_WINDOW_MINUTES = int(os.environ.get(
    "BRIDGE_IDLE_WINDOW_MINUTES",
    os.environ.get("BRIDGE_MAX_TURN_MINUTES", "50"),
))
ABS_CAP_MINUTES = int(os.environ.get("BRIDGE_ABS_CAP_MINUTES", "720"))
HEALTH_CHECK_MINUTES = int(os.environ.get("BRIDGE_HEALTH_CHECK_MINUTES", "15"))
# PROJ-N: a tool call with no result for this long while the pane is static is
# almost certainly sitting on a permission prompt (or an auto-mode denial).
# 0 disables the check. Detection only: nothing is approved or changed.
PERMISSION_BLOCK_MINUTES = int(os.environ.get("BRIDGE_PERMISSION_BLOCK_MINUTES", "15"))
PERMISSION_BLOCK_STATIC_SECONDS = 300  # pane must also have been silent this long


def _job_start_ts(gid: str) -> float:
    """Return the epoch when the bridge last spawned a tmux for this job.
    Falls back to job.json mtime, then 0."""
    d = job_dir(gid)
    f = d / "job_started.txt"
    if f.exists():
        try:
            return float(f.read_text().strip())
        except (OSError, ValueError):
            pass
    jf = d / "job.json"
    if jf.exists():
        try:
            return jf.stat().st_mtime
        except OSError:
            pass
    return 0.0


def _job_has_progress(gid: str, window_secs: float) -> bool:
    """Return True if any progress signal is younger than window_secs.

    Progress = tool call (last_action.txt) OR tmux output (tmux.log).
    If last_action.txt doesn't exist the job hasn't made any tool calls
    yet — treat as "has progress" so we don't interfere with early startup.
    """
    d = job_dir(gid)
    now = time.time()
    la = d / "last_action.txt"
    if not la.exists():
        return True  # too early to judge
    if now - la.stat().st_mtime < window_secs:
        return True
    tl = d / "tmux.log"
    if tl.exists() and now - tl.stat().st_mtime < window_secs:
        return True
    return False


def _last_activity_secs(gid: str) -> float:
    """Return seconds since the last progress signal (tool call or tmux output).
    Returns 0 if last_action.txt doesn't exist (job hasn't started tools)."""
    d = job_dir(gid)
    la = d / "last_action.txt"
    if not la.exists():
        return 0.0
    now = time.time()
    best = la.stat().st_mtime
    tl = d / "tmux.log"
    if tl.exists():
        try:
            best = max(best, tl.stat().st_mtime)
        except OSError:
            pass
    return now - best


def _enforce_max_turn(task: dict[str, Any]) -> None:
    """Progress-aware idle detector.

    Stages:
      1. Progress signal present → clear stall state, do nothing.
      2. Job age ≥ ABS_CAP and no cap-question posted → post [QUESTION]
         "extend / stop", add needs-input label, move to Waiting.
      3. No progress for IDLE_WINDOW and no stall warning posted → warn once.
      4. No progress for IDLE_WINDOW after the stall warning → park + respawn.
    """
    gid = task["gid"]
    if is_parked(gid):
        return
    sname = tmux_session_name(gid)
    if not tmux_session_exists(sname):
        return
    d = job_dir(gid)
    now = time.time()
    idle_window_secs = IDLE_WINDOW_MINUTES * 60
    abs_cap_secs = ABS_CAP_MINUTES * 60

    has_progress = _job_has_progress(gid, idle_window_secs)

    if has_progress:
        # Still active — wipe any stall / cap state so the clock restarts.
        for _sf in ("max_turn_state.json", "max_turn_cap_state.json"):
            (d / _sf).unlink(missing_ok=True)
        return

    # --- Absolute cap ---
    start_ts = _job_start_ts(gid)
    if start_ts > 0 and (now - start_ts) >= abs_cap_secs:
        cap_file = d / "max_turn_cap_state.json"
        try:
            if cap_file.exists() and json.loads(cap_file.read_text()).get("cap_question_posted"):
                return  # Already asked; waiting for OWNER's answer
        except Exception:
            pass
        # 0.9.13: the "12h no activity, extend/stop" question is gone. Idle
        # sessions are reaped and respawned fresh on the next comment.
        return

    # --- Idle stall window ---
    # Only proceed once the job has made at least one tool call.
    idle_secs = _last_activity_secs(gid)
    if idle_secs == 0.0:
        return  # last_action.txt absent — job is still initializing

    if idle_secs < idle_window_secs:
        return  # Within the window — not stale yet

    stall_file = d / "max_turn_state.json"
    # 0.9.20: a job that is finished or waiting on OWNER is not stalled. Keep it
    # parked until he replies (12-01 rule); no "stalled?", no park, no nudge.
    if _finished_or_waiting_on_OWNER(gid):
        stall_file.unlink(missing_ok=True)
        return
    try:
        stall_state: dict[str, Any] = json.loads(stall_file.read_text()) if stall_file.exists() else {}
    except Exception:
        stall_state = {}

    warn_ts = float(stall_state.get("warn_ts", 0.0))

    if warn_ts == 0.0:
        # First warning
        log(f"task {gid}: no activity for {int(idle_secs/60)} min — posting stall warning")
        try:
            comment(gid, (
                f"[STATUS] stalled? No tool or output activity for {int(idle_secs/60)} min. "
                f"Waiting {IDLE_WINDOW_MINUTES} more min before pausing."
            ))
        except Exception as e:
            log(f"task {gid}: stall-warning comment failed: {e}")
        stall_state["warn_ts"] = now
        try:
            stall_file.write_text(json.dumps(stall_state))
        except Exception:
            pass
        return

    if (now - warn_ts) < idle_window_secs:
        return  # Give it the full window after the warning

    # Still no progress after the warning — park and respawn.
    idle_total_min = int(idle_secs / 60) + int((now - warn_ts) / 60)
    log(f"task {gid}: still no activity after stall warning — parking (idle ~{int(idle_secs/60)} min)")
    try:
        sid = (d / "session_id").read_text().strip() if (d / "session_id").exists() else ""
    except OSError:
        sid = ""
    park_for_limit(
        gid,
        sid,
        time.time() + 60,
        f"No activity for ~{int(idle_secs/60)} min (idle window: {IDLE_WINDOW_MINUTES} min). Respawning to continue.",
        kind="max_turn",
    )
    try:
        comment(gid, f"[STATUS] Paused — no activity for ~{int(idle_secs/60)} min. Respawning shortly.")
    except Exception as e:
        log(f"task {gid}: max-turn park comment failed: {e}")
    stall_file.unlink(missing_ok=True)


# ---- Progress status line + script stall check (PROJ-N) ----
# The job writes "NN|step" to progress.txt; the watcher keeps ONE Jira comment
# "[PROGRESS] NN% - step" in sync by editing it. Stall = pct AND step unchanged
# for 20 min, checked every 15 min by plain script. Self-heal restarts a dead
# or hung session. A stall never adds the needs-input label (no push).

def _pw_paths(gid: str) -> dict[str, Path]:
    d = job_dir(gid)
    return {
        "input": d / "progress.txt",
        "state": d / "progress_state.json",
        "cid": d / "progress_comment_id.txt",
        "last_check": d / "progress_last_check.txt",
    }


def _pw_load(p: Path) -> dict[str, Any]:
    try:
        return json.loads(p.read_text()) if p.exists() else {}
    except Exception:
        return {}


def _pw_save(p: Path, st: dict[str, Any]) -> None:
    try:
        p.write_text(json.dumps(st))
    except Exception as e:
        log(f"progress: state write failed: {e}")


def _publish_progress(gid: str, note: str | None = None) -> dict[str, Any]:
    """Read progress.txt, update stall tracking, and keep ONE Jira comment in sync.
    Returns the tracking state ({} if the job reports no progress)."""
    if not (_jira_enabled and _jira and _is_jira_key(gid)):
        return {}
    p = _pw_paths(gid)
    if not p["input"].exists():
        return {}
    try:
        parsed = _pw.parse_progress(p["input"].read_text(errors="replace"))
    except Exception:
        parsed = None
    prev = _pw_load(p["state"])
    if parsed is None:
        return prev
    pct, step = parsed
    now = time.time()
    changed = prev.get("pct") != pct or prev.get("step") != step or "changed_ts" not in prev
    st = _pw.step_state(prev, pct, step, now)
    if note is None and not changed:
        note = prev.get("note")  # self-heal note stays until the step moves
    st["note"] = note
    line = _pw.format_line(pct, step, note)
    if line != prev.get("published"):
        ok = False
        cid = p["cid"].read_text().strip() if p["cid"].exists() else ""
        if cid:
            try:
                _jira.edit_comment(gid, cid, line)
                ok = True
            except Exception as e:
                log(f"progress: edit of comment {cid} on {gid} failed ({e}); posting a new one")
        if not ok:
            try:
                new_id = comment(gid, line)
                if new_id:
                    p["cid"].write_text(str(new_id))
                    ok = True
            except Exception as e:
                log(f"progress: post on {gid} failed: {e}")
        if ok:
            st["published"] = line
    _pw_save(p["state"], st)
    return st


def _pane_waiting_on_permission(sname: str) -> bool:
    """True if the tmux pane shows a Claude Code permission prompt."""
    try:
        r = subprocess.run(["tmux", "capture-pane", "-p", "-t", sname],
                           capture_output=True, text=True, timeout=10)
    except Exception:
        return False
    out = r.stdout or ""
    return bool(re.search(r"Do you want (to|me to) ", out)) and "1. Yes" in out


def _check_job_health(task: dict[str, Any]) -> None:
    """15-minute script health check (PROJ-N). Plain script, no LLM.

    Stalled only if BOTH pct and step are unchanged for 20 min. Self-heal:
      - tmux session gone  -> respawn via park_for_limit (resume)
      - permission prompt  -> reported in the status line, NOT auto-approved (PROJ-N owns that)
      - otherwise (hung)   -> respawn via park_for_limit
    Never adds needs-input: a stall is not a decision for OWNER.
    Jobs that never write progress.txt are left to _enforce_max_turn.
    """
    gid = task["gid"]
    if not (_jira_enabled and _jira and _is_jira_key(gid)):
        return
    p = _pw_paths(gid)
    if not p["input"].exists():
        return
    now = time.time()
    try:
        last = float(p["last_check"].read_text().strip())
    except Exception:
        last = 0.0
    if not _pw.due_for_check(last, now):
        return
    p["last_check"].write_text(str(now))

    st = _publish_progress(gid)
    if not st or not _pw.is_stalled(st, now):
        return

    stall_min = int((now - float(st["changed_ts"])) / 60)
    pct, step = st.get("pct"), st.get("step")
    sname = tmux_session_name(gid)
    d = job_dir(gid)

    # 0.9.20: finished or waiting on OWNER is not a stall (12-01 rule).
    if _finished_or_waiting_on_OWNER(gid):
        st["changed_ts"] = now
        _pw_save(p["state"], st)
        return

    if not tmux_session_exists(sname):
        reason = "tmux session gone"
        note = f"session gone for {stall_min} min — respawned"
    elif _pane_waiting_on_permission(sname):
        log(f"task {gid}: stalled at {pct}% on a permission prompt — not auto-approved (PROJ-N)")
        st["changed_ts"] = now
        _pw_save(p["state"], st)
        _publish_progress(gid, note=f"stalled {stall_min} min on a permission prompt — not auto-approved (PROJ-N)")
        return
    else:
        reason = f"no progress for {stall_min} min"
        note = f"no progress for {stall_min} min — respawned"

    log(f"task {gid}: stalled at {pct}% ({step!r}) — {reason}; self-heal respawn")
    try:
        sid = (d / "session_id").read_text().strip() if (d / "session_id").exists() else ""
    except OSError:
        sid = ""
    try:
        park_for_limit(gid, sid, time.time() + 60,
                       f"Stalled ({reason}). Respawning to continue.", kind="max_turn")
    except Exception as e:
        log(f"task {gid}: stall respawn park failed: {e}")
        note = f"{reason} — respawn failed, will retry"
    # Restart the 20-min window so the next check gives the respawned session time.
    st["changed_ts"] = now
    _pw_save(p["state"], st)
    _publish_progress(gid, note=note)


def _check_permission_block(task: dict[str, Any]) -> None:
    """Flag a job whose tool call has had no result for PERMISSION_BLOCK_MINUTES.

    Hooks keep $JOB/pending_tools.json (PreToolUse adds, PostToolUse/Stop
    remove). A pending call older than the threshold while tmux.log is static
    (a running command redraws its spinner, a permission dialog does not) is
    reported once per call: [STATUS] "blocked on permission: <tool / command>".
    Status line only: no needs-input label, no Jira push (PROJ-N, 2026-11-30).
    Detection only.
    """
    if PERMISSION_BLOCK_MINUTES <= 0:
        return
    gid = task["gid"]
    d = job_dir(gid)
    flag = d / "permission_block_flagged.json"
    try:
        pending = json.loads((d / "pending_tools.json").read_text())
        if not isinstance(pending, dict):
            pending = {}
    except Exception:
        pending = {}
    now = time.time()
    try:
        flagged = set(json.loads(flag.read_text())) if flag.exists() else set()
    except Exception:
        flagged = set()

    if flagged and not (flagged & set(pending)):
        # Everything we flagged has finished: clear the alert state.
        flag.unlink(missing_ok=True)
        log(f"task {gid}: permission block cleared")
        return

    tl = d / "tmux.log"
    if tl.exists() and (now - tl.stat().st_mtime) < PERMISSION_BLOCK_STATIC_SECONDS:
        return  # pane still redrawing: the call is running, not waiting on a prompt
    for key, ent in sorted(pending.items(), key=lambda kv: kv[1].get("ts", now)):
        if key in flagged:
            continue
        age_min = int((now - float(ent.get("ts", now))) / 60)
        if age_min < PERMISSION_BLOCK_MINUTES:
            continue
        what = f"{ent.get('tool', 'tool')}: {ent.get('cmd', '')}".strip()[:200]
        log(f"task {gid}: blocked on permission {age_min} min: {what}")
        try:
            comment(gid, f"[STATUS] blocked on permission: {what} (waiting {age_min} min, no output). Flagging for review.")
        except Exception as e:
            log(f"task {gid}: permission-block comment failed: {e}")
            return
        flagged.add(key)
        try:
            flag.write_text(json.dumps(sorted(flagged)))
        except Exception:
            pass
        # PROJ-N decision (2026-11-30): status line only. No needs-input label,
        # no Jira push. A permission block that still happens is a watcher bug to log on PROJ-N.
        break  # one status line per sweep


def _execute_dedup_close(gid: str, op_gid: str, dup_gid: str) -> None:
    """Execute the dedup closure after OWNER approves. Called from _handle_dedup_pending."""
    # Comment on the operative that the dup was merged.
    try:
        comment(op_gid, f"[STATUS] duplicate {dup_gid} closed and merged here (approved by OWNER).")
    except Exception as e:
        log(f"dedup: comment on operative {op_gid} failed: {e}")

    if _jira_enabled and _jira:
        # Link: duplicate duplicates operative.
        try:
            _jira.create_issue_link(dup_gid, op_gid, "Duplicate")
        except Exception as e:
            log(f"dedup: Duplicate link failed: {e}")
        # Label the duplicate.
        try:
            _jira._get_client().add_label(dup_gid, "duplicate")
        except Exception as e:
            log(f"dedup: add label to {dup_gid} failed: {e}")

    # Close the duplicate.
    try:
        comment(dup_gid, f"[STATUS] closed as duplicate of {op_gid} — work continues there.")
        move_task(dup_gid, "done")
    except Exception as e:
        log(f"dedup: close duplicate {dup_gid} failed: {e}")


def _handle_dedup_pending(task: dict[str, Any]) -> bool:
    """Check if task has a pending dedup-approval request and process any new answer.

    Returns True if the task has a .dedup_pending marker (caller must return
    without further processing, whether or not an answer arrived).
    Returns False if no marker — normal flow continues.
    """
    gid = task["gid"]
    dup_pending = job_dir(gid) / ".dedup_pending"
    if not dup_pending.exists():
        return False

    try:
        parts = dup_pending.read_text().strip().split(":", 1)
        op_gid = parts[0]
        dup_gid = parts[1] if len(parts) > 1 else gid
    except Exception:
        log(f"task {gid}: .dedup_pending unreadable — clearing")
        dup_pending.unlink(missing_ok=True)
        return False

    # Scan for a new answer from OWNER since the last seen comment.
    marker = seen_marker(gid)
    last_seen = marker.read_text().strip() if marker.exists() else ""
    all_comments = list_comments(gid)
    if last_seen:
        idx = next((i for i, c in enumerate(all_comments) if c["gid"] == last_seen), -1)
        new = all_comments[idx + 1:] if idx >= 0 else all_comments
    else:
        new = all_comments

    answer_cid: str | None = None
    answer_body: str | None = None
    for c in new:
        text = (c.get("text") or "").lstrip()
        upper = text[:20].upper()
        if _is_watcher_comment(text) or _is_self_applied(c):
            continue
        if upper.startswith("[ANSWER]"):
            answer_body = text.split("]", 1)[1].strip()
        else:
            answer_body = text
        answer_cid = c["gid"]
        break  # process first answer only

    if answer_body is None:
        # No answer yet — still waiting.
        return True

    marker.write_text(answer_cid)
    dup_pending.unlink(missing_ok=True)

    body_l = answer_body.lower().strip()
    dismissing = (
        body_l.startswith(("2", "no", "keep", "dismiss"))
        or "dismiss" in body_l or "keep both" in body_l or "not a duplicate" in body_l
    )
    approved = (not dismissing) and (
        body_l.startswith(("1", "yes", "approve", "close")) or "approve close" in body_l
    )

    if approved:
        log(f"task {gid}: OWNER approved dedup close — operative={op_gid}, dup={dup_gid}")
        _execute_dedup_close(gid, op_gid, dup_gid)
        # If gid itself is NOT the duplicate, it's the operative — requeue for normal start.
        if dup_gid != gid:
            try:
                comment(gid, "[STATUS] dedup approved — re-queueing this task for normal start.")
                move_task(gid, "queued")
            except Exception as e:
                log(f"task {gid}: dedup requeue failed: {e}")
    else:
        log(f"task {gid}: OWNER dismissed dedup — moving back to Queued")
        _dedup_remember_dismissed(op_gid, dup_gid)
        try:
            comment(gid, "[STATUS] dedup dismissed — re-queueing task for normal start.")
            move_task(gid, "queued")
        except Exception as e:
            log(f"task {gid}: dedup dismiss requeue failed: {e}")

    return True


def process_waiting(task: dict[str, Any]) -> None:
    if is_taken_over(task["gid"]):
        return
    if _handle_dedup_pending(task):
        return
    _recheck_adb_auth_from_notes(task)
    _scan_action_needed(task)
    _poll_pending_kill(task)
    _try_resume_parked(task)
    _inject_new_comments(task, move_back_to_running=True)


def process_running(task: dict[str, Any]) -> None:
    """Interject-style: new comments on a Running task get piped straight into claude."""
    if is_taken_over(task["gid"]):
        return
    _recheck_adb_auth_from_notes(task)
    _scan_action_needed(task)
    _poll_pending_kill(task)
    _publish_progress(task["gid"])  # PROJ-N: keep the single [PROGRESS] line current
    _check_job_health(task)
    _check_permission_block(task)
    _enforce_max_turn(task)
    _scan_tmux_for_quota(task)
    _try_resume_parked(task)
    _inject_new_comments(task, move_back_to_running=False)


# ---------------- bridge-svc-* services registry ----------------
# Long-running services a job launches (web servers, bots, pollers) MUST be
# detached from the job's tmux so the idle reaper can tear the session down
# without taking the service with it. The canonical helper is
# scripts/start-service.sh, which writes a `bridge-svc-<name>.service`
# systemd --user unit and records it here. The reaper and the health probe
# both consult this registry: the reaper refuses to stop any registered
# unit, and the probe TCP-checks each registered port each tick.
SERVICES_REGISTRY = ROOT / "services.json"


def _read_services_registry() -> dict[str, Any]:
    try:
        return json.loads(SERVICES_REGISTRY.read_text())
    except (OSError, json.JSONDecodeError):
        return {"services": {}}


def registered_services() -> dict[str, dict[str, Any]]:
    """Return {name: entry} for every entry in the services.json registry.
    Entries missing their systemd unit on disk are dropped from the view so
    stale registrations don't trip the reaper's "don't kill unregistered
    listeners" branch forever."""
    reg = _read_services_registry()
    svcs = reg.get("services") or {}
    out: dict[str, dict[str, Any]] = {}
    unit_dir = Path(os.path.expanduser("~/.config/systemd/user"))
    for name, entry in svcs.items():
        if not isinstance(entry, dict):
            continue
        unit = entry.get("unit") or ""
        if unit and not (unit_dir / unit).exists():
            continue
        out[name] = entry
    return out


def _systemctl_user_env() -> dict[str, str]:
    """Env needed to reach the user systemd bus. The watcher runs as
    OWNER without a login session, so XDG_RUNTIME_DIR isn't set
    automatically — fill it in from the UID."""
    env = os.environ.copy()
    uid = str(os.getuid())
    env.setdefault("XDG_RUNTIME_DIR", f"/run/user/{uid}")
    env.setdefault("DBUS_SESSION_BUS_ADDRESS", f"unix:path=/run/user/{uid}/bus")
    return env


def _systemctl_user(*args: str, timeout: float = 15.0) -> tuple[int, str, str]:
    try:
        proc = subprocess.run(
            ["systemctl", "--user", *args],
            env=_systemctl_user_env(),
            capture_output=True,
            text=True,
            timeout=timeout,
        )
    except subprocess.TimeoutExpired:
        return 124, "", "systemctl --user timed out"
    except FileNotFoundError:
        return 127, "", "systemctl not found"
    return proc.returncode, (proc.stdout or "").strip(), (proc.stderr or "").strip()


def _port_listening(port: int, host: str = "127.0.0.1", timeout: float = 2.0) -> bool:
    import socket
    try:
        with socket.create_connection((host, int(port)), timeout=timeout):
            return True
    except OSError:
        return False


def _tmux_tree_pids(sname: str) -> set[int]:
    """All PIDs transitively descended from the tmux session's panes. Used
    to decide whether a TCP listener is "inside the job's tmux" (and will
    die with it) or safely parented elsewhere (systemd --user, nohup, etc)."""
    try:
        out = subprocess.check_output(
            ["tmux", "list-panes", "-s", "-t", sname, "-F", "#{pane_pid}"],
            stderr=subprocess.DEVNULL,
            text=True,
            timeout=5,
        )
    except (subprocess.CalledProcessError, FileNotFoundError, subprocess.TimeoutExpired):
        return set()
    seeds = [int(x) for x in out.split() if x.isdigit()]
    seen: set[int] = set()
    stack = list(seeds)
    while stack:
        pid = stack.pop()
        if pid in seen:
            continue
        seen.add(pid)
        try:
            kids = subprocess.check_output(
                ["pgrep", "-P", str(pid)],
                stderr=subprocess.DEVNULL,
                text=True,
                timeout=5,
            )
        except (subprocess.CalledProcessError, FileNotFoundError, subprocess.TimeoutExpired):
            kids = ""
        for k in kids.split():
            if k.isdigit():
                stack.append(int(k))
    return seen


_SS_LISTEN_RE = re.compile(r":(\d+)\s.*?pid=(\d+)")


def _tmux_tree_listeners(sname: str) -> list[dict[str, Any]]:
    """TCP listeners whose PID is inside the tmux process tree. These are
    the processes the idle reaper's tmux kill WILL take down. Registered
    bridge-svc-* services are ALREADY in systemd's user@<uid>.service cgroup
    (reparented at exec time), so they will not appear here."""
    tree = _tmux_tree_pids(sname)
    if not tree:
        return []
    try:
        out = subprocess.check_output(
            ["ss", "-tlnpH"],
            stderr=subprocess.DEVNULL,
            text=True,
            timeout=5,
        )
    except (subprocess.CalledProcessError, FileNotFoundError, subprocess.TimeoutExpired):
        return []
    result: list[dict[str, Any]] = []
    seen_pids: set[int] = set()
    for line in out.splitlines():
        m = _SS_LISTEN_RE.search(line)
        if not m:
            continue
        port, pid = int(m.group(1)), int(m.group(2))
        if pid not in tree or pid in seen_pids:
            continue
        seen_pids.add(pid)
        comm = "?"
        try:
            with open(f"/proc/{pid}/comm") as f:
                comm = f.read().strip()
        except OSError:
            pass
        result.append({"pid": pid, "port": port, "comm": comm})
    return result


def _warn_tmux_listeners_before_kill(gid: str, sname: str, reason: str) -> None:
    """Quiet [STATUS] comment if the tmux session we're about to kill has any
    TCP listener in its process tree. These listeners WILL die with the
    tmux. Not a beep — OWNER has no choice at this point — but visible so the
    failure mode gets noticed for next time."""
    try:
        listeners = _tmux_tree_listeners(sname)
    except Exception as e:
        log(f"warn-listeners: {gid} {sname}: {e}")
        return
    if not listeners:
        return
    parts = [f"pid={l['pid']} port={l['port']} cmd={l['comm']}" for l in listeners]
    msg = (
        f"[STATUS] reaper killing tmux ({reason}) but found TCP listeners "
        f"inside the session tree — these will die with it: "
        + "; ".join(parts)
        + ". Next time, launch long-running services with "
        "scripts/start-service.sh so they run under systemd --user "
        "and survive the session."
    )
    try:
        comment(gid, msg[:3500])
    except Exception as e:
        log(f"warn-listeners: comment failed for {gid}: {e}")


# Crashed service recovery: up to 3 restart attempts with backoff before
# giving up. Per-service state tracks attempt count and last attempt time.
# Backoff delays: attempt 1→10s, 2→30s, 3→90s. After 3 failures, post the
# log tail on the owning task and stop retrying until the service comes back.
_SVC_RESTART_COOLDOWN = 30.0  # kept for backward compat; superseded by backoff below
_svc_last_restart: dict[str, float] = {}
# {svc_name: {"attempts": int, "last_ts": float, "gave_up": bool}}
_svc_restart_state: dict[str, dict[str, Any]] = {}
_SVC_BACKOFF_DELAYS = (10.0, 30.0, 90.0)
_SVC_MAX_ATTEMPTS = 3


def _svc_log_tail(log_path: str, chars: int = 1500) -> str:
    """Read the last `chars` bytes of the service log file."""
    if not log_path:
        return ""
    try:
        p = Path(log_path)
        if not p.exists():
            # Fall back to journalctl for the unit
            return ""
        size = p.stat().st_size
        with p.open("rb") as f:
            f.seek(max(0, size - chars))
            return f.read(chars).decode("utf-8", errors="replace")
    except OSError:
        return ""


def _health_check_services() -> None:
    """Probe each registered bridge-svc-* and restart a crashed one.

    Up to _SVC_MAX_ATTEMPTS (3) restarts with exponential backoff
    (10 s / 30 s / 90 s). After all attempts fail, post the log tail
    directly in the owning task's Jira comment and stop retrying until
    the service comes back on its own.
    """
    svcs = registered_services()
    if not svcs:
        return
    now = time.time()
    for name, entry in svcs.items():
        port = entry.get("port")
        unit = entry.get("unit") or ""
        if not port or not unit:
            continue
        if _port_listening(int(port)):
            # Service is up — reset failure state so the next crash starts fresh.
            if name in _svc_restart_state:
                del _svc_restart_state[name]
            continue

        state = _svc_restart_state.setdefault(name, {"attempts": 0, "last_ts": 0.0, "gave_up": False})

        if state["gave_up"]:
            # Already exhausted retries; waiting for the service to self-recover.
            continue

        attempts = int(state["attempts"])
        if attempts >= _SVC_MAX_ATTEMPTS:
            state["gave_up"] = True
            log(f"health: bridge-svc {name} gave up after {_SVC_MAX_ATTEMPTS} attempts")
            gid = entry.get("task_gid") or ""
            if gid:
                log_path = entry.get("log") or ""
                tail = _svc_log_tail(log_path)
                tail_block = f"\n\nLog tail:\n```\n{tail[-1200:]}\n```" if tail else " (no log file found)"
                try:
                    comment(gid, (
                        f"[STATUS] bridge-svc {name} (port {port}) failed to restart after "
                        f"{_SVC_MAX_ATTEMPTS} attempts — giving up.{tail_block}"
                    ))
                except Exception as e:
                    log(f"health: gave-up comment failed for {gid}: {e}")
                # 0.9.14: a service death wakes the job (even if it sleeps on a wait);
                # a second identical crash (same service, same last log line, digits
                # ignored) goes to needs-input with a one-line reason.
                try:
                    last_line = re.sub(r"\d+", "", (tail.strip().splitlines() or [""])[-1])[:200] if tail else ""
                    sig_f = WORK / gid / ".svc_crash_sigs.json"
                    try:
                        sigs = json.loads(sig_f.read_text())
                    except Exception:
                        sigs = {}
                    key = f"{name}|{last_line}"
                    sigs[key] = sigs.get(key, 0) + 1
                    sig_f.write_text(json.dumps(sigs))
                    if sigs[key] >= 2 and _jira_enabled and _jira and _is_jira_key(gid):
                        _jira.add_needs_input_label(gid)
                        comment(gid, f"[STATUS] service {name} crashed twice with the same error: {last_line or 'no log'}")
                    sn = tmux_session_name(gid)
                    if tmux_session_exists(sn):
                        tmux_send(sn, f"Your service {name} (port {port}) died and failed {_SVC_MAX_ATTEMPTS} restarts. Log tail:\n{tail[-800:]}\nFix it and restart it.", press_enter=True)
                except Exception as e:
                    log(f"health: service-death wake failed for {gid}: {e}")
            continue

        # Check backoff delay for this attempt number.
        delay = _SVC_BACKOFF_DELAYS[min(attempts, len(_SVC_BACKOFF_DELAYS) - 1)]
        if now - float(state["last_ts"]) < delay:
            continue

        state["attempts"] = attempts + 1
        state["last_ts"] = now
        log(f"health: bridge-svc {name} port {port} down — attempt {attempts + 1}/{_SVC_MAX_ATTEMPTS} restart {unit}")
        rc, _, err = _systemctl_user("restart", unit, timeout=20.0)
        if rc != 0:
            log(f"health: restart {unit} failed rc={rc}: {err}")
        time.sleep(3)

        if _port_listening(int(port)):
            gid = entry.get("task_gid") or ""
            if gid:
                try:
                    comment(gid, (
                        f"[STATUS] bridge-svc {name} was down (port {port}); "
                        f"restarted (attempt {attempts + 1}) and it's back."
                    ))
                except Exception as e:
                    log(f"health: recovery comment failed for {gid}: {e}")
            # Reset state on successful recovery.
            del _svc_restart_state[name]


# ---------------- loop ----------------
HEARTBEAT_SECONDS = 300  # post a status breadcrumb at least this often while Running
WAIT_REMIND_SECONDS = int(os.environ.get("BRIDGE_WAIT_REMIND_SECONDS", "1800"))
WAIT_REMIND_MAX = int(os.environ.get("BRIDGE_WAIT_REMIND_MAX", "3"))

# Idle-without-result nudge: inject a prompt when a turn ends without a terminal marker.
# BRIDGE_NUDGE_GRACE_SECONDS — how long after the turn ends before the first nudge.
# BRIDGE_NUDGE_INTERVAL_SECONDS — gap between nudges.
# BRIDGE_NUDGE_MAX — max nudges per idle episode (0 to disable).
NUDGE_GRACE_SECONDS = int(os.environ.get("BRIDGE_NUDGE_GRACE_SECONDS", "90"))
NUDGE_INTERVAL_SECONDS = int(os.environ.get("BRIDGE_NUDGE_INTERVAL_SECONDS", "60"))
NUDGE_MAX = int(os.environ.get("BRIDGE_NUDGE_MAX", "2"))

_TERMINAL_PREFIXES: tuple[str, ...] = ("[RESULT]", "[QUESTION]", "[ACTION NEEDED]", "[ACTION_NEEDED]")
_BRIDGE_PREFIXES: tuple[str, ...] = (
    "[STATUS]", "[PROGRESS]", "[QUESTION]", "[RESULT]", "[ACTION NEEDED]", "[ACTION_NEEDED]", "[PART ", "[SUMMARY]"
)


def _find_transcript(session_id: str) -> Path | None:
    if not session_id:
        return None
    root = Path(os.path.expanduser("~/.claude/projects"))
    if not root.exists():
        return None
    matches = sorted(
        root.glob(f"**/{session_id}.jsonl"),
        key=lambda p: p.stat().st_mtime,
        reverse=True,
    )
    return matches[0] if matches else None


def _last_assistant_from_transcript(p: Path, max_chars: int = 400) -> str:
    try:
        raw = p.read_text(errors="replace")
    except OSError:
        return ""
    last = ""
    for line in raw.splitlines():
        try:
            evt = json.loads(line)
        except json.JSONDecodeError:
            continue
        msg = evt.get("message") or {}
        if msg.get("role") != "assistant":
            continue
        content = msg.get("content") or []
        parts: list[str] = []
        if isinstance(content, str):
            parts = [content]
        elif isinstance(content, list):
            for c in content:
                if isinstance(c, dict) and c.get("type") == "text":
                    parts.append(c.get("text", ""))
        text = "\n".join(p for p in parts if p).strip()
        if text:
            last = text
    if len(last) > max_chars:
        last = last[: max_chars - 1] + "…"
    return last


def _session_activity_summary(gid: str) -> str:
    """One-line summary of what the session is doing, pulled from the transcript."""
    d = WORK / gid
    stop_log = d / "stop-events.ndjson"
    tx_path: Path | None = None
    if stop_log.exists():
        try:
            last_entry = stop_log.read_text().strip().splitlines()[-1]
            evt = json.loads(last_entry)
            tp = evt.get("transcript_path")
            if tp and Path(tp).exists():
                tx_path = Path(tp)
            else:
                sid = evt.get("session_id") or evt.get("sessionId")
                if sid:
                    tx_path = _find_transcript(sid)
        except Exception:
            tx_path = None
    if tx_path is None:
        last_action = d / "last_action.txt"
        if last_action.exists():
            try:
                return last_action.read_text().strip()[:240]
            except OSError:
                pass
        return ""
    text = _last_assistant_from_transcript(tx_path, max_chars=400)
    if not text:
        return ""
    first = next((ln.strip() for ln in text.splitlines() if ln.strip()), "")
    return first[:240]


def _post_heartbeat_if_quiet(task: dict[str, Any]) -> None:
    """If this task's throttle file is older than HEARTBEAT_SECONDS, post a watcher
    [STATUS] so the task doesn't look dead when Claude is deep in a tool run."""
    gid = task["gid"]
    sname = tmux_session_name(gid)
    if not tmux_session_exists(sname):
        return
    d = job_dir(gid)
    throttle = d / "last_status_ts"
    now = time.time()
    try:
        last = float(throttle.read_text().strip()) if throttle.exists() else 0.0
    except ValueError:
        last = 0.0
    if now - last < HEARTBEAT_SECONDS:
        return
    summary = _session_activity_summary(gid)
    throttle.write_text(str(now))
    comment(gid, f"[STATUS] heartbeat: session alive. Doing: {summary or '(no recent assistant text)'}")


def _remind_waiting_if_due(task: dict[str, Any]) -> None:
    """Re-beep a Waiting task via AutoRemote.

    For Jira-backend tasks (which get immediate push via @mention on the question),
    the first AutoRemote fallback fires after 15 min (JIRA_WAIT_REMIND_SECONDS),
    once only. For Asana tasks the original WAIT_REMIND_SECONDS / WAIT_REMIND_MAX apply.
    """
    gid = task["gid"]
    if is_taken_over(gid):
        return
    # Jira tasks use shorter interval + single fallback beep
    is_jira = task.get("_jira", False)
    remind_seconds = int(os.environ.get("BRIDGE_JIRA_WAIT_REMIND_SECONDS", "900")) if is_jira else WAIT_REMIND_SECONDS
    remind_max = 1 if is_jira else WAIT_REMIND_MAX

    d = job_dir(gid)
    state_file = d / "wait_state.json"
    try:
        state = json.loads(state_file.read_text()) if state_file.exists() else {}
    except Exception:
        state = {}
    count = int(state.get("count", 0))
    last = float(state.get("last", 0.0))
    now = time.time()
    if count >= remind_max:
        return
    if now - last < remind_seconds:
        return
    sname = tmux_session_name(gid)
    alive = tmux_session_exists(sname)
    name = task.get("name") or gid
    if os.environ.get("BRIDGE_AUTOREMOTE_ENABLED", "0") == "1":
        try:
            import urllib.parse as _up
            import urllib.request as _ur
            key_file = os.environ.get("AUTOREMOTE_KEY_FILE", "$SECRETS_DIR/<secret-file>")
            if os.path.exists(key_file):
                base = Path(key_file).read_text().strip()
                if base:
                    sep = "&" if "?" in base else "?"
                    remind_label = "15-min fallback" if is_jira else f"reminder {count + 1}/{remind_max}"
                    payload = f"claude_bridge=::=question=::={name}=::=still waiting ({remind_label})"
                    url = f"{base}{sep}" + _up.urlencode({"message": payload, "ttl": "600"})
                    _ur.urlopen(url, timeout=10).read()
        except Exception as e:
            log(f"wait-remind: autoremote ping failed for {gid}: {e}")
    try:
        remind_label = "15-min fallback" if is_jira else f"reminder {count + 1}/{remind_max}"
        comment(gid, f"[STATUS] still waiting for OWNER — {remind_label}. tmux={'alive' if alive else 'gone'}.")
    except Exception as e:
        log(f"wait-remind: comment failed for {gid}: {e}")
    state_file.write_text(json.dumps({"count": count + 1, "last": now}))


def _last_OWNER_and_bridge_cid(
    comments: list[dict[str, Any]],
) -> tuple[str, str, bool]:
    """Scan a task's comment list and return a 3-tuple:
        (last_OWNER_cid, latest_non_heartbeat_bridge_cid, is_terminal)

    - last_OWNER_cid: GID of the most recent non-bridge comment (OWNER's
      comment), or "" if none.
    - latest_non_heartbeat_bridge_cid: GID of the most recent bridge comment
      that appears *after* the last OWNER comment and is NOT a watcher
      heartbeat ("[STATUS] heartbeat:"). "" if none.
    - is_terminal: True iff latest_non_heartbeat_bridge_cid is a
      [RESULT] / [QUESTION] / [ACTION NEEDED] marker.
    """
    last_OWNER_idx = -1
    for i, c in enumerate(comments):
        text = (c.get("text") or "").lstrip()
        upper = text[:30].upper()
        if not any(upper.startswith(p.upper()) for p in _BRIDGE_PREFIXES):
            last_OWNER_idx = i

    latest_bridge_cid = ""
    is_terminal = False
    for i, c in enumerate(comments):
        if last_OWNER_idx >= 0 and i <= last_OWNER_idx:
            continue
        text = (c.get("text") or "").lstrip()
        upper = text[:40].upper()
        if upper.startswith("[STATUS] HEARTBEAT"):
            continue
        if not any(upper.startswith(p.upper()) for p in _BRIDGE_PREFIXES):
            continue
        latest_bridge_cid = c["gid"]
        is_terminal = any(upper.startswith(p.upper()) for p in _TERMINAL_PREFIXES)

    last_OWNER_cid = comments[last_OWNER_idx]["gid"] if last_OWNER_idx >= 0 else ""
    return last_OWNER_cid, latest_bridge_cid, is_terminal


def _check_idle_nudge(task: dict[str, Any]) -> None:
    """Inject a prompt when Claude ends a turn without a terminal marker.

    Fires at most NUDGE_MAX times per idle episode (NUDGE_INTERVAL_SECONDS apart).
    After NUDGE_MAX nudges with no terminal marker, moves the task to Waiting for
    OWNER and sends one beep. Set BRIDGE_NUDGE_MAX=0 to disable completely.

    Not-nudged cases (guaranteed by guards):
      - is_parked or is_taken_over
      - tmux session is gone
      - No completed turn yet (stop-events.ndjson absent)
      - Claude is mid-turn (last_action.txt newer than stop-events.ndjson)
      - Latest bridge comment since last OWNER comment is a terminal marker
      - Turn ended less than NUDGE_GRACE_SECONDS ago (comment may still be in transit)
    """
    if NUDGE_MAX <= 0:
        return
    gid = task["gid"]
    if is_parked(gid) or is_taken_over(gid):
        return
    sname = tmux_session_name(gid)
    if not tmux_session_exists(sname):
        return

    d = job_dir(gid)

    # Only nudge after at least one turn has completed.
    stop_log = d / "stop-events.ndjson"
    if not stop_log.exists():
        return
    try:
        stop_mtime = stop_log.stat().st_mtime
    except OSError:
        return

    now = time.time()
    if now - stop_mtime < NUDGE_GRACE_SECONDS:
        return  # Too soon after turn end — comment may still be in transit

    # Don't nudge mid-turn (Claude is actively using tools).
    last_action = d / "last_action.txt"
    if last_action.exists():
        try:
            if last_action.stat().st_mtime > stop_mtime:
                return
        except OSError:
            pass

    # Scan comments to find the latest bridge comment and whether it's terminal.
    try:
        all_comments = list_comments(gid)
    except Exception as e:
        log(f"nudge: list_comments failed for {gid}: {e}")
        return

    _, latest_bridge_cid, is_terminal = _last_OWNER_and_bridge_cid(all_comments)

    nudge_file = d / "nudge_state.json"
    if is_terminal or not latest_bridge_cid:
        nudge_file.unlink(missing_ok=True)
        return

    # Load per-episode nudge state.
    try:
        state: dict[str, Any] = json.loads(nudge_file.read_text()) if nudge_file.exists() else {}
    except Exception:
        state = {}

    episode_cid = state.get("episode_last_bridge_cid", "")
    nudge_count = int(state.get("nudge_count", 0))
    last_nudge_ts = float(state.get("last_nudge_ts", 0.0))
    stall_posted = bool(state.get("stall_posted", False))

    # Reset if Claude has posted something new (new latest_bridge_cid).
    if episode_cid != latest_bridge_cid:
        state = {
            "episode_last_bridge_cid": latest_bridge_cid,
            "episode_start_ts": now,
            "nudge_count": 0,
            "last_nudge_ts": 0.0,
            "stall_posted": False,
        }
        nudge_count = 0
        last_nudge_ts = 0.0
        stall_posted = False

    if stall_posted:
        return

    if nudge_count >= NUDGE_MAX:
        log(f"task {gid}: idle nudge stall — {NUDGE_MAX} nudges sent, escalating to Waiting")
        try:
            comment(gid, f"[STATUS] stalled: no result after {NUDGE_MAX} nudges — moving to Waiting for OWNER.")
            move_task(gid, "waiting")
        except Exception as e:
            log(f"nudge: stall comment/move failed for {gid}: {e}")
        if os.environ.get("BRIDGE_AUTOREMOTE_ENABLED", "0") == "1":
            try:
                import urllib.parse as _up
                import urllib.request as _ur
                key_file = os.environ.get("AUTOREMOTE_KEY_FILE", "$SECRETS_DIR/<secret-file>")
                if os.path.exists(key_file):
                    base = Path(key_file).read_text().strip()
                    if base:
                        sep = "&" if "?" in base else "?"
                        tname = task.get("name") or gid
                        payload = f"claude_bridge=::=question=::={tname}=::=stalled after {NUDGE_MAX} nudges"
                        url = f"{base}{sep}" + _up.urlencode({"message": payload, "ttl": "600"})
                        _ur.urlopen(url, timeout=10).read()
            except Exception as e:
                log(f"nudge: stall beep failed for {gid}: {e}")
        state["stall_posted"] = True
        nudge_file.write_text(json.dumps(state))
        return

    # Interval check (skip if too soon after previous nudge).
    if nudge_count > 0 and now - last_nudge_ts < NUDGE_INTERVAL_SECONDS:
        return

    # Inject the nudge into the live tmux session.
    nudge_text = (
        "You went idle without posting [RESULT], [QUESTION] or [ACTION NEEDED]. "
        "Post one now: the result with evidence, or the exact question/action you need from OWNER."
    )
    try:
        tmux_send(sname, nudge_text, press_enter=True)
        log(f"task {gid}: idle nudge #{nudge_count + 1}/{NUDGE_MAX} injected into {sname}")
    except Exception as e:
        log(f"nudge: tmux_send failed for {gid}: {e}")
        return

    state["nudge_count"] = nudge_count + 1
    state["last_nudge_ts"] = now
    nudge_file.write_text(json.dumps(state))


def _has_result_comment(gid: str) -> bool:
    try:
        for c in list_comments(gid):
            text = (c.get("text") or "").lstrip().upper()
            if text.startswith("[RESULT]"):
                return True
    except Exception:
        pass
    return False


def reap_sessions() -> None:
    """Housekeeping on every tick. Round-2 rules:
      - Waiting sessions are never reaped. They re-beep up to WAIT_REMIND_MAX times.
      - Running with no tmux: if a real [RESULT] comment exists → Done; else Failed.
      - User rename [KILLED] or task completed → kill tmux + Failed.
      - Orphan tmux (task not in Queued/Running/Waiting) → kill tmux.
      - Idle-TTL kill applies ONLY to Running (never Waiting), and skips tasks with
        a live [RESULT] waiting to be processed.
    """
    live = set(tmux_list_bridge_sessions())
    try:
        running_tasks = list_tasks_in_section("running")
        waiting_tasks = list_tasks_in_section("waiting")
        queued_tasks = list_tasks_in_section("queued")
        suspended_tasks = list_tasks_in_section("suspended")
    except Exception as e:
        log(f"reap: Asana list failed: {e}")
        return

    # Ownership contract: never let reap move, kill, comment on, or heartbeat
    # a task belonging to the other watcher. Filter on tag only here — the
    # Queued-only grace/claim rules don't apply to reap, they're about the
    # pickup race. For reap, section_key=None gives us tag-only semantics.
    running_tasks = [t for t in running_tasks if not is_other_machine_task(t)]
    waiting_tasks = [t for t in waiting_tasks if not is_other_machine_task(t)]
    queued_tasks = [t for t in queued_tasks if not is_other_machine_task(t)]
    suspended_tasks = [t for t in suspended_tasks if not is_other_machine_task(t)]

    expected: dict[str, dict[str, Any]] = {}
    # Suspended tasks count as "expected" so their tmux (if any) isn't reaped.
    for t in running_tasks + waiting_tasks + queued_tasks + suspended_tasks:
        if not t.get("completed"):
            expected[t["gid"]] = t
    # Also include Jira tasks so their sessions aren't reaped as orphans.
    if _jira_enabled and _jira:
        try:
            for section_key in ("running", "waiting", "queued"):
                for t in _jira.list_issues_in_section(section_key):
                    if not t.get("completed"):
                        expected[t["gid"]] = t
        except Exception as _jira_reap_err:
            log(f"reap: jira section query failed: {_jira_reap_err}")

    # a) Running but tmux is gone: use [RESULT] presence as the Done signal.
    for t in running_tasks:
        gid = t["gid"]
        if is_taken_over(gid):
            continue
        sname = tmux_session_name(gid)
        if sname in live:
            continue
        if is_parked(gid):
            # Parked for a usage/spend limit — tmux will be respawned when the
            # reset deadline passes. Don't Fail it just because tmux is gone.
            continue
        if _has_result_comment(gid):
            log(f"reap: task {gid} Running but tmux gone + [RESULT] seen → Done")
            _run_restore_script(gid, "normal end ([RESULT] + tmux gone)")
            try:
                move_task(gid, "done")
            except Exception as e:
                log(f"reap: Done move failed for {gid}: {e}")
        else:
            # Before counting as a crash, check whether the last tmux output
            # shows a quota error — if so, park for the reset window instead
            # of burning a strike.
            _tail = ""
            _tail_log = job_dir(gid) / "tmux.log"
            if _tail_log.exists():
                try:
                    _sz = _tail_log.stat().st_size
                    with _tail_log.open("rb") as _f:
                        _f.seek(max(0, _sz - 8192))
                        _tail = _f.read(8192).decode("utf-8", errors="replace")
                except OSError:
                    pass
            if _tail and SPEND_LIMIT_RE.search(_tail):
                log(f"reap: task {gid} tmux gone + quota error in log — parking for reset (no strike)")
                _apply_quota_park(gid, _tail)
            else:
                # Unexpected end (crash / reboot / API error). Park for a short
                # window + respawn with --resume, counted as a strike. The 4th
                # strike in a row fails the job. The Stop hook resets the counter
                # when a real [RESULT] is posted.
                n = _bump_unexpected_end(gid)
                log(f"reap: task {gid} Running but tmux gone + no [RESULT] (strike {n}/4)")
                if n >= 4:
                    _run_restore_script(gid, "tmux gone without [RESULT] (4th strike)")
                    try:
                        comment(gid, "[STATUS] 4th unexpected session end in a row — moving to Failed. Re-queue to try again.")
                        move_task(gid, "failed")
                    except Exception as e:
                        log(f"reap: Failed move failed for {gid}: {e}")
                    _reset_unexpected_ends(gid)
                else:
                    try:
                        sid_path = job_dir(gid) / "session_id"
                        sid = sid_path.read_text().strip() if sid_path.exists() else ""
                    except OSError:
                        sid = ""
                    park_for_limit(
                        gid,
                        sid,
                        time.time() + 60,
                        f"Unexpected session end (crash / reboot / API error) — strike {n}/4.",
                        kind="unexpected_end",
                    )
                    try:
                        comment(gid, f"[STATUS] Paused - unexpected session end (strike {n}/4). Respawning with --resume shortly.")
                    except Exception as e:
                        log(f"reap: paused comment failed for {gid}: {e}")

    # a2) Jira In Progress tasks with no tmux — mirrors Asana section a).
    # Only applies to tasks the bridge actually started (job_dir must exist).
    if _jira_enabled and _jira:
        try:
            jira_running = _jira.list_issues_in_section("running")
        except Exception as _jira_run_err:
            jira_running = []
            log(f"reap: jira running list failed: {_jira_run_err}")
        for t in jira_running:
            if t.get("completed"):
                continue
            gid = t["gid"]
            if not (job_dir(gid) / "job.json").exists():
                continue  # migrated/manual task; bridge never started a session
            if is_taken_over(gid):
                continue
            sname = tmux_session_name(gid)
            if sname in live:
                continue
            if is_parked(gid):
                continue
            d_for_anchor = job_dir(gid)
            if (d_for_anchor / "done_comment_anchor").exists():
                # Task was previously Done (anchor written) but re-opened without a
                # new bridge session spawning (e.g. OWNER manually moved to In Progress).
                # Don't auto-Done — let the done-watch or OWNER handle next steps.
                pass
            elif _has_result_comment(gid):
                log(f"reap: Jira {gid} In Progress + tmux gone + [RESULT] seen → Done")
                _run_restore_script(gid, "normal end ([RESULT] + tmux gone)")
                move_task(gid, "done")  # bridge's move_task also writes done_comment_anchor
            else:
                _tail = ""
                _tail_log = job_dir(gid) / "tmux.log"
                if _tail_log.exists():
                    try:
                        _sz = _tail_log.stat().st_size
                        with _tail_log.open("rb") as _f:
                            _f.seek(max(0, _sz - 8192))
                            _tail = _f.read(8192).decode("utf-8", errors="replace")
                    except OSError:
                        pass
                if _tail and SPEND_LIMIT_RE.search(_tail):
                    log(f"reap: Jira {gid} tmux gone + quota error in log — parking for reset (no strike)")
                    _apply_quota_park(gid, _tail)
                else:
                    n = _bump_unexpected_end(gid)
                    log(f"reap: Jira {gid} In Progress + tmux gone + no [RESULT] (strike {n}/4)")
                    if n >= 4:
                        _run_restore_script(gid, "tmux gone without [RESULT] (4th strike)")
                        try:
                            comment(gid, "[STATUS] 4th unexpected session end in a row — moving to Failed. Re-queue to try again.")
                            _jira.move_task(gid, "failed")
                        except Exception as e:
                            log(f"reap: Jira Failed move failed for {gid}: {e}")
                        _reset_unexpected_ends(gid)
                    else:
                        try:
                            sid_path = job_dir(gid) / "session_id"
                            sid = sid_path.read_text().strip() if sid_path.exists() else ""
                        except OSError:
                            sid = ""
                        park_for_limit(
                            gid,
                            sid,
                            time.time() + 60,
                            f"Unexpected session end (crash / reboot / API error) — strike {n}/4.",
                            kind="unexpected_end",
                        )
                        try:
                            comment(gid, f"[STATUS] Paused - unexpected session end (strike {n}/4). Respawning with --resume shortly.")
                        except Exception as e:
                            log(f"reap: Jira paused comment failed for {gid}: {e}")

    # b) User flagged task as killed by rename or by marking completed.
    for t in list(running_tasks) + list(waiting_tasks):
        gid = t["gid"]
        name = t.get("name") or ""
        sname = tmux_session_name(gid)
        if not tmux_session_exists(sname):
            continue
        if t.get("completed") or "[KILLED]" in name.upper() or name.strip().upper().endswith("KILL"):
            _kill_task(gid, f"user marked task: {name!r}")

    # c) Orphan tmux sessions and idle-TTL kill — Running only.
    waiting_gids = {t["gid"] for t in waiting_tasks}
    # Also protect Jira "Waiting on OWNER" tasks from idle-TTL kill (PROJ-N: they were
    # added to expected but not to waiting_gids, so idle-TTL fired and moved them to Done).
    if _jira_enabled and _jira:
        try:
            for _t in _jira.list_issues_in_section("waiting"):
                if not _t.get("completed"):
                    waiting_gids.add(_t["gid"])
        except Exception as _e:
            log(f"reap: jira waiting list for waiting_gids failed: {_e}")
    # Build a reverse map tmux-session-name -> task gid so br-* sessions resolve
    # to the task they belong to via the persisted work/<gid>/tmux_name file.
    sname_to_gid: dict[str, str] = {}
    for gid_candidate in expected:
        try:
            sn = tmux_session_name(gid_candidate)
            sname_to_gid[sn] = gid_candidate
        except Exception:
            pass
    now = time.time()
    for sname in live:
        gid = sname_to_gid.get(sname, "")
        if not gid:
            # Legacy bridge-<gid> fallback for sessions that pre-date the
            # persisted-name file.
            if sname.startswith("bridge-"):
                gid = sname.split("bridge-", 1)[-1]
        if gid in waiting_gids:
            # Never reap a Waiting session. The wait-reminder handles beeps.
            continue
        if gid and is_parked(gid):
            # Usage-limit park: keep the tmux alive until _try_resume_parked
            # hits the reset deadline. Skipping the idle-TTL check here is the
            # whole point of the park state.
            continue
        if not gid or gid not in expected:
            log(f"reap: task {gid or '?'} not in expected set — killing {sname}")
            tmux_kill(sname)
            continue
        d = job_dir(gid) if (WORK / gid).exists() else None
        tmux_log = (d / "tmux.log") if d else None
        job_file = (d / "job.json") if d else None
        if tmux_log and tmux_log.exists():
            last_mtime = tmux_log.stat().st_mtime
        elif job_file and job_file.exists():
            last_mtime = job_file.stat().st_mtime
        else:
            continue
        if now - last_mtime > IDLE_TTL and _has_unseen_human_comment(gid):
            # A new instruction arrived (PROJ-N, 2026-11-27: reaped 26 s after one).
            # Reset the clock; the inject path delivers the comment.
            log(f"reap: {sname} idle but has unseen human comment — resetting idle clock, not killing")
            _touch_idle_clock(gid)
            continue
        if now - last_mtime > IDLE_TTL:
            # Resumable stop: keep session_id for a potential --resume.
            log(f"reap: {sname} idle > {IDLE_TTL}s — killing")
            # Detach-safety audit: warn OWNER if the session had TCP
            # listeners that aren't registered as bridge-svc-*. They'll die
            # with the tmux — exactly the br-<NAME>-map-#1 failure mode.
            _warn_tmux_listeners_before_kill(gid, sname, f"idle-TTL {IDLE_TTL}s")
            _run_restore_script(gid, "idle-TTL reap")
            # A job that posted a [RESULT] and is just waiting idle should
            # be marked Done, not Failed. The OWNER idle reaper was
            # wrongly failing finished jobs whose Stop-hook section move
            # didn't land (Asana error, or [RESULT] came from an interject).
            # An open question (needs-input label) means OWNER hasn't answered
            # yet — leave it in To Do rather than burying it in Failed/Done.
            _has_open_question = False
            if _jira_enabled and _jira and _is_jira_key(gid):
                try:
                    _has_open_question = _jira.has_needs_input_label(gid)
                except Exception as _e:
                    log(f"reap: has_needs_input_label failed for {gid}: {_e}")
            if _has_open_question:
                try:
                    comment(gid, f"[STATUS] idle timeout ({IDLE_TTL}s) — open question pending; leaving in To Do with needs-input so it isn't lost.")
                    move_task(gid, "queued")
                except Exception as e:
                    log(f"reap: To Do move (open question) failed for {gid}: {e}")
            elif _has_result_comment(gid):
                try:
                    comment(gid, f"[STATUS] idle timeout ({IDLE_TTL}s) — session already posted [RESULT]; moving to Done.")
                    move_task(gid, "done")
                except Exception as e:
                    log(f"reap: Done move failed for {gid}: {e}")
            else:
                # Never leave a reaped In Progress job silent or in Failed: park it so
                # the next comment respawns a session (resume, or fresh seeded when the
                # session id is empty), and raise needs-input so OWNER is alerted.
                try:
                    try:
                        sid = (job_dir(gid) / "session_id").read_text().strip()
                    except OSError:
                        sid = ""
                    park_for_limit(gid, sid, time.time() + 365 * 86400,
                                   "Idle-TTL reap — respawns on the next comment.", kind="unexpected_end")
                    comment(gid, f"[STATUS] idle timeout ({IDLE_TTL}s) — session reaped. A new comment on this issue will start a fresh session automatically (no re-queue needed). Needs your input.")
                    if _jira_enabled and _jira and _is_jira_key(gid):
                        _jira.add_needs_input_label(gid)
                except Exception as e:
                    log(f"reap: idle-park failed for {gid}: {e}")
            tmux_kill(sname)

    # d) 5-minute heartbeat for every live Running task.
    for t in running_tasks:
        if is_taken_over(t["gid"]):
            continue
        try:
            _post_heartbeat_if_quiet(t)
        except Exception as e:
            log(f"reap: heartbeat failed for {t['gid']}: {e}")

    # e) Re-beep Waiting tasks every WAIT_REMIND_SECONDS.
    for t in waiting_tasks:
        try:
            _remind_waiting_if_due(t)
        except Exception as e:
            log(f"reap: wait-remind failed for {t['gid']}: {e}")

    # f) Idle-without-result nudge for every live Running task.
    for t in running_tasks:
        if is_taken_over(t["gid"]):
            continue
        try:
            _check_idle_nudge(t)
        except Exception as e:
            log(f"reap: idle nudge check failed for {t['gid']}: {e}")
        try:
            _check_respawn_stuck(t["gid"])
        except Exception as e:
            log(f"reap: respawn-stuck check failed for {t['gid']}: {e}")


# Heartbeat file read by the external watchdog timer. If this file is older
# than ~5 min the watchdog beeps OWNER via AutoRemote, independent of this
# process. Written once per loop tick.
HEARTBEAT_FILE = ROOT / "bridge.heartbeat"


def _touch_heartbeat() -> None:
    try:
        HEARTBEAT_FILE.write_text(str(int(time.time())))
    except Exception as e:
        log(f"heartbeat write failed: {e}")


def restart_self(reason: str = "") -> None:
    """Restart the watcher via the narrow NOPASSWD sudoers rule.

    Never SIGHUP, never self-kill. systemd restarts us under the Restart=always
    policy; tmux sessions survive because the unit uses KillMode=process so
    only this PID is terminated, not the whole cgroup.
    """
    log(f"restart_self: requesting sudo systemctl restart ({reason or 'no reason'})")
    try:
        subprocess.Popen(
            ["sudo", "-n", "/usr/bin/systemctl", "restart", "claude-code-bridge.service"],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            start_new_session=True,
        )
    except Exception as e:
        log(f"restart_self failed: {e}")


def _bootstrap_with_backoff() -> None:
    """Call refresh_sections() with capped backoff so a cold boot without
    network does not thrash restart loops. Loop forever: systemd Restart=always
    is a safety net, but staying inside the process on transient network drops
    is cheaper than respawning."""
    delay = 10
    while True:
        try:
            refresh_sections()
            return
        except Exception as e:
            log(f"bootstrap: refresh_sections failed ({type(e).__name__}: {e}); retry in {delay}s")
            _touch_heartbeat()
            time.sleep(delay)
            delay = min(delay * 2, 120)


PAUSED_FILE = ROOT / "PAUSED"


def is_paused() -> bool:
    """If PAUSED exists at the project root, the watcher skips pickup of new
    Queued tasks. Running / Waiting handling is unaffected — existing sessions
    keep receiving comments, pings, and reap passes. Lift pause by deleting
    the file (no restart needed)."""
    return PAUSED_FILE.exists()


def _any_task_parked() -> bool:
    """True iff any job folder has a .parked.json. Used by the pickup loop
    to skip starting new tasks while a usage limit is active anywhere —
    piling new work on top of a pending reset would just burn through the
    pass as soon as it unlocks."""
    try:
        for job in WORK.iterdir():
            try:
                if (job / ".parked.json").exists():
                    return True
            except OSError:
                continue
    except OSError:
        pass
    return False


def _paused_reason() -> str:
    """Return the first line of PAUSED (if any), for the claim comment."""
    try:
        return PAUSED_FILE.read_text().splitlines()[0][:200]
    except (OSError, IndexError):
        return ""


def _process_webhook_signals() -> None:
    """Process tasks immediately signaled by the Jira webhook receiver.

    The webhook receiver (webhook_receiver.py, port 8788) writes
    WORK/<issue_key>/.webhook_signal when the Jira automation POSTs a
    notification that OWNER has answered. We pick that up here on the very
    next poll tick (≤5 s) and call process_waiting() without waiting for the
    full waiting-section JQL query to run.

    OWNER path only. FPGA3 uses the claude-input label poll below.
    """
    if not (_jira_enabled and _jira):
        return
    try:
        for job_path in WORK.iterdir():
            if not job_path.is_dir():
                continue
            signal_file = job_path / ".webhook_signal"
            if not signal_file.exists():
                continue
            issue_key = job_path.name
            if not _is_jira_key(issue_key):
                signal_file.unlink(missing_ok=True)
                continue
            try:
                signal_file.unlink(missing_ok=True)
            except OSError:
                pass
            log(f"webhook signal: {issue_key} — processing immediately")
            try:
                t = _jira.get_issue(issue_key)
                if (
                    not t.get("completed")
                    and not _jira.is_other_machine_task(t)
                ):
                    process_waiting(t)
            except Exception as e:
                log(f"webhook signal: processing {issue_key} failed: {e}")
    except OSError:
        pass


# Tracks last time we ran the claude-input label fast-path.
_CLAUDE_INPUT_LAST_CHECK: float = 0.0
_CLAUDE_INPUT_INTERVAL = 15  # seconds


def _process_claude_input_tasks() -> None:
    """Fast-path: poll for Jira issues with 'claude-input' label every 15 s.

    The Jira automation adds 'claude-input' when OWNER comments on an issue
    that had 'needs-input'. We remove the label immediately on pickup to prevent
    double-processing, then call process_waiting() just like the normal path.

    Why both paths?
    - OWNER: webhook is the primary fast path; this is a belt-and-suspenders
      fallback in case a webhook delivery fails (Jira retries, but we don't want
      to wait minutes).
    - FPGA3: work network has no inbound access, so the webhook can't reach it.
      This label poll IS the fast path there (15 s vs the normal tick cadence).
    """
    global _CLAUDE_INPUT_LAST_CHECK
    if not (_jira_enabled and _jira):
        return
    now = time.time()
    if now - _CLAUDE_INPUT_LAST_CHECK < _CLAUDE_INPUT_INTERVAL:
        return
    _CLAUDE_INPUT_LAST_CHECK = now
    try:
        tasks = _jira.list_claude_input_issues()
    except Exception as e:
        log(f"claude-input poll: list failed: {e}")
        return
    for t in tasks:
        if t.get("completed"):
            continue
        if _jira.is_other_machine_task(t):
            continue
        gid = t["gid"]
        # Remove the label FIRST so a concurrent webhook or second tick doesn't
        # double-process, even if process_waiting fails.
        try:
            _jira.remove_claude_input_label(gid)
        except Exception as e:
            log(f"claude-input poll: remove label {gid} failed: {e}")
        log(f"claude-input poll: found {gid} — calling process_waiting")
        try:
            process_waiting(t)
        except Exception as e:
            log(f"claude-input poll: process_waiting {gid} failed: {e}")


_ON_DEMAND_LAST = 0.0
_MCP_REAP_LAST = 0.0
_MCP_ORPHAN_RE = re.compile(r"graphifyy/bin/|phone-adb-mcp|tasker-mcp|markitdown|mcp-server-|hermes.*mcp|kiwi.*mcp|google-flights")


def _reap_orphan_mcp() -> None:
    """MCP helpers must exit with their session. Kill ones whose claude parent is gone
    (reparented to init) and that are older than 10 min. Every 5 min."""
    global _MCP_REAP_LAST
    if time.time() - _MCP_REAP_LAST < 300:
        return
    _MCP_REAP_LAST = time.time()
    try:
        out = subprocess.run(["ps", "-u", str(os.getuid()), "-o", "pid=,ppid=,etimes=,args="], capture_output=True, text=True, timeout=20).stdout
        killed = []
        for line in out.splitlines():
            parts = line.split(None, 3)
            if len(parts) < 4:
                continue
            pid, ppid, et, args = int(parts[0]), int(parts[1]), int(parts[2]), parts[3]
            if ppid == 1 and et > 600 and _MCP_ORPHAN_RE.search(args):
                try:
                    os.kill(pid, 15)
                    killed.append(pid)
                except OSError:
                    pass
        if killed:
            log(f"mcp-reap: terminated orphan MCP helpers {killed}")
    except Exception as e:
        log(f"mcp-reap failed: {e}")


def _on_demand_reap() -> None:
    """Every ~60 s: stop on-demand heavy services nobody uses (see ~/bin/on-demand)."""
    global _ON_DEMAND_LAST
    if time.time() - _ON_DEMAND_LAST < 60:
        return
    _ON_DEMAND_LAST = time.time()
    try:
        r = subprocess.run([os.path.expanduser("~/bin/on-demand"), "reap"], capture_output=True, text=True, timeout=120)
        if r.stdout.strip():
            log(f"on-demand: {r.stdout.strip()}")
    except Exception as e:
        log(f"on-demand reap failed: {e}")


def _jira_poll_tick() -> None:
    """One poll tick for Jira issues. Called from the main loop when Jira is enabled."""
    _on_demand_reap()
    _reap_orphan_mcp()
    if not (_jira_enabled and _jira):
        return
    # Fast paths: webhook signal files (OWNER) and claude-input label (all watchers).
    # Run before the full section scans so an answer lands in claude within seconds.
    _process_webhook_signals()
    _process_claude_input_tasks()
    try:
        try:
            _self_apply_tick()
        except Exception as e:
            log(f"self-apply tick failed: {e}")
        # Queued (To Do) → start new jobs
        if not is_paused() and not _any_task_parked():
            for t in _jira.list_issues_in_section("queued"):
                if t.get("completed"):
                    continue
                if _jira.is_other_machine_task(t):
                    continue
                if _todo_is_held(t["gid"]):
                    continue  # To Do = HOLD for previously-claimed issues (0.9.13)
                start_job(t)
        # Waiting → inject new OWNER comments
        for t in _jira.list_issues_in_section("waiting"):
            if t.get("completed"):
                continue
            process_waiting(t)
            if not _jira.is_other_machine_task(t):
                try:
                    _check_respawn_stuck(t["gid"])
                except Exception as e:
                    log(f"jira: ack check failed for {t['gid']}: {e}")
        # Running → inject interjected comments; also recover orphan tasks
        # (tasks moved to In Progress directly, bypassing the Queued pickup).
        running_tasks = _jira.list_issues_in_section("running")
        has_orphan = False
        for t in running_tasks:
            if t.get("completed"):
                continue
            if _jira.is_other_machine_task(t):
                continue
            gid = t["gid"]
            jd = job_dir(gid)
            if not jd.is_dir() or not (jd / "job.json").exists():
                # No session for this In Progress task. Before treating it as a new
                # orphan, check whether a tmux session already exists (e.g. done-watch
                # just respawned it). If so, write job.json and fall through to
                # process_running to avoid a competing start_job call.
                _orphan_sname = tmux_session_name(gid)
                if tmux_session_exists(_orphan_sname):
                    log(f"jira: In Progress task {gid} has no job.json but tmux exists — writing job.json and processing as running")
                    jd.mkdir(parents=True, exist_ok=True)
                    (jd / "job.json").write_text(json.dumps(t, indent=2))
                    process_running(t)
                else:
                    has_orphan = True
                    log(f"jira: In Progress task {gid} has no job session — starting orphan session")
                    start_job(t)
            else:
                process_running(t)
            # 0.9.17: the ACK / stuck check used to run only in the Asana reap
            # pass, so it never fired for Jira jobs.
            try:
                _check_respawn_stuck(gid)
            except Exception as e:
                log(f"jira: ack check failed for {gid}: {e}")
        # Watchdog: if running tasks exist but no job started in _JIRA_NO_CLAIM_WATCHDOG
        # seconds (and we've never started any), log a warning comment.
        if running_tasks and _last_jira_job_start == 0:
            # First tick after startup — set the baseline so we don't fire spuriously.
            pass
        elif has_orphan and _last_jira_job_start > 0 and time.time() - _last_jira_job_start > _JIRA_NO_CLAIM_WATCHDOG:
            log(f"jira watchdog: orphan In Progress task present, last job start was >{_JIRA_NO_CLAIM_WATCHDOG}s ago")
    except Exception as e:
        log(f"jira poll tick error: {type(e).__name__}: {e}")
    # Done-watch: scan Done issues for new human comments and reopen if found.
    try:
        _poll_done_issues_for_comments()
    except Exception as e:
        log(f"done-watch poll error: {type(e).__name__}: {e}")


def loop() -> None:
    _touch_heartbeat()
    _bootstrap_with_backoff()
    try:
        _startup_wake_sweep()
    except Exception as _e:
        log(f"startup sweep error: {_e}")
    if _jira_enabled:
        log(f"bridge watching Jira project {os.environ.get('BRIDGE_JIRA_PROJECT_KEY', 'AR')} (parallel to Asana)")
    log(f"bridge watching project {PROJECT_GID}, sections {SECTIONS}")
    ensure_announcer()
    last_reap = 0.0
    last_announce_check = 0.0
    last_svc_health = 0.0
    while True:
        try:
            _touch_heartbeat()
            if is_paused():
                # Log once per minute while paused so bridge.log makes the
                # state obvious — but never block running-session work.
                if int(time.time()) % 60 < POLL:
                    log(f"PAUSED file present at {PAUSED_FILE} — skipping Queued pickup")
            elif _any_task_parked():
                # Usage limit is active on at least one task. Starting new
                # jobs now would just burn through the reset as soon as it
                # unlocks. Existing sessions keep running (the park logic
                # handles their resume).
                if int(time.time()) % 60 < POLL:
                    log("usage-limit park active on at least one task — skipping Queued pickup until reset")
            else:
                for t in list_tasks_in_section("queued"):
                    if t.get("completed"):
                        continue
                    if is_other_machine_task(t, section_key="queued"):
                        continue
                    # Explicit `wait for: <gid>[, <gid>...]` ordering. Never
                    # inferred: only applies when a task body or OWNER
                    # comment carries the line.
                    if not _wait_for_satisfied(t):
                        continue
                    if _todo_is_held(t["gid"]):
                        continue  # To Do = HOLD (0.9.13)
                    start_job(t)
            for t in list_tasks_in_section("waiting"):
                if t.get("completed"):
                    continue
                if is_other_machine_task(t, section_key="waiting"):
                    continue
                process_waiting(t)
            # Interject support: new user comments on Running tasks also land in the session
            for t in list_tasks_in_section("running"):
                if t.get("completed"):
                    continue
                if is_other_machine_task(t, section_key="running"):
                    continue
                process_running(t)
            # Jira parallel backend poll
            _jira_poll_tick()
            now = time.time()
            if now - last_reap > 60:
                reap_sessions()
                try:
                    _reap_long_idle_sessions()
                except Exception as e:
                    log(f"long-idle reap failed: {e}")
                last_reap = now
            if now - last_announce_check > 120:
                ensure_announcer()
                last_announce_check = now
            if now - last_svc_health > 120:
                try:
                    _health_check_services()
                except Exception as e:
                    log(f"svc health check error: {type(e).__name__}: {e}")
                last_svc_health = now
        except Exception as e:
            log(f"loop error: {type(e).__name__}: {e}")
        time.sleep(POLL)


def _sigterm(*_: Any) -> None:
    log("received SIGTERM, exiting (Restart=always will respawn us)")
    sys.exit(0)


if __name__ == "__main__":
    signal.signal(signal.SIGTERM, _sigterm)
    WORK.mkdir(parents=True, exist_ok=True)
    loop()
