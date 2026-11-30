#!/usr/bin/env python3
"""Run unittest in an isolated process without operator environment settings."""
from __future__ import annotations

import os
import shutil
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from deploy.test_environment import initialize_test_environment


def main() -> int:
    if (ROOT / ".node-version").is_file():
        from deploy.runtime_versions import resolve_runtime
        node = resolve_runtime(ROOT, "node")
    else:
        found = shutil.which("node")
        if not found:
            raise RuntimeError("Node.js 20 or newer is required")
        node = Path(found)
        version = subprocess.check_output([str(node), "--version"], text=True).strip()
        if int(version.lstrip("v").split(".")[0]) < 20:
            raise RuntimeError("Node.js 20 or newer is required")
    os.environ["PATH"] = str(node.parent) + os.pathsep + os.environ.get("PATH", "")
    initialize_test_environment()
    os.umask(0o022)
    arguments = sys.argv[1:] or ["discover", "-s", "tests", "-t", ".", "-v"]
    completed = subprocess.run([sys.executable, "-B", "-m", "unittest", *arguments], cwd=ROOT, env=os.environ.copy())
    return completed.returncode


if __name__ == "__main__":
    raise SystemExit(main())
