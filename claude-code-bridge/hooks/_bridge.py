"""Shared helpers for bridge hooks.

Hooks run inside the Claude Code process. They read JSON on stdin, look at
$BRIDGE_TASK_GID, and (if set) post an Asana comment + ping the phone via
AutoRemote. If $BRIDGE_TASK_GID is unset, hooks exit 0 silently so normal
non-bridge Claude Code sessions are unaffected.

When BRIDGE_BACKEND=jira (set for Jira-originated tasks), comment() and
move_to_section() route to Jira instead of Asana.
"""
from __future__ import annotations

import json
import os
import sys
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any

ASANA_BASE = "https://tracker.example.net/api/1.0"


def _is_jira_backend() -> bool:
    return os.environ.get("BRIDGE_BACKEND", "").lower() == "jira"


def _jira_comment(text: str) -> None:
    """Post a comment to a Jira issue (Jira-backend sessions only)."""
    issue_key = os.environ.get("BRIDGE_JIRA_ISSUE_KEY") or os.environ.get("BRIDGE_TASK_GID", "")
    if not issue_key:
        return
    base_url = os.environ.get("JIRA_BASE_URL", "")
    email = os.environ.get("JIRA_EMAIL", "")
    token = os.environ.get("JIRA_API_TOKEN", "")
    if not (base_url and email and token):
        print("bridge-hook: Jira env vars missing (JIRA_BASE_URL/JIRA_EMAIL/JIRA_API_TOKEN)", file=sys.stderr)
        return
    import base64
    auth = base64.b64encode(f"{email}:{token}".encode()).decode()
    # Build ADF for the comment
    adf = _simple_adf(text)
    url = f"{base_url.rstrip('/')}/rest/api/3/issue/{issue_key}/comment"
    body = json.dumps({"body": adf}).encode()
    req = urllib.request.Request(url, data=body, method="POST", headers={
        "Authorization": f"Basic {auth}",
        "Content-Type": "application/json",
        "Accept": "application/json",
    })
    try:
        urllib.request.urlopen(req, timeout=15).read()
    except Exception as e:
        print(f"bridge-hook: jira comment failed: {e}", file=sys.stderr)


def _jira_transition(status_name: str) -> None:
    """Transition a Jira issue to a status (Jira-backend sessions only)."""
    issue_key = os.environ.get("BRIDGE_JIRA_ISSUE_KEY") or os.environ.get("BRIDGE_TASK_GID", "")
    if not issue_key:
        return
    base_url = os.environ.get("JIRA_BASE_URL", "")
    email = os.environ.get("JIRA_EMAIL", "")
    token = os.environ.get("JIRA_API_TOKEN", "")
    if not (base_url and email and token):
        return
    import base64
    auth = base64.b64encode(f"{email}:{token}".encode()).decode()
    headers = {
        "Authorization": f"Basic {auth}",
        "Accept": "application/json",
        "Content-Type": "application/json",
    }
    base = base_url.rstrip("/")
    # Fetch transitions
    try:
        req = urllib.request.Request(
            f"{base}/rest/api/3/issue/{issue_key}/transitions",
            headers=headers,
        )
        data = json.loads(urllib.request.urlopen(req, timeout=10).read())
        transitions = data.get("transitions") or []
    except Exception as e:
        print(f"bridge-hook: jira get-transitions failed: {e}", file=sys.stderr)
        return
    target = status_name.lower()
    t_id = next(
        (t["id"] for t in transitions if (t.get("to") or {}).get("name", "").lower() == target),
        None,
    )
    if not t_id:
        return
    try:
        body = json.dumps({"transition": {"id": t_id}}).encode()
        req = urllib.request.Request(
            f"{base}/rest/api/3/issue/{issue_key}/transitions",
            data=body, method="POST", headers=headers,
        )
        urllib.request.urlopen(req, timeout=10).read()
    except Exception as e:
        print(f"bridge-hook: jira transition failed: {e}", file=sys.stderr)


def _simple_adf(text: str) -> dict:
    """Minimal ADF for a plain-text Jira comment."""
    paragraphs = text.split("\n\n")
    content = []
    for para in paragraphs:
        lines = para.split("\n")
        inline = []
        for i, line in enumerate(lines):
            if line:
                inline.append({"type": "text", "text": line})
            if i < len(lines) - 1:
                inline.append({"type": "hardBreak"})
        if inline:
            content.append({"type": "paragraph", "content": inline})
    return {"version": 1, "type": "doc", "content": content or [{"type": "paragraph", "content": []}]}


def is_bridge_session() -> bool:
    return bool(os.environ.get("BRIDGE_TASK_GID"))


def task_gid() -> str:
    return os.environ["BRIDGE_TASK_GID"]


def task_name() -> str:
    return os.environ.get("BRIDGE_TASK_NAME", task_gid())


def asana_token() -> str | None:
    tok = os.environ.get("BRIDGE_ASANA_TOKEN")
    if tok:
        return tok
    env_file = os.environ.get("BRIDGE_ENV_FILE", "/path/to/home/claude-code-bridge/bridge.env")
    try:
        for line in Path(env_file).read_text().splitlines():
            if line.startswith("ASANA_TOKEN="):
                return line.split("=", 1)[1].strip()
    except OSError:
        pass
    return None


COMMENT_CHUNK = 15000  # Asana renders comments cleanly below ~20k; keep headroom


_MASK_PLACEHOLDER = "***SECRET***"


def _secret_mask_values() -> list[str]:
    """Load the injected-secret values the watcher staged for this job. Never
    cached longer than a single hook invocation — hooks are short-lived."""
    jd = os.environ.get("BRIDGE_JOB_DIR")
    if not jd:
        return []
    try:
        p = Path(jd) / ".secret_values_mask"
        if not p.exists():
            return []
        return [ln for ln in p.read_text().splitlines() if len(ln) >= 8]
    except OSError:
        return []


def mask_secrets(text: str) -> str:
    """Strip injected secret values from any text that may surface in an
    Asana comment or a hook-trace log line. Called inside comment() so every
    hook path benefits automatically."""
    if not text:
        return text
    vals = _secret_mask_values()
    if not vals:
        return text
    for v in sorted(vals, key=len, reverse=True):
        text = text.replace(v, _MASK_PLACEHOLDER)
    return text


def _post_one(text: str) -> None:
    tok = asana_token()
    if not tok:
        return
    url = f"{ASANA_BASE}/tasks/{task_gid()}/stories"
    body = json.dumps({"data": {"text": text[:65000]}}).encode()
    req = urllib.request.Request(url, data=body, method="POST", headers={
        "Authorization": f"Bearer {tok}",
        "Content-Type": "application/json",
        "Accept": "application/json",
    })
    try:
        urllib.request.urlopen(req, timeout=10).read()
    except Exception as e:
        print(f"bridge-hook: asana comment failed: {e}", file=sys.stderr)


def comment(text: str) -> None:
    """Post a comment. Routes to Jira or Asana based on BRIDGE_BACKEND env var."""
    text = mask_secrets(text)
    if _is_jira_backend():
        _jira_comment(text)
        return
    if len(text) <= COMMENT_CHUNK:
        _post_one(text)
        return
    # Split on paragraph boundaries where possible.
    chunks: list[str] = []
    remaining = text
    while remaining:
        if len(remaining) <= COMMENT_CHUNK:
            chunks.append(remaining)
            break
        slice_ = remaining[:COMMENT_CHUNK]
        # Prefer a paragraph break, then a newline, then a space.
        cut = max(slice_.rfind("\n\n"), slice_.rfind("\n"), slice_.rfind(" "))
        if cut < COMMENT_CHUNK // 2:
            cut = COMMENT_CHUNK  # no good break point; hard cut
        chunks.append(remaining[:cut])
        remaining = remaining[cut:].lstrip()
    total = len(chunks)
    for i, c in enumerate(chunks, 1):
        _post_one(f"[PART {i}/{total}]\n{c}")


def move_to_section(section_name: str) -> None:
    if _is_jira_backend():
        # Map Asana section names to Jira status names
        _SECTION_MAP = {
            "queued": "To Do",
            "to do": "To Do",
            "running": "In Progress",
            "in progress": "In Progress",
            "waiting for OWNER": "Waiting on OWNER",
            "waiting on OWNER": "Waiting on OWNER",
            "done": "Done",
            "failed": "Done",
        }
        jira_status = _SECTION_MAP.get(section_name.lower(), section_name)
        _jira_transition(jira_status)
        return
    tok = asana_token()
    if not tok:
        return
    project = os.environ.get("BRIDGE_PROJECT_GID")
    if not project:
        return
    # Look up section gid
    try:
        req = urllib.request.Request(
            f"{ASANA_BASE}/projects/{project}/sections?opt_fields=gid,name",
            headers={"Authorization": f"Bearer {tok}", "Accept": "application/json"},
        )
        data = json.loads(urllib.request.urlopen(req, timeout=10).read())
        sec_gid = next((s["gid"] for s in data["data"] if s["name"] == section_name), None)
        if not sec_gid:
            return
        req = urllib.request.Request(
            f"{ASANA_BASE}/sections/{sec_gid}/addTask",
            data=json.dumps({"data": {"task": task_gid()}}).encode(),
            method="POST",
            headers={
                "Authorization": f"Bearer {tok}",
                "Content-Type": "application/json",
                "Accept": "application/json",
            },
        )
        urllib.request.urlopen(req, timeout=10).read()
    except Exception as e:
        print(f"bridge-hook: section move failed: {e}", file=sys.stderr)


def autoremote_url() -> str | None:
    f = os.environ.get("AUTOREMOTE_KEY_FILE", "$SECRETS_DIR/<secret-file>")
    try:
        content = Path(f).read_text().strip()
    except OSError:
        return None
    # The secret file stores the full endpoint URL incl. ?key=...
    # Example: https://autoremotejoaomgcd.appspot.com/?key=...
    return content


def _jira_label_op(op: str, label: str) -> None:
    """Add or remove a label on the Jira issue for this session."""
    if not _is_jira_backend():
        return
    issue_key = os.environ.get("BRIDGE_JIRA_ISSUE_KEY") or os.environ.get("BRIDGE_TASK_GID", "")
    if not issue_key:
        return
    base_url = os.environ.get("JIRA_BASE_URL", "")
    email = os.environ.get("JIRA_EMAIL", "")
    token = os.environ.get("JIRA_API_TOKEN", "")
    if not (base_url and email and token):
        return
    import base64
    auth = base64.b64encode(f"{email}:{token}".encode()).decode()
    headers = {"Authorization": f"Basic {auth}", "Accept": "application/json", "Content-Type": "application/json"}
    base = base_url.rstrip("/")
    try:
        req = urllib.request.Request(f"{base}/rest/api/3/issue/{issue_key}?fields=labels", headers=headers)
        data = json.loads(urllib.request.urlopen(req, timeout=10).read())
        existing = [l for l in (data.get("fields") or {}).get("labels") or []]
        if op == "add" and label not in existing:
            existing.append(label)
        elif op == "remove" and label in existing:
            existing.remove(label)
        else:
            return  # no change needed
        body = json.dumps({"fields": {"labels": existing}}).encode()
        req = urllib.request.Request(f"{base}/rest/api/3/issue/{issue_key}", data=body, method="PUT", headers=headers)
        urllib.request.urlopen(req, timeout=10).read()
    except Exception as e:
        print(f"bridge-hook: jira label {op} '{label}' failed: {e}", file=sys.stderr)


def jira_add_needs_input_label() -> None:
    """Add needs-input label so the automation rule fires and @mentions OWNER."""
    _jira_label_op("add", "needs-input")


def jira_remove_needs_input_label() -> None:
    """Remove needs-input label after OWNER answers."""
    _jira_label_op("remove", "needs-input")


def jira_mention(kind: str, text: str) -> None:
    """Post an @-mention comment on the Jira issue for this session.

    Only fires when BRIDGE_BACKEND=jira AND JIRA_PUSH_ENABLED=1.
    kind: 'question' | 'result'. Triggers Jira mobile push notification.
    """
    if not _is_jira_backend():
        return
    if os.environ.get("JIRA_PUSH_ENABLED", "") != "1":
        return
    issue_key = os.environ.get("BRIDGE_JIRA_ISSUE_KEY") or os.environ.get("BRIDGE_TASK_GID", "")
    if not issue_key:
        return
    # Import jira_backend lazily (avoids import overhead on every hook invocation)
    try:
        import sys as _sys
        bridge_root = os.environ.get("BRIDGE_ROOT", "/path/to/home/claude-code-bridge")
        if bridge_root not in _sys.path:
            _sys.path.insert(0, bridge_root)
        import jira_backend as _jb  # type: ignore
        if kind == "question":
            _jb.mention_question(issue_key, text)
        elif kind == "result":
            _jb.mention_result(issue_key, text)
    except Exception as e:
        print(f"bridge-hook: jira_mention failed: {e}", file=sys.stderr)


def ping(kind: str, title: str, body: str = "") -> None:
    """kind: 'question' | 'status' | 'result' | 'failed'.

    Fires two channels when BRIDGE_AUTOREMOTE_ENABLED=1 (default off):
      1. AutoRemote → phone notification (all backends, all kinds).
      2. Announcer tmux session → next time you tap into Claude mobile.
    For Jira sessions, Jira automation rules fire natively regardless (needs-input label / Done).
    Set BRIDGE_AUTOREMOTE_ENABLED=0 (default) to suppress both channels.
    """
    if os.environ.get("BRIDGE_AUTOREMOTE_ENABLED", "0") != "1":
        return

    # 1) AutoRemote
    base = autoremote_url()
    if base:
        payload = f"claude_bridge=::={kind}=::={title}=::={body}"
        sep = "&" if "?" in base else "?"
        url = f"{base}{sep}" + urllib.parse.urlencode({"message": payload, "ttl": "600"})
        try:
            urllib.request.urlopen(url, timeout=10).read()
        except Exception as e:
            print(f"bridge-hook: autoremote ping failed: {e}", file=sys.stderr)

    # 2) Announcer (Claude reader voice)
    announce_script = os.environ.get(
        "BRIDGE_ANNOUNCE_SCRIPT",
        "/path/to/home/claude-code-bridge/scripts/announce.sh",
    )
    if os.path.exists(announce_script):
        verb = {"question": "has a question on", "result": "finished", "failed": "failed on"}.get(kind, "update on")
        line = f"Claude Code {verb} task {title}. {body}".strip()
        try:
            import subprocess  # local import — not every hook needs it
            subprocess.Popen(
                ["bash", announce_script, line[:1000]],
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )  # fire-and-forget; takes ~4s because of the tmux spawn path
        except Exception as e:
            print(f"bridge-hook: announcer fire failed: {e}", file=sys.stderr)


# ---- pending tool calls (permission-block detection, PROJ-N) ----
# PreToolUse records the call; PostToolUse / Stop clear it. The watcher flags a
# call that has no result for PERMISSION_BLOCK_MINUTES while the pane is static.
def _pending_path() -> Path | None:
    jd = os.environ.get("BRIDGE_JOB_DIR")
    return Path(jd) / "pending_tools.json" if jd else None


def _pending_key(evt: dict) -> str:
    k = evt.get("tool_use_id") or evt.get("toolUseId")
    if k:
        return str(k)
    import hashlib
    raw = json.dumps([evt.get("tool_name"), evt.get("tool_input")], sort_keys=True, default=str)
    return hashlib.sha1(raw.encode()).hexdigest()[:16]


def _pending_rw(fn) -> None:
    p = _pending_path()
    if not p:
        return
    try:
        import time as _t
        try:
            d = json.loads(p.read_text())
            if not isinstance(d, dict):
                d = {}
        except Exception:
            d = {}
        fn(d, _t.time())
        tmp = p.with_suffix(".tmp")
        tmp.write_text(json.dumps(d))
        os.replace(tmp, p)
    except Exception:
        pass


def pending_tool_add(evt: dict) -> None:
    name = str(evt.get("tool_name") or evt.get("toolName") or evt.get("tool") or "tool")
    ti = evt.get("tool_input") or evt.get("toolInput") or {}
    if isinstance(ti, dict):
        desc = ti.get("command") or ti.get("file_path") or ti.get("path") or ti.get("url") or json.dumps(ti, default=str)
    else:
        desc = str(ti)
    desc = mask_secrets(" ".join(str(desc).split()))[:200]
    key = _pending_key(evt)
    _pending_rw(lambda d, now: d.__setitem__(key, {"ts": now, "tool": name, "cmd": desc}))


def pending_tool_clear(evt: dict) -> None:
    key = _pending_key(evt)
    _pending_rw(lambda d, now: d.pop(key, None))


def pending_tools_clear_all() -> None:
    _pending_rw(lambda d, now: d.clear())


def read_stdin_json() -> dict[str, Any]:
    raw = sys.stdin.read()
    if not raw.strip():
        return {}
    try:
        return json.loads(raw)
    except json.JSONDecodeError:
        return {"_raw": raw}


def _parse_transcript(path: Path, max_chars: int) -> str:
    try:
        raw = path.read_text(errors="replace")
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
        text_parts: list[str] = []
        if isinstance(content, str):
            text_parts = [content]
        elif isinstance(content, list):
            for c in content:
                if isinstance(c, dict) and c.get("type") == "text":
                    text_parts.append(c.get("text", ""))
        text = "\n".join(t for t in text_parts if t).strip()
        if text:
            last = text
    if len(last) > max_chars:
        last = last[: max_chars - 1] + "…"
    return last


def _parse_last_usage(path: Path) -> tuple[str, dict]:
    """Return (model_short, usage_dict) from the last assistant message in the transcript."""
    try:
        raw = path.read_text(errors="replace")
    except OSError:
        return ("", {})
    last_model = ""
    last_usage: dict = {}
    for line in raw.splitlines():
        try:
            evt = json.loads(line)
        except json.JSONDecodeError:
            continue
        msg = evt.get("message") or {}
        if msg.get("role") != "assistant":
            continue
        u = msg.get("usage")
        if u and isinstance(u, dict):
            last_usage = u
            raw_model = msg.get("model") or ""
            # Shorten "claude-sonnet-4-6" → "sonnet-4-6"
            last_model = raw_model.replace("claude-", "").replace("-20251001", "")
    return (last_model, last_usage)


def _find_transcript_for_session(session_id: str) -> Path | None:
    """Fallback locator: search ~/.claude/projects/*/<session_id>.jsonl."""
    if not session_id:
        return None
    root = Path(os.path.expanduser("~/.claude/projects"))
    if not root.exists():
        return None
    matches = list(root.glob(f"**/{session_id}.jsonl"))
    if matches:
        matches.sort(key=lambda p: p.stat().st_mtime, reverse=True)
        return matches[0]
    return None


def last_assistant_text(
    transcript_path: str | None,
    max_chars: int = 2000,
    session_id: str | None = None,
    retries: int = 3,
    delay: float = 0.3,
) -> str:
    """Pull the final assistant message text from the session JSONL transcript.

    Handles the Stop-hook race: the hook can fire before the assistant line is
    flushed to disk. Retries briefly, and falls back to session-id search if
    transcript_path was missing from the event payload.
    """
    import time
    # Resolve a usable path
    p: Path | None = None
    if transcript_path:
        candidate = Path(transcript_path)
        if candidate.exists():
            p = candidate
    if p is None and session_id:
        p = _find_transcript_for_session(session_id)
    if p is None or not p.exists():
        return ""
    for attempt in range(retries):
        text = _parse_transcript(p, max_chars)
        if text:
            return text
        if attempt < retries - 1:
            time.sleep(delay)
    return ""


def last_assistant_usage(
    transcript_path: str | None,
    session_id: str | None = None,
    retries: int = 3,
    delay: float = 0.3,
) -> tuple[str, dict]:
    """Return (model_short, usage_dict) for the last assistant turn.

    usage_dict keys: input_tokens, output_tokens, cache_read_input_tokens,
    cache_creation_input_tokens. Returns ("", {}) if unavailable.
    """
    import time
    p: Path | None = None
    if transcript_path:
        candidate = Path(transcript_path)
        if candidate.exists():
            p = candidate
    if p is None and session_id:
        p = _find_transcript_for_session(session_id)
    if p is None or not p.exists():
        return ("", {})
    for attempt in range(retries):
        model, usage = _parse_last_usage(p)
        if usage:
            return (model, usage)
        if attempt < retries - 1:
            time.sleep(delay)
    return ("", {})
