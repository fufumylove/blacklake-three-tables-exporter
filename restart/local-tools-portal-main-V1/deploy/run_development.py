#!/usr/bin/env python3
"""Start a loopback-only portal with separate, persistent development data."""
from __future__ import annotations

import argparse
import os
import platform
import secrets
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def development_environment(root: Path, port: int) -> dict[str, str]:
    root = root.resolve()
    runtime = root / ".runtime" / "development"
    # Never follow an operator's runtime link into another checkout or server data.
    if runtime.resolve() != runtime:
        raise RuntimeError("开发运行目录不能通过符号链接指向其他位置。")
    marker = runtime / ".portal-development"
    if runtime.exists() and not marker.is_file() and any(runtime.iterdir()):
        raise RuntimeError("开发目录已有未标记的数据，请先核对；不会覆盖或接管。")
    runtime.mkdir(parents=True, exist_ok=True)
    marker.touch(mode=0o600, exist_ok=True)
    for name in ("tmp", "cache", "python-cache"):
        directory = runtime / name
        if directory.is_symlink():
            raise RuntimeError("开发缓存目录不能是符号链接。")
        directory.mkdir(exist_ok=True)
    key_path = runtime / ".session-key"
    if key_path.is_symlink():
        raise RuntimeError("开发会话文件不能是符号链接。")
    if not key_path.exists():
        try:
            descriptor = os.open(key_path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        except FileExistsError:
            pass
        else:
            with os.fdopen(descriptor, "w") as stream:
                stream.write(secrets.token_urlsafe(48))
    session_key = key_path.read_text().strip()
    if len(session_key) < 32:
        raise RuntimeError("开发会话文件无效，请核对本地开发目录。")
    # Allow only basic OS settings; do not inherit operator integration credentials.
    environment = {name: os.environ[name] for name in ("PATH", "HOME", "LANG", "LC_ALL", "TERM") if name in os.environ}
    environment.update({
        "PORTAL_RUNTIME_DIR": str(runtime),
        "PORTAL_HOST": "127.0.0.1",
        "PORTAL_PORT": str(port),
        "PORTAL_DEBUG": "false",
        "PORTAL_TITLE": "工具站 · 本地开发",
        "PORTAL_SECRET_KEY": session_key,
        "PORTAL_MAILBOX_ENABLED": "false",
        "PORTAL_DINGTALK_BOT_ENABLED": "false",
        "PORTAL_DINGTALK_TEST_BOT_ENABLED": "false",
        "PORTAL_DINGTALK_USAGE_BOT_ENABLED": "false",
        "PORTAL_DINGTALK_TODO_ENABLED": "false",
        "PORTAL_PACKAGING_EMAIL_REMINDERS_ENABLED": "false",
        "PORTAL_PACKAGING_EMAIL_HOURLY_DIGESTS_ENABLED": "false",
        "PRODUCT_MATCHER_WORKER_ENABLED": "false",
        "CHANGXIANG_AUTO_SYNC": "false",
        "TMPDIR": str(runtime / "tmp"),
        "SQLITE_TMPDIR": str(runtime / "tmp"),
        "XDG_CACHE_HOME": str(runtime / "cache"),
        "PYTHONPYCACHEPREFIX": str(runtime / "python-cache"),
        "PYTHONDONTWRITEBYTECODE": "1",
        "PYTHONUNBUFFERED": "1",
    })
    return environment


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--port", type=int, default=8876)
    args = parser.parse_args()
    if not 1024 <= args.port <= 65535:
        parser.error("端口必须在 1024–65535 之间。")
    if platform.system() not in {"Darwin", "Linux"}:
        parser.error("Windows 请在 WSL Linux 内运行；不支持原生 Windows Python。")
    expected = (ROOT / ".python-version").read_text().strip()
    if platform.python_version() != expected:
        parser.error(f"请使用项目固定的 Python {expected}。")
    environment = development_environment(ROOT, args.port)
    print(f"本地开发地址：http://127.0.0.1:{args.port}（Ctrl+C 停止）", flush=True)
    print("首次打开页面时创建自己的测试管理员；数据保存于 .runtime/development。", flush=True)
    try:
        return subprocess.call([sys.executable, "-B", str(ROOT / "app.py")], cwd=ROOT, env=environment)
    except KeyboardInterrupt:
        return 130


if __name__ == "__main__":
    raise SystemExit(main())
