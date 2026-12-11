"""Login/auth attempt limiter (PROJ-N child, 0.9.23).

Rule (OWNER, 2026-12-10, after PROJ-N locked his work Google account):
at most MAX_ATTEMPTS (2) login attempts per account per job; a lockout /
"too many attempts" message stops ALL further auth attempts in that job.
Enforced in PreToolUse (count + block the 3rd) and PostToolUse (lockout scan).
State: $BRIDGE_JOB_DIR/auth_attempts.json and $BRIDGE_JOB_DIR/.auth_locked.
Non-password routes (API keys / tokens / service accounts) are not counted.
"""
from __future__ import annotations

import json
import os
import re

MAX_ATTEMPTS = 2

_LOGIN_CMD_RES = (
    re.compile(r"\bgcloud\s+auth\s+(?:login|activate-\w+|application-default\s+login)\b"),
    re.compile(r"\b(?:az|gh|docker|npm|pnpm|firebase|vercel|heroku|netlify|wrangler|stripe|doctl|flyctl|fly)\s+(?:auth\s+)?login\b"),
    re.compile(r"\baws\s+sso\s+login\b"),
    re.compile(r"\bsshpass\b"),
    re.compile(r"\b(?:oathtool|pyotp|totp)\b"),
    re.compile(r"\b(?:smtplib|imaplib)\b[^\n]*\blogin\b"),
    re.compile(r"\bcurl\b[^|;\n]*(?:-u\s+\S+:\S+|--user\s+\S+:\S+)"),
    re.compile(r"\bcurl\b[^|;\n]*(?:/(?:login|signin|sign-in|session)\b|oauth2?/(?:token|authorize)|grant_type=password)"),
    re.compile(r"(?i)\bpassword=|\bpasswd=|--password\b|--passwd\b"),
)
_LOGIN_TOOL_RE = re.compile(r"(?i)(?:__|_)(?:authenticate|complete_authentication|login|sign_?in)$")
_EMAIL_RE = re.compile(r"[\w.+-]+@[\w-]+(?:\.[\w-]+)+")
_HOST_RE = re.compile(r"https?://([^/\s'\"]+)")
LOCKOUT_RE = re.compile(
    r"(?i)too many (?:failed )?(?:sign-?in |login |authentication )?(?:attempts|requests)"
    r"|account (?:has been |is )?(?:temporarily )?(?:locked|disabled|suspended)"
    r"|(?:temporarily|been) locked out|lockout|try again later.{0,40}(?:sign|log)"
)


def _jd() -> str:
    return os.environ.get("BRIDGE_JOB_DIR", "")


def account_key(tool_name: str, tool_input) -> str | None:
    """Return an account key if this call is an interactive login attempt."""
    if isinstance(tool_input, dict) and tool_name == "Bash":
        cmd = str(tool_input.get("command") or "")
        if any(r.search(cmd) for r in _LOGIN_CMD_RES):
            m = _EMAIL_RE.search(cmd)
            if m:
                return m.group(0).lower()
            m = _HOST_RE.search(cmd)
            if m:
                return m.group(1).lower()
            first = re.search(r"\b(gcloud|az|gh|docker|npm|aws|sshpass|firebase|vercel|heroku|netlify|wrangler|stripe|doctl|fly\w*|curl|oathtool|pyotp)\b", cmd)
            return (first.group(1) if first else "shell").lower()
    elif _LOGIN_TOOL_RE.search(tool_name or ""):
        m = re.match(r"mcp__([^_].*?)__", tool_name)
        return (m.group(1) if m else tool_name).lower()
    return None


def _load() -> dict:
    try:
        with open(os.path.join(_jd(), "auth_attempts.json")) as f:
            return json.load(f)
    except Exception:
        return {}


def is_locked() -> bool:
    return bool(_jd()) and os.path.exists(os.path.join(_jd(), ".auth_locked"))


def lock(reason: str) -> None:
    if _jd():
        with open(os.path.join(_jd(), ".auth_locked"), "w") as f:
            f.write(reason[:300])


def check_and_count(tool_name: str, tool_input) -> str | None:
    """Return a deny reason if this call must be blocked, else None (and
    the attempt is recorded)."""
    key = account_key(tool_name, tool_input)
    if key is None or not _jd():
        return None
    if is_locked():
        return ("auth lockout seen earlier in this job: ALL automated login attempts are stopped. "
                "Post a [QUESTION] to OWNER with exactly what the login screen offered, and wait.")
    data = _load()
    n = int(data.get(key, 0))
    if n >= MAX_ATTEMPTS:
        return (f"login attempt limit reached for '{key}' ({MAX_ATTEMPTS} per account per job). "
                "No 3rd try: post a [QUESTION] with exactly what the login screen offered, and wait for OWNER. "
                "Prefer a trusted session, service token or API key from $SECRETS_DIR.")
    data[key] = n + 1
    try:
        with open(os.path.join(_jd(), "auth_attempts.json"), "w") as f:
            json.dump(data, f)
    except Exception:
        pass
    return None


def scan_output(text: str) -> str | None:
    """PostToolUse: if the output shows a lockout, lock auth for this job."""
    if text and LOCKOUT_RE.search(text):
        m = LOCKOUT_RE.search(text)
        lock(m.group(0))
        return m.group(0)
    return None
