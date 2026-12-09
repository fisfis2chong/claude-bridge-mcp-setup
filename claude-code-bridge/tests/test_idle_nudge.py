#!/usr/bin/env python3
"""Tests for the idle-without-result nudge logic.

Covers:
  - _last_OWNER_and_bridge_cid() comment scanner
  - _check_idle_nudge() behavior: guards, first nudge, second nudge, stall escalation

We mock Asana API calls, tmux calls, and file-system state so tests run
offline in a temp directory. No real sessions are started.

Run with:
  python3 tests/test_idle_nudge.py
"""
from __future__ import annotations

import json
import os
import sys
import time
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

os.environ.setdefault("ASANA_TOKEN", "test-stub")
os.environ.setdefault("ASANA_PROJECT_GID", "0")


def _make_comment(gid: str, text: str, created_offset: int = 0) -> dict:
    """Build a minimal comment dict as list_comments would return it."""
    ts = time.strftime(
        "%Y-%m-%dT%H:%M:%S.000Z",
        time.gmtime(time.time() - created_offset),
    )
    return {"gid": gid, "text": text, "type": "comment", "created_at": ts}


class LastOWNERAndBridgeCidTests(unittest.TestCase):
    """Unit tests for _last_OWNER_and_bridge_cid()."""

    def setUp(self) -> None:
        os.environ["BRIDGE_ROOT"] = str(ROOT)
        os.environ["BRIDGE_WORK"] = "/tmp/bridge-test-work-nudge"
        for mod in list(sys.modules):
            if mod == "bridge":
                del sys.modules[mod]
        import bridge
        self.b = bridge

    def test_empty_comments(self) -> None:
        a, b, t = self.b._last_OWNER_and_bridge_cid([])
        self.assertEqual(a, "")
        self.assertEqual(b, "")
        self.assertFalse(t)

    def test_only_bridge_status_no_OWNER(self) -> None:
        comments = [
            _make_comment("c1", "[STATUS] claimed by OWNER."),
            _make_comment("c2", "[STATUS] model: sonnet."),
            _make_comment("c3", "[STATUS] turn complete — did the thing"),
        ]
        a, b, t = self.b._last_OWNER_and_bridge_cid(comments)
        self.assertEqual(a, "")
        self.assertEqual(b, "c3")
        self.assertFalse(t)

    def test_OWNER_comment_before_bridge_status(self) -> None:
        comments = [
            _make_comment("c1", "[STATUS] claimed by OWNER."),
            _make_comment("c2", "Hey Claude, please do X"),  # OWNER
            _make_comment("c3", "[STATUS] working. last tool: Bash"),
            _make_comment("c4", "[STATUS] turn complete — did X"),
        ]
        a, b, t = self.b._last_OWNER_and_bridge_cid(comments)
        self.assertEqual(a, "c2")
        self.assertEqual(b, "c4")
        self.assertFalse(t)

    def test_terminal_result_found(self) -> None:
        comments = [
            _make_comment("c1", "[STATUS] claimed by OWNER."),
            _make_comment("c2", "Do the thing"),  # OWNER
            _make_comment("c3", "[STATUS] working."),
            _make_comment("c4", "[RESULT] Done! All tests pass."),
        ]
        a, b, t = self.b._last_OWNER_and_bridge_cid(comments)
        self.assertEqual(a, "c2")
        self.assertEqual(b, "c4")
        self.assertTrue(t)

    def test_terminal_question_found(self) -> None:
        comments = [
            _make_comment("c1", "[STATUS] claimed."),
            _make_comment("c2", "Start"),
            _make_comment("c3", "[QUESTION] 1) yes 2) no"),
        ]
        a, b, t = self.b._last_OWNER_and_bridge_cid(comments)
        self.assertTrue(t)

    def test_terminal_action_needed_found(self) -> None:
        comments = [
            _make_comment("c1", "[STATUS] claimed."),
            _make_comment("c2", "Go"),
            _make_comment("c3", "[ACTION NEEDED] tap Allow on the phone"),
        ]
        _, _, t = self.b._last_OWNER_and_bridge_cid(comments)
        self.assertTrue(t)

    def test_heartbeat_skipped(self) -> None:
        """Watcher heartbeats are excluded from latest_bridge_cid tracking."""
        comments = [
            _make_comment("c1", "Do stuff"),  # OWNER
            _make_comment("c2", "[STATUS] heartbeat: session alive. Doing: foo"),
            _make_comment("c3", "[STATUS] turn complete — done"),
        ]
        a, b, t = self.b._last_OWNER_and_bridge_cid(comments)
        self.assertEqual(a, "c1")
        self.assertEqual(b, "c3")
        self.assertFalse(t)

    def test_only_heartbeats_no_other_bridge(self) -> None:
        """If only heartbeats follow the last OWNER comment, latest_bridge_cid is ""."""
        comments = [
            _make_comment("c1", "Do stuff"),  # OWNER
            _make_comment("c2", "[STATUS] heartbeat: session alive. Doing: foo"),
        ]
        a, b, t = self.b._last_OWNER_and_bridge_cid(comments)
        self.assertEqual(a, "c1")
        self.assertEqual(b, "")
        self.assertFalse(t)

    def test_multiple_OWNER_comments(self) -> None:
        """latest_bridge_cid only looks after the LAST OWNER comment."""
        comments = [
            _make_comment("c1", "Do X"),       # OWNER 1
            _make_comment("c2", "[STATUS] working."),
            _make_comment("c3", "[RESULT] Done X"),  # terminal bridge
            _make_comment("c4", "Now do Y"),   # OWNER 2 — resets the window
            _make_comment("c5", "[STATUS] turn complete — started Y"),
        ]
        a, b, t = self.b._last_OWNER_and_bridge_cid(comments)
        self.assertEqual(a, "c4")
        self.assertEqual(b, "c5")
        self.assertFalse(t)  # [RESULT] c3 is BEFORE c4 (OWNER), so not counted


class CheckIdleNudgeTests(unittest.TestCase):
    """Integration-style tests for _check_idle_nudge()."""

    def setUp(self) -> None:
        self.tmpdir = Path(tempfile.mkdtemp(prefix="bridge-nudge-test-"))
        work = self.tmpdir / "work"
        work.mkdir()
        os.environ["BRIDGE_ROOT"] = str(self.tmpdir)
        os.environ["BRIDGE_WORK"] = str(work)
        os.environ["BRIDGE_NUDGE_GRACE_SECONDS"] = "90"
        os.environ["BRIDGE_NUDGE_INTERVAL_SECONDS"] = "60"
        os.environ["BRIDGE_NUDGE_MAX"] = "2"
        for mod in list(sys.modules):
            if mod == "bridge":
                del sys.modules[mod]
        import bridge
        self.bridge = bridge
        self.gid = "test-task-123"
        self.task = {"gid": self.gid, "name": "Test Task"}
        # Pre-create the job dir and stop-events (simulating a completed turn).
        self.job = work / self.gid
        self.job.mkdir()
        # Mocks.
        self.tmux_sent: list[str] = []
        self.comments_posted: list[tuple[str, str]] = []
        self.sections_moved: list[tuple[str, str]] = []
        bridge.tmux_session_exists = lambda name: True  # type: ignore[assignment]
        bridge.tmux_session_name = lambda gid: f"br-{gid}-n1"  # type: ignore[assignment]
        bridge.tmux_send = lambda name, text, press_enter=True: self.tmux_sent.append(text)  # type: ignore[assignment]
        bridge.comment = lambda gid, text: self.comments_posted.append((gid, text))  # type: ignore[assignment]
        bridge.move_task = lambda gid, section: self.sections_moved.append((gid, section))  # type: ignore[assignment]
        bridge.is_parked = lambda gid: False  # type: ignore[assignment]
        bridge.is_taken_over = lambda gid: False  # type: ignore[assignment]
        # Default: list_comments returns a [STATUS] turn complete with no terminal.
        self._comments: list[dict] = [
            _make_comment("c1", "[STATUS] claimed by OWNER."),
            _make_comment("c2", "Do the task"),  # OWNER
            _make_comment("c3", "[STATUS] turn complete — did stuff"),
        ]
        bridge.list_comments = lambda gid: list(self._comments)  # type: ignore[assignment]

    def tearDown(self) -> None:
        import shutil
        shutil.rmtree(self.tmpdir, ignore_errors=True)
        for key in ("BRIDGE_ROOT", "BRIDGE_WORK", "BRIDGE_NUDGE_GRACE_SECONDS",
                    "BRIDGE_NUDGE_INTERVAL_SECONDS", "BRIDGE_NUDGE_MAX"):
            os.environ.pop(key, None)

    def _write_stop_log(self, age_seconds: float = 120.0) -> None:
        """Write stop-events.ndjson with mtime set to `age_seconds` ago."""
        stop_log = self.job / "stop-events.ndjson"
        stop_log.write_text(json.dumps({"session_id": "sid-1"}) + "\n")
        mtime = time.time() - age_seconds
        os.utime(stop_log, (mtime, mtime))

    def test_no_nudge_when_nudge_max_zero(self) -> None:
        os.environ["BRIDGE_NUDGE_MAX"] = "0"
        for mod in list(sys.modules):
            if mod == "bridge":
                del sys.modules[mod]
        import bridge
        bridge.tmux_session_exists = lambda name: True  # type: ignore[assignment]
        bridge.is_parked = lambda gid: False  # type: ignore[assignment]
        bridge.is_taken_over = lambda gid: False  # type: ignore[assignment]
        bridge.list_comments = lambda gid: list(self._comments)  # type: ignore[assignment]
        sent: list[str] = []
        bridge.tmux_send = lambda name, text, press_enter=True: sent.append(text)  # type: ignore[assignment]
        self._write_stop_log(age_seconds=120)
        bridge._check_idle_nudge(self.task)
        self.assertEqual(sent, [])

    def test_no_nudge_when_parked(self) -> None:
        self.bridge.is_parked = lambda gid: True  # type: ignore[assignment]
        self._write_stop_log()
        self.bridge._check_idle_nudge(self.task)
        self.assertEqual(self.tmux_sent, [])

    def test_no_nudge_no_stop_log(self) -> None:
        """No completed turn → no nudge."""
        # stop-events.ndjson absent
        self.bridge._check_idle_nudge(self.task)
        self.assertEqual(self.tmux_sent, [])

    def test_no_nudge_within_grace_period(self) -> None:
        """Turn ended 30s ago — within 90s grace period → no nudge."""
        self._write_stop_log(age_seconds=30)
        self.bridge._check_idle_nudge(self.task)
        self.assertEqual(self.tmux_sent, [])

    def test_no_nudge_mid_turn(self) -> None:
        """last_action.txt newer than stop-events → Claude is mid-turn → no nudge."""
        self._write_stop_log(age_seconds=120)
        last_action = self.job / "last_action.txt"
        last_action.write_text("$ pytest")
        # last_action mtime = now > stop_log mtime → mid-turn
        self.bridge._check_idle_nudge(self.task)
        self.assertEqual(self.tmux_sent, [])

    def test_no_nudge_when_terminal_marker_latest(self) -> None:
        """Latest bridge comment is [RESULT] → no nudge."""
        self._comments = [
            _make_comment("c1", "Do the task"),
            _make_comment("c2", "[RESULT] all done!"),
        ]
        self._write_stop_log(age_seconds=120)
        self.bridge._check_idle_nudge(self.task)
        self.assertEqual(self.tmux_sent, [])

    def test_first_nudge_fires_after_grace(self) -> None:
        """Normal case: 120s after turn end → first nudge injected."""
        self._write_stop_log(age_seconds=120)
        self.bridge._check_idle_nudge(self.task)
        self.assertEqual(len(self.tmux_sent), 1)
        self.assertIn("[RESULT]", self.tmux_sent[0])
        self.assertIn("[QUESTION]", self.tmux_sent[0])
        # nudge_state.json written
        state = json.loads((self.job / "nudge_state.json").read_text())
        self.assertEqual(state["nudge_count"], 1)

    def test_second_nudge_after_interval(self) -> None:
        """Second nudge fires after NUDGE_INTERVAL_SECONDS."""
        self._write_stop_log(age_seconds=200)
        # Simulate first nudge was sent 70s ago.
        (self.job / "nudge_state.json").write_text(json.dumps({
            "episode_last_bridge_cid": "c3",
            "episode_start_ts": time.time() - 200,
            "nudge_count": 1,
            "last_nudge_ts": time.time() - 70,
            "stall_posted": False,
        }))
        self.bridge._check_idle_nudge(self.task)
        self.assertEqual(len(self.tmux_sent), 1)
        state = json.loads((self.job / "nudge_state.json").read_text())
        self.assertEqual(state["nudge_count"], 2)

    def test_no_second_nudge_too_soon(self) -> None:
        """Second nudge blocked if interval hasn't elapsed."""
        self._write_stop_log(age_seconds=200)
        (self.job / "nudge_state.json").write_text(json.dumps({
            "episode_last_bridge_cid": "c3",
            "episode_start_ts": time.time() - 200,
            "nudge_count": 1,
            "last_nudge_ts": time.time() - 10,  # only 10s ago
            "stall_posted": False,
        }))
        self.bridge._check_idle_nudge(self.task)
        self.assertEqual(self.tmux_sent, [])

    def test_stall_after_max_nudges(self) -> None:
        """After NUDGE_MAX nudges, task moves to Waiting and beep fires."""
        self._write_stop_log(age_seconds=300)
        (self.job / "nudge_state.json").write_text(json.dumps({
            "episode_last_bridge_cid": "c3",
            "episode_start_ts": time.time() - 300,
            "nudge_count": 2,  # already at max
            "last_nudge_ts": time.time() - 70,
            "stall_posted": False,
        }))
        self.bridge._check_idle_nudge(self.task)
        # Should NOT inject into tmux — stall path
        self.assertEqual(self.tmux_sent, [])
        # Should post stall [STATUS] comment
        self.assertEqual(len(self.comments_posted), 1)
        self.assertIn("stalled", self.comments_posted[0][1])
        # Should move to waiting
        self.assertEqual(self.sections_moved, [(self.gid, "waiting")])
        # nudge_state should mark stall_posted
        state = json.loads((self.job / "nudge_state.json").read_text())
        self.assertTrue(state["stall_posted"])

    def test_no_repeat_stall(self) -> None:
        """Stall posted once → subsequent calls are no-ops."""
        self._write_stop_log(age_seconds=300)
        (self.job / "nudge_state.json").write_text(json.dumps({
            "episode_last_bridge_cid": "c3",
            "episode_start_ts": time.time() - 300,
            "nudge_count": 2,
            "last_nudge_ts": time.time() - 70,
            "stall_posted": True,
        }))
        self.bridge._check_idle_nudge(self.task)
        self.assertEqual(self.tmux_sent, [])
        self.assertEqual(self.comments_posted, [])
        self.assertEqual(self.sections_moved, [])

    def test_episode_resets_on_new_bridge_comment(self) -> None:
        """If latest_bridge_cid changes (Claude posted something new), episode resets."""
        self._write_stop_log(age_seconds=200)
        # State was tracking an OLD cid "c-old", but comments now show "c3"
        (self.job / "nudge_state.json").write_text(json.dumps({
            "episode_last_bridge_cid": "c-old",
            "episode_start_ts": time.time() - 200,
            "nudge_count": 2,
            "last_nudge_ts": time.time() - 70,
            "stall_posted": False,
        }))
        self.bridge._check_idle_nudge(self.task)
        # Episode reset → first nudge (not stall)
        self.assertEqual(len(self.tmux_sent), 1)
        state = json.loads((self.job / "nudge_state.json").read_text())
        self.assertEqual(state["nudge_count"], 1)
        self.assertFalse(state["stall_posted"])

    def test_terminal_clears_nudge_state(self) -> None:
        """When terminal marker is latest, nudge_state.json is cleaned up."""
        self._comments = [
            _make_comment("c1", "Do stuff"),
            _make_comment("c2", "[RESULT] Done!"),
        ]
        self._write_stop_log(age_seconds=200)
        (self.job / "nudge_state.json").write_text(json.dumps({
            "episode_last_bridge_cid": "c1",
            "nudge_count": 1,
        }))
        self.bridge._check_idle_nudge(self.task)
        self.assertFalse((self.job / "nudge_state.json").exists())

    def test_no_nudge_no_tmux(self) -> None:
        """No tmux session → no nudge."""
        self.bridge.tmux_session_exists = lambda name: False  # type: ignore[assignment]
        self._write_stop_log(age_seconds=120)
        self.bridge._check_idle_nudge(self.task)
        self.assertEqual(self.tmux_sent, [])

    def test_no_nudge_when_no_non_heartbeat_bridge_comment(self) -> None:
        """Only heartbeat comments after last OWNER → nothing to nudge about."""
        self._comments = [
            _make_comment("c1", "Do stuff"),  # OWNER
            _make_comment("c2", "[STATUS] heartbeat: session alive. Doing: foo"),
        ]
        self._write_stop_log(age_seconds=120)
        self.bridge._check_idle_nudge(self.task)
        self.assertEqual(self.tmux_sent, [])


if __name__ == "__main__":
    unittest.main(verbosity=2)
