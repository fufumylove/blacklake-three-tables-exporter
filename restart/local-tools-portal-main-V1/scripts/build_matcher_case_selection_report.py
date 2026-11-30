from __future__ import annotations

"""Build a private schema-v3 selection report from one completed matcher case.

The builder is deliberately staging-only.  It opens both SQLite inputs in
read-only mode, requires an explicit human review recipe, and writes only the
explicit ``--output`` path.  It does not import a report into portal runtime.
"""

import argparse
import hashlib
import json
import math
import os
import re
import sqlite3
import stat
import sys
import tempfile
import uuid
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Iterator, Mapping, Sequence


ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from portal_tools.product_matcher.selection_report_store import (
    SELECTION_REPORT_MATCHER_SCHEMA_VERSION,
    SelectionReportError,
    canonical_selection_report_bytes,
    normalize_selection_report,
)


_SHA256_RE = re.compile(r"^[0-9a-f]{64}$")
_CASE_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:-]{0,127}$")
_MAX_REVIEW_BYTES = 2 * 1024 * 1024
_MAX_MATCHES = 200
_FREEZE_PROOF_MAX_AGE_SECONDS = 15 * 60
_ENTITY_KINDS = {"product", "candidate_item"}
_REVIEW_KEYS = {
    "case_id",
    "report_id",
    "title",
    "subtitle",
    "summary",
    "created_at",
    "reviewer",
    "reviewed_at",
    "selection_policy",
    "trend_filters",
    "items",
    "comparison_groups",
}
_REVIEW_ITEM_KEYS = {
    "rank",
    "entity_kind",
    "entity_id",
    "position",
    "priority",
    "display_label",
    "category_hint",
    "evidence_pages",
    "trend_keys",
    "tags",
}


class MatcherCaseReportBuildError(ValueError):
    pass


def _compact_json(value: object) -> str:
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"))


def _read_regular_json(path: Path, *, label: str) -> dict[str, object]:
    source = Path(path)
    try:
        before = source.lstat()
    except FileNotFoundError as exc:
        raise MatcherCaseReportBuildError(f"{label}不存在。") from exc
    if (
        not stat.S_ISREG(before.st_mode)
        or stat.S_ISLNK(before.st_mode)
        or int(before.st_nlink) != 1
        or int(before.st_size) > _MAX_REVIEW_BYTES
    ):
        raise MatcherCaseReportBuildError(f"{label}必须是不超过 2MB 的普通文件。")
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
    try:
        descriptor = os.open(source, flags)
    except OSError as exc:
        raise MatcherCaseReportBuildError(f"{label}无法安全读取。") from exc
    try:
        opened = os.fstat(descriptor)
        if (
            (before.st_dev, before.st_ino, before.st_size)
            != (opened.st_dev, opened.st_ino, opened.st_size)
            or not stat.S_ISREG(opened.st_mode)
            or int(opened.st_nlink) != 1
        ):
            raise MatcherCaseReportBuildError(f"{label}在读取时发生变化。")
        chunks: list[bytes] = []
        remaining = _MAX_REVIEW_BYTES + 1
        while remaining > 0:
            chunk = os.read(descriptor, min(65536, remaining))
            if not chunk:
                break
            chunks.append(chunk)
            remaining -= len(chunk)
        after = os.fstat(descriptor)
        if (
            (opened.st_dev, opened.st_ino, opened.st_size, opened.st_mtime_ns)
            != (after.st_dev, after.st_ino, after.st_size, after.st_mtime_ns)
            or int(after.st_nlink) != 1
        ):
            raise MatcherCaseReportBuildError(f"{label}在读取时发生变化。")
    finally:
        os.close(descriptor)
    payload = b"".join(chunks)
    if len(payload) > _MAX_REVIEW_BYTES:
        raise MatcherCaseReportBuildError(f"{label}超过 2MB。")
    try:
        decoded = json.loads(payload.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise MatcherCaseReportBuildError(f"{label} JSON 无效。") from exc
    if not isinstance(decoded, Mapping):
        raise MatcherCaseReportBuildError(f"{label}必须是 JSON 对象。")
    return dict(decoded)


def _validated_database_path(path: Path, *, label: str) -> Path:
    database = Path(path)
    try:
        metadata = database.lstat()
    except FileNotFoundError as exc:
        raise MatcherCaseReportBuildError(f"{label}不存在。") from exc
    if (
        not stat.S_ISREG(metadata.st_mode)
        or stat.S_ISLNK(metadata.st_mode)
        or int(metadata.st_nlink) != 1
    ):
        raise MatcherCaseReportBuildError(f"{label}必须是普通 SQLite 文件。")
    return database.resolve(strict=True)


def _stable_file_identity(path: Path, *, label: str) -> dict[str, object]:
    try:
        before = path.lstat()
    except FileNotFoundError as exc:
        raise MatcherCaseReportBuildError(f"{label}不存在或在采样时漂移。") from exc
    if (
        not stat.S_ISREG(before.st_mode)
        or stat.S_ISLNK(before.st_mode)
        or int(before.st_nlink) != 1
    ):
        raise MatcherCaseReportBuildError(f"{label}必须是单链接普通文件。")
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
    try:
        descriptor = os.open(path, flags)
    except OSError as exc:
        raise MatcherCaseReportBuildError(f"{label}无法安全采样。") from exc
    digest = hashlib.sha256()
    total = 0
    try:
        opened = os.fstat(descriptor)
        if (
            (before.st_dev, before.st_ino, before.st_size, before.st_mtime_ns)
            != (opened.st_dev, opened.st_ino, opened.st_size, opened.st_mtime_ns)
            or not stat.S_ISREG(opened.st_mode)
            or int(opened.st_nlink) != 1
        ):
            raise MatcherCaseReportBuildError(f"{label}在采样时发生变化。")
        while True:
            chunk = os.read(descriptor, 1024 * 1024)
            if not chunk:
                break
            digest.update(chunk)
            total += len(chunk)
        after = os.fstat(descriptor)
        if (
            (opened.st_dev, opened.st_ino, opened.st_size, opened.st_mtime_ns)
            != (after.st_dev, after.st_ino, after.st_size, after.st_mtime_ns)
            or int(after.st_nlink) != 1
            or total != int(after.st_size)
        ):
            raise MatcherCaseReportBuildError(f"{label}在采样时发生变化。")
    finally:
        os.close(descriptor)
    return {
        "device": int(opened.st_dev),
        "inode": int(opened.st_ino),
        "size_bytes": int(opened.st_size),
        "mtime_ns": int(opened.st_mtime_ns),
        "sha256": digest.hexdigest(),
    }


def database_storage_identity(path: Path, *, label: str) -> dict[str, object]:
    database = _validated_database_path(path, label=label)
    wal_path = Path(f"{database}-wal")
    wal_identity = None
    if os.path.lexists(wal_path):
        wal_identity = _stable_file_identity(wal_path, label=f"{label} WAL")
    return {
        "path": str(database),
        "main": _stable_file_identity(database, label=label),
        "wal": wal_identity,
    }


def capture_database_freeze_proof(
    *,
    matcher_db_path: Path,
    product_db_path: Path,
    issued_by: str,
    maintenance_mode: bool,
    matcher_worker_stopped: bool,
) -> dict[str, object]:
    """Capture a stable two-DB identity after external writers are frozen."""

    normalized_issuer = " ".join(str(issued_by or "").strip().split())
    if not normalized_issuer or len(normalized_issuer) > 160:
        raise MatcherCaseReportBuildError("freeze proof issued_by 无效。")
    if maintenance_mode is not True or matcher_worker_stopped is not True:
        raise MatcherCaseReportBuildError(
            "freeze proof 仅可在 maintenance mode 且 Matcher worker 已停止时签发。"
        )
    first = {
        "matcher_db": database_storage_identity(
            matcher_db_path, label="Matcher 数据库"
        ),
        "product_db": database_storage_identity(
            product_db_path, label="产品资料库"
        ),
    }
    second = {
        "matcher_db": database_storage_identity(
            matcher_db_path, label="Matcher 数据库"
        ),
        "product_db": database_storage_identity(
            product_db_path, label="产品资料库"
        ),
    }
    if first != second:
        raise MatcherCaseReportBuildError("freeze proof 双次采样期间数据库发生漂移。")
    return {
        "schema_version": 1,
        "freeze_id": str(uuid.uuid4()),
        "issued_by": normalized_issuer,
        "captured_at": datetime.now(timezone.utc).isoformat().replace("+00:00", "Z"),
        "maintenance_mode": True,
        "matcher_worker_stopped": True,
        **first,
    }


def _normalize_database_freeze_proof(value: object) -> dict[str, object]:
    if not isinstance(value, Mapping):
        raise MatcherCaseReportBuildError("freeze proof 必须是 JSON 对象。")
    required = {
        "schema_version",
        "freeze_id",
        "issued_by",
        "captured_at",
        "maintenance_mode",
        "matcher_worker_stopped",
        "matcher_db",
        "product_db",
    }
    if set(value) != required or value.get("schema_version") != 1:
        raise MatcherCaseReportBuildError("freeze proof schema 或字段无效。")
    try:
        freeze_id = str(uuid.UUID(str(value.get("freeze_id") or "")))
    except (AttributeError, TypeError, ValueError) as exc:
        raise MatcherCaseReportBuildError("freeze proof freeze_id 无效。") from exc
    issued_by = " ".join(str(value.get("issued_by") or "").strip().split())
    if not issued_by or len(issued_by) > 160:
        raise MatcherCaseReportBuildError("freeze proof issued_by 无效。")
    if value.get("maintenance_mode") is not True or value.get(
        "matcher_worker_stopped"
    ) is not True:
        raise MatcherCaseReportBuildError(
            "freeze proof 必须证明 maintenance mode 与 Matcher worker 已停止。"
        )
    captured_at = str(value.get("captured_at") or "")
    try:
        parsed = datetime.fromisoformat(captured_at.replace("Z", "+00:00"))
    except ValueError as exc:
        raise MatcherCaseReportBuildError("freeze proof captured_at 无效。") from exc
    if parsed.tzinfo is None:
        raise MatcherCaseReportBuildError("freeze proof captured_at 必须含时区。")
    age = (datetime.now(timezone.utc) - parsed.astimezone(timezone.utc)).total_seconds()
    if age < -30 or age > _FREEZE_PROOF_MAX_AGE_SECONDS:
        raise MatcherCaseReportBuildError("freeze proof 已过期或时间在未来。")
    normalized = dict(value)
    normalized["freeze_id"] = freeze_id
    normalized["issued_by"] = issued_by
    normalized["captured_at"] = captured_at
    for key in ("matcher_db", "product_db"):
        identity = normalized.get(key)
        if not isinstance(identity, Mapping):
            raise MatcherCaseReportBuildError(f"freeze proof {key} identity 无效。")
        normalized[key] = dict(identity)
    return normalized


def load_database_freeze_proof(path: Path) -> dict[str, object]:
    return _normalize_database_freeze_proof(
        _read_regular_json(path, label="freeze proof 文件")
    )


def _assert_database_freeze_proof_current(
    proof: Mapping[str, object],
    *,
    matcher_db_path: Path,
    product_db_path: Path,
) -> None:
    current_matcher = database_storage_identity(
        matcher_db_path, label="Matcher 数据库"
    )
    current_product = database_storage_identity(
        product_db_path, label="产品资料库"
    )
    if current_matcher != dict(proof["matcher_db"]):
        raise MatcherCaseReportBuildError(
            "Matcher 数据库与 freeze proof 不一致；外部冻结已失效。"
        )
    if current_product != dict(proof["product_db"]):
        raise MatcherCaseReportBuildError(
            "产品资料库与 freeze proof 不一致；外部冻结已失效。"
        )


@contextmanager
def _read_only_connection(path: Path, *, label: str) -> Iterator[sqlite3.Connection]:
    database = _validated_database_path(path, label=label)
    uri = f"{database.as_uri()}?mode=ro"
    try:
        connection = sqlite3.connect(uri, uri=True, timeout=30)
    except sqlite3.Error as exc:
        raise MatcherCaseReportBuildError(f"{label}无法以只读方式打开。") from exc
    connection.row_factory = sqlite3.Row
    try:
        connection.execute("PRAGMA query_only = ON")
        connection.execute("BEGIN")
        yield connection
    finally:
        connection.rollback()
        connection.close()


def _profile_index_version(
    rows: Iterator[sqlite3.Row], *, identity_field: str, prefix: str
) -> tuple[str, int]:
    """Mirror the owner-store fingerprint tuple exactly once per profile field."""

    digest = hashlib.sha256()
    count = 0
    for row in rows:
        count += 1
        identity: object = row[identity_field]
        if identity_field == "product_id":
            identity = int(identity)
        else:
            identity = str(identity)
        digest.update(
            _compact_json(
                [
                    identity,
                    str(row["source_hash"] or ""),
                    str(row["model_version"] or ""),
                    str(row["prompt_version"] or ""),
                    int(row["schema_version"] or 0),
                    float(row["updated_at"] or 0),
                ]
            ).encode("utf-8")
        )
    return f"{prefix}:{count}:{digest.hexdigest()}", count


def _entity_index_version(connection: sqlite3.Connection) -> str:
    product_rows = connection.execute(
        """
        SELECT sp.product_id, sp.source_hash, sp.model_version,
               sp.prompt_version, sp.schema_version, sp.updated_at
        FROM product_search_profiles sp
        JOIN products p ON p.id = sp.product_id
          AND p.is_active = 1
          AND p.lifecycle_status IN ('sampling', 'shipped')
        WHERE sp.index_status = 'ready'
        ORDER BY sp.product_id
        """
    )
    product_version, product_count = _profile_index_version(
        product_rows,
        identity_field="product_id",
        prefix="v1",
    )
    candidate_rows = connection.execute(
        """
        SELECT p.candidate_id, p.source_hash, p.model_version,
               p.prompt_version, p.schema_version, p.updated_at
        FROM candidate_search_profiles p
        JOIN candidate_items i ON i.id = p.candidate_id
        WHERE i.status = 'active' AND p.index_status = 'ready'
        ORDER BY p.candidate_id
        """
    )
    candidate_version, candidate_count = _profile_index_version(
        candidate_rows,
        identity_field="candidate_id",
        prefix="candidate-v1",
    )
    combined = hashlib.sha256(
        _compact_json([product_version, candidate_version]).encode("utf-8")
    ).hexdigest()
    return f"entity-v2:p{product_count}:c{candidate_count}:{combined}"


def read_entity_index_version(product_db_path: Path) -> str:
    """Return the exact mixed-entity fingerprint without ensuring/migrating the DB."""

    try:
        with _read_only_connection(product_db_path, label="产品资料库") as connection:
            return _entity_index_version(connection)
    except sqlite3.Error as exc:
        raise MatcherCaseReportBuildError(f"产品资料库 schema 不完整：{exc}。") from exc


def _json_object(value: object, *, label: str) -> dict[str, object]:
    try:
        decoded = json.loads(str(value or ""))
    except json.JSONDecodeError as exc:
        raise MatcherCaseReportBuildError(f"{label} JSON 无效。") from exc
    if not isinstance(decoded, Mapping):
        raise MatcherCaseReportBuildError(f"{label}必须是 JSON 对象。")
    return dict(decoded)


def _json_array(value: object, *, label: str) -> list[object]:
    try:
        decoded = json.loads(str(value or ""))
    except json.JSONDecodeError as exc:
        raise MatcherCaseReportBuildError(f"{label} JSON 无效。") from exc
    if not isinstance(decoded, list):
        raise MatcherCaseReportBuildError(f"{label}必须是 JSON 数组。")
    return decoded


def _entity_id(value: object, *, entity_kind: str, label: str) -> str:
    if entity_kind == "candidate_item":
        try:
            return str(uuid.UUID(str(value or "")))
        except (AttributeError, TypeError, ValueError) as exc:
            raise MatcherCaseReportBuildError(f"{label}必须是候选素材 UUID。") from exc
    try:
        product_id = int(value)
    except (TypeError, ValueError, OverflowError) as exc:
        raise MatcherCaseReportBuildError(f"{label}必须是正整数产品 ID。") from exc
    if isinstance(value, bool) or product_id < 1:
        raise MatcherCaseReportBuildError(f"{label}必须是正整数产品 ID。")
    return str(product_id)


def _score(value: object, *, label: str) -> float:
    if isinstance(value, bool):
        raise MatcherCaseReportBuildError(f"{label}无效。")
    try:
        numeric = float(value)
    except (TypeError, ValueError, OverflowError) as exc:
        raise MatcherCaseReportBuildError(f"{label}无效。") from exc
    if not math.isfinite(numeric) or numeric < 0 or numeric > 1:
        raise MatcherCaseReportBuildError(f"{label}必须在 0 到 1 之间。")
    return numeric


def _normalized_strings(
    values: Sequence[object], *, label: str, minimum: int, maximum: int
) -> list[str]:
    if len(values) < minimum or len(values) > maximum:
        raise MatcherCaseReportBuildError(
            f"{label}必须包含 {minimum} 到 {maximum} 项。"
        )
    result: list[str] = []
    for value in values:
        item = " ".join(str(value or "").strip().split())
        if not item:
            raise MatcherCaseReportBuildError(f"{label}不能包含空值。")
        result.append(item)
    return result


def _load_case_and_matches(
    connection: sqlite3.Connection, *, case_id: str
) -> tuple[dict[str, object], list[dict[str, object]]]:
    case_row = connection.execute(
        """
        SELECT id, original_name, sha256, status, page_count,
               confirmed_signals_json, vision_model, embedding_model,
               index_version
        FROM trend_cases WHERE id = ?
        """,
        (case_id,),
    ).fetchone()
    if case_row is None:
        raise MatcherCaseReportBuildError("指定 Matcher case 不存在。")
    case = dict(case_row)
    if str(case.get("status") or "") != "ready":
        raise MatcherCaseReportBuildError("Matcher case 必须处于 ready 状态。")
    if not _SHA256_RE.fullmatch(str(case.get("sha256") or "")):
        raise MatcherCaseReportBuildError("Matcher case 源文件 SHA-256 无效。")
    try:
        page_count = int(case.get("page_count") or 0)
    except (TypeError, ValueError, OverflowError) as exc:
        raise MatcherCaseReportBuildError("Matcher case page_count 无效。") from exc
    if page_count < 1 or page_count > 80:
        raise MatcherCaseReportBuildError("Matcher case page_count 必须在 1 到 80 之间。")
    case["page_count"] = page_count
    for key, label in (
        ("original_name", "Matcher case 源文件名"),
        ("vision_model", "Matcher case vision_model"),
        ("embedding_model", "Matcher case embedding_model"),
        ("index_version", "Matcher case index_version"),
    ):
        if not str(case.get(key) or "").strip():
            raise MatcherCaseReportBuildError(f"{label}不能为空。")
    case["confirmed_signals"] = _json_object(
        case.pop("confirmed_signals_json", "{}"),
        label="Matcher case confirmed_signals",
    )
    if not str(dict(case["confirmed_signals"]).get("summary") or "").strip():
        raise MatcherCaseReportBuildError("Matcher case confirmed_signals 尚未完成确认。")

    rows = connection.execute(
        """
        SELECT entity_kind, entity_id, rank, score, semantic_score,
               attribute_score, category_score, lexical_score,
               reasons_json, differences_json, entity_snapshot_json
        FROM trend_entity_matches
        WHERE case_id = ? ORDER BY rank
        """,
        (case_id,),
    ).fetchall()
    if not rows or len(rows) > _MAX_MATCHES:
        raise MatcherCaseReportBuildError(
            f"Matcher case 必须包含 1 到 {_MAX_MATCHES} 条实体匹配。"
        )
    matches: list[dict[str, object]] = []
    identities: set[tuple[str, str]] = set()
    ranks: set[int] = set()
    for raw_row in rows:
        row = dict(raw_row)
        entity_kind = str(row.get("entity_kind") or "").strip().lower()
        if entity_kind == "candidate":
            entity_kind = "candidate_item"
        if entity_kind not in _ENTITY_KINDS:
            raise MatcherCaseReportBuildError("Matcher match entity_kind 无效。")
        entity_id = _entity_id(
            row.get("entity_id"),
            entity_kind=entity_kind,
            label="Matcher match entity_id",
        )
        try:
            rank = int(row.get("rank"))
        except (TypeError, ValueError, OverflowError) as exc:
            raise MatcherCaseReportBuildError("Matcher match rank 无效。") from exc
        if isinstance(row.get("rank"), bool) or rank < 1 or rank > _MAX_MATCHES:
            raise MatcherCaseReportBuildError("Matcher match rank 无效。")
        identity = (entity_kind, entity_id)
        if identity in identities or rank in ranks:
            raise MatcherCaseReportBuildError("Matcher matches 存在重复实体或 rank。")
        identities.add(identity)
        ranks.add(rank)
        reasons_raw = _json_array(row.get("reasons_json"), label="Matcher match reasons")
        differences_raw = _json_array(
            row.get("differences_json"), label="Matcher match differences"
        )
        match = {
            "entity_kind": entity_kind,
            "entity_id": entity_id,
            "rank": rank,
            "score": _score(row.get("score"), label="Matcher match score"),
            "semantic_score": _score(
                row.get("semantic_score"), label="Matcher match semantic_score"
            ),
            "attribute_score": _score(
                row.get("attribute_score"), label="Matcher match attribute_score"
            ),
            "category_score": _score(
                row.get("category_score"), label="Matcher match category_score"
            ),
            "lexical_score": _score(
                row.get("lexical_score"), label="Matcher match lexical_score"
            ),
            "reasons": _normalized_strings(
                reasons_raw, label="Matcher match reasons", minimum=2, maximum=4
            ),
            "differences": _normalized_strings(
                differences_raw,
                label="Matcher match differences",
                minimum=0,
                maximum=5,
            ),
            "entity_snapshot": _json_object(
                row.get("entity_snapshot_json"), label="Matcher match entity_snapshot"
            ),
        }
        matches.append(match)
    expected_ranks = set(range(1, len(matches) + 1))
    if ranks != expected_ranks:
        raise MatcherCaseReportBuildError("Matcher matches rank 必须从 1 连续排列。")
    return case, matches


def _library_snapshot(
    connection: sqlite3.Connection,
) -> tuple[str, dict[str, int], dict[str, str], set[str]]:
    product_rows = connection.execute(
        """
        SELECT p.id, p.lifecycle_status,
               CASE WHEN sp.product_id IS NULL THEN 'missing'
                    ELSE sp.index_status END AS profile_status
        FROM products p
        LEFT JOIN product_search_profiles sp ON sp.product_id = p.id
        WHERE p.is_active = 1
          AND p.lifecycle_status IN ('sampling', 'shipped')
        ORDER BY p.id
        """
    ).fetchall()
    product_status_totals: dict[str, int] = {}
    for row in product_rows:
        status = str(row["profile_status"] or "missing")
        product_status_totals[status] = product_status_totals.get(status, 0) + 1
    incomplete_products = {
        status: count
        for status, count in product_status_totals.items()
        if status != "ready" and count
    }
    if incomplete_products:
        detail = ", ".join(
            f"{status}={count}" for status, count in sorted(incomplete_products.items())
        )
        raise MatcherCaseReportBuildError(
            f"正式产品 ready profile 未精确覆盖 eligible：{detail}。"
        )
    products = {
        str(int(row["id"])): str(row["lifecycle_status"] or "")
        for row in product_rows
    }
    candidate_rows = connection.execute(
        """
        SELECT i.id,
               CASE WHEN sp.candidate_id IS NULL THEN 'missing'
                    ELSE sp.index_status END AS profile_status
        FROM candidate_items i
        LEFT JOIN candidate_search_profiles sp ON sp.candidate_id = i.id
        WHERE i.status = 'active'
        ORDER BY i.id
        """
    ).fetchall()
    candidate_status_totals: dict[str, int] = {}
    for row in candidate_rows:
        status = str(row["profile_status"] or "missing")
        candidate_status_totals[status] = candidate_status_totals.get(status, 0) + 1
    incomplete_candidates = {
        status: count
        for status, count in candidate_status_totals.items()
        if status != "ready" and count
    }
    if incomplete_candidates:
        detail = ", ".join(
            f"{status}={count}" for status, count in sorted(incomplete_candidates.items())
        )
        raise MatcherCaseReportBuildError(
            f"候选素材 ready profile 未精确覆盖 eligible：{detail}。"
        )
    candidates = {str(uuid.UUID(str(row["id"]))) for row in candidate_rows}
    if product_status_totals.get("ready", 0) != len(products):
        raise MatcherCaseReportBuildError("正式产品 ready profile 计数与 eligible 不一致。")
    if candidate_status_totals.get("ready", 0) != len(candidates):
        raise MatcherCaseReportBuildError("候选素材 ready profile 计数与 eligible 不一致。")
    index_version = _entity_index_version(connection)
    sampling = sum(1 for status in products.values() if status == "sampling")
    shipped = sum(1 for status in products.values() if status == "shipped")
    eligible_totals = {
        "candidate_item": len(candidates),
        "sampling": sampling,
        "shipped": shipped,
        "total": len(candidates) + sampling + shipped,
    }
    return index_version, eligible_totals, products, candidates


def _verify_match_entities(
    matches: Sequence[Mapping[str, object]],
    *,
    products: Mapping[str, str],
    candidates: set[str],
) -> None:
    for match in matches:
        entity_kind = str(match["entity_kind"])
        entity_id = str(match["entity_id"])
        snapshot = dict(match["entity_snapshot"])
        if entity_kind == "product":
            if entity_id not in products:
                raise MatcherCaseReportBuildError(
                    f"Matcher match product:{entity_id} 已不是 active sampling/shipped。"
                )
            try:
                snapshot_id = str(int(snapshot.get("id")))
            except (TypeError, ValueError, OverflowError) as exc:
                raise MatcherCaseReportBuildError(
                    f"Matcher match product:{entity_id} 快照 ID 无效。"
                ) from exc
            if snapshot_id != entity_id:
                raise MatcherCaseReportBuildError(
                    f"Matcher match product:{entity_id} 与快照实体不一致。"
                )
            snapshot_lifecycle = str(snapshot.get("lifecycle_status") or "")
            if snapshot_lifecycle and snapshot_lifecycle != products[entity_id]:
                raise MatcherCaseReportBuildError(
                    f"Matcher match product:{entity_id} 生命周期快照已过期。"
                )
        else:
            if entity_id not in candidates:
                raise MatcherCaseReportBuildError(
                    f"Matcher match candidate_item:{entity_id} 已不是 active。"
                )
            try:
                snapshot_id = str(uuid.UUID(str(snapshot.get("id") or "")))
            except (AttributeError, TypeError, ValueError) as exc:
                raise MatcherCaseReportBuildError(
                    f"Matcher match candidate_item:{entity_id} 快照 ID 无效。"
                ) from exc
            if snapshot_id != entity_id:
                raise MatcherCaseReportBuildError(
                    f"Matcher match candidate_item:{entity_id} 与快照实体不一致。"
                )


def match_digest(matches: Sequence[Mapping[str, object]]) -> str:
    canonical = [
        {
            "entity_kind": str(match["entity_kind"]),
            "entity_id": str(match["entity_id"]),
            "rank": int(match["rank"]),
            "score": float(match["score"]),
            "semantic_score": float(match["semantic_score"]),
            "attribute_score": float(match["attribute_score"]),
            "category_score": float(match["category_score"]),
            "lexical_score": float(match["lexical_score"]),
            "reasons": list(match["reasons"]),
            "differences": list(match["differences"]),
            "entity_snapshot": dict(match["entity_snapshot"]),
        }
        for match in sorted(matches, key=lambda item: int(item["rank"]))
    ]
    payload = json.dumps(
        canonical,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
        allow_nan=False,
    ).encode("utf-8")
    return hashlib.sha256(payload).hexdigest()


def _verify_report_provenance_snapshot(
    report: Mapping[str, object],
    *,
    matcher_connection: sqlite3.Connection,
    product_connection: sqlite3.Connection,
) -> dict[str, object]:
    try:
        normalized = normalize_selection_report(report)
    except SelectionReportError as exc:
        raise MatcherCaseReportBuildError(f"schema v3 报告校验失败：{exc}") from exc
    if int(normalized.get("schema_version") or 0) != SELECTION_REPORT_MATCHER_SCHEMA_VERSION:
        raise MatcherCaseReportBuildError("只能对 schema v3 报告执行 Matcher provenance 再验证。")
    provenance = dict(normalized["matcher_provenance"])
    case_id = str(provenance["case_id"])
    case, matches = _load_case_and_matches(
        matcher_connection,
        case_id=case_id,
    )
    (
        current_index_version,
        eligible_totals,
        products,
        candidates,
    ) = _library_snapshot(product_connection)
    _verify_match_entities(
        matches,
        products=products,
        candidates=candidates,
    )

    source_document = dict(normalized["source_document"])
    expected_source = {
        "name": str(case["original_name"]),
        "sha256": str(case["sha256"]),
        "page_count": int(case["page_count"]),
    }
    if source_document != expected_source:
        raise MatcherCaseReportBuildError(
            "schema v3 source_document 与 Matcher case 源文件不一致。"
        )
    if str(provenance["case_source_sha256"]) != str(case["sha256"]):
        raise MatcherCaseReportBuildError(
            "schema v3 matcher_provenance.case_source_sha256 与 Matcher case 不一致。"
        )
    for field in ("vision_model", "embedding_model", "index_version"):
        if str(provenance[field]) != str(case[field]):
            raise MatcherCaseReportBuildError(
                f"schema v3 matcher_provenance.{field} 与 Matcher case 不一致。"
            )
    if str(case["index_version"]) != current_index_version:
        raise MatcherCaseReportBuildError(
            "Matcher case index_version 与当前产品资料库索引快照不一致。"
        )
    if str(provenance["index_version"]) != current_index_version:
        raise MatcherCaseReportBuildError(
            "schema v3 matcher_provenance.index_version 与当前索引快照不一致。"
        )
    if dict(provenance["eligible_totals"]) != eligible_totals:
        raise MatcherCaseReportBuildError(
            "schema v3 matcher_provenance.eligible_totals 与当前资料库不一致。"
        )
    if int(provenance["match_total"]) != len(matches):
        raise MatcherCaseReportBuildError(
            "schema v3 matcher_provenance.match_total 与 Matcher case 不一致。"
        )
    current_match_digest = match_digest(matches)
    if str(provenance["match_digest"]) != current_match_digest:
        raise MatcherCaseReportBuildError(
            "schema v3 matcher_provenance.match_digest 与 Matcher case 不一致。"
        )

    case_signal_report = dict(normalized)
    case_signal_report["confirmed_signals"] = case["confirmed_signals"]
    try:
        normalized_case_signals = normalize_selection_report(case_signal_report)[
            "confirmed_signals"
        ]
    except SelectionReportError as exc:
        raise MatcherCaseReportBuildError(
            f"Matcher case confirmed_signals 无法通过 schema v3 校验：{exc}"
        ) from exc
    if normalized["confirmed_signals"] != normalized_case_signals:
        raise MatcherCaseReportBuildError(
            "schema v3 confirmed_signals 与 Matcher case 不一致。"
        )

    matches_by_rank = {int(match["rank"]): match for match in matches}
    for index, raw_item in enumerate(normalized.get("items") or []):
        item = dict(raw_item)
        match_ref = dict(item["match_ref"])
        rank = int(match_ref["rank"])
        match = matches_by_rank.get(rank)
        if match is None:
            raise MatcherCaseReportBuildError(
                f"schema v3 items[{index}].match_ref.rank 未引用 Matcher match。"
            )
        if (str(item["entity_kind"]), str(item["entity_id"])) != (
            str(match["entity_kind"]),
            str(match["entity_id"]),
        ):
            raise MatcherCaseReportBuildError(
                f"schema v3 items[{index}] 实体与 Matcher match rank 不一致。"
            )
        for score_field in (
            "score",
            "semantic_score",
            "attribute_score",
            "category_score",
            "lexical_score",
        ):
            if float(match_ref[score_field]) != float(match[score_field]):
                raise MatcherCaseReportBuildError(
                    f"schema v3 items[{index}].match_ref.{score_field} "
                    "与 Matcher match 不一致。"
                )
        if list(item["reasons"]) != list(match["reasons"]):
            raise MatcherCaseReportBuildError(
                f"schema v3 items[{index}].reasons 与 Matcher match 不一致。"
            )
        if list(item["differences"]) != list(match["differences"]):
            raise MatcherCaseReportBuildError(
                f"schema v3 items[{index}].differences 与 Matcher match 不一致。"
            )
    return {
        "status": "verified",
        "case_id": case_id,
        "match_total": len(matches),
        "selected_total": len(normalized.get("items") or []),
        "match_digest": current_match_digest,
        "index_version": current_index_version,
        "eligible_totals": eligible_totals,
    }


def verify_report_provenance(
    report: Mapping[str, object],
    *,
    matcher_db_path: Path,
    product_db_path: Path,
) -> dict[str, object]:
    """Re-derive every schema-v3 provenance claim from read-only DB snapshots."""

    try:
        with _read_only_connection(
            matcher_db_path, label="Matcher 数据库"
        ) as matcher_connection, _read_only_connection(
            product_db_path, label="产品资料库"
        ) as product_connection:
            return _verify_report_provenance_snapshot(
                report,
                matcher_connection=matcher_connection,
                product_connection=product_connection,
            )
    except MatcherCaseReportBuildError:
        raise
    except sqlite3.Error as exc:
        raise MatcherCaseReportBuildError(f"读取 SQLite 快照失败：{exc}。") from exc


@contextmanager
def hold_verified_report_provenance(
    report: Mapping[str, object],
    *,
    matcher_db_path: Path,
    product_db_path: Path,
    freeze_proof: Mapping[str, object],
) -> Iterator[dict[str, object]]:
    """Verify under an externally frozen two-DB contract and detect WAL drift."""

    normalized_proof = _normalize_database_freeze_proof(freeze_proof)
    try:
        _assert_database_freeze_proof_current(
            normalized_proof,
            matcher_db_path=matcher_db_path,
            product_db_path=product_db_path,
        )
        with _read_only_connection(
            matcher_db_path, label="Matcher 数据库"
        ) as matcher_connection, _read_only_connection(
            product_db_path, label="产品资料库"
        ) as product_connection:
            initial = _verify_report_provenance_snapshot(
                report,
                matcher_connection=matcher_connection,
                product_connection=product_connection,
            )
            yield initial
        _assert_database_freeze_proof_current(
            normalized_proof,
            matcher_db_path=matcher_db_path,
            product_db_path=product_db_path,
        )
        current = verify_report_provenance(
            report,
            matcher_db_path=matcher_db_path,
            product_db_path=product_db_path,
        )
        _assert_database_freeze_proof_current(
            normalized_proof,
            matcher_db_path=matcher_db_path,
            product_db_path=product_db_path,
        )
        if current != initial:
            raise MatcherCaseReportBuildError(
                "freeze proof guard 前后 provenance 不一致；拒绝提交。"
            )
    except MatcherCaseReportBuildError:
        raise
    except sqlite3.Error as exc:
        raise MatcherCaseReportBuildError(f"读取 SQLite 快照失败：{exc}。") from exc


def _review_items(
    review: Mapping[str, object],
    *,
    matches: Sequence[Mapping[str, object]],
) -> list[dict[str, object]]:
    raw_items = review.get("items")
    if not isinstance(raw_items, Sequence) or isinstance(
        raw_items, (str, bytes, bytearray)
    ):
        raise MatcherCaseReportBuildError("review.items 必须是数组。")
    if not raw_items or len(raw_items) > _MAX_MATCHES:
        raise MatcherCaseReportBuildError(
            f"review.items 必须包含 1 到 {_MAX_MATCHES} 项。"
        )
    match_by_rank = {int(match["rank"]): match for match in matches}
    items: list[dict[str, object]] = []
    for index, raw_item in enumerate(raw_items):
        if not isinstance(raw_item, Mapping):
            raise MatcherCaseReportBuildError(f"review.items[{index}] 必须是对象。")
        unexpected = set(raw_item) - _REVIEW_ITEM_KEYS
        if unexpected:
            raise MatcherCaseReportBuildError(
                f"review.items[{index}] 包含未支持字段："
                f"{', '.join(sorted(unexpected))}。"
            )
        try:
            rank = int(raw_item.get("rank"))
        except (TypeError, ValueError, OverflowError) as exc:
            raise MatcherCaseReportBuildError(
                f"review.items[{index}].rank 无效。"
            ) from exc
        if isinstance(raw_item.get("rank"), bool) or rank not in match_by_rank:
            raise MatcherCaseReportBuildError(
                f"review.items[{index}].rank 未引用指定 case 的 match。"
            )
        match = match_by_rank[rank]
        entity_kind = str(raw_item.get("entity_kind") or "").strip().lower()
        if entity_kind == "candidate":
            entity_kind = "candidate_item"
        if entity_kind not in _ENTITY_KINDS:
            raise MatcherCaseReportBuildError(
                f"review.items[{index}].entity_kind 无效。"
            )
        entity_id = _entity_id(
            raw_item.get("entity_id"),
            entity_kind=entity_kind,
            label=f"review.items[{index}].entity_id",
        )
        if (entity_kind, entity_id) != (
            str(match["entity_kind"]),
            str(match["entity_id"]),
        ):
            raise MatcherCaseReportBuildError(
                f"review.items[{index}] 的 rank 与实体不一致。"
            )
        items.append(
            {
                "entity_kind": entity_kind,
                "entity_id": entity_id,
                "position": raw_item.get("position"),
                "priority": raw_item.get("priority"),
                "display_label": raw_item.get("display_label"),
                "category_hint": raw_item.get("category_hint"),
                "evidence_pages": raw_item.get("evidence_pages"),
                "trend_keys": raw_item.get("trend_keys"),
                "tags": raw_item.get("tags") or [],
                "reasons": list(match["reasons"]),
                "differences": list(match["differences"]),
                "match_ref": {
                    "rank": int(match["rank"]),
                    "score": float(match["score"]),
                    "semantic_score": float(match["semantic_score"]),
                    "attribute_score": float(match["attribute_score"]),
                    "category_score": float(match["category_score"]),
                    "lexical_score": float(match["lexical_score"]),
                },
            }
        )
    return items


def build_report(
    *,
    matcher_db_path: Path,
    product_db_path: Path,
    case_id: str,
    review_path: Path,
) -> dict[str, object]:
    normalized_case_id = str(case_id or "").strip()
    if not _CASE_ID_RE.fullmatch(normalized_case_id):
        raise MatcherCaseReportBuildError("case_id 无效。")
    review = _read_regular_json(review_path, label="review 文件")
    unexpected_review = set(review) - _REVIEW_KEYS
    if unexpected_review:
        raise MatcherCaseReportBuildError(
            f"review 包含未支持字段：{', '.join(sorted(unexpected_review))}。"
        )
    if str(review.get("case_id") or "").strip() != normalized_case_id:
        raise MatcherCaseReportBuildError("review.case_id 与命令指定 case_id 不一致。")
    try:
        with _read_only_connection(
            matcher_db_path, label="Matcher 数据库"
        ) as matcher_connection, _read_only_connection(
            product_db_path, label="产品资料库"
        ) as product_connection:
            case, matches = _load_case_and_matches(
                matcher_connection, case_id=normalized_case_id
            )
            (
                current_index_version,
                eligible_totals,
                products,
                candidates,
            ) = _library_snapshot(product_connection)
            if str(case["index_version"]) != current_index_version:
                raise MatcherCaseReportBuildError(
                    "Matcher case index_version 与当前产品资料库索引快照不一致。"
                )
            _verify_match_entities(
                matches,
                products=products,
                candidates=candidates,
            )
            report = {
                "schema_version": SELECTION_REPORT_MATCHER_SCHEMA_VERSION,
                "report_id": review.get("report_id"),
                "title": review.get("title"),
                "subtitle": review.get("subtitle") or "",
                "summary": review.get("summary"),
                "created_at": review.get("created_at"),
                "selection_method": "matcher_assisted_manual_review",
                "source_document": {
                    "name": case["original_name"],
                    "sha256": case["sha256"],
                    "page_count": case["page_count"],
                },
                "confirmed_signals": case["confirmed_signals"],
                "trend_filters": review.get("trend_filters"),
                "items": _review_items(review, matches=matches),
                "comparison_groups": review.get("comparison_groups") or [],
                "matcher_provenance": {
                    "case_id": normalized_case_id,
                    "case_source_sha256": case["sha256"],
                    "vision_model": case["vision_model"],
                    "embedding_model": case["embedding_model"],
                    "index_version": current_index_version,
                    "match_digest": match_digest(matches),
                    "eligible_totals": eligible_totals,
                    "match_total": len(matches),
                    "selection_policy": review.get("selection_policy"),
                    "reviewer": review.get("reviewer"),
                    "reviewed_at": review.get("reviewed_at"),
                },
            }
            return normalize_selection_report(report)
    except MatcherCaseReportBuildError:
        raise
    except sqlite3.Error as exc:
        raise MatcherCaseReportBuildError(f"读取 SQLite 快照失败：{exc}。") from exc
    except SelectionReportError as exc:
        raise MatcherCaseReportBuildError(f"schema v3 报告校验失败：{exc}") from exc


def write_report_output(
    report: Mapping[str, object], *, output_path: Path
) -> dict[str, object]:
    payload = canonical_selection_report_bytes(report)
    target = Path(output_path)
    parent = target.parent
    try:
        parent_metadata = parent.lstat()
    except FileNotFoundError as exc:
        raise MatcherCaseReportBuildError("显式 output 的父目录不存在。") from exc
    if not stat.S_ISDIR(parent_metadata.st_mode) or stat.S_ISLNK(parent_metadata.st_mode):
        raise MatcherCaseReportBuildError("显式 output 的父目录无效。")
    if os.path.lexists(target):
        raise MatcherCaseReportBuildError("显式 output 已存在；拒绝覆盖。")
    descriptor, temporary_name = tempfile.mkstemp(
        prefix=f".{target.name}.", suffix=".tmp", dir=parent
    )
    temporary = Path(temporary_name)
    cleanup_temporary = True
    durability_warning: str | None = None
    try:
        os.fchmod(descriptor, 0o600)
        with os.fdopen(descriptor, "wb", closefd=True) as handle:
            handle.write(payload)
            handle.flush()
            os.fsync(handle.fileno())
        descriptor = -1
        try:
            os.link(temporary, target, follow_symlinks=False)
        except FileExistsError as exc:
            raise MatcherCaseReportBuildError("显式 output 已存在；拒绝覆盖。") from exc
        try:
            temporary.unlink()
            cleanup_temporary = False
        except OSError as exc:
            try:
                target.unlink()
            except OSError as cleanup_exc:
                raise MatcherCaseReportBuildError(
                    "显式 output link 已发生，但临时链接清理失败；提交状态不确定。"
                ) from cleanup_exc
            raise MatcherCaseReportBuildError(
                "显式 output 未提交：临时链接清理失败且已补偿删除目标。"
            ) from exc
        try:
            directory_fd = os.open(
                parent, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0)
            )
        except OSError as exc:
            durability_warning = f"目录无法打开以 fsync：{exc}"
        else:
            try:
                try:
                    os.fsync(directory_fd)
                except OSError as exc:
                    durability_warning = f"目录 fsync 失败：{exc}"
            finally:
                try:
                    os.close(directory_fd)
                except OSError as exc:
                    durability_warning = f"目录句柄关闭失败：{exc}"
    finally:
        if descriptor >= 0:
            os.close(descriptor)
        if cleanup_temporary:
            temporary.unlink(missing_ok=True)
    return {
        "status": (
            "committed_with_durability_warning"
            if durability_warning
            else "written"
        ),
        "output": str(target),
        "sha256": hashlib.sha256(payload).hexdigest(),
        "report_id": str(report["report_id"]),
        "item_total": len(report.get("items") or []),
        "durability_warning": durability_warning,
    }


def main() -> int:
    parser = argparse.ArgumentParser(
        description="从明确 Matcher case 和人工 review 构建 schema v3 选品报告。"
    )
    parser.add_argument("--matcher-db", type=Path, required=True)
    parser.add_argument("--product-db", type=Path, required=True)
    parser.add_argument("--case-id", required=True)
    parser.add_argument("--review-json", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    try:
        report = build_report(
            matcher_db_path=args.matcher_db,
            product_db_path=args.product_db,
            case_id=args.case_id,
            review_path=args.review_json,
        )
        result = write_report_output(report, output_path=args.output)
    except (OSError, MatcherCaseReportBuildError) as exc:
        parser.error(str(exc))
    print(json.dumps(result, ensure_ascii=False, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
