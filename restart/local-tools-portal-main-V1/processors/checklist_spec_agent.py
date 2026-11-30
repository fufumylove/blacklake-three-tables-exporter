from __future__ import annotations

import json
import io
import re
import shutil
import xml.etree.ElementTree as ET
import zipfile
from copy import copy
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable

from openpyxl import load_workbook
from openpyxl.drawing.image import Image as ExcelImage


ProgressCallback = Callable[[int, str], None]

GUIDE_FILENAME = "MiniMax_Checklist_Specification_写作指南.md"
TEMPLATE_KNOWLEDGE_FILENAME = "MiniMax_Template_Knowledge.json"
MAX_GUIDE_CHARS = 26000
MAX_SOURCE_CHARS = 28000
MAX_CELL_TEXT = 240
MAX_TEMPLATE_KNOWLEDGE_CHARS = 30000
MAX_TEMPLATE_PROFILE_CHARS = 2400
MAX_TEMPLATE_REFERENCE_ITEMS = 10


@dataclass
class GeneratedChecklistSpecPackage:
    output_path: Path
    download_name: str
    mimetype: str
    metadata: dict[str, Any]


def clean_text(value: Any) -> str:
    return re.sub(r"\s+", " ", str(value or "").replace("\u00a0", " ")).strip()


def _safe_filename_part(value: Any, fallback: str = "checklist_spec") -> str:
    cleaned = re.sub(r"[^\w\u4e00-\u9fff\-]+", "", clean_text(value), flags=re.UNICODE)
    return cleaned[:80] or fallback


def _read_text_file(path: Path, limit: int = 12000) -> str:
    for encoding in ("utf-8", "utf-8-sig", "gb18030", "latin-1"):
        try:
            return path.read_text(encoding=encoding, errors="replace")[:limit]
        except Exception:
            continue
    return ""


def _extract_pdf_text(path: Path, limit: int = 16000) -> str:
    try:
        from pypdf import PdfReader
    except Exception:
        return ""

    try:
        reader = PdfReader(str(path))
    except Exception:
        return ""

    parts: list[str] = []
    for page in reader.pages[:10]:
        try:
            text = page.extract_text() or ""
        except Exception:
            text = ""
        if text.strip():
            parts.append(text.strip())
        if sum(len(part) for part in parts) >= limit:
            break
    return "\n\n".join(parts)[:limit]


def _extract_docx_text(path: Path, limit: int = 14000) -> str:
    try:
        from docx import Document
    except ImportError as exc:
        raise RuntimeError("缺少 python-docx，暂时无法读取 Word 参考文件。") from exc

    try:
        document = Document(str(path))
    except Exception as exc:
        raise RuntimeError(f"无法读取 Word 参考文件：{path.name}") from exc

    parts = [paragraph.text.strip() for paragraph in document.paragraphs if paragraph.text.strip()]
    for table in document.tables[:8]:
        for row in table.rows[:40]:
            values = [cell.text.strip() for cell in row.cells if cell.text.strip()]
            if values:
                parts.append(" | ".join(values))
    return "\n".join(parts)[:limit]


def _extract_xlsx_text(path: Path, limit: int = 16000) -> str:
    try:
        workbook = load_workbook(path, read_only=True, data_only=True)
    except Exception:
        return ""

    parts: list[str] = []
    try:
        for sheet in workbook.worksheets[:5]:
            parts.append(f"[Sheet: {sheet.title}]")
            emitted = 0
            for row in sheet.iter_rows(max_row=min(sheet.max_row or 0, 120), max_col=min(sheet.max_column or 0, 28)):
                values = []
                for cell in row:
                    value = cell.value
                    if value is None:
                        values.append("")
                    else:
                        values.append(clean_text(value)[:MAX_CELL_TEXT])
                while values and not values[-1]:
                    values.pop()
                if not any(values):
                    continue
                parts.append(" | ".join(values))
                emitted += 1
                if emitted >= 80:
                    break
            if sum(len(part) for part in parts) >= limit:
                break
    finally:
        workbook.close()
    return "\n".join(parts)[:limit]


def _extract_source_text(path: Path) -> str:
    suffix = path.suffix.lower()
    if suffix in {".txt", ".csv", ".tsv", ".md"}:
        return _read_text_file(path)
    if suffix in {".xlsx", ".xlsm"}:
        return _extract_xlsx_text(path)
    if suffix == ".pdf":
        return _extract_pdf_text(path)
    if suffix == ".docx":
        return _extract_docx_text(path)
    return ""


def _load_guide(template_root: Path) -> str:
    guide_path = template_root / GUIDE_FILENAME
    if not guide_path.exists():
        return ""
    return guide_path.read_text(encoding="utf-8", errors="replace")[:MAX_GUIDE_CHARS]


def _template_document_kind(path: Path) -> str:
    name = path.name.lower()
    if "checklist" in name or "checkinglist" in name:
        return "checklist"
    if "spec" in name:
        return "specification"
    return "other"


def _template_category(path: Path) -> str:
    haystack = f"{path.parent} {path.name}".lower()
    for category in ("bottle", "lunch_bag", "bento_box", "tableware"):
        if category in haystack:
            return category
    category_keywords = {
        "bottle": ["bottle", "btl", "tumbler", "tmblr", "cylinder", "glass", "vacuum", "sport"],
        "lunch_bag": ["cold box", "top loader", "case", "lunch", "bag", "loader"],
        "bento_box": ["bento", "salad", "container", "plastic", "box"],
        "tableware": ["bowl", "food", "storage", "container"],
    }
    for category, keywords in category_keywords.items():
        if any(keyword in haystack for keyword in keywords):
            return category
    return "other"


def _template_keycode(path: Path) -> str:
    match = re.search(r"\b(4\d{7})\b", path.name)
    return match.group(1) if match else ""


def _compact_template_row(values: list[str]) -> str:
    while values and not values[-1]:
        values.pop()
    if not any(values):
        return ""
    compacted: list[str] = []
    empty_seen = False
    for value in values:
        if value:
            compacted.append(value[:MAX_CELL_TEXT])
            empty_seen = False
        elif not empty_seen:
            compacted.append("")
            empty_seen = True
    text = " | ".join(compacted).strip(" |")
    return re.sub(r"\s+", " ", text).strip()


def _xml_local_name(tag: str) -> str:
    return tag.rsplit("}", 1)[-1] if "}" in tag else tag


def _column_index(cell_ref: str) -> int:
    letters = re.sub(r"[^A-Za-z]", "", cell_ref or "").upper()
    index = 0
    for char in letters:
        index = index * 26 + (ord(char) - ord("A") + 1)
    return index or 1


def _xml_text(element: ET.Element) -> str:
    return clean_text("".join(element.itertext()))


def _read_shared_strings(archive: zipfile.ZipFile, limit: int = 30000) -> list[str]:
    try:
        data = archive.read("xl/sharedStrings.xml")
    except KeyError:
        return []

    strings: list[str] = []
    try:
        for _, elem in ET.iterparse(io.BytesIO(data), events=("end",)):
            if _xml_local_name(elem.tag) == "si":
                strings.append(_xml_text(elem))
                elem.clear()
                if len(strings) >= limit:
                    break
    except Exception:
        return []
    return strings


def _worksheet_cell_text(cell: ET.Element, shared_strings: list[str]) -> str:
    cell_type = cell.attrib.get("t", "")
    if cell_type == "inlineStr":
        return _xml_text(cell)

    value_text = ""
    for child in cell:
        if _xml_local_name(child.tag) == "v":
            value_text = clean_text(child.text)
            break
    if not value_text:
        return ""
    if cell_type == "s":
        try:
            return clean_text(shared_strings[int(value_text)])
        except Exception:
            return ""
    return value_text


def _extract_template_rows_fast(path: Path) -> tuple[list[str], list[str]]:
    labels: list[str] = []
    excerpt_lines: list[str] = []
    with zipfile.ZipFile(path) as archive:
        shared_strings = _read_shared_strings(archive)
        sheet_names = sorted(
            [name for name in archive.namelist() if re.fullmatch(r"xl/worksheets/sheet\d+\.xml", name)],
            key=lambda item: int(re.search(r"sheet(\d+)\.xml", item).group(1)) if re.search(r"sheet(\d+)\.xml", item) else 0,
        )
        for sheet_index, sheet_name in enumerate(sheet_names[:4], start=1):
            sheet_lines: list[str] = []
            try:
                data = archive.read(sheet_name)
            except Exception:
                continue
            for _, row in ET.iterparse(io.BytesIO(data), events=("end",)):
                if _xml_local_name(row.tag) != "row":
                    continue
                try:
                    row_number = int(row.attrib.get("r") or "0")
                except ValueError:
                    row_number = 0
                if row_number > 140:
                    row.clear()
                    break

                values = [""] * 34
                for cell in row:
                    if _xml_local_name(cell.tag) != "c":
                        continue
                    column = _column_index(cell.attrib.get("r", "")) - 1
                    if column < 0 or column >= len(values):
                        continue
                    values[column] = _worksheet_cell_text(cell, shared_strings)

                text = _compact_template_row(values)
                if text:
                    sheet_lines.append(text)
                    for value in values[:8]:
                        if 2 <= len(value) <= 80 and not re.fullmatch(r"[\d./%+\-]+", value):
                            labels.append(value)
                row.clear()
                if len(sheet_lines) >= 70:
                    break
            if sheet_lines:
                excerpt_lines.append(f"[Sheet: {sheet_index}]")
                excerpt_lines.extend(sheet_lines)
            if sum(len(line) for line in excerpt_lines) >= MAX_TEMPLATE_PROFILE_CHARS:
                break
    return labels, excerpt_lines


def _extract_template_profile(path: Path, template_root: Path, *, source_label: str = "内置模板") -> dict[str, Any]:
    relative_path = str(path.relative_to(template_root))
    display_path = relative_path if source_label == "内置模板" else f"{source_label}/{relative_path}"
    profile: dict[str, Any] = {
        "path": display_path,
        "name": path.name,
        "kind": _template_document_kind(path),
        "category": _template_category(path),
        "keycode": _template_keycode(path),
        "source_label": source_label,
        "labels": [],
        "excerpt": "",
    }

    try:
        labels, excerpt_lines = _extract_template_rows_fast(path)
    except Exception as exc:
        profile["error"] = str(exc)
        labels = []
        excerpt_lines = []

    deduped_labels: list[str] = []
    seen: set[str] = set()
    for label in labels:
        normalized = label.lower()
        if normalized in seen:
            continue
        seen.add(normalized)
        deduped_labels.append(label)
        if len(deduped_labels) >= 80:
            break

    profile["labels"] = deduped_labels
    profile["excerpt"] = "\n".join(excerpt_lines)[:MAX_TEMPLATE_PROFILE_CHARS]
    return profile


def _iter_template_files(template_root: Path, extra_template_roots: list[Path] | None = None) -> list[tuple[Path, Path, str]]:
    roots: list[tuple[Path, str]] = [(template_root, "内置模板")]
    for root in extra_template_roots or []:
        if root and root != template_root:
            roots.append((root, "上传学习库"))

    seen: set[Path] = set()
    results: list[tuple[Path, Path, str]] = []
    for root, label in roots:
        if not root.exists():
            continue
        for path in sorted(root.rglob("*")):
            if path.suffix.lower() not in {".xlsx", ".xlsm"} or path.name.startswith(("~$", "._")):
                continue
            resolved = path.resolve()
            if resolved in seen:
                continue
            seen.add(resolved)
            results.append((path, root, label))
    return results


def build_template_knowledge(
    template_root: Path,
    output_path: Path | None = None,
    *,
    extra_template_roots: list[Path] | None = None,
) -> dict[str, Any]:
    templates: list[dict[str, Any]] = []
    for path, root, label in _iter_template_files(template_root, extra_template_roots):
        templates.append(_extract_template_profile(path, root, source_label=label))

    payload: dict[str, Any] = {
        "schema_version": 1,
        "source": str(template_root),
        "extra_sources": [str(root) for root in extra_template_roots or []],
        "template_count": len(templates),
        "templates": templates,
    }
    if output_path is not None:
        output_path.parent.mkdir(parents=True, exist_ok=True)
        output_path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    return payload


def _load_template_knowledge(template_root: Path, extra_template_roots: list[Path] | None = None) -> dict[str, Any]:
    knowledge_paths = [root / TEMPLATE_KNOWLEDGE_FILENAME for root in extra_template_roots or []]
    knowledge_paths.append(template_root / TEMPLATE_KNOWLEDGE_FILENAME)
    for knowledge_path in knowledge_paths:
        if knowledge_path.exists():
            try:
                payload = json.loads(knowledge_path.read_text(encoding="utf-8"))
                if isinstance(payload, dict) and isinstance(payload.get("templates"), list):
                    return payload
            except Exception:
                pass

    payload = build_template_knowledge(template_root, extra_template_roots=extra_template_roots)
    try:
        knowledge_path = knowledge_paths[0]
        knowledge_path.parent.mkdir(parents=True, exist_ok=True)
        knowledge_path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    except Exception:
        pass
    return payload


def _template_profile_score(profile: dict[str, Any], template_root: Path, document_kind: str, category: str, hint: str) -> int:
    path = Path(str(profile.get("path") or profile.get("name") or ""))
    score = _template_score(path, document_kind, category, hint)
    if str(profile.get("kind") or "") == document_kind:
        score += 30
    if str(profile.get("category") or "") == category:
        score += 20

    haystack = " ".join(
        [
            str(profile.get("path") or ""),
            str(profile.get("name") or ""),
            str(profile.get("keycode") or ""),
            " ".join(str(item) for item in profile.get("labels") or []),
            str(profile.get("excerpt") or "")[:1200],
        ]
    ).lower()
    for keyword in re.split(r"[\s,;，；/()（）#\\-]+", hint.lower()):
        if len(keyword) >= 4 and keyword in haystack:
            score += 6
    return score


def _template_knowledge_prompt(
    *,
    template_root: Path,
    knowledge: dict[str, Any],
    output_mode: str,
    product_category: str,
    hint: str,
) -> tuple[str, list[str]]:
    desired_kinds = {"checklist", "specification"} if output_mode == "both" else {output_mode}
    templates = [item for item in knowledge.get("templates") or [] if isinstance(item, dict)]
    selected: list[tuple[int, dict[str, Any]]] = []
    for item in templates:
        kind = str(item.get("kind") or "other")
        if kind not in desired_kinds:
            continue
        selected.append((_template_profile_score(item, template_root, kind, product_category, hint), item))
    selected.sort(key=lambda item: (-item[0], str(item[1].get("path") or "").lower()))

    picked = [item for _, item in selected[:MAX_TEMPLATE_REFERENCE_ITEMS]]
    lines = [
        f"工具站已从现有模板学习 {len(templates)} 个文件。本次只展示最相近的 {len(picked)} 个模板摘要，完整 Excel 模板仍由程序套用。",
        "这些摘要用于模仿字段命名、检查项措辞、状态保守程度、组件/合规写法；不得照抄与当前产品无关的数据。",
    ]
    selected_names: list[str] = []
    for item in picked:
        path = str(item.get("path") or "")
        selected_names.append(path)
        labels = [clean_text(label) for label in item.get("labels") or [] if clean_text(label)]
        excerpt = str(item.get("excerpt") or "").strip()
        lines.extend(
            [
                "",
                f"### {item.get('kind') or 'template'} | {item.get('category') or 'other'} | {path}",
                f"Keycode: {item.get('keycode') or '(未识别)'}",
                "常见字段/行标题：" + ("；".join(labels[:45]) if labels else "(未提取到标题)"),
                "模板摘录：",
                excerpt[:1800] or "(无可读摘录)",
            ]
        )
        if sum(len(line) for line in lines) >= MAX_TEMPLATE_KNOWLEDGE_CHARS:
            break
    return "\n".join(lines)[:MAX_TEMPLATE_KNOWLEDGE_CHARS], selected_names


def _template_score(path: Path, document_kind: str, category: str, hint: str) -> int:
    name = path.name.lower()
    parent = str(path.parent).lower()
    haystack = f"{parent} {name}"
    score = 0

    if document_kind == "checklist":
        if "checklist" in name or "checkinglist" in name:
            score += 40
        if "spec" in name:
            score -= 80
    else:
        if "spec" in name:
            score += 40
        if "checklist" in name or "checkinglist" in name:
            score -= 80

    category_keywords = {
        "bottle": ["bottle", "btl", "tumbler", "tmblr", "cylinder", "glass", "vacuum", "sport"],
        "lunch_bag": ["cold box", "top loader", "case", "lunch", "bag", "loader"],
        "bento_box": ["bento", "salad", "container", "plastic", "box"],
        "tableware": ["bowl", "food", "storage", "container"],
    }
    for keyword in category_keywords.get(category, []):
        if keyword in haystack:
            score += 24

    for keyword in re.split(r"[\s,;，；/]+", hint.lower()):
        if len(keyword) >= 3 and keyword in haystack:
            score += 5

    if "final" in name:
        score += 4
    if "version 8.2" in name:
        score += 5
    if "v1.04" in name or "v1" in name:
        score += 3
    return score


def _select_template(
    template_root: Path,
    document_kind: str,
    category: str,
    hint: str,
    *,
    extra_template_roots: list[Path] | None = None,
) -> Path:
    candidates = [path for path, _, _ in _iter_template_files(template_root, extra_template_roots)]
    if not candidates:
        raise RuntimeError("没有找到 Checklist / Specification 模板文件。")

    scored = [(_template_score(path, document_kind, category, hint), path) for path in candidates]
    scored.sort(key=lambda item: (-item[0], len(str(item[1])), str(item[1]).lower()))
    best_score, best_path = scored[0]
    if best_score <= 0:
        raise RuntimeError(f"没有找到可用的 {document_kind} 模板。")
    return best_path


def _display_template_path(path: Path, template_root: Path, extra_template_roots: list[Path] | None = None) -> str:
    try:
        return str(path.relative_to(template_root))
    except ValueError:
        pass
    for root in extra_template_roots or []:
        try:
            return f"上传学习库/{path.relative_to(root)}"
        except ValueError:
            continue
    return path.name


def _json_from_text(text: str) -> dict[str, Any]:
    raw = str(text or "").strip()
    raw = re.sub(r"<think>.*?</think>", "", raw, flags=re.DOTALL | re.IGNORECASE).strip()
    raw = re.sub(r"<thinking>.*?</thinking>", "", raw, flags=re.DOTALL | re.IGNORECASE).strip()
    if raw.startswith("```"):
        raw = re.sub(r"^```(?:json)?", "", raw, flags=re.IGNORECASE).strip()
        raw = re.sub(r"```$", "", raw).strip()
    try:
        payload = json.loads(raw)
    except Exception:
        match = re.search(r"\{.*\}", raw, flags=re.DOTALL)
        if not match:
            raise RuntimeError("AI 模型没有返回可解析的 JSON。")
        payload = json.loads(match.group(0))
    if not isinstance(payload, dict):
        raise RuntimeError("AI 模型返回的 JSON 不是对象。")
    return payload


def _message_text(message: Any) -> str:
    content = getattr(message, "content", "")
    if isinstance(content, str):
        return content.strip()
    parts: list[str] = []
    for item in content or []:
        if isinstance(item, dict):
            parts.append(str(item.get("text") or "").strip())
        else:
            parts.append(str(getattr(item, "text", "") or "").strip())
    return "\n".join(part for part in parts if part)


def _completion_json(*, api_key: str, base_url: str, model: str, messages: list[dict[str, str]]) -> tuple[dict[str, Any], str]:
    from openai import OpenAI

    client_kwargs: dict[str, str] = {"api_key": api_key}
    if clean_text(base_url):
        client_kwargs["base_url"] = clean_text(base_url)
    client = OpenAI(**client_kwargs)

    kwargs: dict[str, Any] = {
        "model": model,
        "messages": messages,
        "temperature": 0,
    }
    try:
        response = client.chat.completions.create(**kwargs, response_format={"type": "json_object"})
    except Exception as exc:
        if "response_format" not in str(exc).lower():
            raise
        response = client.chat.completions.create(**kwargs)

    text = _message_text(response.choices[0].message)
    return _json_from_text(text), text


def _build_ai_messages(
    *,
    guide_text: str,
    template_knowledge_text: str,
    output_mode: str,
    product_category: str,
    product_info: str,
    extra_requirements: str,
    source_text: str,
    image_names: list[str],
) -> list[dict[str, str]]:
    system_prompt = f"""
你是阿拉秀质检部门的 Checklist / GM Product Specification 文件起草助手。
你必须严格按照下面的内部写作指南工作，只输出 JSON 对象，不输出解释文字。

内部写作指南：
{guide_text}

已学习模板库摘要：
{template_knowledge_text or "(没有可用模板摘要)"}
""".strip()

    user_prompt = f"""
请根据用户资料起草结构化数据，后续程序会把这些数据写进 Excel 模板。

输出类型：{output_mode}
产品分类：{product_category}

用户直接填写的产品资料：
{product_info or "(未填写)"}

补充要求：
{extra_requirements or "(无)"}

上传文件提取文本：
{source_text or "(没有可提取文本)"}

上传图片文件名：
{", ".join(image_names) if image_names else "(未上传图片)"}

只输出 JSON，结构必须为：
{{
  "product": {{
    "keycode": "",
    "description": "",
    "chinese_description": "",
    "brand": "ANKO",
    "apn": "",
    "hs_code": "",
    "factory_name": "",
    "supplier_name": "ORIENTGROW DESIGN HOLDING CO.,LTD",
    "technician": "",
    "technician_position": "",
    "technician_email": "",
    "phone": "",
    "date": "",
    "first_cons_date": "",
    "inspector": "",
    "checking_date_qa": "",
    "checking_date_seal": "",
    "dimensions": "",
    "weight": "",
    "capacity": "",
    "colour": ""
  }},
  "checklist": {{
    "key_measurement_requirement": "",
    "key_measurement_qa": "",
    "key_measurement_seal": "",
    "component_material": "",
    "workmanship": "",
    "applicable_tests": "",
    "vendor_in_house_testing": "",
    "warning_care_instruction": "",
    "statuses": {{
      "appearance": "",
      "key_measurement": "",
      "component_material": "",
      "workmanship": "",
      "sharp_edges": "",
      "moisture": "",
      "assessment": "",
      "product_specification": "",
      "vendor_testing": "",
      "specification_format": "",
      "testing_report": "",
      "im": "",
      "warning": "",
      "other_document": "",
      "eco_package": "",
      "drop_test": "",
      "heap_test": ""
    }},
    "remarks": {{}}
  }},
  "specification": {{
    "components": [
      {{
        "description": "",
        "material": "",
        "qty": "",
        "dimension": "",
        "weight": "",
        "tolerance": "±5%",
        "critical": "",
        "critical_reason": "",
        "critical_diagram": "NO"
      }}
    ],
    "compliance": {{
      "liquids": "NO",
      "sds": "NO",
      "chemical_docs": "NO",
      "wood": "NO",
      "illegal_logging": "NO",
      "wood_harvest_country": "",
      "wood_species": "",
      "wood_evidence": "N/A",
      "magnets": "NO",
      "two_or_more_magnets": "NO",
      "loose_magnets": "NO",
      "magnet_small_part": "NO",
      "high_powered_magnet": "NO",
      "pfas_high_risk": "NO",
      "contains_pfas": "NO",
      "power_supply": "NO",
      "age_under_3": "NO",
      "small_part_ball": "NO",
      "small_part_risk_assessment": "N/A"
    }},
    "packaging_claims": {{
      "size_length_volume": "",
      "performance": "",
      "materials": "",
      "standards": "",
      "endorsements": ""
    }},
    "attachments": [],
    "features_comments": ""
  }},
  "uncertain_fields": []
}}

规则：
1. 没有证据的字段必须留空，或在 uncertain_fields 中列出。
2. 测试报告、drop test、heap test 没有完成时不要写 Meet。
3. 状态只允许 Meet、Not Meet、Pending、N/A。
4. YES/NO 字段只用 YES、NO、N/A、DONE、NOT COMPLETE。
5. 不要编造 APN、HS Code、工厂名、测试报告或组件重量。
""".strip()
    return [{"role": "system", "content": system_prompt}, {"role": "user", "content": user_prompt}]


def _nested(data: dict[str, Any], *keys: str) -> Any:
    current: Any = data
    for key in keys:
        if not isinstance(current, dict):
            return ""
        current = current.get(key)
    return current


def _first_text(*values: Any) -> str:
    for value in values:
        text = clean_text(value)
        if text:
            return text
    return ""


def _normalize_status(value: Any, default: str = "Pending") -> str:
    text = clean_text(value).lower().replace(" ", "")
    mapping = {
        "meet": "Meet",
        "met": "Meet",
        "yes": "Meet",
        "pass": "Meet",
        "notmeet": "Not Meet",
        "fail": "Not Meet",
        "failed": "Not Meet",
        "pending": "Pending",
        "tbc": "Pending",
        "na": "N/A",
        "n/a": "N/A",
        "notapplicable": "N/A",
    }
    return mapping.get(text, default)


def _normalize_yes_no(value: Any, default: str = "NO") -> str:
    text = clean_text(value).upper().replace(" ", "")
    if text in {"YES", "Y"}:
        return "YES"
    if text in {"NO", "N"}:
        return "NO"
    if text in {"N/A", "NA", "NOTAPPLICABLE"}:
        return "N/A"
    if text in {"DONE", "NOTCOMPLETE"}:
        return "DONE" if text == "DONE" else "NOT COMPLETE"
    return default


def _measurement_text(product: dict[str, Any]) -> str:
    dimensions = clean_text(product.get("dimensions"))
    weight = clean_text(product.get("weight"))
    capacity = clean_text(product.get("capacity"))
    parts = []
    if dimensions:
        parts.append(dimensions)
    if weight:
        parts.append(weight)
    if capacity:
        parts.append(capacity)
    return ",".join(parts)


def _find_row(ws, *needles: str, min_row: int = 1, max_row: int | None = None) -> int | None:
    lowered = [needle.lower() for needle in needles if needle]
    for row in range(min_row, (max_row or ws.max_row) + 1):
        values = []
        for cell in ws[row]:
            if cell.value is not None:
                values.append(str(cell.value))
        row_text = " ".join(values).lower()
        if lowered and all(needle in row_text for needle in lowered):
            return row
    return None


def _set(ws, cell_ref: str, value: Any) -> None:
    target_ref = cell_ref
    for merged_range in ws.merged_cells.ranges:
        if cell_ref in merged_range:
            target_ref = merged_range.start_cell.coordinate
            break
    ws[target_ref].value = "" if value is None else value


def _set_if_text(ws, cell_ref: str, value: Any) -> None:
    text = clean_text(value)
    if text:
        _set(ws, cell_ref, text)


def _status_for(facts: dict[str, Any], key: str, default: str) -> str:
    return _normalize_status(_nested(facts, "checklist", "statuses", key), default)


def _set_checklist_result(ws, row: int | None, value: str, remark: str = "") -> None:
    if not row:
        return
    ws[f"I{row}"].value = value
    ws[f"L{row}"].value = value
    if remark:
        ws[f"J{row}"].value = remark
        ws[f"M{row}"].value = remark


def _fill_checklist(template_path: Path, output_path: Path, facts: dict[str, Any]) -> None:
    workbook = load_workbook(template_path)
    ws = workbook.active
    product = facts.get("product") if isinstance(facts.get("product"), dict) else {}
    checklist = facts.get("checklist") if isinstance(facts.get("checklist"), dict) else {}

    measurement = _first_text(
        checklist.get("key_measurement_requirement"),
        _measurement_text(product),
    )
    qa_measurement = _first_text(checklist.get("key_measurement_qa"), measurement)
    seal_measurement = _first_text(checklist.get("key_measurement_seal"), qa_measurement)
    material = _first_text(checklist.get("component_material"), product.get("materials"))
    workmanship = clean_text(checklist.get("workmanship"))
    tests = clean_text(checklist.get("applicable_tests"))
    warning = clean_text(checklist.get("warning_care_instruction"))

    _set(ws, "H1", clean_text(product.get("factory_name")))
    _set(ws, "K1", _first_text(product.get("supplier_name"), "ORIENTGROW DESIGN HOLDING COMPANY LTD"))
    _set(ws, "H2", clean_text(product.get("keycode")))
    _set(ws, "K2", clean_text(product.get("description")))
    _set(ws, "H3", _first_text(product.get("first_cons_date"), product.get("date")))
    _set(ws, "K3", clean_text(product.get("inspector")))
    _set(ws, "I5", clean_text(product.get("checking_date_qa")))
    _set(ws, "L5", clean_text(product.get("checking_date_seal")))

    row_appearance = _find_row(ws, "apperance")
    row_measurement = _find_row(ws, "key measurement")
    row_material = _find_row(ws, "component material")
    row_workmanship = _find_row(ws, "workmanship")
    row_sharp = _find_row(ws, "sharp points")
    row_moisture = _find_row(ws, "moisture content")
    row_assessment = _find_row(ws, "assessment if applicable") or _find_row(ws, "assess")
    row_product_spec = _find_row(ws, "product specification", min_row=8, max_row=18)
    row_vendor_testing = _find_row(ws, "vendor in-house testing")
    row_spec_format = _find_row(ws, "specification format")
    row_testing_report = _find_row(ws, "testing report")
    row_im = _find_row(ws, "kas im template")
    row_warning = _find_row(ws, "warning")
    row_other_doc = _find_row(ws, "other documentation")
    row_eco = _find_row(ws, "eco package")
    row_drop = _find_row(ws, "drop test")
    row_heap = _find_row(ws, "heap test")

    if row_measurement:
        _set(ws, f"D{row_measurement}", measurement)
        _set(ws, f"H{row_measurement}", qa_measurement)
        _set(ws, f"K{row_measurement}", seal_measurement)
    if row_material:
        _set(ws, f"D{row_material}", material or "")
    if row_workmanship:
        _set(ws, f"D{row_workmanship}", workmanship or "")
    if row_assessment and tests:
        _set(ws, f"B{row_assessment}", tests)
    if row_product_spec:
        _set(ws, f"D{row_product_spec}", "Product Dimensions，Product capacity" if product.get("capacity") else "Product Dimensions")
        _set(ws, f"H{row_product_spec}", qa_measurement)
        _set(ws, f"K{row_product_spec}", seal_measurement)
    if row_vendor_testing:
        _set(ws, f"D{row_vendor_testing}", _first_text(checklist.get("vendor_in_house_testing"), tests, "Test & assess according to testing protocol or actual use"))
    if row_warning:
        _set(ws, f"D{row_warning}", warning or "")

    defaults = {
        "appearance": "Meet" if _first_text(product.get("description"), product.get("colour")) else "Pending",
        "key_measurement": "Meet" if measurement else "Pending",
        "component_material": "Meet" if material else "Pending",
        "workmanship": "Meet" if workmanship else "Pending",
        "sharp_edges": "Meet",
        "moisture": "N/A",
        "assessment": "Pending" if tests else "N/A",
        "product_specification": "Meet" if measurement else "Pending",
        "vendor_testing": "Pending" if tests else "N/A",
        "specification_format": "Meet",
        "testing_report": "Pending",
        "im": "N/A",
        "warning": "Meet" if warning else "Pending",
        "other_document": "N/A",
        "eco_package": "Pending",
        "drop_test": "Pending",
        "heap_test": "Pending",
    }
    row_map = {
        "appearance": row_appearance,
        "key_measurement": row_measurement,
        "component_material": row_material,
        "workmanship": row_workmanship,
        "sharp_edges": row_sharp,
        "moisture": row_moisture,
        "assessment": row_assessment,
        "product_specification": row_product_spec,
        "vendor_testing": row_vendor_testing,
        "specification_format": row_spec_format,
        "testing_report": row_testing_report,
        "im": row_im,
        "warning": row_warning,
        "other_document": row_other_doc,
        "eco_package": row_eco,
        "drop_test": row_drop,
        "heap_test": row_heap,
    }
    remarks = checklist.get("remarks") if isinstance(checklist.get("remarks"), dict) else {}
    for key, row in row_map.items():
        _set_checklist_result(ws, row, _status_for(facts, key, defaults[key]), clean_text(remarks.get(key)))

    output_path.parent.mkdir(parents=True, exist_ok=True)
    workbook.save(output_path)
    workbook.close()


def _copy_row_style(ws, source_row: int, target_row: int, max_col: int = 54) -> None:
    for col in range(1, max_col + 1):
        source = ws.cell(source_row, col)
        target = ws.cell(target_row, col)
        if source.has_style:
            target._style = copy(source._style)
        target.font = copy(source.font)
        target.fill = copy(source.fill)
        target.border = copy(source.border)
        target.alignment = copy(source.alignment)
        target.number_format = source.number_format
        target.protection = copy(source.protection)
    ws.row_dimensions[target_row].height = ws.row_dimensions[source_row].height


def _clear_component_row(ws, row: int) -> None:
    for col in ("C", "D", "H", "K", "L", "R", "T", "U", "X", "Y", "AB", "AK"):
        ws[f"{col}{row}"].value = ""


def _component_weight_number(value: Any) -> float | None:
    text = clean_text(value)
    if not text:
        return None
    match = re.search(r"-?\d+(?:\.\d+)?", text)
    if not match:
        return None
    try:
        return float(match.group(0))
    except ValueError:
        return None


def _set_spec_answer(ws, needles: tuple[str, ...], value: str, *, default: str = "NO") -> None:
    row = _find_row(ws, *needles)
    if row:
        _set(ws, f"AE{row}", _normalize_yes_no(value, default))


def _set_spec_text_answer(ws, needles: tuple[str, ...], value: str) -> None:
    row = _find_row(ws, *needles)
    if row and clean_text(value):
        _set(ws, f"AE{row}", clean_text(value))


def _insert_spec_images(ws, image_paths: list[Path]) -> None:
    ws._images = []
    anchors = ["D16", "L16", "W16", "D17", "L17", "W17"]
    for path, anchor in zip(image_paths, anchors):
        if path.suffix.lower() not in {".png", ".jpg", ".jpeg"}:
            continue
        try:
            image = ExcelImage(str(path))
        except Exception:
            continue
        image.width = 190
        image.height = 145
        image.anchor = anchor
        ws.add_image(image)


def _fill_components(ws, facts: dict[str, Any]) -> None:
    spec = facts.get("specification") if isinstance(facts.get("specification"), dict) else {}
    components = spec.get("components") if isinstance(spec.get("components"), list) else []
    components = [item for item in components if isinstance(item, dict) and clean_text(item.get("description"))]
    section4_row = _find_row(ws, "products containing liquids") or 38
    data_start = 26
    total_row = None
    for row in range(data_start, max(data_start, section4_row)):
        if clean_text(ws[f"D{row}"].value).lower() == "total":
            total_row = row
            break
    if total_row is None:
        total_row = max(data_start + len(components), section4_row - 2)

    available_slots = max(1, total_row - data_start)
    needed_slots = max(1, len(components))
    if needed_slots > available_slots:
        insert_count = needed_slots - available_slots
        ws.insert_rows(total_row, insert_count)
        for row in range(total_row, total_row + insert_count):
            _copy_row_style(ws, max(data_start, total_row - 1), row)
        total_row += insert_count

    for row in range(data_start, total_row):
        _clear_component_row(ws, row)

    weight_numbers: list[float] = []
    for index, item in enumerate(components, start=0):
        row = data_start + index
        _set(ws, f"C{row}", index + 1)
        _set(ws, f"D{row}", clean_text(item.get("description")))
        _set(ws, f"H{row}", clean_text(item.get("material")))
        _set(ws, f"K{row}", clean_text(item.get("qty")) or "1")
        _set(ws, f"L{row}", clean_text(item.get("dimension")))
        _set(ws, f"R{row}", clean_text(item.get("weight")))
        _set(ws, f"T{row}", clean_text(item.get("tolerance")) or "±5%")
        critical = _normalize_yes_no(item.get("critical"), "")
        if critical:
            _set(ws, f"U{row}", "Yes" if critical == "YES" else "No" if critical == "NO" else critical)
        _set(ws, f"X{row}", clean_text(item.get("critical_reason")))
        _set(ws, f"Y{row}", _normalize_yes_no(item.get("critical_diagram"), "NO"))
        number = _component_weight_number(item.get("weight"))
        if number is not None:
            weight_numbers.append(number)

    _clear_component_row(ws, total_row)
    _set(ws, f"C{total_row}", len(components) + 1 if components else "")
    _set(ws, f"D{total_row}", "Total")
    product_weight = clean_text(_nested(facts, "product", "weight"))
    if components and len(weight_numbers) == len(components):
        total = sum(weight_numbers)
        ws[f"R{total_row}"].value = int(total) if total.is_integer() else round(total, 2)
    else:
        ws[f"R{total_row}"].value = product_weight


def _fill_specification(template_path: Path, output_path: Path, facts: dict[str, Any], image_paths: list[Path]) -> None:
    workbook = load_workbook(template_path)
    ws = workbook["Main Page"] if "Main Page" in workbook.sheetnames else workbook.active
    product = facts.get("product") if isinstance(facts.get("product"), dict) else {}
    spec = facts.get("specification") if isinstance(facts.get("specification"), dict) else {}
    compliance = spec.get("compliance") if isinstance(spec.get("compliance"), dict) else {}
    claims = spec.get("packaging_claims") if isinstance(spec.get("packaging_claims"), dict) else {}

    _set(ws, "AD2", clean_text(product.get("date")))
    _set(ws, "H6", _first_text(product.get("brand"), "ANKO"))
    _set(ws, "H7", clean_text(product.get("description")))
    _set(ws, "H9", clean_text(product.get("keycode")))
    _set(ws, "H10", clean_text(product.get("apn")))
    _set(ws, "H11", clean_text(product.get("hs_code")))
    _set(ws, "H12", clean_text(product.get("dimensions")))
    _set(ws, "H13", clean_text(product.get("colour")))
    _set(ws, "H14", clean_text(product.get("weight")))
    _set(ws, "W6", _first_text(product.get("supplier_name"), "ORIENTGROW DESIGN HOLDING CO.,LTD"))
    _set(ws, "W7", clean_text(product.get("factory_name")))
    _set(ws, "W8", clean_text(product.get("technician")))
    _set(ws, "W9", clean_text(product.get("technician_position")))
    _set(ws, "W10", clean_text(product.get("technician_email")))
    _set(ws, "W11", clean_text(product.get("phone")))

    _insert_spec_images(ws, image_paths)
    _fill_components(ws, facts)

    _set_spec_answer(ws, ("as sold to the customer", "liquids"), compliance.get("liquids"), default="NO")
    _set_spec_answer(ws, ("safety data sheet",), compliance.get("sds"), default="NO")
    _set_spec_answer(ws, ("supporting documents", "chemical"), compliance.get("chemical_docs"), default="NO")
    _set_spec_answer(ws, ("made of wood",), compliance.get("wood"), default="NO")
    _set_spec_answer(ws, ("illegal logging act",), compliance.get("illegal_logging"), default="NO")
    _set_spec_text_answer(ws, ("country of harvest",), compliance.get("wood_harvest_country"))
    _set_spec_text_answer(ws, ("species of wood",), compliance.get("wood_species"))
    _set_spec_answer(ws, ("credible bodies", "low-risk"), compliance.get("wood_evidence"), default="N/A")
    _set_spec_answer(ws, ("part of product", "magnetic"), compliance.get("magnets"), default="NO")
    _set_spec_answer(ws, ("two or more magnets",), compliance.get("two_or_more_magnets"), default="NO")
    _set_spec_answer(ws, ("separated or loose",), compliance.get("loose_magnets"), default="NO")
    _set_spec_answer(ws, ("small part", "magnets"), compliance.get("magnet_small_part"), default="NO")
    _set_spec_answer(ws, ("high-powered",), compliance.get("high_powered_magnet"), default="NO")
    _set_spec_answer(ws, ("high-risk product scope",), compliance.get("pfas_high_risk"), default="NO")
    _set_spec_answer(ws, ("does the product contain pfas",), compliance.get("contains_pfas"), default="NO")
    _set_spec_answer(ws, ("operated by electric",), compliance.get("power_supply"), default="NO")
    _set_spec_answer(ws, ("age less than 3 years old",), compliance.get("age_under_3"), default="NO")
    _set_spec_answer(ws, ("contain/attach small part",), compliance.get("small_part_ball"), default="NO")
    _set_spec_answer(ws, ("product risk assessment checklist",), compliance.get("small_part_risk_assessment"), default="N/A")

    size_row = _find_row(ws, "size, length, volume")
    if size_row:
        _set(ws, f"O{size_row}", _first_text(claims.get("size_length_volume"), product.get("capacity")))
    performance_row = _find_row(ws, "performance", min_row=90)
    if performance_row:
        _set(ws, f"O{performance_row}", clean_text(claims.get("performance")))
    materials_row = _find_row(ws, "materials (e.g recycled", min_row=90)
    if materials_row:
        _set(ws, f"O{materials_row}", clean_text(claims.get("materials")))
    standards_row = _find_row(ws, "meets australian standards", min_row=90)
    if standards_row:
        _set(ws, f"O{standards_row}", clean_text(claims.get("standards")))
    endorsements_row = _find_row(ws, "endorsements/certifications", min_row=90)
    if endorsements_row:
        _set(ws, f"O{endorsements_row}", clean_text(claims.get("endorsements")))

    comments_row = _find_row(ws, "features, functions, benefits")
    if comments_row:
        for row in range(comments_row + 1, min(comments_row + 7, ws.max_row + 1)):
            if clean_text(spec.get("features_comments")):
                ws[f"C{row}"].value = clean_text(spec.get("features_comments"))
                break

    output_path.parent.mkdir(parents=True, exist_ok=True)
    workbook.save(output_path)
    workbook.close()


def _build_readme(facts: dict[str, Any], generated_names: list[str], template_names: list[str]) -> str:
    uncertain = facts.get("uncertain_fields") if isinstance(facts.get("uncertain_fields"), list) else []
    lines = [
        "Checklist / Specification AI 生成说明",
        "",
        "已生成文件：",
        *[f"- {name}" for name in generated_names],
        "",
        "使用模板：",
        *[f"- {name}" for name in template_names],
        "",
        "待确认字段：",
    ]
    if uncertain:
        lines.extend(f"- {clean_text(item)}" for item in uncertain if clean_text(item))
    else:
        lines.append("- AI 模型未列出额外待确认字段；仍建议人工复核 APN、HS Code、测试报告和组件重量。")
    lines.extend(
        [
            "",
            "提醒：缺少证据的测试项应保持 Pending 或 N/A，不要直接当成 Meet。",
        ]
    )
    return "\n".join(lines)


def build_checklist_spec_package(
    *,
    output_dir: Path,
    template_root: Path,
    extra_template_roots: list[Path] | None = None,
    source_paths: list[Path],
    image_paths: list[Path],
    product_info: str,
    output_mode: str,
    product_category: str,
    extra_requirements: str,
    api_key: str,
    base_url: str,
    model: str,
    progress_callback: ProgressCallback | None = None,
) -> GeneratedChecklistSpecPackage:
    def progress(value: int, text: str) -> None:
        if progress_callback:
            progress_callback(value, text)

    normalized_mode = output_mode if output_mode in {"checklist", "specification", "both"} else "both"
    learning_roots = [root for root in extra_template_roots or [] if root.exists()]
    output_dir.mkdir(parents=True, exist_ok=True)

    progress(8, "正在读取 Checklist / Specification 写作指南...")
    guide_text = _load_guide(template_root)
    if not guide_text:
        raise RuntimeError("没有找到 Checklist / Specification 写作指南，请先确认 SPEC&Checklist 目录完整。")

    progress(18, "正在提取上传资料里的产品信息...")
    source_parts: list[str] = []
    for path in source_paths:
        extracted = _extract_source_text(path)
        if extracted:
            source_parts.append(f"## {path.name}\n{extracted}")
    source_text = "\n\n".join(source_parts)[:MAX_SOURCE_CHARS]

    hint = " ".join([product_info, extra_requirements, source_text])
    progress(28, "正在读取已学习的模板知识库...")
    template_knowledge = _load_template_knowledge(template_root, learning_roots)
    template_knowledge_text, knowledge_template_names = _template_knowledge_prompt(
        template_root=template_root,
        knowledge=template_knowledge,
        output_mode=normalized_mode,
        product_category=product_category,
        hint=hint,
    )

    progress(34, f"正在选择最相近的历史模板（{product_category}）...")
    selected_templates: dict[str, Path] = {}
    if normalized_mode in {"checklist", "both"}:
        selected_templates["checklist"] = _select_template(
            template_root,
            "checklist",
            product_category,
            hint,
            extra_template_roots=learning_roots,
        )
    if normalized_mode in {"specification", "both"}:
        selected_templates["specification"] = _select_template(
            template_root,
            "specification",
            product_category,
            hint,
            extra_template_roots=learning_roots,
        )

    progress(42, f"正在调用 AI 模型（{model}）结合模板库整理字段和检查项...")
    messages = _build_ai_messages(
        guide_text=guide_text,
        template_knowledge_text=template_knowledge_text,
        output_mode=normalized_mode,
        product_category=product_category,
        product_info=product_info,
        extra_requirements=extra_requirements,
        source_text=source_text,
        image_names=[path.name for path in image_paths],
    )
    facts, raw_answer = _completion_json(api_key=api_key, base_url=base_url, model=model, messages=messages)
    product = facts.get("product") if isinstance(facts.get("product"), dict) else {}
    keycode = _safe_filename_part(product.get("keycode"), "no_keycode")
    description = _safe_filename_part(product.get("description"), "Checklist_Spec")
    base_name = f"{keycode}_{description}"

    generated_files: list[Path] = []
    template_names: list[str] = []
    if "checklist" in selected_templates:
        progress(64, "AI 模型已完成字段整理，正在套用 Checklist 模板...")
        output_path = output_dir / f"{base_name}_Checklist.xlsx"
        _fill_checklist(selected_templates["checklist"], output_path, facts)
        generated_files.append(output_path)
        template_names.append(_display_template_path(selected_templates["checklist"], template_root, learning_roots))

    if "specification" in selected_templates:
        progress(78, "正在套用 GM Product Specification 模板...")
        output_path = output_dir / f"{base_name}_GM_PRODUCT_SPECIFICTION_FORM.xlsx"
        _fill_specification(selected_templates["specification"], output_path, facts, image_paths)
        generated_files.append(output_path)
        template_names.append(_display_template_path(selected_templates["specification"], template_root, learning_roots))

    if not generated_files:
        raise RuntimeError("没有生成任何文件，请检查输出类型。")

    metadata = {
        "mode": normalized_mode,
        "model": model,
        "template_names": template_names,
        "knowledge_template_names": knowledge_template_names,
        "learned_template_count": int(template_knowledge.get("template_count") or 0),
        "source_names": [path.name for path in source_paths],
        "image_names": [path.name for path in image_paths],
        "uncertain_fields": facts.get("uncertain_fields") if isinstance(facts.get("uncertain_fields"), list) else [],
        "ai_answer": raw_answer[:12000],
    }

    if len(generated_files) == 1:
        result = generated_files[0]
        progress(94, "文件已生成，正在准备下载...")
        return GeneratedChecklistSpecPackage(
            output_path=result,
            download_name=result.name,
            mimetype="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
            metadata=metadata,
        )

    progress(90, "Checklist 和 Specification 已生成，正在打包 ZIP...")
    zip_path = output_dir / f"{base_name}_Checklist_Specification.zip"
    with zipfile.ZipFile(zip_path, "w", compression=zipfile.ZIP_DEFLATED) as archive:
        for path in generated_files:
            archive.write(path, path.name)
        archive.writestr("生成说明.txt", _build_readme(facts, [path.name for path in generated_files], template_names))

    return GeneratedChecklistSpecPackage(
        output_path=zip_path,
        download_name=zip_path.name,
        mimetype="application/zip",
        metadata=metadata,
    )
