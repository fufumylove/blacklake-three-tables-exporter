from __future__ import annotations

import io
import re
from collections import defaultdict
from pathlib import Path
from typing import Any

from pypdf import PdfReader, PdfWriter


ORDER_KEYCODE_PATTERN = re.compile(
    r"(?P<po>\d{7,})\s+(?P<keycode>[A-Z0-9-]{4,})\s*Order\s*Keycode",
    re.IGNORECASE,
)
PO_PATTERN = re.compile(r"\bPO\s*[-:]\s*(?P<po>\d{6,})\b", re.IGNORECASE)
CPID_PATTERN = re.compile(r"\bCPID\s*[-:]\s*(?P<keycode>[A-Z0-9*_-]{4,})\b", re.IGNORECASE)
PACK_SIZE_PATTERN = re.compile(r"Pack\s*Size\s*(?P<pack_size>\d+\s*[Xx]\s*\d+)", re.IGNORECASE)
LABEL_NO_PATTERN = re.compile(r"Label\s*No\s*(?P<label_no>\d+)", re.IGNORECASE)


def _natural_sort_key(text: str) -> list[Any]:
    parts = re.split(r"(\d+)", text)
    return [int(part) if part.isdigit() else part.lower() for part in parts]


def _normalize_query(value: str) -> str:
    return re.sub(r"[^0-9A-Z]+", "", (value or "").upper())


def _safe_path_part(value: str) -> str:
    cleaned = re.sub(r"[^\w\u4e00-\u9fff-]+", "_", (value or "").strip(), flags=re.UNICODE)
    cleaned = re.sub(r"_+", "_", cleaned).strip("_")
    return cleaned or "label"


def _parse_page_text(text: str) -> dict[str, Any] | None:
    compact_text = re.sub(r"\s+", " ", text or "").strip()
    order_match = ORDER_KEYCODE_PATTERN.search(compact_text)
    po = ""
    keycode = ""
    if order_match is not None:
        po = order_match.group("po").strip()
        keycode = order_match.group("keycode").strip().upper()
    else:
        po_match = PO_PATTERN.search(compact_text)
        cpid_match = CPID_PATTERN.search(compact_text)
        if po_match is None or cpid_match is None:
            return None
        po = po_match.group("po").strip()
        keycode = cpid_match.group("keycode").strip().upper()

    pack_size_match = PACK_SIZE_PATTERN.search(compact_text)
    label_no_match = LABEL_NO_PATTERN.search(compact_text)
    pack_size = ""
    if pack_size_match is not None:
        pack_size = re.sub(r"\s+", " ", pack_size_match.group("pack_size")).upper().replace("X", " X ")
        pack_size = re.sub(r"\s+", " ", pack_size).strip()

    label_no = None
    if label_no_match is not None:
        try:
            label_no = int(label_no_match.group("label_no"))
        except Exception:
            label_no = None

    return {
        "po": po,
        "keycode": keycode,
        "pack_size": pack_size,
        "label_no": label_no,
    }


def build_label_index(pdf_dir: Path) -> dict[str, Any]:
    pdf_files = sorted(
        [path for path in pdf_dir.iterdir() if path.is_file() and path.suffix.lower() == ".pdf" and not path.name.startswith("._")],
        key=lambda path: _natural_sort_key(path.name),
    )
    if not pdf_files:
        raise ValueError("没有收到可识别的 PDF 文件。")

    entries: list[dict[str, Any]] = []
    unmatched_pages = 0
    total_pages = 0
    source_files: list[dict[str, Any]] = []
    skipped_files: list[dict[str, str]] = []

    for pdf_path in pdf_files:
        try:
            reader = PdfReader(str(pdf_path))
        except Exception as exc:
            skipped_files.append(
                {
                    "name": pdf_path.name,
                    "reason": str(exc),
                }
            )
            continue
        page_total = len(reader.pages)
        total_pages += page_total
        source_files.append({"name": pdf_path.name, "page_total": page_total})

        for page_number, page in enumerate(reader.pages, start=1):
            text = page.extract_text() or ""
            page_info = _parse_page_text(text)
            if page_info is None:
                unmatched_pages += 1
                continue

            entries.append(
                {
                    **page_info,
                    "source_file": pdf_path.name,
                    "page_number": page_number,
                }
            )

    if not entries:
        raise ValueError("没有在这批 PDF 里识别到可用的 `keycode / CPID`，请确认文件内容和样式是否一致。")

    grouped: dict[tuple[str, str], list[dict[str, Any]]] = defaultdict(list)
    for entry in entries:
        grouped[(str(entry["po"]), str(entry["keycode"]))].append(entry)

    keycodes: list[dict[str, Any]] = []
    for po, keycode in sorted(
        grouped.keys(),
        key=lambda item: (
            min(entry["page_number"] for entry in grouped[item]),
            _natural_sort_key(item[1]),
        ),
    ):
        group_entries = sorted(grouped[(po, keycode)], key=lambda item: (item["source_file"], item["page_number"]))
        pack_sizes = sorted(
            {str(item.get("pack_size") or "").strip() for item in group_entries if str(item.get("pack_size") or "").strip()},
            key=_natural_sort_key,
        )
        label_numbers = [int(item["label_no"]) for item in group_entries if isinstance(item.get("label_no"), int)]
        keycodes.append(
            {
                "po": po,
                "keycode": keycode,
                "page_count": len(group_entries),
                "first_page": min(int(item["page_number"]) for item in group_entries),
                "pack_sizes": pack_sizes,
                "label_no_min": min(label_numbers) if label_numbers else None,
                "label_no_max": max(label_numbers) if label_numbers else None,
                "source_files": sorted({str(item["source_file"]) for item in group_entries}, key=_natural_sort_key),
                "search_text": " ".join([po, keycode, *pack_sizes]),
            }
        )

    po_numbers = sorted({str(item["po"]) for item in entries}, key=_natural_sort_key)
    return {
        "source_files": source_files,
        "skipped_files": skipped_files,
        "entries": entries,
        "keycodes": keycodes,
        "po_numbers": po_numbers,
        "matched_pages": len(entries),
        "unmatched_pages": unmatched_pages,
        "total_pages": total_pages,
    }


def resolve_label_selection(index_data: dict[str, Any], keycode_query: str) -> dict[str, Any]:
    normalized_query = _normalize_query(keycode_query)
    if not normalized_query:
        raise ValueError("请先输入或点选要拆分的产品款号。")

    keycodes = list(index_data.get("keycodes", []))
    exact_matches = [item for item in keycodes if _normalize_query(str(item.get("keycode") or "")) == normalized_query]
    if exact_matches:
        return exact_matches[0]

    prefix_matches = [item for item in keycodes if _normalize_query(str(item.get("keycode") or "")).startswith(normalized_query)]
    if len(prefix_matches) == 1:
        return prefix_matches[0]
    if len(prefix_matches) > 1:
        raise ValueError("匹配到多个相近款号，请从建议列表里点一下你要的那一个。")

    contains_matches = [item for item in keycodes if normalized_query in _normalize_query(str(item.get("keycode") or ""))]
    if len(contains_matches) == 1:
        return contains_matches[0]
    if len(contains_matches) > 1:
        raise ValueError("匹配到多个包含当前输入的款号，请从建议列表里点选后再导出。")

    raise ValueError("没有找到对应的款号，请检查输入是否正确。")


def build_label_split_pdf_bytes(
    pdf_dir: Path,
    index_data: dict[str, Any],
    selection: dict[str, Any],
) -> bytes:
    selected_po = str(selection.get("po") or "")
    selected_keycode = str(selection.get("keycode") or "")
    matching_entries = [
        entry
        for entry in index_data.get("entries", [])
        if str(entry.get("po") or "") == selected_po and str(entry.get("keycode") or "") == selected_keycode
    ]
    if not matching_entries:
        raise ValueError("没有找到这个款号对应的标贴页。")

    matching_entries.sort(key=lambda item: (str(item.get("source_file") or ""), int(item.get("page_number") or 0)))
    entries_by_source: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for entry in matching_entries:
        entries_by_source[str(entry["source_file"])].append(entry)

    writer = PdfWriter()
    for source_name, source_entries in sorted(entries_by_source.items(), key=lambda item: _natural_sort_key(item[0])):
        source_path = pdf_dir / source_name
        reader = PdfReader(str(source_path))
        for entry in source_entries:
            page_number = int(entry["page_number"])
            writer.add_page(reader.pages[page_number - 1])

    pdf_buffer = io.BytesIO()
    writer.write(pdf_buffer)
    pdf_buffer.seek(0)
    return pdf_buffer.getvalue()
