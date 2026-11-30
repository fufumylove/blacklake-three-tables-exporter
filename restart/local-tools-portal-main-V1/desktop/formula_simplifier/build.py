from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import shutil
import stat
import subprocess
import sys
import zipfile


HERE = Path(__file__).resolve().parent
REPO = HERE.parents[1]
WORK = REPO / ".runtime/windows-formula-simplifier-build"
DOWNLOADS = REPO / ".runtime/windows-mark-build/downloads"
OUTPUT = Path.home() / "Desktop/公式简略版-Win11-64位"
DESKTOP_TARGET = Path.home() / "Desktop/公式简略版.exe"


def sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def extract_wheel(wheel: Path, destination: Path) -> None:
    with zipfile.ZipFile(wheel) as archive:
        archive.extractall(destination)


def prepare_stage() -> Path:
    stage = WORK / "stage"
    if stage.exists():
        shutil.rmtree(stage)
    stage.mkdir(parents=True)

    python_zip = DOWNLOADS / "python-3.13.15-embed-amd64.zip"
    openpyxl = DOWNLOADS / "openpyxl-3.1.5-py2.py3-none-any.whl"
    et_xmlfile = DOWNLOADS / "et_xmlfile-2.0.0-py3-none-any.whl"
    pillow_candidates = sorted(DOWNLOADS.glob("pillow-*-cp313-cp313-win_amd64.whl"))
    if not pillow_candidates:
        raise FileNotFoundError("缺少 Windows x64 Pillow wheel")
    pillow = pillow_candidates[-1]
    for package in (python_zip, openpyxl, et_xmlfile, pillow):
        if not package.is_file():
            raise FileNotFoundError(package)

    with zipfile.ZipFile(python_zip) as archive:
        archive.extractall(stage)
    extract_wheel(openpyxl, stage)
    extract_wheel(et_xmlfile, stage)
    extract_wheel(pillow, stage)
    (stage / "python313._pth").write_text("python313.zip\n.\nimport site\n", encoding="utf-8")
    shutil.copyfile(HERE / "worker.py", stage / "worker.py")
    shutil.copyfile(REPO / "processors/formula_simplifier.py", stage / "formula_simplifier.py")
    return stage


def build() -> Path:
    stage = prepare_stage()
    pillow = sorted(DOWNLOADS.glob("pillow-*-cp313-cp313-win_amd64.whl"))[-1]
    build_dir = WORK / "build"
    build_dir.mkdir(parents=True, exist_ok=True)
    payload = build_dir / "payload.cab"
    if payload.exists():
        payload.unlink()
    files = sorted(str(path.relative_to(stage)) for path in stage.rglob("*") if path.is_file())
    subprocess.run(["gcab", "-cz", str(payload), *files], cwd=stage, check=True)

    rc = build_dir / "app.rc"
    rc.write_text(f'101 RCDATA "{payload.as_posix()}"\n', encoding="utf-8")
    res = build_dir / "app.res"
    llvm_rc = shutil.which("llvm-rc") or "/opt/homebrew/opt/llvm@20/bin/llvm-rc"
    subprocess.run([llvm_rc, "/c65001", "/fo", res.name, rc.name], cwd=build_dir, check=True)

    OUTPUT.mkdir(parents=True, exist_ok=True)
    target = OUTPUT / "公式简略版.exe"
    zig = REPO / ".runtime/windows-mark-build/zig/ziglang/zig"
    subprocess.run(
        [
            str(zig), "cc", "-target", "x86_64-windows-gnu", "-Os", "-s", "-nostdlib",
            "-fno-builtin", "-fno-stack-protector",
            "-isystem", str(zig.parent / "lib/libc/include/any-windows-any"),
            "-Wl,--entry,WinMainCRTStartup", "-Wl,--subsystem,windows",
            str(HERE / "launcher.c"), str(res), "-lkernel32", "-luser32", "-lcomdlg32", "-lsetupapi",
            "-o", str(target),
        ],
        check=True,
    )
    if hasattr(os, "chflags"):
        os.chflags(str(target), target.stat().st_flags & ~stat.UF_HIDDEN)
    shutil.copy2(target, DESKTOP_TARGET)

    manifest = {
        "target": "Windows 11 Home 64-bit (x86-64)",
        "filename": target.name,
        "bytes": target.stat().st_size,
        "sha256": sha256(target),
        "processor_sha256": sha256(REPO / "processors/formula_simplifier.py"),
        "python_runtime": "3.13.15 embedded x64",
        "openpyxl": "3.1.5",
        "pillow": pillow.name,
        "windows_runtime_tested": False,
    }
    (OUTPUT / "版本信息.json").write_text(json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8")
    return target


if __name__ == "__main__":
    result = build()
    print(result)
    print(f"{result.stat().st_size / 1024 / 1024:.1f} MB")
