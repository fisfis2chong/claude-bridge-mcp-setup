#!/usr/bin/env python3
"""Tests for the PROJ-N progress line + script stall check (progress_watch.py).

Run with:  python3 tests/test_progress_watch.py
"""
from __future__ import annotations

import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import progress_watch as pw  # noqa: E402


class ParseTests(unittest.TestCase):
    def test_parses_pct_and_step(self):
        self.assertEqual(pw.parse_progress("42|running tests\n"), (42, "running tests"))

    def test_clamps_pct(self):
        self.assertEqual(pw.parse_progress("250|x")[0], 100)

    def test_rejects_garbage(self):
        self.assertIsNone(pw.parse_progress("hello world"))
        self.assertIsNone(pw.parse_progress(""))

    def test_format_line(self):
        self.assertEqual(pw.format_line(7, "editing bridge.py"), "[PROGRESS] 7% - editing bridge.py")
        self.assertIn("self-heal: restarted", pw.format_line(7, "x", "restarted"))


class StallTests(unittest.TestCase):
    T0 = 1_000_000.0

    def test_unchanged_for_20_min_is_stalled(self):
        st = pw.step_state({}, 30, "step A", self.T0)
        self.assertFalse(pw.is_stalled(st, self.T0 + 19 * 60))
        self.assertTrue(pw.is_stalled(st, self.T0 + 20 * 60))

    def test_pct_change_resets_clock(self):
        st = pw.step_state({}, 30, "step A", self.T0)
        st = pw.step_state(st, 31, "step A", self.T0 + 19 * 60)
        self.assertFalse(pw.is_stalled(st, self.T0 + 25 * 60))

    def test_step_change_resets_clock(self):
        st = pw.step_state({}, 30, "step A", self.T0)
        st = pw.step_state(st, 30, "step B", self.T0 + 19 * 60)
        self.assertFalse(pw.is_stalled(st, self.T0 + 25 * 60))

    def test_same_values_do_not_reset(self):
        st = pw.step_state({}, 30, "step A", self.T0)
        st = pw.step_state(st, 30, "step A", self.T0 + 10 * 60)
        self.assertEqual(st["changed_ts"], self.T0)
        self.assertTrue(pw.is_stalled(st, self.T0 + 20 * 60))

    def test_no_state_is_not_stalled(self):
        self.assertFalse(pw.is_stalled({}, self.T0))

    def test_check_cadence_is_15_min(self):
        self.assertFalse(pw.due_for_check(self.T0, self.T0 + 14 * 60))
        self.assertTrue(pw.due_for_check(self.T0, self.T0 + 15 * 60))


if __name__ == "__main__":
    unittest.main(verbosity=2)
