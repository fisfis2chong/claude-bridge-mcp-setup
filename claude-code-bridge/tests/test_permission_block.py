#!/usr/bin/env python3
"""Tests for _check_permission_block (PROJ-N): offline, temp job dir.

Run: python3 tests/test_permission_block.py
"""
from __future__ import annotations
import json, os, sys, tempfile, time, unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
os.environ.setdefault("ASANA_TOKEN", "test-stub")
os.environ.setdefault("ASANA_PROJECT_GID", "0")
import bridge  # noqa: E402


class PermissionBlockTests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.comments = []
        self.labels = []
        jira = mock.Mock()
        jira.add_needs_input_label.side_effect = lambda g: self.labels.append(("add", g))
        jira.remove_needs_input_label.side_effect = lambda g: self.labels.append(("rm", g))
        self.patches = [
            mock.patch.object(bridge, "job_dir", lambda gid: self.tmp),
            mock.patch.object(bridge, "comment", lambda gid, t: self.comments.append(t)),
            mock.patch.object(bridge, "_jira", jira),
            mock.patch.object(bridge, "_jira_enabled", True),
        ]
        for p in self.patches:
            p.start()
        self.task = {"gid": "PROJ-N"}

    def tearDown(self):
        for p in self.patches:
            p.stop()

    def _pending(self, age_min, key="k1"):
        (self.tmp / "pending_tools.json").write_text(json.dumps(
            {key: {"ts": time.time() - age_min * 60, "tool": "Bash", "cmd": "docker compose up -d"}}))

    def _tmux(self, stale_s):
        p = self.tmp / "tmux.log"
        p.write_text("x")
        os.utime(p, (time.time() - stale_s,) * 2)

    def test_young_pending_not_flagged(self):
        self._pending(5); self._tmux(900)
        bridge._check_permission_block(self.task)
        self.assertEqual(self.comments, [])

    def test_old_pending_but_pane_active_not_flagged(self):
        self._pending(30); self._tmux(10)
        bridge._check_permission_block(self.task)
        self.assertEqual(self.comments, [])

    def test_old_pending_static_pane_flagged_once_then_cleared(self):
        self._pending(20); self._tmux(900)
        bridge._check_permission_block(self.task)
        bridge._check_permission_block(self.task)  # second sweep: no repeat
        self.assertEqual(len(self.comments), 1)
        self.assertTrue(self.comments[0].startswith("[STATUS] blocked on permission: Bash: docker compose up -d"))
        self.assertEqual(self.labels, [])  # PROJ-N: status line only, no needs-input push
        (self.tmp / "pending_tools.json").write_text("{}")  # call finished
        bridge._check_permission_block(self.task)
        self.assertEqual(self.labels, [])
        self.assertFalse((self.tmp / "permission_block_flagged.json").exists())

    def test_disabled(self):
        self._pending(60); self._tmux(900)
        with mock.patch.object(bridge, "PERMISSION_BLOCK_MINUTES", 0):
            bridge._check_permission_block(self.task)
        self.assertEqual(self.comments, [])


class HookHelperTests(unittest.TestCase):
    def test_add_clear_roundtrip(self):
        sys.path.insert(0, str(ROOT / "hooks"))
        import _bridge as hb
        d = tempfile.mkdtemp()
        with mock.patch.dict(os.environ, {"BRIDGE_JOB_DIR": d}):
            evt = {"tool_name": "Bash", "tool_input": {"command": "ls  -l\n/tmp"}, "tool_use_id": "t1"}
            hb.pending_tool_add(evt)
            data = json.loads((Path(d) / "pending_tools.json").read_text())
            self.assertEqual(data["t1"]["cmd"], "ls -l /tmp")
            hb.pending_tool_clear(evt)
            self.assertEqual(json.loads((Path(d) / "pending_tools.json").read_text()), {})


if __name__ == "__main__":
    unittest.main(verbosity=2)
