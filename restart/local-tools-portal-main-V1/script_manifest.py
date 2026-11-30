from __future__ import annotations

import argparse
import ast
import hashlib
import json
import re
import sys
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from typing import Any


SCRIPT_MANIFEST_SCHEMA_VERSION = 1
APPROVED_ADAPTER_KINDS = frozenset(
    {
        "existing_tool",
        "callable",
        "cli",
        "dialog_auto",
        "raw_host",
        "support_only",
    }
)
RUNNABLE_ADAPTER_KINDS = frozenset({"callable", "cli", "dialog_auto", "raw_host"})
_SHA256_RE = re.compile(r"^[0-9a-f]{64}$")


@dataclass(frozen=True)
class ScriptManifestInspection:
    entries: dict[str, dict[str, Any]]
    errors: tuple[str, ...]
    disabled: tuple[str, ...]


@dataclass(frozen=True)
class ApprovedScriptBundle:
    """One approved entry plus the exact source bytes it may execute/import."""

    relative_path: str
    metadata: dict[str, Any]
    sources: dict[str, bytes]


def script_manifest_path(script_root: Path) -> Path:
    return Path(script_root).resolve().parent / "script_registry.json"


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with Path(path).open("rb") as source:
        for chunk in iter(lambda: source.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def sha256_bytes(source: bytes) -> str:
    return hashlib.sha256(source).hexdigest()


def _validated_script_path(script_root: Path, relative_path: object) -> tuple[str, Path]:
    if not isinstance(relative_path, str):
        raise ValueError("脚本路径必须是字符串")
    if not relative_path or relative_path.strip() != relative_path:
        raise ValueError("脚本路径不能为空或包含首尾空白")
    if "\\" in relative_path or "\x00" in relative_path:
        raise ValueError("脚本路径必须使用规范的 POSIX 相对路径")

    pure_path = PurePosixPath(relative_path)
    if pure_path.is_absolute() or any(part in {"", ".", ".."} for part in pure_path.parts):
        raise ValueError("脚本路径必须位于脚本根目录内")
    if pure_path.as_posix() != relative_path:
        raise ValueError("脚本路径必须是规范的 POSIX 相对路径")
    if pure_path.suffix.lower() not in {".py", ".pyw"}:
        raise ValueError("脚本扩展名必须是 .py 或 .pyw")

    root = Path(script_root).resolve()
    candidate = root.joinpath(*pure_path.parts)
    resolved = candidate.resolve()
    try:
        resolved.relative_to(root)
    except ValueError as exc:
        raise ValueError("脚本路径越过脚本根目录") from exc

    # 审核清单绑定的是实际文件，而不是可在审核后改指向的符号链接。
    if resolved != candidate:
        raise ValueError("脚本路径不允许经过符号链接")
    if not resolved.is_file():
        raise ValueError("脚本文件不存在")
    return pure_path.as_posix(), resolved


def _normalise_dependencies(raw_dependencies: object) -> tuple[str, ...]:
    if raw_dependencies is None:
        return ()
    if not isinstance(raw_dependencies, list):
        raise ValueError("dependencies 必须是路径字符串数组")

    dependencies: list[str] = []
    for raw_dependency in raw_dependencies:
        if not isinstance(raw_dependency, str):
            raise ValueError("dependencies 只能包含路径字符串")
        if raw_dependency in dependencies:
            raise ValueError(f"dependencies 含重复路径: {raw_dependency}")
        dependencies.append(raw_dependency)
    return tuple(dependencies)


def _module_source_chain(base: Path, module_name: str) -> tuple[tuple[Path, ...], bool]:
    parts = tuple(part for part in module_name.split(".") if part)
    if not parts:
        return (), base.is_dir()

    module_path = base.joinpath(*parts)
    module_file = module_path.with_suffix(".py")
    module_init = module_path / "__init__.py"
    resolved = module_file.exists() or module_init.exists() or module_path.is_dir()
    if not resolved:
        return (), False

    sources: list[Path] = []
    for index in range(1, len(parts)):
        package_init = base.joinpath(*parts[:index]) / "__init__.py"
        if package_init.exists():
            sources.append(package_init)
    if module_file.exists():
        sources.append(module_file)
    elif module_init.exists():
        sources.append(module_init)
    return tuple(dict.fromkeys(sources)), True


def _resolve_module_sources(
    bases: tuple[Path, ...],
    module_name: str,
) -> tuple[tuple[Path, ...], bool]:
    for base in dict.fromkeys(bases):
        sources, resolved = _module_source_chain(base, module_name)
        if resolved:
            return sources, True
    return (), False


def _package_initializers(root: Path, package_dir: Path) -> tuple[Path, ...]:
    try:
        relative_package = package_dir.absolute().relative_to(root)
    except ValueError:
        return ()
    initializers: list[Path] = []
    for index in range(1, len(relative_package.parts) + 1):
        package_init = root.joinpath(*relative_package.parts[:index]) / "__init__.py"
        if package_init.exists():
            initializers.append(package_init)
    return tuple(initializers)


def _local_dependency_from_path(
    root: Path,
    candidate: Path,
    *,
    context: str,
) -> tuple[str | None, str | None]:
    candidate = candidate.absolute()
    try:
        candidate.relative_to(root)
    except ValueError:
        if candidate.suffix.lower() in {".py", ".pyw"}:
            return None, f"{context}越过脚本根目录: {candidate}"
        return None, None

    if candidate.suffix.lower() not in {".py", ".pyw"}:
        return None, None
    if not candidate.exists():
        return None, f"{context}不存在: {candidate.relative_to(root).as_posix()}"
    try:
        relative_path, _resolved = _validated_script_path(
            root,
            candidate.relative_to(root).as_posix(),
        )
    except ValueError as exc:
        return None, f"{context}无效: {exc}"
    return relative_path, None


def _eval_static_path(node: ast.AST, values: dict[str, Path], script_path: Path) -> Path | None:
    if isinstance(node, ast.Name):
        if node.id == "__file__":
            return script_path
        return values.get(node.id)
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return Path(node.value)
    if isinstance(node, ast.Call):
        function = node.func
        if isinstance(function, ast.Name) and function.id == "Path" and len(node.args) == 1:
            return _eval_static_path(node.args[0], values, script_path)
        if isinstance(function, ast.Attribute):
            base = _eval_static_path(function.value, values, script_path)
            if base is None:
                return None
            strings = [arg.value for arg in node.args if isinstance(arg, ast.Constant) and isinstance(arg.value, str)]
            if len(strings) != len(node.args):
                return None
            if function.attr == "with_name" and len(strings) == 1:
                try:
                    return base.with_name(strings[0])
                except ValueError:
                    return None
            if function.attr == "joinpath":
                return base.joinpath(*strings)
            if function.attr in {"absolute", "resolve"} and not strings:
                return base.absolute()
    if isinstance(node, ast.Attribute) and node.attr == "parent":
        base = _eval_static_path(node.value, values, script_path)
        return base.parent if base is not None else None
    if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Div):
        base = _eval_static_path(node.left, values, script_path)
        child = _eval_static_path(node.right, values, script_path)
        if base is not None and child is not None:
            return base / child
    return None


def _path_expression_uses_file(node: ast.AST, file_variables: set[str]) -> bool:
    return any(
        isinstance(child, ast.Name)
        and (child.id == "__file__" or child.id in file_variables)
        for child in ast.walk(node)
    )


def _discover_local_dependencies(
    root: Path,
    relative_path: str,
    source: bytes,
) -> tuple[set[str], list[str]]:
    """Find statically resolvable local imports, including common dynamic loaders."""

    script_path = root.joinpath(*PurePosixPath(relative_path).parts)
    try:
        tree = ast.parse(source, filename=str(script_path))
    except (SyntaxError, ValueError) as exc:
        return set(), [f"Python 源码无法解析: {exc}"]

    dependencies: set[str] = set()
    errors: list[str] = []
    dynamic_loader_names = {
        "import_module",
        "__import__",
        "spec_from_file_location",
        "run_path",
        "SourceFileLoader",
        "SourcelessFileLoader",
    }
    loader_aliases = {name: name for name in dynamic_loader_names}

    # Follow common aliases so ``from importlib import import_module as load``
    # and ``load = importlib.import_module`` cannot evade dependency discovery.
    for node in ast.walk(tree):
        if not isinstance(node, ast.ImportFrom):
            continue
        for alias in node.names:
            if alias.name in dynamic_loader_names:
                loader_aliases[alias.asname or alias.name] = alias.name
    alias_assignments = [node for node in ast.walk(tree) if isinstance(node, (ast.Assign, ast.AnnAssign))]
    for _ in range(len(alias_assignments) + 1):
        changed = False
        for assignment in alias_assignments:
            value_node = assignment.value
            canonical_name: str | None = None
            if isinstance(value_node, ast.Name):
                canonical_name = loader_aliases.get(value_node.id)
            elif isinstance(value_node, ast.Attribute):
                canonical_name = loader_aliases.get(value_node.attr)
            if canonical_name is None:
                continue
            targets = assignment.targets if isinstance(assignment, ast.Assign) else [assignment.target]
            for target in targets:
                if isinstance(target, ast.Name) and loader_aliases.get(target.id) != canonical_name:
                    loader_aliases[target.id] = canonical_name
                    changed = True
        if not changed:
            break

    def add_candidate(candidate: Path, context: str, *, only_if_present: bool = False) -> bool:
        if only_if_present and not candidate.exists():
            return False
        dependency, error = _local_dependency_from_path(root, candidate, context=context)
        if error:
            errors.append(error)
        elif dependency and dependency != relative_path:
            dependencies.add(dependency)
        return bool(dependency or error)

    def add_sources(sources: tuple[Path, ...], context: str) -> None:
        for candidate in sources:
            add_candidate(candidate, context, only_if_present=True)

    def add_absolute_module(module_name: str, context: str) -> bool:
        sources, resolved = _resolve_module_sources(
            (script_path.parent, root),
            module_name,
        )
        if resolved:
            add_sources(sources, context)
            return True
        project_sources, project_resolved = _resolve_module_sources(
            (root.parent.parent,),
            module_name,
        )
        if project_resolved:
            add_sources(project_sources, f"清单外{context}")
            return True
        return False

    def relative_module_sources(base: Path, module_name: str) -> tuple[tuple[Path, ...], bool]:
        package_sources = list(_package_initializers(root, base))
        module_sources, resolved = _module_source_chain(base, module_name)
        package_sources.extend(module_sources)
        return tuple(dict.fromkeys(package_sources)), resolved or base.is_dir()

    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                add_absolute_module(alias.name, f"本地 import {alias.name} ")
        elif isinstance(node, ast.ImportFrom):
            module_name = node.module or ""
            if node.level:
                base = script_path.parent
                for _ in range(max(node.level - 1, 0)):
                    base = base.parent
                module_parts = tuple(part for part in module_name.split(".") if part)
                sources, _resolved = relative_module_sources(base, module_name)
                add_sources(sources, f"本地 import {module_name} ")
            else:
                module_parts = tuple(part for part in module_name.split(".") if part)
                add_absolute_module(module_name, f"本地 import {module_name} ")
            for alias in node.names:
                if alias.name == "*":
                    continue
                child_name = ".".join((*module_parts, alias.name))
                if node.level:
                    child_sources, _child_resolved = relative_module_sources(base, child_name)
                    add_sources(child_sources, f"本地 import {child_name} ")
                else:
                    add_absolute_module(child_name, f"本地 import {child_name} ")

    # Resolve simple Path(__file__) data flow used by importlib/runpy loaders.
    values: dict[str, Path] = {}
    file_variables: set[str] = set()
    assignments = [node for node in ast.walk(tree) if isinstance(node, (ast.Assign, ast.AnnAssign))]
    for _ in range(len(assignments) + 1):
        changed = False
        for assignment in assignments:
            value_node = assignment.value
            value = _eval_static_path(value_node, values, script_path) if value_node is not None else None
            if value is None:
                continue
            file_derived = _path_expression_uses_file(value_node, file_variables)
            targets = assignment.targets if isinstance(assignment, ast.Assign) else [assignment.target]
            for target in targets:
                if isinstance(target, ast.Name) and values.get(target.id) != value:
                    values[target.id] = value
                    changed = True
                if isinstance(target, ast.Name) and file_derived and target.id not in file_variables:
                    file_variables.add(target.id)
                    changed = True
        if not changed:
            break

    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        function_name = ""
        if isinstance(node.func, ast.Name):
            function_name = node.func.id
        elif isinstance(node.func, ast.Attribute):
            function_name = node.func.attr
        function_name = loader_aliases.get(function_name, function_name)

        path_argument: ast.AST | None = None
        if function_name == "spec_from_file_location" and len(node.args) >= 2:
            path_argument = node.args[1]
        elif function_name == "run_path" and node.args:
            path_argument = node.args[0]
        elif function_name in {"SourceFileLoader", "SourcelessFileLoader"} and len(node.args) >= 2:
            path_argument = node.args[1]

        if path_argument is not None:
            candidate = _eval_static_path(path_argument, values, script_path)
            if candidate is None:
                errors.append(f"动态 Python 加载路径无法静态确认（第 {getattr(node, 'lineno', '?')} 行）")
            elif not _path_expression_uses_file(path_argument, file_variables):
                errors.append(
                    f"动态 Python 加载路径必须从 __file__ 派生（第 {getattr(node, 'lineno', '?')} 行）"
                )
            else:
                if not candidate.is_absolute():
                    candidate = script_path.parent / candidate
                candidate_suffix = candidate.suffix.lower()
                if candidate_suffix in {".pyc", ".pyo"}:
                    errors.append("禁止直接加载未绑定源码的 Python bytecode")
                elif candidate_suffix not in {".py", ".pyw"}:
                    errors.append("动态 Python 加载仅允许清单绑定的 .py 或 .pyw 源码")
                else:
                    add_candidate(candidate, "动态 Python 依赖 ")
            continue

        if function_name in {"import_module", "__import__"} and node.args:
            module_arg = node.args[0]
            if isinstance(module_arg, ast.Constant) and isinstance(module_arg.value, str):
                if module_arg.value.startswith("."):
                    errors.append(
                        f"相对动态 import 无法静态确认（第 {getattr(node, 'lineno', '?')} 行）"
                    )
                else:
                    add_absolute_module(module_arg.value, f"动态 import {module_arg.value} ")
                    if function_name == "__import__":
                        fromlist_node: ast.AST | None = node.args[3] if len(node.args) >= 4 else None
                        if fromlist_node is None:
                            fromlist_node = next(
                                (keyword.value for keyword in node.keywords if keyword.arg == "fromlist"),
                                None,
                            )
                        if fromlist_node is not None:
                            if isinstance(fromlist_node, (ast.List, ast.Tuple, ast.Set)) and all(
                                isinstance(item, ast.Constant) and isinstance(item.value, str)
                                for item in fromlist_node.elts
                            ):
                                for item in fromlist_node.elts:
                                    child = str(item.value)
                                    if child != "*":
                                        add_absolute_module(
                                            f"{module_arg.value}.{child}",
                                            f"动态 import fromlist {module_arg.value}.{child} ",
                                        )
                            else:
                                errors.append(
                                    f"动态 __import__ fromlist 无法静态确认（第 {getattr(node, 'lineno', '?')} 行）"
                                )
            else:
                errors.append(f"动态 import 名称无法静态确认（第 {getattr(node, 'lineno', '?')} 行）")

    return dependencies, errors


def inspect_script_manifest(
    script_root: Path,
    manifest_path: Path | None = None,
) -> ScriptManifestInspection:
    root = Path(script_root).resolve()
    registry_path = Path(manifest_path).resolve() if manifest_path else script_manifest_path(root)
    if not registry_path.is_file():
        return ScriptManifestInspection({}, (f"审核清单不存在: {registry_path}",), ())

    try:
        payload = json.loads(registry_path.read_text(encoding="utf-8"))
    except Exception as exc:
        return ScriptManifestInspection({}, (f"审核清单无法解析: {exc}",), ())

    if not isinstance(payload, dict):
        return ScriptManifestInspection({}, ("审核清单顶层必须是对象",), ())
    schema_version = payload.get("schema_version")
    if type(schema_version) is not int or schema_version != SCRIPT_MANIFEST_SCHEMA_VERSION:
        return ScriptManifestInspection(
            {},
            (f"审核清单 schema_version 必须是 {SCRIPT_MANIFEST_SCHEMA_VERSION}",),
            (),
        )

    scripts = payload.get("scripts")
    if not isinstance(scripts, dict):
        return ScriptManifestInspection({}, ("审核清单 scripts 必须是对象",), ())

    candidates: dict[str, dict[str, Any]] = {}
    source_bytes: dict[str, bytes] = {}
    disabled: list[str] = []
    errors: list[str] = []
    invalid: set[str] = set()
    for raw_relative_path in sorted(scripts, key=lambda value: str(value)):
        metadata = scripts[raw_relative_path]
        label = str(raw_relative_path)
        if not isinstance(metadata, dict):
            errors.append(f"{label}: 清单项必须是对象")
            continue

        enabled = metadata.get("enabled")
        adapter_kind = metadata.get("adapter_kind")
        expected_sha256 = metadata.get("sha256")
        if type(enabled) is not bool:
            errors.append(f"{label}: enabled 必须是布尔值")
            continue
        if not isinstance(adapter_kind, str) or adapter_kind not in APPROVED_ADAPTER_KINDS:
            errors.append(f"{label}: adapter_kind 不在允许范围内")
            continue
        if not isinstance(expected_sha256, str) or not _SHA256_RE.fullmatch(expected_sha256):
            errors.append(f"{label}: sha256 必须是 64 位小写十六进制")
            continue

        try:
            dependencies = _normalise_dependencies(metadata.get("dependencies"))
        except ValueError as exc:
            errors.append(f"{label}: {exc}")
            continue

        try:
            relative_path, script_path = _validated_script_path(root, raw_relative_path)
        except (OSError, RuntimeError, ValueError) as exc:
            errors.append(f"{label}: {exc}")
            continue

        try:
            source = script_path.read_bytes()
        except OSError as exc:
            errors.append(f"{label}: 脚本文件无法读取: {exc}")
            continue
        actual_sha256 = sha256_bytes(source)
        if actual_sha256 != expected_sha256:
            errors.append(f"{label}: 文件校验和与审核清单不一致")
            continue

        normalised_metadata = dict(metadata)
        normalised_metadata["dependencies"] = list(dependencies)
        candidates[relative_path] = normalised_metadata
        source_bytes[relative_path] = source
        if not enabled:
            disabled.append(relative_path)

    # Validate declared graph edges, then prove that statically visible local imports
    # are declared. Extra edges are allowed for genuinely runtime-selected imports.
    graph: dict[str, tuple[str, ...]] = {}
    for relative_path, metadata in candidates.items():
        declared: list[str] = []
        for raw_dependency in metadata.get("dependencies", []):
            try:
                dependency, _dependency_path = _validated_script_path(root, raw_dependency)
            except (OSError, RuntimeError, ValueError) as exc:
                errors.append(f"{relative_path}: 依赖 {raw_dependency} 无效: {exc}")
                invalid.add(relative_path)
                continue
            dependency_metadata = candidates.get(dependency)
            if dependency_metadata is None or not bool(dependency_metadata.get("enabled")):
                errors.append(f"{relative_path}: 依赖未在审核清单中启用: {dependency}")
                invalid.add(relative_path)
                continue
            if dependency_metadata.get("adapter_kind") == "existing_tool":
                errors.append(f"{relative_path}: existing_tool 不能作为脚本运行器依赖: {dependency}")
                invalid.add(relative_path)
                continue
            declared.append(dependency)
        graph[relative_path] = tuple(declared)

        if metadata.get("adapter_kind") == "existing_tool":
            discovered, discovery_errors = set(), []
        else:
            discovered, discovery_errors = _discover_local_dependencies(
                root,
                relative_path,
                source_bytes[relative_path],
            )
        for error in discovery_errors:
            errors.append(f"{relative_path}: {error}")
            invalid.add(relative_path)
        undeclared = sorted(discovered.difference(declared))
        for dependency in undeclared:
            errors.append(f"{relative_path}: 本地 Python 依赖未在 dependencies 中声明: {dependency}")
            invalid.add(relative_path)

    visiting: list[str] = []
    visited: set[str] = set()

    def visit(relative_path: str) -> None:
        if relative_path in visiting:
            cycle_start = visiting.index(relative_path)
            cycle = visiting[cycle_start:] + [relative_path]
            for member in set(cycle):
                invalid.add(member)
            errors.append(f"{relative_path}: dependencies 存在循环: {' -> '.join(cycle)}")
            return
        if relative_path in visited:
            return
        visiting.append(relative_path)
        for dependency in graph.get(relative_path, ()):
            visit(dependency)
        visiting.pop()
        visited.add(relative_path)

    for relative_path in candidates:
        visit(relative_path)

    # A valid entry cannot depend (directly or transitively) on an invalid entry.
    changed = True
    while changed:
        changed = False
        for relative_path, dependencies in graph.items():
            if relative_path in invalid:
                continue
            broken = next((dependency for dependency in dependencies if dependency in invalid), None)
            if broken is not None:
                errors.append(f"{relative_path}: 依赖校验失败: {broken}")
                invalid.add(relative_path)
                changed = True

    approved = {
        relative_path: dict(metadata)
        for relative_path, metadata in candidates.items()
        if bool(metadata.get("enabled")) and relative_path not in invalid
    }
    return ScriptManifestInspection(approved, tuple(errors), tuple(disabled))


def load_approved_script_bundle(
    script_root: Path,
    script_path: Path,
    *,
    expected_mode: str | None = None,
    manifest_path: Path | None = None,
) -> ApprovedScriptBundle:
    """Re-read and hash every dependency, retaining only the verified bytes."""

    root = Path(script_root).resolve()
    candidate = Path(script_path).resolve()
    try:
        relative_path = candidate.relative_to(root).as_posix()
    except ValueError as exc:
        raise PermissionError("拒绝执行脚本根目录之外的文件") from exc

    inspection = inspect_script_manifest(root, manifest_path)
    metadata = inspection.entries.get(relative_path)
    if metadata is None:
        detail = next(
            (error for error in inspection.errors if error.startswith(f"{relative_path}:")),
            "脚本未在审核清单中启用",
        )
        raise PermissionError(f"拒绝执行未获批准的脚本: {detail}")

    # Treat the manifest as one security boundary: a broken entry must not be
    # hidden while another entry keeps executing against the same registry.
    if inspection.errors:
        raise PermissionError(f"拒绝使用含校验错误的脚本审核清单: {inspection.errors[0]}")

    for compiled_path in root.rglob("*"):
        if not compiled_path.is_file() or compiled_path.suffix.lower() not in {".pyc", ".pyo"}:
            continue
        relative_compiled = compiled_path.relative_to(root)
        if "__pycache__" not in relative_compiled.parts:
            raise PermissionError(
                f"拒绝执行：脚本目录含未绑定源码的 bytecode: {relative_compiled.as_posix()}"
            )

    adapter_kind = str(metadata["adapter_kind"])
    if expected_mode is not None:
        if adapter_kind not in RUNNABLE_ADAPTER_KINDS:
            raise PermissionError(f"审核类型 {adapter_kind} 不允许由脚本运行器直接执行")
        if expected_mode != adapter_kind:
            raise PermissionError(
                f"执行模式与审核清单不一致: 期望 {adapter_kind}，收到 {expected_mode}"
            )

    sources: dict[str, bytes] = {}
    visiting: set[str] = set()

    def load(relative_source: str) -> None:
        if relative_source in sources:
            return
        if relative_source in visiting:
            raise PermissionError("拒绝执行 dependencies 循环")
        visiting.add(relative_source)
        source_metadata = inspection.entries.get(relative_source)
        if source_metadata is None:
            raise PermissionError(f"拒绝执行未获批准的依赖: {relative_source}")
        try:
            _normalised, source_path = _validated_script_path(root, relative_source)
            source = source_path.read_bytes()
        except (OSError, RuntimeError, ValueError) as exc:
            raise PermissionError(f"拒绝读取依赖 {relative_source}: {exc}") from exc
        if sha256_bytes(source) != source_metadata["sha256"]:
            raise PermissionError(f"拒绝执行已漂移的脚本或依赖: {relative_source}")
        sources[relative_source] = source
        for dependency in source_metadata.get("dependencies", []):
            load(str(dependency))
        visiting.remove(relative_source)

    load(relative_path)
    return ApprovedScriptBundle(
        relative_path=relative_path,
        metadata=dict(metadata),
        sources=sources,
    )


def require_approved_script(
    script_root: Path,
    script_path: Path,
    *,
    expected_mode: str | None = None,
    manifest_path: Path | None = None,
) -> dict[str, Any]:
    return load_approved_script_bundle(
        script_root,
        script_path,
        expected_mode=expected_mode,
        manifest_path=manifest_path,
    ).metadata


def _main(argv: list[str] | None = None) -> int:
    default_root = Path(__file__).resolve().parent / "tool_library" / "scripts"
    parser = argparse.ArgumentParser(description="校验工具站脚本审核清单（只读，不自动批准脚本）")
    parser.add_argument("--root", type=Path, default=default_root, help="脚本根目录")
    parser.add_argument("--manifest", type=Path, default=None, help="审核清单路径")
    args = parser.parse_args(argv)

    inspection = inspect_script_manifest(args.root, args.manifest)
    print(f"approved={len(inspection.entries)} disabled={len(inspection.disabled)} errors={len(inspection.errors)}")
    for error in inspection.errors:
        print(f"ERROR: {error}", file=sys.stderr)
    return 1 if inspection.errors else 0


if __name__ == "__main__":
    raise SystemExit(_main())
