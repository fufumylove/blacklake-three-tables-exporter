#!/usr/bin/env python3
from __future__ import annotations

import argparse
import os
import signal
import socket
import subprocess
import sys
import tempfile
import time
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from deploy.http_smoke import run_smoke


def free_loopback_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def run_preflight(app_dir: Path, *, timeout: float = 45.0) -> None:
    port = free_loopback_port()
    with tempfile.TemporaryDirectory(prefix="portal-gunicorn-preflight-") as tmpdir:
        temp_root = Path(tmpdir)
        runtime_dir = temp_root / "runtime"
        runtime_dir.mkdir()
        log_path = temp_root / "gunicorn.log"
        path_value = os.environ.get("PATH") or "/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin"
        env = {
            "PATH": path_value,
            "HOME": str(temp_root),
            "XDG_RUNTIME_DIR": str(temp_root),
            "TMPDIR": str(temp_root),
            "SQLITE_TMPDIR": str(temp_root),
            "XDG_CACHE_HOME": str(temp_root / "cache"),
            "PYTHONDONTWRITEBYTECODE": "1",
            "LANG": "C.UTF-8",
            "LC_ALL": "C.UTF-8",
            "PYTHONUNBUFFERED": "1",
            "PORTAL_RUNTIME_DIR": str(runtime_dir),
            "PORTAL_HOST": "127.0.0.1",
            "PORTAL_PORT": str(port),
            "PORTAL_DEBUG": "false",
            "PORTAL_SECRET_KEY": "local-tools-portal-dev-key",
            "PORTAL_TRUST_PROXY": "false",
            "CHANGXIANG_NODE_ROLE": "receiver",
            "CHANGXIANG_AUTO_SYNC": "false",
            "PORTAL_DINGTALK_BOT_ENABLED": "false",
            "PORTAL_DINGTALK_USAGE_BOT_ENABLED": "false",
            "GUNICORN_BIND": f"127.0.0.1:{port}",
            "GUNICORN_WORKERS": "1",
            "GUNICORN_THREADS": "1",
            "GUNICORN_TIMEOUT": "30",
        }
        with log_path.open("w", encoding="utf-8") as log_handle:
            process = subprocess.Popen(
                [
                    sys.executable,
                    "-m",
                    "gunicorn",
                    "--config",
                    str(app_dir / "deploy" / "gunicorn.conf.py"),
                    "wsgi:app",
                ],
                cwd=app_dir,
                env=env,
                stdin=subprocess.DEVNULL,
                stdout=log_handle,
                stderr=subprocess.STDOUT,
                start_new_session=True,
            )
            deadline = time.monotonic() + timeout
            last_error = "尚未就绪"
            try:
                while time.monotonic() < deadline:
                    if process.poll() is not None:
                        break
                    try:
                        run_smoke(
                            f"http://127.0.0.1:{port}",
                            app_dir / "static" / "vendor" / "lucide" / "lucide.min.js",
                            allow_setup_admin=True,
                        )
                        return
                    except Exception as exc:  # startup polling reports final bounded error
                        last_error = str(exc)
                        time.sleep(0.5)
                detail = log_path.read_text(encoding="utf-8", errors="replace")[-4000:]
                raise RuntimeError(f"staged Gunicorn 未通过端到端预检：{last_error}\n{detail}")
            finally:
                if process.poll() is None:
                    os.killpg(process.pid, signal.SIGTERM)
                    try:
                        process.wait(timeout=8)
                    except subprocess.TimeoutExpired:
                        os.killpg(process.pid, signal.SIGKILL)
                        process.wait(timeout=5)


def main() -> int:
    parser = argparse.ArgumentParser(description="用临时 runtime 启动真实 Gunicorn 并做端到端 smoke。")
    parser.add_argument("--app-dir", type=Path, required=True)
    args = parser.parse_args()
    run_preflight(args.app_dir.resolve())
    print("staged_gunicorn_preflight=OK")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
