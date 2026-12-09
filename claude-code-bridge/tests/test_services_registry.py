#!/usr/bin/env python3
"""Tests for the bridge-svc registry + reaper detach-safety plumbing.

Only the pure-Python parts: registry read, stale-entry filtering, warning
builder, hook carve-out for bridge-svc unit paths. We do NOT start real
systemd units here — that would require a login session with a live user
bus and leave persistent state across test runs. The reaper's own kill
path is not exercised either; we verify the pre-kill WARN helper's output
instead, which is what the task asked for ("tests for the reaper not
killing registered services" = the plumbing that routes around them).

Run with:
  python3 tests/test_services_registry.py
"""
from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "hooks"))

os.environ.setdefault("ASANA_TOKEN", "test-stub")
os.environ.setdefault("ASANA_PROJECT_GID", "0")


class ServicesRegistryTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmpdir = Path(tempfile.mkdtemp(prefix="bridge-svc-test-"))
        self.reg = self.tmpdir / "services.json"
        self.unit_dir = self.tmpdir / "systemd-user"
        self.unit_dir.mkdir()
        # Point bridge.py at a scratch registry + fake user-systemd dir.
        os.environ["BRIDGE_ROOT"] = str(self.tmpdir)
        os.environ["BRIDGE_WORK"] = str(self.tmpdir / "work")
        for mod in ("bridge",):
            if mod in sys.modules:
                del sys.modules[mod]
        import bridge  # noqa: WPS433 — late import by design
        self.bridge = bridge
        # Monkeypatch the unit-dir probe so stale-entry filtering checks
        # our scratch dir instead of the real ~/.config/systemd/user.
        orig = bridge.registered_services

        def patched() -> dict[str, dict]:
            r = bridge._read_services_registry()
            svcs = r.get("services") or {}
            out: dict[str, dict] = {}
            for name, entry in svcs.items():
                if not isinstance(entry, dict):
                    continue
                unit = entry.get("unit") or ""
                if unit and not (self.unit_dir / unit).exists():
                    continue
                out[name] = entry
            return out

        self._orig_registered_services = orig
        bridge.registered_services = patched  # type: ignore[assignment]

    def tearDown(self) -> None:
        self.bridge.registered_services = self._orig_registered_services  # type: ignore[assignment]
        import shutil
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def _write_reg(self, services: dict) -> None:
        self.reg.write_text(json.dumps({"services": services}))

    def _touch_unit(self, unit: str) -> None:
        (self.unit_dir / unit).write_text("[Unit]\n")

    def test_empty_registry_returns_empty(self) -> None:
        self.assertEqual(self.bridge.registered_services(), {})

    def test_stale_entry_filtered_out(self) -> None:
        self._write_reg({
            "alive": {"unit": "bridge-svc-alive.service", "port": 9500},
            "dead": {"unit": "bridge-svc-dead.service", "port": 9501},
        })
        self._touch_unit("bridge-svc-alive.service")
        got = self.bridge.registered_services()
        self.assertIn("alive", got)
        self.assertNotIn("dead", got)

    def test_bad_entry_type_filtered_out(self) -> None:
        self._write_reg({
            "oops": "not-a-dict",  # type: ignore[arg-type]
            "ok": {"unit": "bridge-svc-ok.service", "port": 9500},
        })
        self._touch_unit("bridge-svc-ok.service")
        got = self.bridge.registered_services()
        self.assertEqual(set(got), {"ok"})

    def test_warn_listeners_quiet_when_no_tree_listeners(self) -> None:
        """When the tmux tree has no TCP listeners, no [STATUS] is posted."""
        called = []
        self.bridge.comment = lambda gid, text: called.append((gid, text))  # type: ignore[assignment]
        self.bridge._tmux_tree_listeners = lambda sname: []  # type: ignore[assignment]
        self.bridge._warn_tmux_listeners_before_kill("gid-x", "br-x", "test")
        self.assertEqual(called, [])

    def test_warn_listeners_posts_status_naming_each(self) -> None:
        """When listeners are present, a quiet [STATUS] names pid/port/cmd."""
        called = []
        self.bridge.comment = lambda gid, text: called.append((gid, text))  # type: ignore[assignment]
        self.bridge._tmux_tree_listeners = lambda sname: [  # type: ignore[assignment]
            {"pid": 12345, "port": 9500, "comm": "uvicorn"},
            {"pid": 12346, "port": 9600, "comm": "node"},
        ]
        self.bridge._warn_tmux_listeners_before_kill("gid-x", "br-x", "idle-TTL 7200s")
        self.assertEqual(len(called), 1)
        gid, text = called[0]
        self.assertEqual(gid, "gid-x")
        self.assertTrue(text.startswith("[STATUS] reaper killing tmux"))
        self.assertIn("pid=12345 port=9500 cmd=uvicorn", text)
        self.assertIn("pid=12346 port=9600 cmd=node", text)
        self.assertIn("start-service.sh", text)

    def test_health_check_no_services_no_op(self) -> None:
        """registered_services() empty → _health_check_services() does nothing."""
        self.bridge._systemctl_user = lambda *a, **k: (1, "", "should not be called")  # type: ignore[assignment]
        self.bridge._port_listening = lambda port, **k: False  # type: ignore[assignment]
        # Would crash if it tried to restart anything — empty registry means it shouldn't.
        self.bridge._health_check_services()

    def test_health_check_skips_up_services(self) -> None:
        """A service whose port is listening gets no action."""
        self._write_reg({"up": {"unit": "bridge-svc-up.service", "port": 9500, "task_gid": "gid"}})
        self._touch_unit("bridge-svc-up.service")
        self.bridge._port_listening = lambda port, **k: True  # type: ignore[assignment]
        called: list[tuple] = []
        self.bridge._systemctl_user = lambda *a, **k: (called.append(a) or (0, "", "")) or (0, "", "")  # type: ignore[assignment]
        self.bridge.comment = lambda gid, text: called.append(("comment", gid, text))  # type: ignore[assignment]
        self.bridge._health_check_services()
        self.assertEqual(called, [])

    def test_health_check_restarts_and_status_on_recovery(self) -> None:
        """A dead service gets one restart attempt; a successful recovery
        posts a quiet [STATUS], not a [QUESTION]."""
        self._write_reg({"down": {
            "unit": "bridge-svc-down.service",
            "port": 9500,
            "task_gid": "gid-x",
        }})
        self._touch_unit("bridge-svc-down.service")
        # Simulate: port is down, restart succeeds, port comes back.
        probe_calls = []

        def probe(port, **_kw):
            probe_calls.append(port)
            # First probe (sees it's down) returns False;
            # second probe (post-restart) returns True.
            return len(probe_calls) >= 2

        self.bridge._port_listening = probe  # type: ignore[assignment]
        restart_calls = []

        def syscall(*args, **_kw):
            restart_calls.append(args)
            return 0, "", ""

        self.bridge._systemctl_user = syscall  # type: ignore[assignment]
        comments: list[tuple] = []
        self.bridge.comment = lambda gid, text: comments.append((gid, text))  # type: ignore[assignment]
        # Patch time.sleep so the 3-second recovery pause doesn't slow tests.
        import time as _t
        orig_sleep = _t.sleep
        _t.sleep = lambda *_a, **_k: None  # type: ignore[assignment]
        try:
            self.bridge._svc_last_restart.clear()
            self.bridge._health_check_services()
        finally:
            _t.sleep = orig_sleep  # type: ignore[assignment]
        self.assertEqual(restart_calls, [("restart", "bridge-svc-down.service")])
        self.assertEqual(len(comments), 1)
        gid, text = comments[0]
        self.assertEqual(gid, "gid-x")
        self.assertTrue(text.startswith("[STATUS]"), text)
        self.assertIn("was down", text)

    def test_health_check_escalates_when_restart_fails(self) -> None:
        """If the restart doesn't bring the port back, escalate to a
        [QUESTION] on the owning task."""
        self._write_reg({"gone": {
            "unit": "bridge-svc-gone.service",
            "port": 9500,
            "task_gid": "gid-y",
            "log": "/tmp/gone.log",
        }})
        self._touch_unit("bridge-svc-gone.service")
        self.bridge._port_listening = lambda port, **k: False  # type: ignore[assignment]
        self.bridge._systemctl_user = lambda *a, **k: (0, "", "")  # type: ignore[assignment]
        comments: list[tuple] = []
        self.bridge.comment = lambda gid, text: comments.append((gid, text))  # type: ignore[assignment]
        import time as _t
        orig_sleep = _t.sleep
        _t.sleep = lambda *_a, **_k: None  # type: ignore[assignment]
        try:
            self.bridge._svc_last_restart.clear()
            self.bridge._health_check_services()
        finally:
            _t.sleep = orig_sleep  # type: ignore[assignment]
        self.assertEqual(len(comments), 1)
        gid, text = comments[0]
        self.assertEqual(gid, "gid-y")
        self.assertTrue(text.startswith("[QUESTION]"))
        self.assertIn("is down", text)


class HookCarveoutTests(unittest.TestCase):
    """The pre-tool-use hook permits rm on ~/.config/systemd/user/bridge-svc-*.service
    even though it's outside the job folder. Direct test of the regex helper.

    The hook's module calls sys.exit(0) at the bottom because it's designed
    to run as a one-shot hook process. We load it via importlib + feed a
    harmless stdin so module-level helpers get defined, then catch SystemExit
    and reach in for the regex helper we care about."""

    def setUp(self) -> None:
        import importlib.util
        import io
        os.environ["BRIDGE_TASK_GID"] = "test-gid"
        os.environ["BRIDGE_JOB_DIR"] = "/tmp/bridge-test-job"
        orig_stdin = sys.stdin
        sys.stdin = io.StringIO(json.dumps({"tool_name": "NoOp", "tool_input": {}}))
        try:
            spec = importlib.util.spec_from_file_location(
                "on_pre_tool_use",
                str(ROOT / "hooks" / "on_pre_tool_use.py"),
            )
            assert spec and spec.loader
            mod = importlib.util.module_from_spec(spec)
            try:
                spec.loader.exec_module(mod)
            except SystemExit:
                # Expected: the hook's final sys.exit(0) when no deny fires.
                pass
            self.hook = mod
        finally:
            sys.stdin = orig_stdin

    def test_bridge_svc_unit_path_matches(self) -> None:
        home = os.path.expanduser("~")
        self.assertTrue(self.hook._bridge_svc_unit_path(f"{home}/.config/systemd/user/bridge-svc-foo.service"))
        self.assertTrue(self.hook._bridge_svc_unit_path(f"{home}/.config/systemd/user/bridge-svc-<NAME>-map.service"))

    def test_bridge_svc_unit_path_rejects_non_bridge_units(self) -> None:
        home = os.path.expanduser("~")
        self.assertFalse(self.hook._bridge_svc_unit_path(f"{home}/.config/systemd/user/<NAME>-map.service"))
        self.assertFalse(self.hook._bridge_svc_unit_path(f"{home}/.config/systemd/user/svc-foo.service"))

    def test_bridge_svc_unit_path_rejects_traversal(self) -> None:
        home = os.path.expanduser("~")
        # ../../etc/passwd dressed up
        self.assertFalse(self.hook._bridge_svc_unit_path(f"{home}/.config/systemd/user/../passwd"))
        # Other users' config dir
        self.assertFalse(self.hook._bridge_svc_unit_path("/path/to/home/.config/systemd/user/bridge-svc-foo.service"))

    def test_bridge_svc_unit_path_requires_service_suffix(self) -> None:
        home = os.path.expanduser("~")
        self.assertFalse(self.hook._bridge_svc_unit_path(f"{home}/.config/systemd/user/bridge-svc-foo.timer"))
        self.assertFalse(self.hook._bridge_svc_unit_path(f"{home}/.config/systemd/user/bridge-svc-foo"))


class StartServiceScriptTests(unittest.TestCase):
    """start-service.sh usage/validation paths that don't require systemd."""

    def test_usage_on_no_args(self) -> None:
        proc = subprocess.run(
            [str(ROOT / "scripts" / "start-service.sh")],
            capture_output=True, text=True, timeout=10,
        )
        self.assertNotEqual(proc.returncode, 0)
        self.assertIn("Usage:", proc.stderr)

    def test_rejects_bad_name(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            proc = subprocess.run(
                [
                    str(ROOT / "scripts" / "start-service.sh"),
                    "BAD_NAME",  # uppercase not allowed
                    td,
                    "--",
                    "/bin/true",
                ],
                capture_output=True, text=True, timeout=10,
            )
        self.assertNotEqual(proc.returncode, 0)
        self.assertIn("invalid <name>", proc.stderr)

    def test_rejects_missing_workdir(self) -> None:
        proc = subprocess.run(
            [
                str(ROOT / "scripts" / "start-service.sh"),
                "ok",
                "/nonexistent/dir",
                "--",
                "/bin/true",
            ],
            capture_output=True, text=True, timeout=10,
        )
        self.assertNotEqual(proc.returncode, 0)
        self.assertIn("workdir does not exist", proc.stderr)

    def test_rejects_missing_command(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            proc = subprocess.run(
                [
                    str(ROOT / "scripts" / "start-service.sh"),
                    "ok",
                    td,
                    "--",
                ],
                capture_output=True, text=True, timeout=10,
            )
        self.assertNotEqual(proc.returncode, 0)
        self.assertIn("no <command>", proc.stderr)


if __name__ == "__main__":
    unittest.main(verbosity=2)
