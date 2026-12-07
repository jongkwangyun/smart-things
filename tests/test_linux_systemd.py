"""Linux systemd preflight, 워치독, 유닛 렌더링/설치 단위 테스트."""

from __future__ import annotations

import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from server.deploy.linux_systemd import (
    check_health_three_times,
    install_units,
    probe_health,
    render_unit_files,
    run_preflight,
    run_watchdog,
)


class TestLinuxSystemd(unittest.TestCase):
    def setUp(self) -> None:
        self.temp_dir = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.root = Path(self.temp_dir.name)
        (self.root / "server" / "data").mkdir(parents=True)

    def tearDown(self) -> None:
        self.temp_dir.cleanup()

    def test_preflight_skips_when_db_missing_or_empty(self) -> None:
        with patch.dict("os.environ", {}, clear=False):
            ok, msg = run_preflight(self.root)
            self.assertFalse(ok)
            self.assertIn("없음", msg)

            db_path = self.root / "server" / "data" / "smart_things.db"
            db_path.write_bytes(b"")
            ok_empty, msg_empty = run_preflight(self.root)
            self.assertFalse(ok_empty)
            self.assertIn("비어 있음", msg_empty)

    def test_preflight_passes_when_db_nonempty(self) -> None:
        db_path = self.root / "server" / "data" / "smart_things.db"
        db_path.write_bytes(b"SQLite format 3\x00")
        ok, msg = run_preflight(self.root)
        self.assertTrue(ok)
        self.assertIn("통과", msg)

    def test_check_health_three_times_short_circuits(self) -> None:
        calls: list[int] = []

        def fake_probe(port: int, *, timeout: float = 5.0, use_https: bool = False) -> bool:
            calls.append(port)
            return len(calls) != 2

        self.assertFalse(
            check_health_three_times(8080, probe_fn=fake_probe, sleep_fn=lambda _: None)
        )
        self.assertEqual(len(calls), 2)

        calls.clear()
        def record_ok(port: int, **_: object) -> bool:
            calls.append(port)
            return True

        self.assertTrue(
            check_health_three_times(8080, probe_fn=record_ok, sleep_fn=lambda _: None)
        )
        self.assertEqual(len(calls), 3)

    def test_run_watchdog_healthy_does_not_restart(self) -> None:
        commands: list[list[str]] = []

        def fake_run(cmd: list[str], **_: object) -> subprocess.CompletedProcess[str]:
            commands.append(cmd)
            return subprocess.CompletedProcess(cmd, 0, "", "")

        rc = run_watchdog(
            self.root,
            probe_fn=lambda *_, **__: True,
            sleep_fn=lambda _: None,
            run_cmd=fake_run,
        )
        self.assertEqual(rc, 0)
        self.assertEqual(commands, [])
        log_text = (self.root / "server" / "logs" / "systemd_watchdog.log").read_text(encoding="utf-8")
        self.assertIn("OK: server healthy", log_text)

    def test_run_watchdog_unhealthy_restarts_and_verifies(self) -> None:
        commands: list[list[str]] = []
        probe_results = iter([False, False, True])

        def fake_probe(*_: object, **__: object) -> bool:
            return next(probe_results, True)

        def fake_run(cmd: list[str], **_: object) -> subprocess.CompletedProcess[str]:
            commands.append(cmd)
            return subprocess.CompletedProcess(cmd, 0, "", "")

        rc = run_watchdog(
            self.root,
            probe_fn=fake_probe,
            sleep_fn=lambda _: None,
            run_cmd=fake_run,
        )
        self.assertEqual(rc, 0)
        self.assertEqual(commands, [["systemctl", "--user", "restart", "smart-things-server.service"]])
        log_text = (self.root / "server" / "logs" / "systemd_watchdog.log").read_text(encoding="utf-8")
        self.assertIn("restarting smart-things-server.service", log_text)
        self.assertIn("verified: server healthy", log_text)

    def test_run_watchdog_returns_nonzero_when_recovery_fails(self) -> None:
        rc = run_watchdog(
            self.root,
            probe_fn=lambda *_, **__: False,
            sleep_fn=lambda _: None,
            run_cmd=lambda cmd, **_: subprocess.CompletedProcess(cmd, 0, "", ""),
        )
        self.assertEqual(rc, 1)

    def test_render_and_install_units_self_contained(self) -> None:
        units = render_unit_files(self.root)
        self.assertEqual(
            set(units.keys()),
            {"smart-things-server.service", "smart-things-watchdog.service", "smart-things-watchdog.timer"},
        )
        for name, content in units.items():
            self.assertNotIn("systemd-migration", content, f"{name} still references external directory")
        self.assertIn("server.deploy.linux_systemd preflight", units["smart-things-server.service"])
        self.assertIn("server.deploy.linux_systemd watchdog", units["smart-things-watchdog.service"])

        target_dir = self.root / "systemd_user"
        written = install_units(self.root, systemd_user_dir=target_dir, reload_daemon=False)
        self.assertEqual(len(written), 3)
        for path in written:
            self.assertTrue(path.is_file())

    def test_probe_health_returns_false_on_connection_error(self) -> None:
        with patch("urllib.request.urlopen", side_effect=OSError("refused")):
            self.assertFalse(probe_health(8080, timeout=0.1))
