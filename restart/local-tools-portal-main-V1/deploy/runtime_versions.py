"""Resolve and verify pinned portal runtimes without changing system defaults."""
from __future__ import annotations

import argparse
import platform
import re
import shutil
import subprocess
from pathlib import Path


def pinned_version(root: Path, kind: str) -> str:
    value = (root / f".{kind}-version").read_text().strip()
    if not re.fullmatch(r"[0-9]+\.[0-9]+\.[0-9]+", value):
        raise RuntimeError(f"Invalid {kind} version pin")
    return value


def runtime_prefix(root: Path) -> Path:
    if platform.system() == "Linux" and str(root).startswith("/opt/local-tools-portal"):
        return Path("/opt/local-tools-portal.runtimes")
    return root / ".runtime" / "runtimes"


def resolve_runtime(root: Path, kind: str, fallback: str | None = None) -> Path:
    version = pinned_version(root, kind)
    executable = "node" if kind == "node" else "python" + ".".join(version.split(".")[:2])
    preferred = runtime_prefix(root) / f"{kind}-{version}" / "bin" / executable
    found = str(preferred) if preferred.is_file() else (fallback or shutil.which("node" if kind == "node" else "python3"))
    if not found:
        raise RuntimeError(f"Missing {kind} {version}; install deploy/runtime-distributions.json first")
    path = Path(found).absolute()
    command = [str(path), "--version"] if kind == "node" else [str(path), "-c", "import platform; print(platform.python_version())"]
    actual = subprocess.check_output(command, text=True, timeout=15).strip()
    expected = "v" + version if kind == "node" else version
    if actual != expected:
        raise RuntimeError(f"{kind} requires {expected}, found {actual}")
    return path


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("kind", choices=("python", "node"))
    parser.add_argument("--project-root", type=Path, default=Path(__file__).resolve().parents[1])
    parser.add_argument("--fallback")
    args = parser.parse_args()
    print(resolve_runtime(args.project_root.resolve(), args.kind, args.fallback))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
