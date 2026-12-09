#!/usr/bin/env python3
"""Regression tests for the secrets-injection feature (v0.4.0).

Covers:
  - `secrets:` header parsing + malformed-name rejection
  - File resolution with .env / .ini fallbacks + symlink-escape refusal
  - KEY=val parse, quote stripping, section-header skip
  - Pickup-path env injection + mask file write + available_secrets.txt
  - Runtime [ANSWER] path: $SECRETS_DIR.env written, mask appended
  - Redaction: _redact strips values >=8 chars, leaves short tokens alone
  - PreToolUse hook: cat / cp / git add $SECRETS_DIR.env → blocked, source .→ ok
  - PreToolUse hook: still blocks raw $SECRETS_DIR reads (regression guard)

Run: BRIDGE_SECRETS_DIR=/tmp/<fake-secrets-dir> python3 scripts/test-secrets.py
"""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import tempfile
import types
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))


def _import_bridge(secrets_dir: Path, work_dir: Path) -> types.ModuleType:
    """Import bridge.py with the right env. Required because bridge.py reads
    BRIDGE_SECRETS_DIR / BRIDGE_WORK at import time."""
    os.environ["BRIDGE_SECRETS_DIR"] = str(secrets_dir)
    os.environ["BRIDGE_WORK"] = str(work_dir)
    os.environ.setdefault("ASANA_TOKEN", "test-token")
    os.environ.setdefault("ASANA_PROJECT_GID", "0")
    # Force a fresh import so the env takes effect.
    for mod in list(sys.modules):
        if mod == "bridge":
            del sys.modules[mod]
    import bridge  # noqa: WPS433 — intentional late import
    return bridge


class SecretsCoreTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="bridge-secrets-test-"))
        self$SECRETS_DIR = self.tmp / "secrets"
        self$SECRETS_DIR.mkdir()
        self.work = self.tmp / "work"
        self.work.mkdir()
        # google: env-style, two KEY=val, one quoted
        (self$SECRETS_DIR / "google.env").write_text(
            "# comment\n"
            "GOOGLE_PLACES_KEY=abcdefghijKLMNOP1234567890\n"
            "GOOGLE_API_KEY=\"shorterQuotedValue123\"\n"
            "lowercase_ignored=whatever\n"
        )
        # autoremote: exact-name, single-line
        (self$SECRETS_DIR / "autoremote").write_text(
            "AUTOREMOTE_KEY=https://example.com/?key=zzzzzzzzzzzzz\n"
        )
        # badshape.ini: has a [section] header + keys; exercises section skip
        (self$SECRETS_DIR / "badshape.ini").write_text(
            "[default]\n"
            "SECTION_KEY=value-should-load-anyway-12345\n"
        )
        # tiny-value: value under 8 chars, shouldn't mask
        (self$SECRETS_DIR / "shortval.env").write_text("SHORT=abc\n")
        self.bridge = _import_bridge(self$SECRETS_DIR, self.work)

    def tearDown(self) -> None:
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_extract_secrets_requested_dedup_and_filter(self) -> None:
        body = (
            "Please do X.\n"
            "secrets: google, autoremote\n"
            "secret: google\n"            # singular, dup
            "secrets: ../etc/passwd\n"    # must be rejected
            "secrets: Google\n"           # case-insensitive dedup
        )
        got = self.bridge.extract_secrets_requested(body)
        self.assertEqual(got, ["google", "autoremote"])

    def test_resolve_secret_file_variants(self) -> None:
        self.assertEqual(
            self.bridge._resolve_secret_file("google").name,
            "google.env",
        )
        self.assertEqual(
            self.bridge._resolve_secret_file("autoremote").name,
            "autoremote",
        )
        self.assertEqual(
            self.bridge._resolve_secret_file("badshape").name,
            "badshape.ini",
        )
        self.assertIsNone(self.bridge._resolve_secret_file("nonexistent"))

    def test_resolve_refuses_symlink_escape(self) -> None:
        outside = self.tmp / "outside.env"
        outside.write_text("EVIL_KEY=xxxxxxxxxxxxx\n")
        (self$SECRETS_DIR / "evil.env").symlink_to(outside)
        self.assertIsNone(self.bridge._resolve_secret_file("evil"))

    def test_resolve_refuses_malformed_name(self) -> None:
        for bad in ("../etc/passwd", "foo/bar", ".hidden", "WITHCAPS"):
            self.assertIsNone(self.bridge._resolve_secret_file(bad), bad)

    def test_parse_env_file_handles_sections_and_quotes(self) -> None:
        pairs = self.bridge._parse_env_file(self$SECRETS_DIR / "google.env")
        self.assertIn("GOOGLE_PLACES_KEY", pairs)
        self.assertEqual(pairs["GOOGLE_PLACES_KEY"], "abcdefghijKLMNOP1234567890")
        self.assertEqual(pairs["GOOGLE_API_KEY"], "shorterQuotedValue123")
        self.assertNotIn("lowercase_ignored", pairs)
        ini_pairs = self.bridge._parse_env_file(self$SECRETS_DIR / "badshape.ini")
        self.assertEqual(ini_pairs["SECTION_KEY"], "value-should-load-anyway-12345")

    def test_list_available_secret_names_hides_suffix(self) -> None:
        names = self.bridge.list_available_secret_names()
        # strip .env / .ini
        self.assertIn("google", names)
        self.assertIn("autoremote", names)
        self.assertIn("badshape", names)
        # dup .env + file-without-suffix would collide; we're only writing one
        # of each name here so this just checks the strip.

    def test_apply_secrets_at_pickup_writes_mask_and_env(self) -> None:
        gid = "99000001"
        job = self.work / gid
        job.mkdir()
        env: dict[str, str] = {"PRESET": "ok"}
        keys = self.bridge._apply_secrets_at_pickup(
            gid,
            "secrets: google\n",
            env,
        )
        self.assertIn("GOOGLE_PLACES_KEY", keys)
        self.assertIn("GOOGLE_PLACES_KEY", env)
        # Mask has the LONG values only (not any short tokens).
        mask = (job / ".secret_values_mask").read_text().splitlines()
        self.assertIn("abcdefghijKLMNOP1234567890", mask)
        self.assertIn("shorterQuotedValue123", mask)
        # Available names file exists and has no values
        avail = (job / ".available_secrets.txt").read_text()
        self.assertIn("google", avail)
        self.assertNotIn("abcdefghijKLMNOP1234567890", avail)
        audit = json.loads((job / ".secrets_injected.json").read_text())
        self.assertEqual(audit["names"], ["google"])
        # Audit keeps names + key names but never values
        self.assertNotIn("abcdefghijKLMNOP1234567890", audit)

    def test_apply_secrets_runtime_writes_env_and_masks(self) -> None:
        gid = "99000002"
        (self.work / gid).mkdir()
        keys, missing = self.bridge._apply_secrets_runtime(gid, ["google", "nope"])
        self.assertIn("GOOGLE_PLACES_KEY", keys)
        self.assertEqual(missing, ["nope"])
        envfile = self.work / gid / "$SECRETS_DIR.env"
        self.assertTrue(envfile.exists())
        text = envfile.read_text()
        self.assertIn("GOOGLE_PLACES_KEY='abcdefghijKLMNOP1234567890'", text)
        self.assertEqual(oct(envfile.stat().st_mode & 0o777), "0o600")

    def test_redact_strips_values_leaves_short_tokens(self) -> None:
        gid = "99000003"
        (self.work / gid).mkdir()
        env: dict[str, str] = {}
        self.bridge._apply_secrets_at_pickup(gid, "secrets: google, shortval\n", env)
        got = self.bridge._redact(
            gid,
            "curl abcdefghijKLMNOP1234567890 then short=abc done",
        )
        self.assertIn("***SECRET***", got)
        self.assertNotIn("abcdefghijKLMNOP1234567890", got)
        # Short value `abc` must NOT be masked (below the 8-char floor)
        self.assertIn("short=abc", got)


class HookBlockingTests(unittest.TestCase):
    """Drive the PreToolUse hook as a subprocess so the deny path is exercised
    end-to-end (match the real Claude Code hook invocation)."""

    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="bridge-hook-test-"))
        self.job = self.tmp / "job"
        self.job.mkdir()
        (self.job / "$SECRETS_DIR.env").write_text("GOOGLE_PLACES_KEY='xxx'\n")
        self.hook = ROOT / "hooks" / "on_pre_tool_use.py"

    def tearDown(self) -> None:
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _run(self, cmd: str) -> subprocess.CompletedProcess:
        evt = {"tool_name": "Bash", "tool_input": {"command": cmd}}
        env = os.environ.copy()
        env["BRIDGE_TASK_GID"] = "testgid"
        env["BRIDGE_JOB_DIR"] = str(self.job)
        return subprocess.run(
            ["python3", str(self.hook)],
            input=json.dumps(evt).encode(),
            env=env,
            capture_output=True,
            timeout=10,
        )

    def test_cat_secrets_env_blocked(self) -> None:
        res = self._run(f"cat {self.job}/$SECRETS_DIR.env")
        self.assertNotEqual(res.returncode, 0, msg=res.stderr.decode())
        self.assertIn(b"secrets", res.stderr.lower())

    def test_cp_secrets_env_blocked(self) -> None:
        res = self._run(f"cp {self.job}/$SECRETS_DIR.env /tmp/leaked.env")
        self.assertNotEqual(res.returncode, 0)

    def test_source_secrets_env_allowed(self) -> None:
        res = self._run(
            f"set -a; source {self.job}/$SECRETS_DIR.env; set +a; echo loaded"
        )
        self.assertEqual(res.returncode, 0, msg=res.stderr.decode())

    def test_dot_source_secrets_env_allowed(self) -> None:
        res = self._run(f". {self.job}/$SECRETS_DIR.env && curl test")
        self.assertEqual(res.returncode, 0, msg=res.stderr.decode())

    def test_raw_dot_secrets_dir_still_blocked(self) -> None:
        res = self._run("cat $SECRETS_DIR/<secret-file>")
        self.assertNotEqual(res.returncode, 0)

    def test_ls_dot_secrets_dir_blocked(self) -> None:
        res = self._run("ls $SECRETS_DIR/")
        self.assertNotEqual(res.returncode, 0)

    def test_git_add_secrets_env_blocked(self) -> None:
        res = self._run(f"git add {self.job}/$SECRETS_DIR.env")
        self.assertNotEqual(res.returncode, 0)


if __name__ == "__main__":
    unittest.main()
