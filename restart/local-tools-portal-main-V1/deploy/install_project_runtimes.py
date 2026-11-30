#!/usr/bin/env python3
"""Install hash-verified, versioned portal runtimes without changing system tools."""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import platform
import shutil
import subprocess
import tarfile
import tempfile
import urllib.request
from pathlib import Path


def install(item: dict, prefix: Path, cache: Path) -> dict:
    destination = prefix / item["directory"]
    executable = destination / item["executable"]
    if destination.exists():
        receipt = destination / ".portal-distribution.json"
        if not receipt.is_file() or json.loads(receipt.read_text()) != item:
            raise RuntimeError("Existing runtime has a different installation receipt")
        return {"path": str(executable), "version": subprocess.check_output([str(executable), "--version"], text=True).strip()}
    cache.mkdir(parents=True, exist_ok=True)
    archive = cache / (item["sha256"] + ".tar")
    def digest(path):
        with path.open("rb") as stream:
            return hashlib.file_digest(stream, "sha256").hexdigest()
    if not archive.exists() or digest(archive) != item["sha256"]:
        partial = archive.with_suffix(".part")
        request = urllib.request.Request(item["url"], headers={"User-Agent": "local-tools-portal-runtime-installer"})
        with urllib.request.urlopen(request, timeout=120) as response, partial.open("wb") as stream:
            shutil.copyfileobj(response, stream)
        if digest(partial) != item["sha256"]:
            partial.unlink()
            raise RuntimeError("Runtime distribution hash mismatch")
        partial.replace(archive)
    prefix.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix=".portal-runtime-", dir=prefix) as stage_name:
        stage = Path(stage_name)
        with tarfile.open(archive) as tar:
            tar.extractall(stage, filter="data")
        children = list(stage.iterdir())
        if len(children) != 1 or not children[0].is_dir() or children[0].is_symlink():
            raise RuntimeError("Unexpected runtime archive layout")
        extracted = children[0]
        probe = subprocess.check_output([str(extracted / item["executable"]), "--version"], text=True).strip()
        (extracted / ".portal-distribution.json").write_text(json.dumps(item, sort_keys=True) + "\n")
        extracted.rename(destination)
    return {"path": str(executable), "version": probe}


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--manifest", type=Path, default=Path(__file__).with_name("runtime-distributions.json"))
    parser.add_argument("--prefix", required=True, type=Path)
    parser.add_argument("--cache", required=True, type=Path)
    parser.add_argument("--only", choices=("python", "node"))
    args = parser.parse_args()
    if platform.system() == "Linux" and str(args.prefix).startswith("/opt/local-tools-portal"):
        runtime = Path("/var/lib/local-tools-portal")
        # This bootstrap also runs before the new application modules exist.
        if runtime.is_symlink() or not runtime.is_mount() or runtime.stat().st_dev == Path("/").stat().st_dev:
            raise RuntimeError("Server runtime data disk is not mounted")
        if not args.cache.resolve().is_relative_to(runtime):
            raise RuntimeError("Server runtime downloads must use the data disk")
    manifest = json.loads(args.manifest.read_text())
    machine = {"aarch64": "arm64", "AMD64": "x86_64"}.get(platform.machine(), platform.machine())
    key = platform.system().lower() + "-" + machine
    entries = manifest["platforms"][key]
    os.umask(0o022)
    result = {name: install(item, args.prefix.resolve(), args.cache.resolve()) for name, item in entries.items() if not args.only or name == args.only}
    print(json.dumps(result, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
