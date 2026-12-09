"""Jira backend for the Claude Code Bridge watcher.

Provides the same interface as the Asana helpers in bridge.py so the main
loop can call either backend. Loaded only when JIRA_API_TOKEN is set in env.

Design: Jira issue keys (e.g. "PROJ-N") are used as the task GID throughout
the bridge. bridge.py detects them via JiraClient.is_jira_key() and routes
comment()/move_task()/list_comments() calls here instead of Asana.

FPGA3 reuse: import this module from FPGA3's bridge.py the same way.
"""
from __future__ import annotations

import json
import os
import time
from pathlib import Path
from typing import Any

ROOT = Path(os.environ.get("BRIDGE_ROOT", "/path/to/home/claude-code-bridge"))

try:
    from jira_client import JiraClient, SECTION_TO_STATUS, STATUS_TO_SECTION, _text_to_adf, adf_to_text
except ImportError:
    import sys
    sys.path.insert(0, str(ROOT))
    from jira_client import JiraClient, SECTION_TO_STATUS, STATUS_TO_SECTION, _text_to_adf, adf_to_text  # type: ignore

PROJECT_KEY = os.environ.get("BRIDGE_JIRA_PROJECT_KEY", "AR")
WATCHER_LABEL = os.environ.get("BRIDGE_JIRA_WATCHER_LABEL", "OWNER")
SKIP_LABEL = os.environ.get("BRIDGE_JIRA_SKIP_LABEL", "fpga3")

# OWNER's Jira account ID — used to @mention him in push-notification comments.
OWNER_ACCOUNT_ID = os.environ.get("JIRA_OWNER_ACCOUNT_ID", "<ACCOUNT-ID>")

# Label applied to issues the bridge has moved to "waiting" state. Used as a
# fallback when the "Waiting on OWNER" status doesn't exist in the project
# (team-managed / next-gen business projects can't have custom statuses without
# admin access; labels are the portable alternative).
BRIDGE_WAITING_LABEL = "bridge-waiting"
NEEDS_INPUT_LABEL = "needs-input"

# Label applied by Jira automation when OWNER posts a comment on an issue
# that had needs-input. The automation: removes needs-input → adds claude-input
# → fires webhook. The bridge removes claude-input after injecting the answer.
# FPGA3 (no inbound webhook) polls for this label every 15 s instead.
CLAUDE_INPUT_LABEL = "claude-input"

# Cache so we don't re-build on every call
_client: JiraClient | None = None


def _get_client() -> JiraClient:
    global _client
    if _client is None:
        _client = JiraClient.from_env()
    return _client


def reset_client() -> None:
    global _client
    _client = None


# ---- issue → bridge task dict conversion ----

def issue_to_task(issue: dict[str, Any]) -> dict[str, Any]:
    """Convert a Jira issue dict to the bridge's internal task shape."""
    fields = issue.get("fields") or {}
    status_name = (fields.get("status") or {}).get("name") or "To Do"
    labels: list[str] = fields.get("labels") or []
    summary = fields.get("summary") or issue.get("key") or ""
    description_adf = fields.get("description")
    description = adf_to_text(description_adf) if description_adf else ""
    created = fields.get("created") or ""
    tags = [{"name": lb} for lb in labels]
    return {
        "gid": issue["key"],           # e.g. "PROJ-N"
        "name": summary,
        "notes": description,
        "completed": status_name.lower() == "done",
        "created_at": created,
        "modified_at": fields.get("updated") or created,
        "memberships": [{"section": {"name": status_name, "gid": status_name}}],
        "tags": tags,
        "_jira": True,
        "_jira_issue": issue,
    }


# ---- section listing ----

def list_issues_in_section(section_key: str) -> list[dict[str, Any]]:
    """Return bridge task dicts for all Jira issues in the given section.

    For the 'waiting' section: first tries the "Waiting on OWNER" status; if
    that returns nothing (the status doesn't exist in this project), falls back
    to querying by the bridge-waiting label. This handles team-managed / next-gen
    business projects that can't have custom statuses without Jira Admin access.
    """
    c = _get_client()
    watcher_clause = f' AND labels = "{WATCHER_LABEL}"' if WATCHER_LABEL else ""
    fields = ["summary", "description", "status", "labels", "created", "updated", "parent"]

    if section_key == "waiting":
        # Primary: "Waiting on OWNER" status (may not exist in all projects)
        jql_status = (
            f'project = {PROJECT_KEY} AND status = "Waiting on OWNER"'
            f'{watcher_clause} ORDER BY created ASC'
        )
        try:
            issues_status = c.search_all(jql_status, fields=fields)
        except Exception:
            issues_status = []
        # Fallback: bridge-waiting label (used when status doesn't exist)
        jql_label = (
            f'project = {PROJECT_KEY} AND labels = "{BRIDGE_WAITING_LABEL}"'
            f'{watcher_clause} ORDER BY created ASC'
        )
        try:
            issues_label = c.search_all(jql_label, fields=fields)
        except Exception as e:
            _log(f"jira: list_issues_in_section(waiting/label) failed: {e}")
            issues_label = []
        # Merge by key, prefer status-based entries
        seen: dict[str, dict[str, Any]] = {}
        for i in issues_status + issues_label:
            key = i.get("key") or ""
            if key and key not in seen:
                seen[key] = i
        return [issue_to_task(i) for i in seen.values()]

    status_name = SECTION_TO_STATUS.get(section_key)
    if not status_name:
        return []
    jql = f'project = {PROJECT_KEY} AND status = "{status_name}"{watcher_clause} ORDER BY created ASC'
    try:
        issues = c.search_all(jql, fields=fields)
    except Exception as e:
        _log(f"jira: list_issues_in_section({section_key}) failed: {e}")
        return []
    return [issue_to_task(i) for i in issues]


# ---- single issue ----

def get_issue(key: str) -> dict[str, Any]:
    return issue_to_task(_get_client().get_issue(key))


# ---- comment ----

def comment(issue_key: str, text: str) -> str:
    """Post a comment. Returns comment id."""
    c = _get_client()
    result = c.add_comment(issue_key, text)
    return str(result.get("id") or "")


def edit_comment(issue_key: str, comment_id: str, text: str) -> None:
    """Edit an existing comment in place. Raises JiraError on failure (404 = gone)."""
    _get_client().edit_comment(issue_key, comment_id, text)


# ---- list comments (bridge-compatible shape) ----

def list_comments(issue_key: str) -> list[dict[str, Any]]:
    """Return comments as bridge dicts with gid/text/created_at/created_by."""
    c = _get_client()
    try:
        raw = c.list_comments(issue_key)
    except Exception as e:
        _log(f"jira: list_comments({issue_key}) failed: {e}")
        return []
    out: list[dict[str, Any]] = []
    for item in raw:
        body_adf = item.get("body")
        text = adf_to_text(body_adf) if body_adf else ""
        author = (item.get("author") or {})
        author_name = author.get("displayName") or "unknown"
        author_account_type = author.get("accountType") or ""
        created = item.get("created") or ""
        out.append({
            "gid": str(item.get("id") or ""),
            "type": "comment",
            "text": text,
            "created_at": created,
            "created_by": {"name": author_name, "account_type": author_account_type},
        })
    return out


# ---- move task (transition + label fallback) ----

def move_task(issue_key: str, section_key: str) -> bool:
    """Transition a Jira issue to the status corresponding to section_key.

    For the 'waiting' section: also adds the bridge-waiting label as a fallback
    so the issue can be found even if "Waiting on OWNER" status doesn't exist.
    For 'running': removes the bridge-waiting label so the label-based query
    doesn't falsely include it.
    """
    c = _get_client()
    ok = False
    try:
        ok = c.transition_by_section(issue_key, section_key)
    except Exception as e:
        _log(f"jira: move_task({issue_key}, {section_key}) transition failed: {e}")

    # Label-based waiting state management (works regardless of status availability)
    if section_key == "waiting":
        try:
            c.add_label(issue_key, BRIDGE_WAITING_LABEL)
        except Exception as e:
            _log(f"jira: move_task({issue_key}, waiting) add-label failed: {e}")
    elif section_key in ("running", "done", "failed"):
        try:
            c.remove_label(issue_key, BRIDGE_WAITING_LABEL)
        except Exception as e:
            _log(f"jira: move_task({issue_key}, {section_key}) remove-label failed: {e}")
    return ok


# ---- ownership check ----

def is_other_machine_task(task: dict[str, Any]) -> bool:
    """Return True if this Jira issue belongs to the other (FPGA3) watcher."""
    if not SKIP_LABEL:
        return False
    for tag in task.get("tags") or []:
        if (tag.get("name") or "").strip().lower() == SKIP_LABEL.lower():
            return True
    return False


# ---- claim marker (comment) ----

def claim(issue_key: str, watcher_name: str) -> str:
    """Post a claim comment and return its ID."""
    return comment(issue_key, f"[STATUS] claimed by {watcher_name}.")


# ---- seen-comment marker ----

def seen_marker_path(issue_key: str, work_dir: Path) -> Path:
    return work_dir / issue_key.replace("/", "_") / "last_comment"


# ---- project setup ----

def ensure_project(name: str = "OWNER watcher", key: str = "TNW") -> dict[str, Any]:
    """Ensure the Jira project exists. Creates it if missing."""
    c = _get_client()
    existing = c.get_project(key)
    if existing:
        return existing
    _log(f"jira: creating project {key} ({name})")
    return c.create_project(name, key, description="Claude Code Bridge tasks for OWNER")


def ensure_status(status_name: str, category: str = "IN_PROGRESS") -> bool:
    """Ensure a global status exists. Returns True if newly created or already there."""
    c = _get_client()
    try:
        existing = c.list_statuses()
        for s in existing:
            if (s.get("name") or "").lower() == status_name.lower():
                return True
        c.create_status(status_name, category)
        return True
    except Exception as e:
        _log(f"jira: ensure_status({status_name}) failed (may need admin): {e}")
        return False


def setup_project(name: str = "OWNER", key: str = "AR") -> dict[str, Any]:
    """Verify the AR project exists and return info. No creation needed — AR already exists."""
    c = _get_client()
    proj = c.get_project(key)
    result: dict[str, Any] = {
        "project": proj,
        "project_url": f"{c.base}/jira/core/projects/{key}/board",
    }
    # Try to ensure "Waiting on OWNER" status (may fail without admin — that's OK)
    try:
        ar_id = (proj or {}).get("id")
        created = ensure_status("Waiting on OWNER", "IN_PROGRESS")
        result["waiting_status_created"] = created
    except Exception:
        result["waiting_status_created"] = False
    return result


# ---- env vars for tmux sessions (Jira-originated tasks) ----

def jira_task_env(issue_key: str) -> dict[str, str]:
    """Extra env vars to inject when starting a tmux session from a Jira issue."""
    return {
        "BRIDGE_BACKEND": "jira",
        "BRIDGE_JIRA_ISSUE_KEY": issue_key,
        "BRIDGE_JIRA_PROJECT_KEY": PROJECT_KEY,
        "JIRA_PUSH_ENABLED": "1",
    }


# ---- Jira push notifications (via @mention) ----

def add_needs_input_label(issue_key: str) -> None:
    """Add the 'needs-input' label so the Jira automation rule fires and @mentions OWNER."""
    c = _get_client()
    try:
        c.add_label(issue_key, NEEDS_INPUT_LABEL)
        _log(f"jira: add_needs_input_label({issue_key})")
    except Exception as e:
        _log(f"jira: add_needs_input_label({issue_key}) failed: {e}")


def remove_needs_input_label(issue_key: str) -> None:
    """Remove the 'needs-input' label once OWNER has answered."""
    c = _get_client()
    try:
        c.remove_label(issue_key, NEEDS_INPUT_LABEL)
        _log(f"jira: remove_needs_input_label({issue_key})")
    except Exception as e:
        _log(f"jira: remove_needs_input_label({issue_key}) failed: {e}")


def has_needs_input_label(issue_key: str) -> bool:
    """Return True if the issue currently has the needs-input label."""
    c = _get_client()
    try:
        issue = c.get_issue(issue_key, fields="labels")
        labels = (issue.get("fields") or {}).get("labels") or []
        return NEEDS_INPUT_LABEL in labels
    except Exception as e:
        _log(f"jira: has_needs_input_label({issue_key}) failed: {e}")
        return False


def remove_claude_input_label(issue_key: str) -> None:
    """Remove the 'claude-input' label after the bridge has processed the answer.

    Called by both the webhook-signal path and the label-poll path so the label
    is cleaned up regardless of which fast-path fired first.
    """
    c = _get_client()
    try:
        c.remove_label(issue_key, CLAUDE_INPUT_LABEL)
        _log(f"jira: remove_claude_input_label({issue_key})")
    except Exception as e:
        _log(f"jira: remove_claude_input_label({issue_key}) failed: {e}")


def has_claude_input_label(issue_key: str) -> bool:
    """Return True if the issue currently has the claude-input label."""
    c = _get_client()
    try:
        issue = c.get_issue(issue_key, fields="labels")
        labels = (issue.get("fields") or {}).get("labels") or []
        return CLAUDE_INPUT_LABEL in labels
    except Exception as e:
        _log(f"jira: has_claude_input_label({issue_key}) failed: {e}")
        return False


def list_claude_input_issues() -> list[dict[str, Any]]:
    """Return bridge task dicts for issues with the 'claude-input' label.

    Used by both watchers as a belt-and-suspenders fallback:
    - OWNER: backup in case a webhook was lost (polled every 15 s).
    - FPGA3: primary fast path, since the work network has no inbound access.
    """
    c = _get_client()
    watcher_clause = f' AND labels = "{WATCHER_LABEL}"' if WATCHER_LABEL else ""
    jql = (
        f'project = {PROJECT_KEY} AND labels = "{CLAUDE_INPUT_LABEL}"'
        f'{watcher_clause} ORDER BY updated ASC'
    )
    fields = ["summary", "description", "status", "labels", "created", "updated", "parent"]
    try:
        issues = c.search_all(jql, fields=fields)
    except Exception as e:
        _log(f"jira: list_claude_input_issues failed: {e}")
        return []
    return [issue_to_task(i) for i in issues]


def create_issue_link(source_key: str, target_key: str, link_type: str = "Duplicate") -> None:
    """Create a Jira issue link (e.g. Duplicate, Relates)."""
    try:
        _get_client().create_issue_link(source_key, target_key, link_type)
        _log(f"jira: create_issue_link({source_key} → {target_key}, {link_type})")
    except Exception as e:
        _log(f"jira: create_issue_link({source_key}, {target_key}, {link_type}) failed: {e}")


def list_issue_links(issue_key: str) -> list[dict[str, Any]]:
    """Return existing issuelinks for an issue."""
    return _get_client().get_issue_links(issue_key)


def mention_question(issue_key: str, question_text: str) -> None:
    """Post a comment @-mentioning OWNER so his Jira app pushes a notification.

    Called after the main [QUESTION] comment is posted. The @mention triggers
    Jira's native mobile push — tapping opens the issue directly in the Jira app.
    Idempotent: if the API call fails it logs and swallows the exception so the
    main question flow is not disrupted.
    """
    c = _get_client()
    snippet = question_text[:120].replace("\n", " ")
    try:
        c.comment_with_mention(
            issue_key,
            f"Question for you above ↑\n{snippet}",
            OWNER_ACCOUNT_ID,
            mention_name="@OWNER",
        )
        _log(f"jira: mention_question({issue_key}) — push triggered")
    except Exception as e:
        _log(f"jira: mention_question({issue_key}) failed: {e}")


def mention_result(issue_key: str, result_text: str) -> None:
    """Post a brief @-mention comment when a job finishes (push on result)."""
    c = _get_client()
    snippet = result_text[:120].replace("\n", " ")
    try:
        c.comment_with_mention(
            issue_key,
            f"Job done ✓\n{snippet}",
            OWNER_ACCOUNT_ID,
            mention_name="@OWNER",
        )
        _log(f"jira: mention_result({issue_key}) — push triggered")
    except Exception as e:
        _log(f"jira: mention_result({issue_key}) failed: {e}")


def ensure_OWNER_watcher(issue_key: str) -> None:
    """Add OWNER as a watcher on this issue (idempotent)."""
    c = _get_client()
    try:
        c.add_watcher(issue_key, OWNER_ACCOUNT_ID)
        _log(f"jira: added OWNER as watcher on {issue_key}")
    except Exception as e:
        _log(f"jira: ensure_OWNER_watcher({issue_key}) failed: {e}")


# ---- logging ----

def _log(*args: Any) -> None:
    print(time.strftime("%Y-%m-%dT%H:%M:%S"), "jira_backend:", *args, flush=True)
