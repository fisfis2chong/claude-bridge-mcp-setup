"""Jira Cloud REST API v3 client — shared module for bridge + FPGA3 watcher.

Usage:
    client = JiraClient.from_env()   # reads JIRA_BASE_URL, JIRA_EMAIL, JIRA_API_TOKEN
    # or
    client = JiraClient("https://tracker.example.net", "user@example.com", "token")
"""
from __future__ import annotations

import base64
import json
import os
import time
import urllib.error
import urllib.parse
import urllib.request
from typing import Any

# Status name → category mapping for Jira status creation.
STATUS_CATEGORIES: dict[str, str] = {
    "To Do": "TODO",
    "In Progress": "IN_PROGRESS",
    "Waiting on OWNER": "IN_PROGRESS",
    "Done": "DONE",
}

# Map bridge section keys → Jira status names.
SECTION_TO_STATUS: dict[str, str] = {
    "queued": "To Do",
    "running": "In Progress",
    "waiting": "Waiting on OWNER",
    "done": "Done",
    "failed": "Done",
    "suspended": "To Do",
}

STATUS_TO_SECTION: dict[str, str] = {v: k for k, v in SECTION_TO_STATUS.items()}


class JiraError(Exception):
    def __init__(self, status: int, url: str, body: str) -> None:
        super().__init__(f"HTTP {status} {url}: {body}")
        self.status = status


class JiraClient:
    def __init__(self, base_url: str, email: str, api_token: str) -> None:
        self.base = base_url.rstrip("/")
        auth = base64.b64encode(f"{email}:{api_token}".encode()).decode()
        self._auth = f"Basic {auth}"

    @classmethod
    def from_env(cls) -> "JiraClient":
        return cls(
            os.environ["JIRA_BASE_URL"],
            os.environ["JIRA_EMAIL"],
            os.environ["JIRA_API_TOKEN"],
        )

    # ---- raw HTTP ----

    def _req(
        self,
        method: str,
        path: str,
        body: dict[str, Any] | None = None,
        params: dict[str, Any] | None = None,
        content_type: str = "application/json",
        timeout: int = 30,
    ) -> Any:
        url = f"{self.base}/rest/api/3/{path.lstrip('/')}"
        if params:
            url += "?" + urllib.parse.urlencode(
                {k: v for k, v in params.items() if v is not None}
            )
        data: bytes | None = None
        headers: dict[str, str] = {
            "Authorization": self._auth,
            "Accept": "application/json",
        }
        if body is not None:
            data = json.dumps(body).encode()
            headers["Content-Type"] = content_type
        req = urllib.request.Request(url, data=data, headers=headers, method=method)
        try:
            with urllib.request.urlopen(req, timeout=timeout) as r:
                raw = r.read()
                if not raw:
                    return {}
                return json.loads(raw)
        except urllib.error.HTTPError as e:
            body_text = e.read().decode(errors="replace")[:800]
            raise JiraError(e.code, url, body_text) from e

    def _req_multipart(self, path: str, filename: str, content: bytes, content_type: str = "application/octet-stream") -> Any:
        """POST a file as multipart/form-data (for attachments)."""
        import email.mime.multipart
        import email.mime.base
        import email.encoders
        import io
        url = f"{self.base}/rest/api/3/{path.lstrip('/')}"
        boundary = "bridgeboundary1234567890"
        body = (
            f"--{boundary}\r\n"
            f'Content-Disposition: form-data; name="file"; filename="{filename}"\r\n'
            f"Content-Type: {content_type}\r\n\r\n"
        ).encode() + content + f"\r\n--{boundary}--\r\n".encode()
        headers = {
            "Authorization": self._auth,
            "Accept": "application/json",
            "Content-Type": f"multipart/form-data; boundary={boundary}",
            "X-Atlassian-Token": "no-check",
        }
        req = urllib.request.Request(url, data=body, headers=headers, method="POST")
        try:
            with urllib.request.urlopen(req, timeout=60) as r:
                raw = r.read()
                return json.loads(raw) if raw else {}
        except urllib.error.HTTPError as e:
            raise JiraError(e.code, url, e.read().decode(errors="replace")[:400]) from e

    # ---- whoami ----

    def myself(self) -> dict[str, Any]:
        return self._req("GET", "myself")

    # ---- projects ----

    def get_project(self, project_key: str) -> dict[str, Any] | None:
        try:
            return self._req("GET", f"project/{project_key}")
        except JiraError as e:
            if e.status == 404:
                return None
            raise

    def create_project(
        self,
        name: str,
        key: str,
        description: str = "",
        lead_account_id: str | None = None,
    ) -> dict[str, Any]:
        """Create a team-managed (nextgen) software project."""
        payload: dict[str, Any] = {
            "name": name,
            "key": key,
            "projectTypeKey": "software",
            "projectTemplateKey": "com.pyxis.greenhopper.jira:gh-simplified-agility-scrum",
            "description": description,
            "assigneeType": "UNASSIGNED",
        }
        if lead_account_id:
            payload["leadAccountId"] = lead_account_id
        return self._req("POST", "project", body=payload)

    def get_project_statuses(self, project_key: str) -> list[dict[str, Any]]:
        """Return flat list of statuses available to this project."""
        resp = self._req("GET", f"project/{project_key}/statuses")
        out: list[dict[str, Any]] = []
        seen: set[str] = set()
        for issue_type in resp if isinstance(resp, list) else []:
            for s in issue_type.get("statuses") or []:
                name = s.get("name") or ""
                if name and name not in seen:
                    seen.add(name)
                    out.append(s)
        return out

    # ---- statuses (global) ----

    def list_statuses(self) -> list[dict[str, Any]]:
        return self._req("GET", "statuses")

    def create_status(self, name: str, category_key: str = "IN_PROGRESS", description: str = "", project_id: str | None = None) -> dict[str, Any]:
        """Create a status scoped to a project (or globally). category_key: TODO | IN_PROGRESS | DONE."""
        scope: dict[str, Any] = {"type": "GLOBAL"} if not project_id else {"type": "PROJECT", "project": {"id": project_id}}
        payload = {
            "statuses": [
                {
                    "name": name,
                    "statusCategory": category_key,
                    "description": description,
                    "scope": scope,
                }
            ]
        }
        result = self._req("POST", "statuses", body=payload)
        if isinstance(result, list) and result:
            return result[0]
        return result

    # ---- issues ----

    def get_issue(self, issue_key: str, fields: str | None = None) -> dict[str, Any]:
        params: dict[str, Any] = {}
        if fields:
            params["fields"] = fields
        return self._req("GET", f"issue/{issue_key}", params=params)

    def create_issue(
        self,
        project_key: str,
        summary: str,
        description_adf: dict[str, Any] | None = None,
        labels: list[str] | None = None,
        issue_type: str = "Task",
        parent_key: str | None = None,
    ) -> dict[str, Any]:
        fields: dict[str, Any] = {
            "project": {"key": project_key},
            "summary": summary[:255],
            "issuetype": {"name": issue_type},
        }
        if description_adf:
            fields["description"] = description_adf
        if labels:
            fields["labels"] = labels
        if parent_key:
            fields["parent"] = {"key": parent_key}
        return self._req("POST", "issue", body={"fields": fields})

    def update_issue(self, issue_key: str, fields: dict[str, Any]) -> None:
        self._req("PUT", f"issue/{issue_key}", body={"fields": fields})

    def search_issues(
        self,
        jql: str,
        fields: list[str] | None = None,
        max_results: int = 100,
        start_at: int = 0,
        next_page_token: str | None = None,
    ) -> dict[str, Any]:
        body: dict[str, Any] = {"jql": jql, "maxResults": max_results}
        if fields:
            body["fields"] = fields
        if next_page_token:
            body["nextPageToken"] = next_page_token
        elif start_at:
            body["startAt"] = start_at
        return self._req("POST", "search/jql", body=body)

    def search_all(self, jql: str, fields: list[str] | None = None) -> list[dict[str, Any]]:
        """Paginate through all results for a JQL query (new /search/jql API)."""
        out: list[dict[str, Any]] = []
        next_page_token: str | None = None
        while True:
            resp = self.search_issues(jql, fields=fields, max_results=100, next_page_token=next_page_token)
            issues = resp.get("issues") or []
            out.extend(issues)
            if resp.get("isLast", True) or not issues:
                break
            next_page_token = resp.get("nextPageToken")
            if not next_page_token:
                break
        return out

    # ---- transitions ----

    def get_transitions(self, issue_key: str) -> list[dict[str, Any]]:
        resp = self._req("GET", f"issue/{issue_key}/transitions")
        return resp.get("transitions") or []

    def transition_issue(self, issue_key: str, status_name: str) -> bool:
        """Transition issue to named status. Returns True if successful."""
        transitions = self.get_transitions(issue_key)
        target = status_name.lower()
        for t in transitions:
            to_status = (t.get("to") or {}).get("name") or ""
            if to_status.lower() == target:
                self._req("POST", f"issue/{issue_key}/transitions", body={"transition": {"id": t["id"]}})
                return True
        return False

    def transition_by_section(self, issue_key: str, section_key: str) -> bool:
        """Bridge section key → Jira status transition."""
        status_name = SECTION_TO_STATUS.get(section_key)
        if not status_name:
            return False
        return self.transition_issue(issue_key, status_name)

    # ---- comments ----

    def add_comment(self, issue_key: str, text: str) -> dict[str, Any]:
        """Add a plain-text comment (ADF paragraph)."""
        adf = _text_to_adf(text)
        return self._req("POST", f"issue/{issue_key}/comment", body={"body": adf})

    def edit_comment(self, issue_key: str, comment_id: str, text: str) -> dict[str, Any]:
        """Replace the body of an existing comment in place (PROJ-N progress line)."""
        adf = _text_to_adf(text)
        return self._req("PUT", f"issue/{issue_key}/comment/{comment_id}", body={"body": adf})

    def list_comments(self, issue_key: str) -> list[dict[str, Any]]:
        """Return all comments, paginated."""
        out: list[dict[str, Any]] = []
        start = 0
        while True:
            resp = self._req("GET", f"issue/{issue_key}/comment", params={"startAt": start, "maxResults": 100})
            comments = resp.get("comments") or []
            out.extend(comments)
            total = resp.get("total") or 0
            start += len(comments)
            if start >= total or not comments:
                break
        return out

    # ---- labels ----

    def add_label(self, issue_key: str, label: str) -> None:
        issue = self.get_issue(issue_key, fields="labels")
        existing = [l for l in (issue.get("fields") or {}).get("labels") or []]
        if label not in existing:
            existing.append(label)
            self.update_issue(issue_key, {"labels": existing})

    def remove_label(self, issue_key: str, label: str) -> None:
        issue = self.get_issue(issue_key, fields="labels")
        existing = [l for l in (issue.get("fields") or {}).get("labels") or []]
        if label in existing:
            existing.remove(label)
            self.update_issue(issue_key, {"labels": existing})

    def assign_issue(self, issue_key: str, account_id: str | None) -> None:
        """Assign issue to account_id. Pass None to unassign."""
        body: dict[str, Any] = {"accountId": account_id}
        self._req("PUT", f"issue/{issue_key}/assignee", body=body)

    # ---- issue links ----

    def create_issue_link(self, inward_key: str, outward_key: str, link_type: str = "Duplicate") -> None:
        """Create a Jira issue link between two issues.

        Standard link types: 'Duplicate' (inward duplicates outward),
        'Relates' (inward relates to outward), 'Blocks', 'Clones'.
        """
        self._req("POST", "issueLink", body={
            "type": {"name": link_type},
            "inwardIssue": {"key": inward_key},
            "outwardIssue": {"key": outward_key},
        })

    def get_issue_links(self, issue_key: str) -> list[dict[str, Any]]:
        """Return issuelinks field from an issue (empty list on failure)."""
        try:
            issue = self.get_issue(issue_key, fields="issuelinks")
            return (issue.get("fields") or {}).get("issuelinks") or []
        except Exception:
            return []

    def add_watcher(self, issue_key: str, account_id: str) -> None:
        """Add account_id as a watcher of the issue.
        The watchers endpoint expects a bare JSON string (not an object)."""
        import json as _json
        url = f"{self.base}/rest/api/3/issue/{issue_key}/watchers"
        data = _json.dumps(account_id).encode()  # produces "\"account-id\""
        req = urllib.request.Request(url, data=data, method="POST", headers={
            "Authorization": self._auth,
            "Content-Type": "application/json",
            "Accept": "application/json",
        })
        try:
            urllib.request.urlopen(req, timeout=15).read()
        except urllib.error.HTTPError as e:
            body_text = e.read().decode(errors="replace")[:400]
            raise JiraError(e.code, url, body_text) from e

    def comment_with_mention(self, issue_key: str, text: str, mention_account_id: str,
                              mention_name: str = "@OWNER") -> dict[str, Any]:
        """Post a comment that includes an @mention node at the end (triggers push)."""
        paragraphs = text.split("\n\n")
        content: list[dict[str, Any]] = []
        for para in paragraphs:
            lines = para.split("\n")
            inline: list[dict[str, Any]] = []
            for i, line in enumerate(lines):
                if line:
                    inline.append({"type": "text", "text": line})
                if i < len(lines) - 1:
                    inline.append({"type": "hardBreak"})
            if inline:
                content.append({"type": "paragraph", "content": inline})
        # Append mention paragraph at the end
        content.append({
            "type": "paragraph",
            "content": [
                {
                    "type": "mention",
                    "attrs": {
                        "id": mention_account_id,
                        "text": mention_name,
                        "userType": "DEFAULT",
                    },
                }
            ],
        })
        adf = {"version": 1, "type": "doc", "content": content}
        return self._req("POST", f"issue/{issue_key}/comment", body={"body": adf})

    # ---- attachments ----

    def add_attachment(self, issue_key: str, filename: str, content: bytes, mime: str = "application/octet-stream") -> Any:
        return self._req_multipart(f"issue/{issue_key}/attachments", filename, content, mime)

    # ---- is-jira-key ----

    @staticmethod
    def is_jira_key(gid: str) -> bool:
        """Return True if gid looks like a Jira issue key (e.g. PROJ-N)."""
        import re
        return bool(re.match(r"^[A-Z][A-Z0-9]+-\d+$", gid or ""))


# ---- ADF helpers ----

def _text_to_adf(text: str) -> dict[str, Any]:
    """Convert plain text to Atlassian Document Format (ADF).
    Preserves newlines as hardBreaks within paragraphs."""
    if not text:
        return {"version": 1, "type": "doc", "content": []}
    paragraphs = text.split("\n\n")
    content: list[dict[str, Any]] = []
    for para in paragraphs:
        lines = para.split("\n")
        inline: list[dict[str, Any]] = []
        for i, line in enumerate(lines):
            if line:
                inline.append({"type": "text", "text": line})
            if i < len(lines) - 1:
                inline.append({"type": "hardBreak"})
        if inline:
            content.append({"type": "paragraph", "content": inline})
    return {"version": 1, "type": "doc", "content": content or [{"type": "paragraph", "content": []}]}


def adf_to_text(adf: dict[str, Any] | None) -> str:
    """Extract plain text from an ADF document (best-effort)."""
    if not adf:
        return ""
    return _extract_text(adf).strip()


def _extract_text(node: Any) -> str:
    if isinstance(node, str):
        return node
    if not isinstance(node, dict):
        return ""
    t = node.get("type") or ""
    if t == "text":
        return node.get("text") or ""
    if t == "hardBreak":
        return "\n"
    if t in ("paragraph", "heading", "blockquote", "listItem", "codeBlock"):
        inner = "".join(_extract_text(c) for c in (node.get("content") or []))
        return inner + "\n"
    if t in ("bulletList", "orderedList", "doc"):
        return "".join(_extract_text(c) for c in (node.get("content") or []))
    return "".join(_extract_text(c) for c in (node.get("content") or []))
