from __future__ import annotations

from dataclasses import dataclass
import json
import re
import secrets
import shutil
import time
from pathlib import Path

from flask import url_for
from openpyxl import load_workbook


BLANK_ROW_STOP = 50


@dataclass(frozen=True)
class LabelSplitterRuntimeDeps:
    data_dir: Path
    product_map_path: Path
    state_dir: Path


@dataclass(frozen=True)
class LabelSplitterViewModelDeps:
    runtime: LabelSplitterRuntimeDeps


def normalize_product_code(value: object) -> str:
    return re.sub(r"[^0-9A-Z]+", "", str(value or "").upper())


def extract_product_code_aliases(value: object) -> set[str]:
    raw = str(value or "").strip().upper()
    if not raw:
        return set()

    aliases: set[str] = set()

    def add_alias(text: str) -> None:
        normalized = normalize_product_code(text)
        if normalized:
            aliases.add(normalized)

    add_alias(raw)

    for part in re.findall(r"[（(]([^）)]+)[）)]", raw):
        add_alias(part)

    outside = re.sub(r"[（(][^）)]*[）)]", " ", raw)
    add_alias(outside)

    for token in re.findall(r"[A-Z0-9*]+(?:-[A-Z0-9]+)?", raw):
        add_alias(token)
        if "-" in token:
            add_alias(token.split("-", 1)[0])

    return aliases


def ensure_label_split_product_map_dir(deps: LabelSplitterRuntimeDeps) -> Path:
    deps.data_dir.mkdir(parents=True, exist_ok=True)
    return deps.data_dir


def read_label_product_map_rows(path: Path) -> list[dict[str, str]]:
    workbook = load_workbook(path, data_only=True, read_only=True)
    worksheet = workbook.active
    header_row = next(worksheet.iter_rows(min_row=1, max_row=1, values_only=True), ())
    headers: dict[str, int] = {}
    for column_index, cell in enumerate(header_row, start=1):
        label = str(cell or "").strip()
        if label:
            headers[label] = column_index

    if "产品编号" not in headers or "中文品名" not in headers:
        raise ValueError("产品资料缺少必要列：产品编号、中文品名。")

    barcode_index = headers.get("产品条码")
    customer_code_index = headers.get("客户产品编号")

    rows: list[dict[str, str]] = []
    seen_keys: set[tuple[str, str, str]] = set()
    blank_streak = 0
    for row in worksheet.iter_rows(min_row=2, values_only=True):
        if not row or not any(str(cell or "").strip() for cell in row):
            blank_streak += 1
            if blank_streak >= BLANK_ROW_STOP:
                break
            continue

        blank_streak = 0
        product_code = str(row[headers["产品编号"] - 1] or "").strip()
        product_name = str(row[headers["中文品名"] - 1] or "").strip()
        barcode = str(row[barcode_index - 1] or "").strip() if barcode_index else ""
        customer_code = str(row[customer_code_index - 1] or "").strip() if customer_code_index else ""
        normalized_code = normalize_product_code(product_code)
        normalized_barcode = normalize_product_code(barcode)
        normalized_customer_code = normalize_product_code(customer_code)
        dedupe_key = (normalized_code, normalized_barcode, normalized_customer_code)
        if not normalized_code or not product_name or dedupe_key in seen_keys:
            continue
        seen_keys.add(dedupe_key)
        rows.append(
            {
                "产品编号": product_code,
                "中文品名": product_name,
                "产品条码": barcode,
                "客户产品编号": customer_code,
            }
        )

    return rows


def load_label_product_lookup(deps: LabelSplitterRuntimeDeps) -> list[dict[str, object]]:
    if not deps.product_map_path.exists():
        return []
    rows = read_label_product_map_rows(deps.product_map_path)
    entries: list[dict[str, object]] = []
    for row in rows:
        aliases: set[str] = set()
        aliases.update(extract_product_code_aliases(row.get("产品编号", "")))
        aliases.update(extract_product_code_aliases(row.get("产品条码", "")))
        aliases.update(extract_product_code_aliases(row.get("客户产品编号", "")))
        entries.append(
            {
                "产品编号": row["产品编号"],
                "中文品名": row["中文品名"],
                "产品条码": row.get("产品条码", ""),
                "客户产品编号": row.get("客户产品编号", ""),
                "aliases": sorted(aliases),
            }
        )
    return entries


def resolve_label_product_name(keycode: object, product_entries: list[dict[str, object]]) -> str:
    normalized_keycode = normalize_product_code(keycode)
    if not normalized_keycode:
        return ""

    best_score = -1
    best_names: list[str] = []
    for entry in product_entries:
        aliases = [str(alias) for alias in entry.get("aliases", []) if str(alias)]
        score = -1
        for alias in aliases:
            if alias == normalized_keycode:
                score = max(score, 1000 + len(alias))
            elif normalized_keycode in alias or alias in normalized_keycode:
                score = max(score, 500 + min(len(alias), len(normalized_keycode)))
        if score < 0:
            continue
        product_name = str(entry.get("中文品名") or "").strip()
        if not product_name:
            continue
        if score > best_score:
            best_score = score
            best_names = [product_name]
        elif score == best_score and product_name not in best_names:
            best_names.append(product_name)

    if not best_names:
        return ""
    return best_names[0]


def label_product_map_status(deps: LabelSplitterRuntimeDeps) -> dict[str, object]:
    if not deps.product_map_path.exists():
        return {"ready": False, "count": 0, "filename": "", "updated_at": ""}

    rows = read_label_product_map_rows(deps.product_map_path)
    updated_at = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(deps.product_map_path.stat().st_mtime))
    return {
        "ready": True,
        "count": len(rows),
        "filename": deps.product_map_path.name,
        "updated_at": updated_at,
    }


def build_label_splitter_view_model(deps: LabelSplitterViewModelDeps) -> dict[str, object]:
    return {
        "index_route": url_for("label_split_index"),
        "product_map_route": url_for("save_label_product_map"),
        "product_map_download_route": url_for("download_label_product_map"),
        "product_map": label_product_map_status(deps.runtime),
    }


def label_split_state_dir(deps: LabelSplitterRuntimeDeps) -> Path:
    deps.state_dir.mkdir(parents=True, exist_ok=True)
    return deps.state_dir


def cleanup_label_split_jobs(deps: LabelSplitterRuntimeDeps, max_age_seconds: int = 24 * 60 * 60) -> None:
    state_dir = label_split_state_dir(deps)
    now = time.time()
    for child in state_dir.iterdir():
        if not child.is_dir():
            continue
        try:
            age_seconds = now - child.stat().st_mtime
        except OSError:
            continue
        if age_seconds <= max_age_seconds:
            continue
        shutil.rmtree(child, ignore_errors=True)


def label_split_index_path(job_dir: Path) -> Path:
    return job_dir / "index.json"


def create_label_split_job(deps: LabelSplitterRuntimeDeps) -> tuple[str, Path, Path]:
    cleanup_label_split_jobs(deps)
    state_dir = label_split_state_dir(deps)
    while True:
        job_id = secrets.token_hex(12)
        job_dir = state_dir / job_id
        if not job_dir.exists():
            break
    upload_dir = job_dir / "uploads"
    upload_dir.mkdir(parents=True, exist_ok=True)
    return job_id, job_dir, upload_dir


def label_split_job_path(deps: LabelSplitterRuntimeDeps, job_id: str) -> Path | None:
    normalized_job_id = (job_id or "").strip().lower()
    if not re.fullmatch(r"[0-9a-f]{24}", normalized_job_id):
        return None

    job_dir = label_split_state_dir(deps) / normalized_job_id
    if not job_dir.exists():
        return None
    return job_dir


def load_label_split_index(job_dir: Path) -> dict[str, object]:
    index_path = label_split_index_path(job_dir)
    if not index_path.exists():
        raise ValueError("这次上传的标贴索引已经失效，请重新上传 PDF。")

    try:
        payload = json.loads(index_path.read_text(encoding="utf-8"))
    except Exception as exc:
        raise ValueError(f"标贴索引读取失败：{exc}") from exc

    if not isinstance(payload, dict):
        raise ValueError("标贴索引格式异常，请重新上传 PDF。")
    return payload
