"""Clone a compatible installed environment without changing the live release."""
from __future__ import annotations

import argparse
import json
import os
import shutil
import stat
import subprocess
import sys
from pathlib import Path

# Changes to either installation inputs or runtime bootstrap invalidate reuse.
REQUIRED_INPUTS = (".python-version", "requirements.txt", "requirements-server.txt", "requirements-tooling.txt")
OPTIONAL_INPUTS = ("requirements-hashed.txt", "deploy/runtime_versions.py", "deploy/runtime-distributions.json")
INPUTS = REQUIRED_INPUTS + OPTIONAL_INPUTS + ("deploy/check_runtime_dependencies.py",)


def compatible_inputs(base: Path, candidate: Path) -> bool:
    for name in INPUTS:
        old, new = base / name, candidate / name
        if name in OPTIONAL_INPUTS and not old.exists() and not new.exists():
            continue
        if not old.is_file() or not new.is_file() or old.read_bytes() != new.read_bytes():
            return False
    # Legacy releases predate the reuse helper. Installed versions and interpreter
    # are still verified independently before accepting their first clone.
    recipe = "deploy/reuse_release_environment.py"
    if (base / recipe).exists():
        return (candidate / recipe).is_file() and (base / recipe).read_bytes() == (candidate / recipe).read_bytes()
    return True


def identity(python: Path) -> dict:
    code = ("import json,sys,platform;print(json.dumps(dict(version=platform.python_version(),"
            "prefix=sys.base_prefix,tag=sys.implementation.cache_tag,machine=platform.machine())))")
    return json.loads(subprocess.check_output([str(python), "-I", "-c", code], text=True, timeout=20))


def copy_environment(source: Path, target: Path, seed: Path) -> None:
    if source.is_symlink() or not source.is_dir() or target.exists() or target.is_symlink():
        raise ValueError("environment directory boundary invalid")
    source = source.resolve(strict=True)
    if stat.S_IMODE(source.stat().st_mode) & 0o022:
        raise ValueError("environment root is writable by group or others")
    # Dereference only internal links and the known interpreter. Never hardlink packages.
    interpreter = (source / "bin/python").resolve(strict=True)
    for parent, dirs, files in os.walk(source, followlinks=False):
        for name in dirs + files:
            path = Path(parent) / name
            if path.is_symlink():
                resolved = path.resolve(strict=True)
                if resolved.is_dir() and not (path == source / "lib64" and resolved == source / "lib"):
                    raise ValueError("unsupported environment directory link")
                if not resolved.is_relative_to(source) and not (
                    path.parent == source / "bin" and name.startswith("python") and resolved == interpreter
                ):
                    raise ValueError("external environment symlink")
            elif not (path.is_dir() or path.is_file()):
                raise ValueError("special environment file")
            if stat.S_IMODE(path.stat().st_mode) & 0o022:
                raise ValueError("environment is writable by group or others")
    shutil.copytree(source, target, symlinks=False, ignore=shutil.ignore_patterns("__pycache__", "*.pyc"))
    # Re-create interpreter/config/activation; repair existing console entrypoint paths.
    subprocess.run([str(seed), "-m", "venv", "--copies", "--without-pip", str(target)], check=True)
    for path in (target / "bin").iterdir():
        if path.is_file():
            raw = path.read_bytes()
            if b"\0" not in raw and str(source).encode() in raw:
                path.write_bytes(raw.replace(str(source).encode(), str(target).encode()))
    for path in target.rglob("*.pth"):
        raw = path.read_bytes()
        if (str(source).encode() in raw or b"__editable__" in raw or
                any(line.strip().startswith(b"/") for line in raw.splitlines())):
            raise ValueError("non-relocatable environment path")


def reuse(base: Path, candidate: Path, seed: Path) -> bool:
    base = base.resolve(strict=True)
    candidate = candidate.resolve(strict=True)
    if base == candidate:
        raise ValueError("cannot replace active environment")
    if not compatible_inputs(base, candidate):
        return False
    source, target = base / ".venv", candidate / ".venv"
    if target.exists() or target.is_symlink():
        raise ValueError("candidate environment already exists")
    if identity(source / "bin/python") != identity(seed):
        return False
    checker = candidate / "deploy/check_runtime_dependencies.py"
    if subprocess.run([str(source / "bin/python"), "-B", str(checker), "--profile", "server"],
                      cwd=candidate, check=False).returncode:
        return False
    try:
        copy_environment(source, target, seed)
        subprocess.run([str(target / "bin/python"), "-B", str(checker), "--profile", "server"],
                       cwd=candidate, check=True)
        subprocess.run([str(target / "bin/python"), "-m", "pip", "check"], cwd=candidate, check=True)
        actual_prefix = subprocess.check_output(
            [str(target / "bin/python"), "-I", "-c", "import sys;print(sys.prefix)"], text=True).strip()
        if Path(actual_prefix).resolve() != target:
            raise ValueError("cloned environment prefix mismatch")
        return True
    except (OSError, ValueError, subprocess.SubprocessError):
        if target.is_dir() and not target.is_symlink():
            shutil.rmtree(target)
        return False


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--base", type=Path, required=True)
    parser.add_argument("--candidate", type=Path, required=True)
    parser.add_argument("--seed", type=Path, required=True)
    args = parser.parse_args()
    try:
        reused = reuse(args.base, args.candidate, args.seed)
    except (OSError, ValueError, subprocess.SubprocessError):
        reused = False
    print("environment_reused=" + ("1" if reused else "0"), flush=True)
    return 0 if reused else 1


if __name__ == "__main__":
    raise SystemExit(main())
