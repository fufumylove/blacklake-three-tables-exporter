from __future__ import annotations

import hashlib
from collections import Counter, defaultdict
from pathlib import Path

from department_catalog import get_department, get_subsection
from script_adapters import build_script_adapter
from script_manifest import inspect_script_manifest

BASE_DIR = Path(__file__).resolve().parent
SHARED_LIBRARY_ROOT = BASE_DIR / "tool_library"
SHARED_SCRIPT_ROOT = SHARED_LIBRARY_ROOT / "scripts"
IGNORE_NAMES = {
    "venv",
    "__pycache__",
    ".idea",
    ".git",
    ".spyproject",
    "build",
    "dist",
    "downloaded-artifact",
    "yuanxiang-github-build",
}
SUPPORT_FILENAMES = {
    "__init__.py",
    "_init_.py",
    "config.py",
    "style_utils.py",
    "check_libraries.py",
    "read_excel.py",
    "openfile.py",
    "get_workbook.py",
    "product_code.py",
}
SUPPORT_PARTS = {"utils"}
STATUS_ORDER = {"ready": 0, "host": 1, "support": 2}


def load_script_registry(root: Path) -> dict[str, dict[str, object]]:
    inspection = inspect_script_manifest(root)
    return {key: dict(value) for key, value in inspection.entries.items()}


def _natural_text_key(value: str):
    parts = []
    token = ""
    for char in value:
        if char.isdigit():
            if token and not token[-1].isdigit():
                parts.append(token.lower())
                token = char
            else:
                token += char
        else:
            if token and token[-1].isdigit():
                parts.append(int(token))
                token = char
            else:
                token += char
    if token:
        parts.append(int(token) if token.isdigit() else token.lower())
    return parts


def _script_id(relative_path: str) -> str:
    digest = hashlib.sha1(relative_path.encode("utf-8")).hexdigest()[:12]
    return f"script-{digest}"


def _is_support_script(path: Path, relative_path: Path) -> bool:
    return path.name in SUPPORT_FILENAMES or any(part in SUPPORT_PARTS for part in relative_path.parts)


def _is_ignored_sidecar(path: Path) -> bool:
    return path.name.startswith("._")


def _group_name(relative_path: Path) -> str:
    if len(relative_path.parts) == 1:
        return "根目录"
    return relative_path.parts[0]


def _folder_name(relative_path: Path) -> str:
    if relative_path.parent == Path("."):
        return "根目录"
    return relative_path.parent.as_posix()


def load_script_directory(root: Path, integrated_rel_map: dict[str, dict[str, str]]) -> dict[str, object]:
    root = Path(root).resolve()
    manifest_inspection = inspect_script_manifest(root)
    script_registry = manifest_inspection.entries
    manifest_errors = list(manifest_inspection.errors)
    entries: list[dict[str, object]] = []

    for relative_key in sorted(script_registry, key=_natural_text_key):
        relative_path = Path(relative_key)
        path = (root / relative_path).resolve()
        if _is_ignored_sidecar(path):
            continue
        if any(part in IGNORE_NAMES for part in relative_path.parts):
            continue

        integrated = integrated_rel_map.get(relative_key)
        registry_meta = script_registry.get(relative_key, {})
        department_id = str(
            registry_meta.get("department")
            or (integrated or {}).get("department_id")
            or ""
        ).strip()
        department = get_department(department_id)
        subsection_id = str(
            registry_meta.get("subsection")
            or (integrated or {}).get("subsection_id")
            or ""
        ).strip()
        subsection = get_subsection(department_id, subsection_id)
        display_name = str(registry_meta.get("display_name") or path.stem).strip() or path.stem
        support_only = _is_support_script(path, relative_path)
        try:
            adapter = build_script_adapter(
                relative_key,
                path,
                integrated,
                support_only,
                approved_kind=str(registry_meta.get("adapter_kind") or ""),
            )
        except ValueError as exc:
            manifest_errors.append(f"{relative_key}: {exc}")
            continue

        if adapter["kind"] == "existing_tool":
            status = "已接入"
            status_key = "ready"
            note = "这个脚本已经接进当前内网站点，可以直接在浏览器里使用。"
            tool_id = integrated["id"] if integrated else ""
            tool_name = integrated["name"] if integrated else ""
        elif adapter["kind"] == "support_only":
            status = "支持文件"
            status_key = "support"
            note = "这个文件更像是被其他脚本调用的支持模块，不单独运行。"
            tool_id = ""
            tool_name = ""
        elif adapter["kind"] == "raw_host":
            status = "主机执行"
            status_key = "host"
            note = "已经接进网站，但当前以主机直接执行方式运行，更适合脚本型任务。"
            tool_id = ""
            tool_name = ""
        else:
            status = "已接入"
            status_key = "ready"
            note = "这个脚本已经接进当前内网站点，可以直接通过网页表单运行。"
            tool_id = ""
            tool_name = ""

        entry = {
            "id": _script_id(relative_key),
            "name": display_name,
            "filename": path.name,
            "suffix": path.suffix.lower(),
            "absolute_path": str(path),
            "relative_path": relative_key,
            "group": _group_name(relative_path),
            "folder": _folder_name(relative_path),
            "status": status,
            "status_key": status_key,
            "tool_id": tool_id,
            "tool_name": tool_name,
            "department_id": department["id"],
            "department_name": department["name"],
            "subsection_id": subsection["id"],
            "subsection_name": subsection["name"],
            "note": note,
            "adapter": adapter,
            "search_text": " ".join(
                {
                    path.stem.lower(),
                    display_name.lower(),
                    path.name.lower(),
                    relative_key.lower(),
                    _group_name(relative_path).lower(),
                    _folder_name(relative_path).lower(),
                    status.lower(),
                    department["name"].lower(),
                    subsection["name"].lower(),
                    str(adapter.get("mode_label", "")).lower(),
                }
            ),
        }
        entries.append(entry)

    entries.sort(key=lambda item: (STATUS_ORDER[str(item["status_key"])], _natural_text_key(str(item["relative_path"]))))

    counter = Counter(str(entry["status_key"]) for entry in entries)
    group_map: dict[str, list[dict[str, object]]] = defaultdict(list)
    for entry in entries:
        group_map[str(entry["group"])].append(entry)

    ordered_groups = []
    for group_name in sorted(group_map.keys(), key=lambda value: (value != "根目录", _natural_text_key(value))):
        scripts = sorted(
            group_map[group_name],
            key=lambda item: (STATUS_ORDER[str(item["status_key"])], _natural_text_key(str(item["relative_path"]))),
        )
        ordered_groups.append(
            {
                "name": group_name,
                "count": len(scripts),
                "online_count": sum(1 for script in scripts if script["status_key"] == "ready"),
                "scripts": scripts,
            }
        )

    return {
        "entries": entries,
        "groups": ordered_groups,
        "summary": {
            "total": len(entries),
            "ready": counter["ready"],
            "host": counter["host"],
            "support": counter["support"],
        },
        "by_id": {str(entry["id"]): entry for entry in entries},
        "manifest_errors": manifest_errors,
    }
