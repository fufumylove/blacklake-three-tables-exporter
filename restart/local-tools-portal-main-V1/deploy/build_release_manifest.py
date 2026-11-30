#!/usr/bin/env python3
"""Build the only file manifest allowed to enter a server release."""

from __future__ import annotations

import argparse
import os
import subprocess
import sys
from pathlib import Path, PurePosixPath


PRIVATE_OR_TRANSIENT_ROOTS = {
    ".git",
    ".idea",
    ".claude",
    ".workbuddy",
    ".venv",
    ".runtime",
    ".playwright-cli",
    ".pytest_cache",
    ".mypy_cache",
    ".ruff_cache",
    ".backups",
    "output",
    "outputs",
    "tmp",
}
PRIVATE_OR_TRANSIENT_COMPONENTS = {
    "__pycache__",
    ".pytest_cache",
    ".mypy_cache",
    ".ruff_cache",
}
PRIVATE_OR_TRANSIENT_FILES = {".ds_store"}
SENSITIVE_PATH_COMPONENTS = {
    ".aws",
    ".docker",
    ".gnupg",
    ".kube",
    ".ssh",
    "credentials",
    "secrets",
}
SENSITIVE_FILE_NAMES = {
    ".env",
    ".envrc",
    ".git-credentials",
    ".htpasswd",
    ".netrc",
    ".npmrc",
    ".pypirc",
    "authorized_keys",
    "credential.json",
    "credentials.json",
    "token.json",
    "tokens.json",
}
SENSITIVE_FILE_SUFFIXES = (
    ".db",
    ".db-shm",
    ".db-wal",
    ".der",
    ".jks",
    ".kdbx",
    ".key",
    ".p12",
    ".pem",
    ".pfx",
    ".sqlite",
    ".sqlite-shm",
    ".sqlite-wal",
    ".sqlite3",
    ".tfstate",
    ".tfvars",
)
SENSITIVE_KEY_FILE_NAMES = {"id_dsa", "id_ecdsa", "id_ed25519", "id_rsa"}
SKIPPABLE_TRACKED_METADATA_ROOTS = {".idea"}


def _git_paths(project_dir: Path, *arguments: str) -> list[str]:
    completed = subprocess.run(
        ["git", "-C", os.fspath(project_dir), "ls-files", "-z", *arguments],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        check=False,
    )
    if completed.returncode != 0:
        message = completed.stderr.decode("utf-8", errors="replace").strip()
        raise RuntimeError(message or "git ls-files failed")
    return [
        os.fsdecode(raw_path)
        for raw_path in completed.stdout.split(b"\0")
        if raw_path
    ]


def is_private_or_transient(relative_path: str) -> bool:
    path = PurePosixPath(relative_path)
    parts = path.parts
    lowered_parts = tuple(part.lower() for part in parts)
    if not parts or path.is_absolute() or ".." in parts:
        return True
    if lowered_parts[0].startswith(".codex-work"):
        return True
    if lowered_parts[0] in PRIVATE_OR_TRANSIENT_ROOTS:
        return True
    if lowered_parts[:2] == ("deploy", "generated"):
        return True
    if any(part in PRIVATE_OR_TRANSIENT_COMPONENTS for part in lowered_parts):
        return True
    lowered_name = lowered_parts[-1]
    if any(part in SENSITIVE_PATH_COMPONENTS for part in lowered_parts):
        return True
    if lowered_name in SENSITIVE_FILE_NAMES or lowered_name in SENSITIVE_KEY_FILE_NAMES:
        return True
    if (
        (lowered_name.endswith(".env") or ".env." in lowered_name)
        and not lowered_name.endswith(".env.example")
    ):
        return True
    if lowered_name.endswith(SENSITIVE_FILE_SUFFIXES):
        return True
    if (
        (lowered_name.startswith("service-account") or lowered_name.startswith("service_account"))
        and lowered_name.endswith(".json")
    ):
        return True
    if lowered_name.startswith("oauth") and lowered_name.endswith(".json"):
        return True
    return (
        lowered_name in PRIVATE_OR_TRANSIENT_FILES
        or lowered_name.startswith("._")
        or lowered_name.startswith("screenlog.")
        or lowered_name.endswith((".pyc", ".pyo", ".log", ".pid"))
    )


def build_manifest(project_dir: Path) -> list[str]:
    project_dir = project_dir.resolve(strict=True)
    tracked = _git_paths(project_dir, "--cached")
    forbidden_tracked = sorted(
        path
        for path in tracked
        if is_private_or_transient(path)
        and PurePosixPath(path).parts[0] not in SKIPPABLE_TRACKED_METADATA_ROOTS
    )
    if forbidden_tracked:
        raise RuntimeError(
            "refusing release: Git tracks private/transient paths "
            f"(count={len(forbidden_tracked)})"
        )

    candidates = _git_paths(project_dir, "--cached", "--others", "--exclude-standard")
    manifest: list[str] = []
    for relative_path in candidates:
        if is_private_or_transient(relative_path):
            continue
        local_path = project_dir / relative_path
        if local_path.exists() or local_path.is_symlink():
            manifest.append(relative_path)
    return manifest


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("project_dir", type=Path)
    args = parser.parse_args()
    try:
        manifest = build_manifest(args.project_dir)
    except (OSError, RuntimeError) as exc:
        print(f"release manifest error: {exc}", file=sys.stderr)
        return 1
    if not manifest:
        print("release manifest error: manifest is empty", file=sys.stderr)
        return 1
    payload = b"\0".join(os.fsencode(path) for path in manifest) + b"\0"
    sys.stdout.buffer.write(payload)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
