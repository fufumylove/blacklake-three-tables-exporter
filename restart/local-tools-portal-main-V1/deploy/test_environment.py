"""Create a test sandbox before importing any application settings."""
from __future__ import annotations

import atexit
import os
import tempfile
from pathlib import Path

_sandbox = None


def initialize_test_environment() -> Path:
    global _sandbox
    existing = os.environ.get("PORTAL_TEST_ISOLATION_ROOT", "")
    if existing:
        root = Path(existing).resolve(strict=True)
        if not (root / ".portal-test-sandbox").is_file():
            raise RuntimeError("Invalid portal test sandbox")
        return root
    # Never inherit operator credentials, notification switches or sender mode.
    for name in list(os.environ):
        if name.startswith(("PORTAL_", "CHANGXIANG_", "PRODUCT_MATCHER_", "OPENAI_")):
            os.environ.pop(name)
    _sandbox = tempfile.TemporaryDirectory(prefix="portal-test-sandbox-")
    atexit.register(_sandbox.cleanup)
    root = Path(_sandbox.name).resolve()
    (root / ".portal-test-sandbox").touch(mode=0o600)
    for name in ("runtime", "tmp", "cache"):
        (root / name).mkdir()
    os.environ.update({
        "PORTAL_TEST_ISOLATION_ROOT": str(root),
        "PORTAL_RUNTIME_DIR": str(root / "runtime"),
        "PORTAL_SECRET_KEY": "local-tools-portal-test-key",
        "CHANGXIANG_NODE_ROLE": "receiver",
        "CHANGXIANG_AUTO_SYNC": "false",
        "PRODUCT_MATCHER_WORKER_ENABLED": "false",
        "PORTAL_DINGTALK_BOT_ENABLED": "false",
        "PORTAL_DINGTALK_TEST_BOT_ENABLED": "false",
        "PORTAL_DINGTALK_USAGE_BOT_ENABLED": "false",
        "PORTAL_DINGTALK_TODO_ENABLED": "false",
        "TMPDIR": str(root / "tmp"),
        "SQLITE_TMPDIR": str(root / "tmp"),
        "XDG_CACHE_HOME": str(root / "cache"),
        "PYTHONDONTWRITEBYTECODE": "1",
    })
    tempfile.tempdir = str(root / "tmp")
    return root


def assert_test_runtime(runtime: str) -> None:
    root_value = os.environ.get("PORTAL_TEST_ISOLATION_ROOT", "")
    if not root_value:
        raise RuntimeError("Run portal tests with .venv/bin/python deploy/run_local_checks.py")
    root = Path(root_value).resolve(strict=True)
    if not (root / ".portal-test-sandbox").is_file() or not runtime or not Path(runtime).expanduser().resolve().is_relative_to(root):
        raise RuntimeError("Refusing to run application tests outside their isolated runtime")
