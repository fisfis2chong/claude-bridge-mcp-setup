#!/usr/bin/env python3
"""Jira webhook receiver for Claude Code Bridge.

Listens on JIRA_WEBHOOK_PORT (default 8788) for POST /jira-webhook from the
Jira automation rule that fires when OWNER answers a [QUESTION].

Authentication: X-Bridge-Token header must match JIRA_WEBHOOK_TOKEN (read from
$SECRETS_DIR/<secret-file> at startup, so this process can run without env
injection).

On a valid request: writes BRIDGE_WORK/<issue_key>/.webhook_signal so the
watcher's _process_webhook_signals() picks it up on the next poll tick (≤5s)
and injects the new comment immediately.

Jira automation payload accepted:
  { "issue": { "key": "PROJ-N" } }          ← Jira native format
  { "issue_key": "PROJ-N" }                  ← custom / test format
"""
from __future__ import annotations

import hmac
import json
import logging
import os
import re
import sys
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s webhook_receiver %(levelname)s %(message)s",
    datefmt="%Y-%m-%dT%H:%M:%S",
)
log = logging.getLogger("webhook_receiver")

WORK = Path(os.environ.get("BRIDGE_WORK", "/path/to/home/claude-code-bridge/work"))
PORT = int(os.environ.get("JIRA_WEBHOOK_PORT", "8788"))

_TOKEN_FILE = Path(
    os.environ.get("JIRA_WEBHOOK_TOKEN_FILE", "$SECRETS_DIR/<secret-file>")
)

_JIRA_KEY_RE = re.compile(r"^[A-Z][A-Z0-9]+-\d+$")


def _load_token() -> str:
    """Read JIRA_WEBHOOK_TOKEN from the secrets file (not env, so systemd unit
    doesn't need to expose the value)."""
    try:
        for line in _TOKEN_FILE.read_text().splitlines():
            line = line.strip()
            if line.startswith("JIRA_WEBHOOK_TOKEN="):
                return line.split("=", 1)[1].strip()
    except OSError as e:
        log.error("cannot read token file %s: %s", _TOKEN_FILE, e)
    return ""


TOKEN: str = _load_token()


def _extract_issue_key(payload: dict) -> str:
    """Extract Jira issue key from the automation payload."""
    # Native Jira automation format: {"issue": {"key": "PROJ-N"}}
    if isinstance(payload.get("issue"), dict):
        key = payload["issue"].get("key") or ""
        if _JIRA_KEY_RE.match(key):
            return key
    # Simple/test format: {"issue_key": "PROJ-N"}
    key = payload.get("issue_key") or ""
    if _JIRA_KEY_RE.match(str(key)):
        return str(key)
    return ""


class WebhookHandler(BaseHTTPRequestHandler):
    def do_POST(self) -> None:
        if self.path not in ("/jira-webhook", "/jira-webhook/"):
            self._respond(404, {"error": "not found"})
            return

        # Validate shared secret
        provided = self.headers.get("X-Bridge-Token", "")
        if not TOKEN:
            log.error("JIRA_WEBHOOK_TOKEN not loaded — refusing all requests")
            self._respond(503, {"error": "token not configured"})
            return
        if not hmac.compare_digest(provided.encode(), TOKEN.encode()):
            log.warning("rejected request: bad X-Bridge-Token from %s", self.client_address[0])
            self._respond(401, {"error": "unauthorized"})
            return

        # Read body
        length = int(self.headers.get("Content-Length", "0") or "0")
        raw = self.rfile.read(length) if length > 0 else b""
        try:
            payload = json.loads(raw) if raw else {}
        except json.JSONDecodeError as e:
            self._respond(400, {"error": f"bad JSON: {e}"})
            return

        issue_key = _extract_issue_key(payload)
        if not issue_key:
            log.warning("webhook: no valid issue key in payload: %s", raw[:200])
            self._respond(400, {"error": "no valid issue key"})
            return

        # Write signal file — bridge reads this next tick (≤5s)
        signal_path = WORK / issue_key / ".webhook_signal"
        try:
            signal_path.parent.mkdir(parents=True, exist_ok=True)
            signal_path.write_text("1")
            log.info("webhook: signaled %s → %s", issue_key, signal_path)
        except OSError as e:
            log.error("webhook: cannot write signal for %s: %s", issue_key, e)
            self._respond(500, {"error": "signal write failed"})
            return

        self._respond(200, {"ok": True, "issue": issue_key})

    def do_GET(self) -> None:
        """Health check."""
        if self.path in ("/health", "/"):
            self._respond(200, {"ok": True, "service": "jira-webhook-receiver"})
        else:
            self._respond(404, {"error": "not found"})

    def _respond(self, status: int, body: dict) -> None:
        data = json.dumps(body).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def log_message(self, fmt: str, *args: object) -> None:
        # Suppress default Apache-style access log — we do our own above
        pass


if __name__ == "__main__":
    if not TOKEN:
        log.error("JIRA_WEBHOOK_TOKEN missing — cannot start securely")
        sys.exit(1)
    WORK.mkdir(parents=True, exist_ok=True)
    server = HTTPServer(("0.0.0.0", PORT), WebhookHandler)
    log.info("Jira webhook receiver listening on port %d (work dir: %s)", PORT, WORK)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        log.info("shutting down")
