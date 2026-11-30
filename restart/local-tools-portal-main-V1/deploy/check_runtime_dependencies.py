#!/usr/bin/env python3
from __future__ import annotations

import argparse
import importlib
import platform
import re
import subprocess
import sys
from importlib import metadata
from pathlib import Path

from packaging.requirements import Requirement


PROJECT_ROOT = Path(__file__).resolve().parents[1]
ALLOWED_UNMANAGED_DISTRIBUTIONS = {"wheel"}
TOOLING_DISTRIBUTIONS = {"pip", "setuptools"}
TOOLING_REQUIREMENTS_FILENAME = "requirements-tooling.txt"
IMPORT_BY_DISTRIBUTION = {
    "annotated-types": "annotated_types",
    "anyio": "anyio",
    "blinker": "blinker",
    "certifi": "certifi",
    "cffi": "cffi",
    "charset-normalizer": "charset_normalizer",
    "click": "click",
    "cryptography": "cryptography",
    "distro": "distro",
    "et-xmlfile": "et_xmlfile",
    "flask": "flask",
    "gunicorn": "gunicorn",
    "h11": "h11",
    "httpcore": "httpcore",
    "httpx": "httpx",
    "idna": "idna",
    "itsdangerous": "itsdangerous",
    "jinja2": "jinja2",
    "jiter": "jiter",
    "lxml": "lxml",
    "markupsafe": "markupsafe",
    "numpy": "numpy",
    "openai": "openai",
    "openpyxl": "openpyxl",
    "packaging": "packaging",
    "pandas": "pandas",
    "pdfminer-six": "pdfminer",
    "pdfplumber": "pdfplumber",
    "pillow": "PIL",
    "pycparser": "pycparser",
    "pydantic": "pydantic",
    "pydantic-core": "pydantic_core",
    "pypdf": "pypdf",
    "pypdfium2": "pypdfium2",
    "python-dateutil": "dateutil",
    "python-docx": "docx",
    "reportlab": "reportlab",
    "six": "six",
    "sniffio": "sniffio",
    "tqdm": "tqdm",
    "typing-extensions": "typing_extensions",
    "typing-inspection": "typing_inspection",
    "werkzeug": "werkzeug",
    "xlrd": "xlrd",
}


def canonical_distribution_name(value: str) -> str:
    return re.sub(r"[-_.]+", "-", value).lower()


def load_requirements(path: Path, *, seen: set[Path] | None = None) -> list[Requirement]:
    resolved = path.resolve()
    visited = seen if seen is not None else set()
    if resolved in visited:
        return []
    visited.add(resolved)

    requirements: list[Requirement] = []
    for line_number, raw_line in enumerate(resolved.read_text(encoding="utf-8").splitlines(), 1):
        line = raw_line.split("#", 1)[0].strip()
        if not line:
            continue
        if line.startswith("-r ") or line.startswith("--requirement "):
            include = line.split(maxsplit=1)[1].strip()
            requirements.extend(load_requirements(resolved.parent / include, seen=visited))
            continue
        try:
            requirements.append(Requirement(line))
        except Exception as exc:
            raise RuntimeError(f"无法解析依赖声明 {resolved.name}:{line_number}") from exc
    return requirements


def load_tooling_requirements(path: Path) -> dict[str, tuple[Requirement, str]]:
    try:
        raw_lines = path.read_text(encoding="utf-8").splitlines()
    except OSError as exc:
        raise RuntimeError(f"无法读取构建工具锁 {path.name}") from exc

    lines = [
        raw_line.split("#", 1)[0].strip()
        for raw_line in raw_lines
        if raw_line.split("#", 1)[0].strip()
    ]
    locked: dict[str, tuple[Requirement, str]] = {}
    for line in lines:
        tokens = line.split()
        if len(tokens) != 2:
            raise RuntimeError(f"{path.name} 每项必须同时声明精确版本和一个 SHA-256")
        try:
            requirement = Requirement(tokens[0])
        except Exception as exc:
            raise RuntimeError(f"无法解析构建工具锁 {path.name}") from exc
        name = canonical_distribution_name(requirement.name)
        specifiers = list(requirement.specifier)
        if (
            name not in TOOLING_DISTRIBUTIONS
            or requirement.url
            or requirement.extras
            or requirement.marker
            or len(specifiers) != 1
            or specifiers[0].operator != "=="
            or "*" in specifiers[0].version
        ):
            raise RuntimeError(f"{path.name} 仅允许 pip/setuptools 的单一精确 ==版本锁")
        if name in locked:
            raise RuntimeError(f"{path.name} 重复声明构建工具 {name}")

        hash_prefix = "--hash=sha256:"
        hash_token = tokens[1]
        digest = hash_token.removeprefix(hash_prefix)
        if not hash_token.startswith(hash_prefix) or not re.fullmatch(r"[0-9a-f]{64}", digest):
            raise RuntimeError(f"{path.name} 必须提供小写的 SHA-256 wheel 摘要")
        locked[name] = requirement, digest
    missing = sorted(TOOLING_DISTRIBUTIONS - locked.keys())
    if missing:
        raise RuntimeError(f"{path.name} 缺少构建工具锁：" + ", ".join(missing))
    return locked


def check_tooling(project_root: Path = PROJECT_ROOT) -> list[str]:
    try:
        locked = load_tooling_requirements(
            project_root / TOOLING_REQUIREMENTS_FILENAME
        )
    except RuntimeError as exc:
        return [str(exc)]
    errors: list[str] = []
    for name, (requirement, _digest) in locked.items():
        try:
            installed_version = metadata.version(name)
        except metadata.PackageNotFoundError:
            errors.append(f"未安装 {name}")
            continue
        if installed_version not in requirement.specifier:
            errors.append(f"{name}=={installed_version} 不满足构建工具锁 {requirement.specifier}")
    return errors


def check_installation_lock(project_root: Path) -> list[str]:
    """The installable wheel lock must represent exactly the reviewed version lock."""
    try:
        expected = {canonical_distribution_name(r.name): str(r.specifier)
                    for r in load_requirements(project_root / "requirements.txt")}
        found = {}
        for raw in (project_root / "requirements-hashed.txt").read_text().splitlines():
            line = raw.split("#", 1)[0].strip()
            if not line:
                continue
            parts = line.split()
            requirement = Requirement(parts[0])
            name = canonical_distribution_name(requirement.name)
            specifiers = list(requirement.specifier)
            if (name in found or requirement.marker or requirement.url or requirement.extras
                    or len(specifiers) != 1 or specifiers[0].operator != "=="
                    or "*" in specifiers[0].version or len(parts) < 2
                    or not all(re.fullmatch(r"--hash=sha256:[0-9a-f]{64}", p) for p in parts[1:])):
                raise ValueError("Invalid runtime wheel lock")
            found[name] = str(requirement.specifier)
        if found != expected:
            return ["安装哈希锁与 requirements.txt 的完整版本清单不一致"]
    except (OSError, ValueError, RuntimeError) as exc:
        return [f"无法验证运行依赖哈希锁（{type(exc).__name__}）"]
    return []


def check_profile(profile: str, project_root: Path = PROJECT_ROOT) -> list[str]:
    requirement_path = project_root / ("requirements-server.txt" if profile == "server" else "requirements.txt")
    errors = check_tooling(project_root) + check_installation_lock(project_root)
    expected_python = (project_root / ".python-version").read_text(encoding="utf-8").strip()
    actual_python = platform.python_version()
    if actual_python != expected_python:
        errors.append(f"Python=={actual_python} 不等于项目锁定版本 {expected_python}")
    requirements = load_requirements(requirement_path)
    locked_requirements: dict[str, Requirement] = {}
    installed_distributions: dict[str, metadata.Distribution] = {}
    for requirement in requirements:
        if requirement.marker and not requirement.marker.evaluate():
            continue
        distribution_name = canonical_distribution_name(requirement.name)
        specifiers = list(requirement.specifier)
        if (
            requirement.url
            or requirement.extras
            or len(specifiers) != 1
            or specifiers[0].operator != "=="
            or "*" in specifiers[0].version
        ):
            errors.append(f"依赖 {requirement.name} 必须使用单一精确 ==版本锁定")
        if distribution_name in locked_requirements:
            errors.append(f"依赖锁重复声明 {requirement.name}")
            continue
        locked_requirements[distribution_name] = requirement
        module_name = IMPORT_BY_DISTRIBUTION.get(distribution_name)
        if not module_name:
            errors.append(f"依赖 {requirement.name} 缺少导入探针映射")
            continue
        try:
            distribution = metadata.distribution(requirement.name)
            installed_version = distribution.version
        except metadata.PackageNotFoundError:
            errors.append(f"未安装 {requirement.name}")
            continue
        installed_distributions[distribution_name] = distribution
        if requirement.specifier and installed_version not in requirement.specifier:
            errors.append(f"{requirement.name}=={installed_version} 不满足 {requirement.specifier}")
            continue
        try:
            importlib.import_module(module_name)
        except Exception as exc:
            errors.append(f"{requirement.name} 无法导入（{exc.__class__.__name__}）")

    for distribution_name, distribution in installed_distributions.items():
        for raw_dependency in distribution.requires or []:
            dependency = Requirement(raw_dependency)
            if dependency.marker and not dependency.marker.evaluate():
                continue
            dependency_name = canonical_distribution_name(dependency.name)
            if dependency_name not in locked_requirements:
                errors.append(
                    f"{distribution_name} 的传递依赖 {dependency.name} 未写入完整依赖锁"
                )

    installed_names = {
        canonical_distribution_name(distribution.metadata["Name"])
        for distribution in metadata.distributions()
        if distribution.metadata.get("Name")
    }
    unexpected = sorted(
        installed_names
        - set(locked_requirements)
        - TOOLING_DISTRIBUTIONS
        - ALLOWED_UNMANAGED_DISTRIBUTIONS
    )
    if unexpected:
        errors.append("虚拟环境存在依赖锁之外的包：" + ", ".join(unexpected))

    try:
        completed = subprocess.run(
            [sys.executable, "-m", "pip", "check"],
            text=True,
            capture_output=True,
            check=False,
            timeout=120,
        )
    except subprocess.TimeoutExpired:
        errors.append("pip check 在 120 秒内未完成")
        return errors
    if completed.returncode != 0:
        details = " ".join(
            part.strip()
            for part in (completed.stdout, completed.stderr)
            if part and part.strip()
        )
        errors.append(f"pip check 失败：{details[:500]}")
    return errors


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="检查工具站 Python 运行依赖。")
    parser.add_argument("--profile", choices=("local", "server"), default="local")
    args = parser.parse_args(argv)

    errors = check_profile(args.profile)
    if errors:
        for error in errors:
            print(f"依赖检查失败：{error}", file=sys.stderr)
        return 1
    print(f"dependency_check=OK profile={args.profile}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
