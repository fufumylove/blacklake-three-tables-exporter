from __future__ import annotations

"""Build an import-ready schema-v2 trend report from a reviewed v1 report.

The builder is intentionally offline and fail closed.  It never mutates the
product library database or a report runtime.  Candidate source identifiers
are resolved from candidate_sources.metadata_json at build time, while formal
products must still be active and in sampling/shipped lifecycle state.
"""

import argparse
import hashlib
import json
import os
import shutil
import sqlite3
import stat
import sys
import tempfile
from pathlib import Path
from typing import Mapping, Sequence

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from portal_tools.product_matcher.selection_report_store import (
    SELECTION_REPORT_MIXED_SCHEMA_VERSION,
    SelectionReportError,
    canonical_selection_report_bytes,
    normalize_selection_report,
)


ALLOWED_PRODUCT_LIFECYCLES = {"sampling", "shipped"}


class MixedReportBuildError(ValueError):
    pass


def _read_regular(path: Path, *, label: str) -> bytes:
    try:
        metadata = path.lstat()
    except FileNotFoundError as exc:
        raise MixedReportBuildError(f"{label}不存在：{path}") from exc
    if not stat.S_ISREG(metadata.st_mode) or stat.S_ISLNK(metadata.st_mode):
        raise MixedReportBuildError(f"{label}必须是普通文件：{path}")
    with path.open("rb") as handle:
        return handle.read()


def _load_json(path: Path, *, label: str) -> dict[str, object]:
    try:
        value = json.loads(_read_regular(path, label=label).decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise MixedReportBuildError(f"{label}不是有效 UTF-8 JSON。") from exc
    if not isinstance(value, dict):
        raise MixedReportBuildError(f"{label}必须是 JSON 对象。")
    return value


def _recipe_rows(recipe: Mapping[str, object], key: str) -> list[dict[str, object]]:
    rows = recipe.get(key)
    if not isinstance(rows, Sequence) or isinstance(rows, (str, bytes, bytearray)):
        raise MixedReportBuildError(f"recipe.{key} 必须是数组。")
    if not all(isinstance(row, Mapping) for row in rows):
        raise MixedReportBuildError(f"recipe.{key} 每项必须是对象。")
    return [dict(row) for row in rows]


def _candidate_source_map(connection: sqlite3.Connection) -> dict[str, set[str]]:
    result: dict[str, set[str]] = {}
    rows = connection.execute(
        "SELECT candidate_id, metadata_json FROM candidate_sources ORDER BY id"
    )
    for candidate_id, metadata_json in rows:
        try:
            metadata = json.loads(str(metadata_json or "{}"))
        except json.JSONDecodeError:
            continue
        if not isinstance(metadata, Mapping):
            continue
        source_item_id = str(metadata.get("source_item_id") or "").strip()
        if source_item_id:
            result.setdefault(source_item_id, set()).add(str(candidate_id))
    return result


def _candidate_status(connection: sqlite3.Connection, candidate_id: str) -> str | None:
    row = connection.execute(
        "SELECT status FROM candidate_items WHERE id = ?", (candidate_id,)
    ).fetchone()
    return str(row[0]) if row is not None else None


def _item_payload(row: Mapping[str, object], *, entity_kind: str, entity_id: str) -> dict[str, object]:
    excluded = {"source_item_id", "product_id", "comparison_ids"}
    payload = {key: value for key, value in row.items() if key not in excluded}
    payload.update({"entity_kind": entity_kind, "entity_id": entity_id})
    reasons = payload.get("reasons")
    differences = payload.get("differences")
    if not isinstance(reasons, list) or len(reasons) != 2:
        raise MixedReportBuildError(
            f"{payload.get('position', entity_id)} 必须恰好包含 2 条理由。"
        )
    if not isinstance(differences, list) or not differences:
        raise MixedReportBuildError(
            f"{payload.get('position', entity_id)} 必须包含至少 1 条差异/待确认项。"
        )
    return payload


def _resolve_tencent_items(
    connection: sqlite3.Connection,
    recipe_rows: Sequence[Mapping[str, object]],
) -> tuple[list[dict[str, object]], dict[str, str]]:
    source_map = _candidate_source_map(connection)
    items: list[dict[str, object]] = []
    resolved: dict[str, str] = {}
    for row in recipe_rows:
        source_item_id = str(row.get("source_item_id") or "").strip()
        if not source_item_id:
            raise MixedReportBuildError("腾讯候选 recipe 缺少 source_item_id。")
        matches = sorted(source_map.get(source_item_id) or [])
        if len(matches) != 1:
            raise MixedReportBuildError(
                f"腾讯候选 source_item_id 必须精确匹配 1 个 UUID："
                f"{source_item_id}（当前 {len(matches)} 个）。"
            )
        candidate_id = matches[0]
        status = _candidate_status(connection, candidate_id)
        if status != "active":
            raise MixedReportBuildError(
                f"腾讯候选 {source_item_id} 当前不是 active：{status or 'missing'}。"
            )
        resolved[source_item_id] = candidate_id
        items.append(_item_payload(row, entity_kind="candidate_item", entity_id=candidate_id))
    return items, resolved


def _resolve_product_items(
    connection: sqlite3.Connection,
    recipe_rows: Sequence[Mapping[str, object]],
) -> tuple[list[dict[str, object]], list[dict[str, object]]]:
    items: list[dict[str, object]] = []
    eligibility: list[dict[str, object]] = []
    for row in recipe_rows:
        try:
            product_id = int(row.get("product_id"))
        except (TypeError, ValueError) as exc:
            raise MixedReportBuildError("正式产品 recipe.product_id 无效。") from exc
        product = connection.execute(
            "SELECT is_active, lifecycle_status FROM products WHERE id = ?",
            (product_id,),
        ).fetchone()
        if product is None:
            raise MixedReportBuildError(f"正式产品 {product_id} 不存在。")
        is_active = bool(product[0])
        lifecycle = str(product[1] or "")
        if not is_active or lifecycle not in ALLOWED_PRODUCT_LIFECYCLES:
            raise MixedReportBuildError(
                f"正式产品 {product_id} 必须是 active sampling/shipped；"
                f"当前 active={is_active}, lifecycle={lifecycle or 'missing'}。"
            )
        items.append(_item_payload(row, entity_kind="product", entity_id=str(product_id)))
        eligibility.append(
            {"product_id": product_id, "is_active": True, "lifecycle_status": lifecycle}
        )
    return items, eligibility


def _base_candidate_items(
    connection: sqlite3.Connection,
    old_report: Mapping[str, object],
) -> list[dict[str, object]]:
    result: list[dict[str, object]] = []
    for raw in old_report.get("items") or []:
        row = dict(raw)
        candidate_id = str(row.pop("candidate_id"))
        status = _candidate_status(connection, candidate_id)
        if status != "active":
            raise MixedReportBuildError(
                f"原报告候选 {candidate_id} 当前不是 active：{status or 'missing'}。"
            )
        result.append(
            {"entity_kind": "candidate_item", "entity_id": candidate_id, **row}
        )
    return result


def _comparison_groups(
    old_report: Mapping[str, object], recipe: Mapping[str, object]
) -> list[dict[str, object]]:
    raw_positions = recipe.get("comparison_item_positions")
    if not isinstance(raw_positions, Mapping):
        raise MixedReportBuildError("recipe.comparison_item_positions 必须是对象。")
    groups: list[dict[str, object]] = []
    old_groups = list(old_report.get("comparison_groups") or [])
    if len(old_groups) != 6 or set(raw_positions) != {
        str(group.get("comparison_id") or "") for group in old_groups
    }:
        raise MixedReportBuildError("recipe 必须为原报告 6 个 comparison group 逐组提供位置。")
    for raw_group in old_groups:
        group = dict(raw_group)
        comparison_id = str(group["comparison_id"])
        positions = raw_positions[comparison_id]
        if not isinstance(positions, list) or not 1 <= len(positions) <= 8:
            raise MixedReportBuildError(
                f"{comparison_id}.item_positions 必须包含 1 到 8 项。"
            )
        group.pop("candidate_ids", None)
        group["item_positions"] = positions
        groups.append(group)
    return groups


def build_report(
    *,
    old_report_path: Path,
    recipe_path: Path,
    product_db_path: Path,
) -> tuple[dict[str, object], dict[str, object]]:
    old_payload = _read_regular(old_report_path, label="原报告")
    old_raw = _load_json(old_report_path, label="原报告")
    try:
        old_report = normalize_selection_report(old_raw)
    except SelectionReportError as exc:
        raise MixedReportBuildError(f"原报告校验失败：{exc}") from exc
    if int(old_report.get("schema_version") or 0) != 1:
        raise MixedReportBuildError("原报告必须是 schema v1。")

    recipe = _load_json(recipe_path, label="构建 recipe")
    expected_digest = str(recipe.get("expected_source_report_sha256") or "")
    actual_digest = hashlib.sha256(old_payload).hexdigest()
    if expected_digest != actual_digest:
        raise MixedReportBuildError(
            f"原报告 SHA-256 不符合 recipe：{actual_digest}。"
        )
    if str(old_report.get("report_id")) != str(recipe.get("source_report_id")):
        raise MixedReportBuildError("原报告 report_id 不符合 recipe。")

    db_metadata = product_db_path.lstat()
    if not stat.S_ISREG(db_metadata.st_mode) or stat.S_ISLNK(db_metadata.st_mode):
        raise MixedReportBuildError("产品资料库快照必须是普通 SQLite 文件。")
    connection = sqlite3.connect(f"file:{product_db_path}?mode=ro", uri=True)
    try:
        old_items = _base_candidate_items(connection, old_report)
        tencent_rows = _recipe_rows(recipe, "tencent_items")
        product_rows = _recipe_rows(recipe, "product_items")
        if len(old_items) != 18 or len(tencent_rows) != 10 or len(product_rows) != 16:
            raise MixedReportBuildError("构建必须严格包含原18候选、腾讯10候选、正式16产品。")
        tencent_items, source_resolution = _resolve_tencent_items(
            connection, tencent_rows
        )
        product_items, product_eligibility = _resolve_product_items(
            connection, product_rows
        )
    finally:
        connection.close()

    report = {
        "schema_version": SELECTION_REPORT_MIXED_SCHEMA_VERSION,
        "report_id": recipe.get("report_id"),
        "title": recipe.get("title") or old_report.get("title"),
        "subtitle": recipe.get("subtitle") or old_report.get("subtitle"),
        "summary": recipe.get("summary"),
        "created_at": recipe.get("created_at"),
        "selection_method": old_report.get("selection_method"),
        "source_document": old_report.get("source_document"),
        "confirmed_signals": old_report.get("confirmed_signals"),
        "trend_filters": recipe.get("trend_filters") or old_report.get("trend_filters"),
        "items": old_items + tencent_items + product_items,
        "comparison_groups": _comparison_groups(old_report, recipe),
    }
    try:
        normalized = normalize_selection_report(report)
    except SelectionReportError as exc:
        raise MixedReportBuildError(f"混排报告校验失败：{exc}") from exc
    if len(normalized["items"]) != 44:
        raise MixedReportBuildError("混排报告必须恰好包含 44 项。")
    positions = {str(item["position"]) for item in normalized["items"]}
    referenced_positions = {
        str(position)
        for group in normalized["comparison_groups"]
        for position in group["item_positions"]
    }
    if not referenced_positions <= positions:
        raise MixedReportBuildError("comparison group 含未知 position。")
    manifest = {
        "schema_version": 1,
        "report_id": normalized["report_id"],
        "source_report_id": old_report["report_id"],
        "source_report_sha256": actual_digest,
        "item_counts": {"candidate_item": 28, "product": 16, "total": 44},
        "comparison_group_count": len(normalized["comparison_groups"]),
        "candidate_source_resolution": source_resolution,
        "product_eligibility": product_eligibility,
    }
    return normalized, manifest


def _atomic_write(path: Path, payload: bytes, *, mode: int = 0o600) -> None:
    descriptor, temporary_name = tempfile.mkstemp(prefix=f".{path.name}-", dir=path.parent)
    temporary = Path(temporary_name)
    try:
        os.fchmod(descriptor, mode)
        with os.fdopen(descriptor, "wb", closefd=True) as handle:
            handle.write(payload)
            handle.flush()
            os.fsync(handle.fileno())
        descriptor = -1
        os.replace(temporary, path)
        os.chmod(path, mode)
    finally:
        if descriptor >= 0:
            os.close(descriptor)
        temporary.unlink(missing_ok=True)


def write_package(
    *,
    report: Mapping[str, object],
    manifest: Mapping[str, object],
    source_reference_root: Path,
    output_dir: Path,
) -> dict[str, object]:
    if output_dir.exists():
        raise MixedReportBuildError(f"输出目录已存在：{output_dir}")
    source_reference_root = source_reference_root.resolve(strict=True)
    output_dir.mkdir(parents=True, mode=0o700)
    os.chmod(output_dir, 0o700)
    reference_output = output_dir / "references"
    reference_output.mkdir(mode=0o700)
    os.chmod(reference_output, 0o700)

    try:
        copied: list[dict[str, object]] = []
        for raw_group in report.get("comparison_groups") or []:
            group = dict(raw_group)
            reference = dict(group["reference"])
            filename = str(reference["filename"])
            candidates = [
                source_reference_root / filename,
                source_reference_root / f"{group['comparison_id']}.png",
            ]
            source = next((path for path in candidates if path.is_file()), None)
            if source is None:
                raise MixedReportBuildError(f"缺少趋势对照 PNG：{filename}")
            payload = _read_regular(source, label=f"趋势对照 PNG {filename}")
            if hashlib.sha256(payload).hexdigest() != str(reference["sha256"]):
                raise MixedReportBuildError(f"趋势对照 PNG 哈希不符：{filename}")
            if len(payload) != int(reference["size_bytes"]):
                raise MixedReportBuildError(f"趋势对照 PNG 大小不符：{filename}")
            _atomic_write(reference_output / filename, payload)
            copied.append(
                {
                    "comparison_id": group["comparison_id"],
                    "filename": filename,
                    "sha256": reference["sha256"],
                }
            )
        report_payload = canonical_selection_report_bytes(report)
        report_sha256 = hashlib.sha256(report_payload).hexdigest()
        final_manifest = {
            **manifest,
            "report_sha256": report_sha256,
            "references": copied,
        }
        manifest_payload = json.dumps(
            final_manifest,
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
            allow_nan=False,
        ).encode("utf-8")
        _atomic_write(output_dir / f"{report['report_id']}.json", report_payload)
        _atomic_write(output_dir / "manifest.json", manifest_payload)
    except Exception:
        shutil.rmtree(output_dir)
        raise
    return final_manifest


def main() -> int:
    parser = argparse.ArgumentParser(
        description="从已审核 v1 报告构建离线 schema-v2 混排报告包。"
    )
    parser.add_argument("--old-report", required=True, type=Path)
    parser.add_argument("--recipe", required=True, type=Path)
    parser.add_argument("--product-db", required=True, type=Path)
    parser.add_argument("--reference-root", required=True, type=Path)
    parser.add_argument("--output-dir", required=True, type=Path)
    args = parser.parse_args()
    try:
        report, manifest = build_report(
            old_report_path=args.old_report,
            recipe_path=args.recipe,
            product_db_path=args.product_db,
        )
        result = write_package(
            report=report,
            manifest=manifest,
            source_reference_root=args.reference_root,
            output_dir=args.output_dir,
        )
    except (OSError, sqlite3.Error, MixedReportBuildError) as exc:
        parser.error(str(exc))
    print(json.dumps(result, ensure_ascii=False, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
