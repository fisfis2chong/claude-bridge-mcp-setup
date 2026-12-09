#!/usr/bin/env python3
"""Tests for quota exhaustion auto-recovery.

Covers:
  - _scan_tmux_for_quota(): detects SPEND_LIMIT_RE in new tmux.log bytes,
    writes .parked.json, posts [STATUS] comment, tracks scan offset.
  - _apply_quota_park(): reset-time parsing with +5 min buffer; exponential
    backoff (15 → 30 → 60 min) when no time is given.
  - _reset_quota_scan_offset(): advancing the offset after resume so the
    old quota message does not retrigger parking.
  - Unexpected-end handler: quota detected in tmux.log → park instead of strike.

All tests run offline in a temp directory. No real Asana/tmux calls.

Run with:
  python3 tests/test_quota_park.py
"""
from __future__ import annotations

import json
import os
import sys
import time
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch, MagicMock

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

os.environ.setdefault("ASANA_TOKEN", "test-stub")
os.environ.setdefault("ASANA_PROJECT_GID", "0")

# Lazy import so env is set before the module loads.
def _import_bridge(work_dir: str):
    for mod in list(sys.modules):
        if mod == "bridge":
            del sys.modules[mod]
    os.environ["BRIDGE_ROOT"] = str(ROOT)
    os.environ["BRIDGE_WORK"] = work_dir
    import bridge
    return bridge


QUOTA_MSGS = [
    "Claude AI usage limit reached. Your plan's usage resets at 3:00 AM UTC.",
    "You've hit your daily usage limit. Resets in 45 minutes.",
    "Usage limit reached",
    "reached your spend limit for today",
    "rate limit reached, please try again later",
]

NO_QUOTA_MSGS = [
    "Task completed successfully.",
    "Running tests...",
    "[RESULT] done",
    "",
]


class SpendLimitReTests(unittest.TestCase):
    """SPEND_LIMIT_RE matches the right messages."""

    def setUp(self) -> None:
        self.tmp = tempfile.mkdtemp(prefix="bridge-test-quota-")
        self.b = _import_bridge(self.tmp)

    def test_matches_quota_messages(self) -> None:
        for msg in QUOTA_MSGS:
            with self.subTest(msg=msg):
                self.assertIsNotNone(
                    self.b.SPEND_LIMIT_RE.search(msg),
                    f"Expected SPEND_LIMIT_RE to match: {msg!r}",
                )

    def test_no_match_on_normal_messages(self) -> None:
        for msg in NO_QUOTA_MSGS:
            with self.subTest(msg=msg):
                self.assertIsNone(
                    self.b.SPEND_LIMIT_RE.search(msg),
                    f"Expected SPEND_LIMIT_RE NOT to match: {msg!r}",
                )


class ParseResetEpochTests(unittest.TestCase):
    """_parse_reset_epoch extracts the right epoch."""

    def setUp(self) -> None:
        self.tmp = tempfile.mkdtemp(prefix="bridge-test-quota-")
        self.b = _import_bridge(self.tmp)

    def test_resets_in_minutes(self) -> None:
        now = time.time()
        result = self.b._parse_reset_epoch("resets in 30 minutes", now=now)
        self.assertAlmostEqual(result, now + 30 * 60, delta=5)

    def test_resets_at_clock(self) -> None:
        # "resets at 3:00 UTC" — pick the next 03:00 UTC occurrence.
        now = 1700000000.0  # arbitrary fixed epoch
        result = self.b._parse_reset_epoch("resets at 3:00 UTC", now=now)
        self.assertIsNotNone(result)
        # Result should be in the future relative to `now`
        self.assertGreater(result, now)

    def test_no_time_returns_none(self) -> None:
        self.assertIsNone(self.b._parse_reset_epoch("usage limit reached"))


class QuotaBackoffTests(unittest.TestCase):
    """_quota_backoff_seconds returns 15/30/60 min for attempts 1/2/3+."""

    def setUp(self) -> None:
        self.tmp = tempfile.mkdtemp(prefix="bridge-test-quota-")
        self.b = _import_bridge(self.tmp)

    def test_backoff_sequence(self) -> None:
        self.assertEqual(self.b._quota_backoff_seconds(1), 15 * 60)
        self.assertEqual(self.b._quota_backoff_seconds(2), 30 * 60)
        self.assertEqual(self.b._quota_backoff_seconds(3), 60 * 60)
        self.assertEqual(self.b._quota_backoff_seconds(99), 60 * 60)


class BumpQuotaAttemptTests(unittest.TestCase):
    """_bump_quota_attempt persists and increments across calls."""

    def setUp(self) -> None:
        self.tmp = tempfile.mkdtemp(prefix="bridge-test-quota-")
        self.b = _import_bridge(self.tmp)
        # Create job dir
        self.gid = "test-quota-gid-1"
        (Path(self.tmp) / self.gid).mkdir(parents=True, exist_ok=True)

    def test_first_bump_returns_1(self) -> None:
        self.assertEqual(self.b._bump_quota_attempt(self.gid), 1)

    def test_second_bump_returns_2(self) -> None:
        self.b._bump_quota_attempt(self.gid)
        self.assertEqual(self.b._bump_quota_attempt(self.gid), 2)

    def test_persists_to_disk(self) -> None:
        self.b._bump_quota_attempt(self.gid)
        self.b._bump_quota_attempt(self.gid)
        f = Path(self.tmp) / self.gid / ".quota_attempts"
        self.assertEqual(f.read_text().strip(), "2")


class ApplyQuotaParkTests(unittest.TestCase):
    """_apply_quota_park writes .parked.json and posts [STATUS] comment."""

    def setUp(self) -> None:
        self.tmp = tempfile.mkdtemp(prefix="bridge-test-quota-")
        self.b = _import_bridge(self.tmp)
        self.gid = "test-quota-gid-2"
        (Path(self.tmp) / self.gid).mkdir(parents=True, exist_ok=True)
        self.comments: list[str] = []

    def _mock_comment(self, gid: str, text: str) -> str:
        self.comments.append(text)
        return "fake-story-gid"

    def test_parks_with_explicit_reset_time(self) -> None:
        text = "usage limit reached. resets in 20 minutes."
        with patch.object(self.b, "comment", side_effect=self._mock_comment):
            self.b._apply_quota_park(self.gid, text)
        park_file = Path(self.tmp) / self.gid / ".parked.json"
        self.assertTrue(park_file.exists(), ".parked.json should be created")
        state = json.loads(park_file.read_text())
        self.assertEqual(state["kind"], "usage_limit")
        self.assertIsNotNone(state["reset_epoch"])
        # reset_epoch should be in the future with +5 min buffer on 20 min
        # = approx time.time() + 25*60
        self.assertGreater(state["reset_epoch"], time.time() + 20 * 60)
        # Comment should mention [STATUS] and "resuming after"
        self.assertEqual(len(self.comments), 1)
        self.assertIn("[STATUS]", self.comments[0])
        self.assertIn("resuming after", self.comments[0])

    def test_parks_with_backoff_when_no_time(self) -> None:
        text = "usage limit reached"
        with patch.object(self.b, "comment", side_effect=self._mock_comment):
            self.b._apply_quota_park(self.gid, text)
        park_file = Path(self.tmp) / self.gid / ".parked.json"
        self.assertTrue(park_file.exists())
        state = json.loads(park_file.read_text())
        # First attempt → 15 min backoff
        expected_min = time.time() + 14 * 60
        expected_max = time.time() + 16 * 60
        self.assertGreater(state["reset_epoch"], expected_min)
        self.assertLess(state["reset_epoch"], expected_max)
        self.assertIn("~15m", self.comments[0])

    def test_idempotent_when_already_parked(self) -> None:
        text = "usage limit reached"
        with patch.object(self.b, "comment", side_effect=self._mock_comment):
            self.b._apply_quota_park(self.gid, text)
            self.b._apply_quota_park(self.gid, text)  # second call is a no-op
        self.assertEqual(len(self.comments), 1, "Should only post one comment")

    def test_backoff_increases_on_second_hit(self) -> None:
        text = "usage limit reached"
        with patch.object(self.b, "comment", side_effect=self._mock_comment):
            self.b._apply_quota_park(self.gid, text)
        # Simulate resume: delete park file
        (Path(self.tmp) / self.gid / ".parked.json").unlink()
        with patch.object(self.b, "comment", side_effect=self._mock_comment):
            self.b._apply_quota_park(self.gid, text)
        # Second attempt → 30 min backoff label in comment
        self.assertIn("~30m", self.comments[1])


class ScanTmuxForQuotaTests(unittest.TestCase):
    """_scan_tmux_for_quota reads new log bytes and parks on quota error."""

    def setUp(self) -> None:
        self.tmp = tempfile.mkdtemp(prefix="bridge-test-quota-")
        self.b = _import_bridge(self.tmp)
        self.gid = "test-quota-gid-3"
        job_path = Path(self.tmp) / self.gid
        job_path.mkdir(parents=True, exist_ok=True)
        self.log_path = job_path / "tmux.log"
        self.comments: list[str] = []

    def _mock_comment(self, gid: str, text: str) -> str:
        self.comments.append(text)
        return "fake-story-gid"

    def _make_task(self) -> dict:
        return {"gid": self.gid, "name": "test task", "completed": False}

    def test_no_action_when_log_absent(self) -> None:
        with patch.object(self.b, "comment", side_effect=self._mock_comment):
            self.b._scan_tmux_for_quota(self._make_task())
        self.assertEqual(len(self.comments), 0)

    def test_no_action_on_normal_output(self) -> None:
        self.log_path.write_text("Task completed successfully.\n")
        with patch.object(self.b, "comment", side_effect=self._mock_comment):
            self.b._scan_tmux_for_quota(self._make_task())
        self.assertEqual(len(self.comments), 0)
        park_file = Path(self.tmp) / self.gid / ".parked.json"
        self.assertFalse(park_file.exists())

    def test_parks_on_quota_message(self) -> None:
        self.log_path.write_text(
            "Some output...\nClaude AI usage limit reached. Resets in 30 minutes.\n"
        )
        with patch.object(self.b, "comment", side_effect=self._mock_comment):
            self.b._scan_tmux_for_quota(self._make_task())
        park_file = Path(self.tmp) / self.gid / ".parked.json"
        self.assertTrue(park_file.exists(), ".parked.json should be created")
        self.assertEqual(len(self.comments), 1)
        self.assertIn("[STATUS]", self.comments[0])
        self.assertIn("quota exhausted", self.comments[0])

    def test_scan_offset_advances_across_ticks(self) -> None:
        self.log_path.write_text("Normal output.\n")
        with patch.object(self.b, "comment", side_effect=self._mock_comment):
            self.b._scan_tmux_for_quota(self._make_task())
        self.assertEqual(len(self.comments), 0)
        # Offset file should now exist and point past the initial content.
        offset_file = Path(self.tmp) / self.gid / ".quota_scan_offset"
        self.assertTrue(offset_file.exists())
        offset_after_first = int(offset_file.read_text().strip())
        self.assertGreater(offset_after_first, 0)

        # Append quota error — the scan should pick it up.
        with self.log_path.open("a") as f:
            f.write("Usage limit reached. Resets in 10 minutes.\n")
        with patch.object(self.b, "comment", side_effect=self._mock_comment):
            self.b._scan_tmux_for_quota(self._make_task())
        self.assertEqual(len(self.comments), 1)

    def test_no_rescan_of_old_quota_after_reset_offset(self) -> None:
        self.log_path.write_text("Usage limit reached.\n")
        with patch.object(self.b, "comment", side_effect=self._mock_comment):
            self.b._scan_tmux_for_quota(self._make_task())
        self.assertEqual(len(self.comments), 1)
        # Simulate resume: remove park file, reset scan offset.
        (Path(self.tmp) / self.gid / ".parked.json").unlink()
        self.b._reset_quota_scan_offset(self.gid)
        # Next tick should NOT re-detect the old message.
        with patch.object(self.b, "comment", side_effect=self._mock_comment):
            self.b._scan_tmux_for_quota(self._make_task())
        self.assertEqual(len(self.comments), 1, "Should not re-park after offset reset")

    def test_skips_when_already_parked(self) -> None:
        self.log_path.write_text("Usage limit reached.\n")
        # Pre-park the job.
        park_file = Path(self.tmp) / self.gid / ".parked.json"
        park_file.write_text(json.dumps({"session_id": "", "reset_epoch": time.time() + 3600,
                                          "excerpt": "", "kind": "usage_limit", "parked_at": time.time(), "attempt": 1}))
        with patch.object(self.b, "comment", side_effect=self._mock_comment):
            self.b._scan_tmux_for_quota(self._make_task())
        self.assertEqual(len(self.comments), 0, "Should not post comment when already parked")


class UnexpectedEndQuotaTests(unittest.TestCase):
    """When tmux dies and log has quota error, park instead of counting strike."""

    def setUp(self) -> None:
        self.tmp = tempfile.mkdtemp(prefix="bridge-test-quota-")
        self.b = _import_bridge(self.tmp)
        self.gid = "test-quota-gid-4"
        job_path = Path(self.tmp) / self.gid
        job_path.mkdir(parents=True, exist_ok=True)
        self.log_path = job_path / "tmux.log"
        self.comments: list[str] = []

    def _mock_comment(self, gid: str, text: str) -> str:
        self.comments.append(text)
        return "fake-story-gid"

    def test_quota_error_in_log_parks_without_strike(self) -> None:
        self.log_path.write_text(
            "Working on task...\nUsage limit reached. Resets at 3:00 UTC.\n"
        )
        with patch.object(self.b, "comment", side_effect=self._mock_comment):
            self.b._apply_quota_park(self.gid, self.log_path.read_text())
        park_file = Path(self.tmp) / self.gid / ".parked.json"
        self.assertTrue(park_file.exists())
        # Strike counter should NOT have been incremented.
        strike_file = Path(self.tmp) / self.gid / ".unexpected_ends"
        self.assertFalse(strike_file.exists(), "No strike should be recorded for quota exhaustion")
        state = json.loads(park_file.read_text())
        self.assertEqual(state["kind"], "usage_limit")


if __name__ == "__main__":
    unittest.main()
