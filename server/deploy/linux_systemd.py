"""Linux systemd 자동 시작 preflight, 헬스 워치독 및 유닛 설치 유틸리티."""

from __future__ import annotations

import argparse
import ssl
import subprocess
import sys
import time
import urllib.error
import urllib.request
from collections.abc import Callable
from pathlib import Path

from server.config import Config
from server.time_utils import format_kst, now_kst

DEFAULT_PROJECT_ROOT = Path(__file__).resolve().parents[2]
DEFAULT_SERVICE_NAME = "smart-things-server.service"
DEFAULT_WATCHDOG_SERVICE_NAME = "smart-things-watchdog.service"
DEFAULT_WATCHDOG_TIMER_NAME = "smart-things-watchdog.timer"


def _resolve_path(project_root: Path, raw: Path) -> Path:
    return raw if raw.is_absolute() else project_root / raw


def _append_log(log_path: Path, message: str) -> None:
    line = f"[{format_kst(now_kst())}] {message}"
    print(line, flush=True)
    log_path.parent.mkdir(parents=True, exist_ok=True)
    with log_path.open("a", encoding="utf-8") as fh:
        fh.write(line + "\n")


def run_preflight(project_root: Path | None = None) -> tuple[bool, str]:
    """서버 기동 전 필수 DB 파일 존재 및 비어있지 않음을 확인한다."""
    root = (project_root or DEFAULT_PROJECT_ROOT).resolve()
    cfg = Config.from_env(env_path=root / ".env")
    db_path = _resolve_path(root, cfg.db_path)
    if not db_path.is_file():
        return False, f"SKIP: SQLite DB 파일 없음 ({db_path})"
    if db_path.stat().st_size <= 0:
        return False, f"SKIP: SQLite DB 파일 비어 있음 ({db_path})"
    return True, f"OK: preflight 통과 ({db_path})"


def probe_health(port: int, timeout: float = 5.0, host: str = "127.0.0.1", use_https: bool = False) -> bool:
    """단일 /health 요청으로 HTTP 200 응답 여부를 반환한다."""
    scheme = "https" if use_https else "http"
    url = f"{scheme}://{host}:{port}/health"
    context = ssl._create_unverified_context() if use_https else None
    try:
        with urllib.request.urlopen(url, timeout=timeout, context=context) as resp:
            return int(resp.getcode()) == 200
    except (urllib.error.URLError, urllib.error.HTTPError, TimeoutError, OSError):
        return False


def check_health_three_times(
    port: int,
    *,
    probes: int = 3,
    timeout: float = 5.0,
    interval: float = 0.5,
    use_https: bool = False,
    probe_fn: Callable[..., bool] = probe_health,
    sleep_fn: Callable[[float], None] = time.sleep,
) -> bool:
    """/health 를 연속 확인해 모두 200이면 True, 하나라도 실패하면 즉시 False를 반환한다."""
    for idx in range(probes):
        if not probe_fn(port, timeout=timeout, use_https=use_https):
            return False
        if idx + 1 < probes and interval > 0:
            sleep_fn(interval)
    return True


def run_watchdog(
    project_root: Path | None = None,
    *,
    service_name: str = DEFAULT_SERVICE_NAME,
    probe_fn: Callable[..., bool] = probe_health,
    sleep_fn: Callable[[float], None] = time.sleep,
    run_cmd: Callable[..., subprocess.CompletedProcess[str]] = subprocess.run,
) -> int:
    """서버 /health 를 3회 점검하고 이상 시 systemd 서비스 재시작 후 복구를 검증한다."""
    root = (project_root or DEFAULT_PROJECT_ROOT).resolve()
    cfg = Config.from_env(env_path=root / ".env")
    use_https = bool(cfg.ssl_cert_path and cfg.ssl_key_path)
    log_path = root / "server" / "logs" / "systemd_watchdog.log"

    if check_health_three_times(cfg.port, use_https=use_https, probe_fn=probe_fn, sleep_fn=sleep_fn):
        _append_log(log_path, f"OK: server healthy (port {cfg.port})")
        return 0

    _append_log(log_path, f"UNHEALTHY (port {cfg.port}): restarting {service_name}")
    proc = run_cmd(
        ["systemctl", "--user", "restart", service_name],
        capture_output=True,
        text=True,
        check=False,
    )
    if proc.returncode != 0:
        err = (proc.stderr or proc.stdout or "").strip()
        _append_log(log_path, f"restart FAILED (rc={proc.returncode}): {err}")
        return 1

    for _ in range(10):
        sleep_fn(2.0)
        if probe_fn(cfg.port, timeout=5.0, use_https=use_https):
            _append_log(log_path, f"verified: server healthy (port {cfg.port})")
            return 0

    _append_log(log_path, f"verify FAILED: no healthy response (port {cfg.port})")
    return 1


def render_unit_files(project_root: Path | None = None) -> dict[str, str]:
    """현재 저장소 경로 기준으로 systemd user 유닛 파일 내용을 생성한다."""
    root = (project_root or DEFAULT_PROJECT_ROOT).resolve()
    python_bin = root / ".venv" / "bin" / "python"

    server_unit = "\n".join(
        [
            "[Unit]",
            "Description=SmartThings server",
            "After=network-online.target",
            "",
            "[Service]",
            "Type=simple",
            f"WorkingDirectory={root}",
            "Environment=TZ=Asia/Seoul",
            "Environment=PYTHONUNBUFFERED=1",
            f"ExecCondition={python_bin} -m server.deploy.linux_systemd preflight",
            f"ExecStart={python_bin} -m server",
            "Restart=on-failure",
            "RestartSec=10",
            "TimeoutStopSec=30",
            "NoNewPrivileges=true",
            "",
            "[Install]",
            "WantedBy=default.target",
            "",
        ]
    )

    watchdog_unit = "\n".join(
        [
            "[Unit]",
            "Description=SmartThings health watchdog (three probes, five seconds each)",
            "",
            "[Service]",
            "Type=oneshot",
            f"WorkingDirectory={root}",
            "Environment=TZ=Asia/Seoul",
            "Environment=PYTHONUNBUFFERED=1",
            f"ExecCondition={python_bin} -m server.deploy.linux_systemd preflight",
            f"ExecStart={python_bin} -m server.deploy.linux_systemd watchdog",
            "TimeoutStartSec=130",
            "",
        ]
    )

    watchdog_timer = "\n".join(
        [
            "[Unit]",
            "Description=SmartThings health at :25 and :55 KST",
            "",
            "[Timer]",
            "OnCalendar=*-*-* *:25,55:00 Asia/Seoul",
            "Persistent=false",
            "",
            "[Install]",
            "WantedBy=timers.target",
            "",
        ]
    )

    return {
        DEFAULT_SERVICE_NAME: server_unit,
        DEFAULT_WATCHDOG_SERVICE_NAME: watchdog_unit,
        DEFAULT_WATCHDOG_TIMER_NAME: watchdog_timer,
    }


def install_units(
    project_root: Path | None = None,
    *,
    systemd_user_dir: Path | None = None,
    reload_daemon: bool = True,
) -> list[Path]:
    """렌더링된 systemd user 유닛 파일을 설치하고 필요 시 daemon-reload 를 실행한다."""
    root = (project_root or DEFAULT_PROJECT_ROOT).resolve()
    target_dir = systemd_user_dir or (Path.home() / ".config" / "systemd" / "user")
    target_dir.mkdir(parents=True, exist_ok=True)

    written: list[Path] = []
    for filename, content in render_unit_files(root).items():
        path = target_dir / filename
        path.write_text(content, encoding="utf-8")
        written.append(path)

    if reload_daemon:
        subprocess.run(["systemctl", "--user", "daemon-reload"], check=True)
    return written


def main(argv: list[str] | None = None) -> int:
    """CLI 진입점 (preflight / watchdog / install)."""
    parser = argparse.ArgumentParser(description="Linux systemd SmartThings 서버 관리 도구")
    parser.add_argument("action", choices=["preflight", "watchdog", "install"], help="실행할 작업")
    args = parser.parse_args(argv)

    if args.action == "preflight":
        ok, message = run_preflight()
        print(message, file=sys.stdout if ok else sys.stderr, flush=True)
        return 0 if ok else 1

    if args.action == "watchdog":
        return run_watchdog()

    written = install_units()
    for path in written:
        print(f"installed: {path}", flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
