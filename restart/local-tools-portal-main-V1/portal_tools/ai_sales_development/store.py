"""Durable SQLite persistence for the local-only AI sales development module.

The store deliberately contains no HTTP client, provider SDK, mailbox code, or
background worker.  It owns one feature database below ``PORTAL_RUNTIME_DIR``;
all mutations are performed by :mod:`service` inside ``BEGIN IMMEDIATE``
transactions so business validation, durable state, and audit rows commit as a
single unit.
"""

from __future__ import annotations

from contextlib import contextmanager
from datetime import datetime, timezone
import fcntl
import json
import os
from pathlib import Path
from threading import Lock
import sqlite3
import stat
from typing import Any, Iterator, Mapping, Sequence
from urllib.parse import quote


SCHEMA_VERSION = 1
_SCHEMA_PATH = Path(__file__).with_name("schema.sql")


class AISalesDevelopmentStoreError(RuntimeError):
    """Base persistence error."""


class StoreConfigurationError(AISalesDevelopmentStoreError):
    """The database path or schema is unsafe/incompatible."""


class RecordNotFoundError(AISalesDevelopmentStoreError):
    """A requested durable record does not exist."""


class VersionConflictError(AISalesDevelopmentStoreError):
    """A stale optimistic revision attempted to overwrite newer data."""


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="microseconds")


def ai_sales_db_path(runtime_dir: str | Path) -> Path:
    """Return the feature-owned database path below ``PORTAL_RUNTIME_DIR``."""

    return Path(runtime_dir) / "ai_sales_development" / "ai_sales_development.db"


def ensure_store(db_path: str | Path) -> Path:
    """Compatibility helper used by application startup composition."""

    return AISalesDevelopmentStore(db_path).initialize()


_BOOL_FIELDS = {
    "global_paused",
    "sender_identity_ready",
    "budget_available",
    "automation_enabled",
    "evidence_conflict",
    "is_primary",
    "has_conflict",
    "is_current",
    "is_active",
}


def row_to_dict(
    row: sqlite3.Row | Mapping[str, object] | None,
) -> dict[str, Any] | None:
    """Convert a row to a route-friendly mapping and decode owned JSON fields."""

    if row is None:
        return None
    item: dict[str, Any] = dict(row)
    for key in tuple(item):
        if key in _BOOL_FIELDS and item[key] is not None:
            item[key] = bool(item[key])
        if key.endswith("_json"):
            raw = item[key]
            try:
                item[key[:-5]] = json.loads(str(raw or ""))
            except (TypeError, ValueError):
                item[key[:-5]] = [] if str(raw or "").lstrip().startswith("[") else {}
    return item


class AISalesDevelopmentStore:
    """Explicit-path, independently initialized SQLite store."""

    def __init__(self, db_path: str | Path, *, busy_timeout_ms: int = 15_000) -> None:
        raw = str(db_path or "").strip()
        if not raw or raw == ":memory:":
            raise StoreConfigurationError("AI 外贸开发数据库必须使用明确的持久化路径。")
        candidate = Path(raw).expanduser()
        if not candidate.is_absolute():
            raise StoreConfigurationError("AI 外贸开发数据库必须使用绝对路径。")
        self.db_path = candidate.resolve(strict=False)
        if self.db_path == Path(self.db_path.anchor):
            raise StoreConfigurationError("数据库不能直接使用文件系统根目录。")
        self.busy_timeout_ms = min(max(int(busy_timeout_ms), 1), 120_000)
        self._initialize_lock = Lock()
        self._initialized = False

    def _prepare_parent(self) -> None:
        parent = self.db_path.parent
        parent.mkdir(parents=True, mode=0o700, exist_ok=True)
        details = os.lstat(parent)
        if stat.S_ISLNK(details.st_mode) or not stat.S_ISDIR(details.st_mode):
            raise StoreConfigurationError("数据库目录必须是非符号链接目录。")
        try:
            os.chmod(parent, 0o700)
        except OSError as exc:
            raise StoreConfigurationError("无法保护数据库目录权限。") from exc

    def connect(self, *, readonly: bool = False) -> sqlite3.Connection:
        if readonly:
            uri = f"file:{quote(str(self.db_path), safe='/')}?mode=ro"
            connection = sqlite3.connect(
                uri,
                uri=True,
                timeout=self.busy_timeout_ms / 1000,
                isolation_level=None,
            )
        else:
            connection = sqlite3.connect(
                str(self.db_path),
                timeout=self.busy_timeout_ms / 1000,
                isolation_level=None,
            )
        connection.row_factory = sqlite3.Row
        connection.execute("PRAGMA foreign_keys = ON")
        connection.execute(f"PRAGMA busy_timeout = {self.busy_timeout_ms}")
        if readonly:
            connection.execute("PRAGMA query_only = ON")
        else:
            connection.execute("PRAGMA secure_delete = ON")
        return connection

    def initialize(self) -> Path:
        """Create/verify the schema under a process-safe initialization lock."""

        if self._initialized:
            return self.db_path
        with self._initialize_lock:
            if self._initialized:
                return self.db_path
            self._prepare_parent()
            lock_path = self.db_path.with_suffix(self.db_path.suffix + ".init.lock")
            with lock_path.open("a+b") as lock_file:
                os.chmod(lock_path, 0o600)
                fcntl.flock(lock_file.fileno(), fcntl.LOCK_EX)
                try:
                    connection = self.connect()
                    try:
                        current_version = int(
                            connection.execute("PRAGMA user_version").fetchone()[0]
                        )
                        if current_version > SCHEMA_VERSION:
                            raise StoreConfigurationError(
                                "AI 外贸开发数据库来自更高版本，当前程序不能安全打开。"
                            )
                        connection.execute("PRAGMA journal_mode = WAL")
                        connection.execute("PRAGMA synchronous = FULL")
                        connection.executescript(_SCHEMA_PATH.read_text(encoding="utf-8"))
                        now = utc_now_iso()
                        connection.execute(
                            """
                            INSERT OR IGNORE INTO asd_meta(
                                singleton_id, schema_version, created_at
                            ) VALUES (1, ?, ?)
                            """,
                            (SCHEMA_VERSION, now),
                        )
                        meta = connection.execute(
                            "SELECT schema_version FROM asd_meta WHERE singleton_id = 1"
                        ).fetchone()
                        if meta is None or int(meta["schema_version"]) != SCHEMA_VERSION:
                            raise StoreConfigurationError("AI 外贸开发数据库版本不受支持。")
                        connection.execute(
                            """
                            INSERT OR IGNORE INTO asd_settings(
                                singleton_id, global_paused, pause_reason,
                                updated_by_user_id, updated_at, revision
                            ) VALUES (1, 1, 'MVP 默认关闭自动发送', NULL, ?, 1)
                            """,
                            (now,),
                        )
                    finally:
                        connection.close()
                    try:
                        os.chmod(self.db_path, 0o600)
                    except OSError as exc:
                        raise StoreConfigurationError("无法保护数据库文件权限。") from exc
                finally:
                    fcntl.flock(lock_file.fileno(), fcntl.LOCK_UN)
            self._initialized = True
        return self.db_path

    @contextmanager
    def transaction(self) -> Iterator[sqlite3.Connection]:
        self.initialize()
        connection = self.connect()
        try:
            connection.execute("BEGIN IMMEDIATE")
            yield connection
            connection.commit()
        except BaseException:
            if connection.in_transaction:
                connection.rollback()
            raise
        finally:
            connection.close()

    @contextmanager
    def read_transaction(self) -> Iterator[sqlite3.Connection]:
        self.initialize()
        connection = self.connect(readonly=True)
        try:
            connection.execute("BEGIN")
            yield connection
        finally:
            if connection.in_transaction:
                connection.rollback()
            connection.close()

    def _one(self, sql: str, params: Sequence[object] = ()) -> dict[str, Any] | None:
        with self.read_transaction() as connection:
            row = connection.execute(sql, tuple(params)).fetchone()
        return row_to_dict(row)

    def _many(self, sql: str, params: Sequence[object] = ()) -> list[dict[str, Any]]:
        with self.read_transaction() as connection:
            rows = connection.execute(sql, tuple(params)).fetchall()
        return [row_to_dict(row) or {} for row in rows]

    @staticmethod
    def _page(limit: int, offset: int = 0) -> tuple[int, int]:
        return min(max(int(limit), 1), 1000), max(int(offset), 0)

    def get_global_pause(self) -> dict[str, Any]:
        item = self._one("SELECT * FROM asd_settings WHERE singleton_id = 1")
        if item is None:
            raise StoreConfigurationError("AI 外贸开发全局设置不存在。")
        return item

    def get_campaign(self, campaign_id: int) -> dict[str, Any] | None:
        return self._one("SELECT * FROM asd_campaigns WHERE id = ?", (campaign_id,))

    def list_campaigns(
        self,
        *,
        status: str | None = None,
        owner_user_id: int | None = None,
        limit: int = 200,
        offset: int = 0,
    ) -> list[dict[str, Any]]:
        where: list[str] = []
        params: list[object] = []
        if status is not None:
            where.append("status = ?")
            params.append(status)
        if owner_user_id is not None:
            where.append("owner_user_id = ?")
            params.append(owner_user_id)
        clause = f"WHERE {' AND '.join(where)}" if where else ""
        page, start = self._page(limit, offset)
        params.extend((page, start))
        return self._many(
            f"SELECT * FROM asd_campaigns {clause} "
            "ORDER BY updated_at DESC, id DESC LIMIT ? OFFSET ?",
            params,
        )

    def get_company(self, company_id: int) -> dict[str, Any] | None:
        return self._one("SELECT * FROM asd_companies WHERE id = ?", (company_id,))

    def get_company_summary(self, company_id: int) -> dict[str, Any] | None:
        return self._one(
            """
            WITH score_summary AS (
                SELECT s.company_id, s.id AS score_id,
                       s.campaign_id AS score_campaign_id,
                       campaign.name AS score_campaign_name,
                       MAX(campaign.score_threshold, 70) AS score_threshold,
                       s.total_score AS score, s.rationale AS score_rationale,
                       s.evidence_ids_json AS score_evidence_ids_json,
                       s.icp_fit AS score_icp_fit,
                       s.product_fit AS score_product_fit,
                       s.procurement_likelihood AS score_procurement_likelihood,
                       s.business_strength AS score_business_strength,
                       s.contact_reliability AS score_contact_reliability,
                       s.evidence_sufficiency AS score_evidence_sufficiency,
                       s.compliance_suitability AS score_compliance_suitability,
                       ROW_NUMBER() OVER (
                           PARTITION BY s.company_id
                           ORDER BY s.created_at DESC, s.id DESC
                       ) AS score_rank
                FROM asd_company_scores s
                JOIN asd_campaigns campaign ON campaign.id = s.campaign_id
                WHERE s.is_current = 1
            ),
            evidence_summary AS (
                SELECT company_id, COUNT(*) AS evidence_count
                FROM asd_evidence_items
                GROUP BY company_id
            ),
            contact_summary AS (
                SELECT company_id, COUNT(*) AS contact_count,
                       SUM(CASE WHEN verification_status = 'valid' THEN 1 ELSE 0 END)
                           AS verified_email_count
                FROM asd_contacts
                GROUP BY company_id
            )
            SELECT c.*, s.score, s.score_id, s.score_campaign_id,
                   s.score_campaign_name, s.score_threshold, s.score_rationale,
                   s.score_evidence_ids_json, s.score_icp_fit, s.score_product_fit,
                   s.score_procurement_likelihood, s.score_business_strength,
                   s.score_contact_reliability, s.score_evidence_sufficiency,
                   s.score_compliance_suitability,
                   COALESCE(e.evidence_count, 0) AS evidence_count,
                   COALESCE(k.contact_count, 0) AS contact_count,
                   COALESCE(k.verified_email_count, 0) AS verified_email_count,
                   CASE
                       WHEN s.score IS NULL THEN '评分待完成'
                       WHEN s.score < s.score_threshold THEN '低于活动门槛'
                       WHEN s.score >= 85 THEN '重点客户'
                       ELSE '达到活动门槛'
                   END AS score_label,
                   CASE
                       WHEN COALESCE(e.evidence_count, 0) >= 3 THEN '证据充足'
                       WHEN COALESCE(e.evidence_count, 0) > 0 THEN '已有来源证据'
                       ELSE '来源待补充'
                   END AS evidence_level
            FROM asd_companies c
            LEFT JOIN score_summary s ON s.company_id = c.id AND s.score_rank = 1
            LEFT JOIN evidence_summary e ON e.company_id = c.id
            LEFT JOIN contact_summary k ON k.company_id = c.id
            WHERE c.id = ?
            """,
            (company_id,),
        )

    def get_company_by_domain(self, normalized_domain: str) -> dict[str, Any] | None:
        return self._one(
            "SELECT * FROM asd_companies WHERE normalized_domain = ?",
            (normalized_domain,),
        )

    def list_companies(
        self,
        *,
        query: str = "",
        campaign_id: int | None = None,
        crm_stage: str | None = None,
        assigned_user_id: int | None = None,
        limit: int = 200,
        offset: int = 0,
    ) -> list[dict[str, Any]]:
        joins = ""
        score_filter = ""
        prefix_params: list[object] = []
        where: list[str] = []
        params: list[object] = []
        if campaign_id is not None:
            joins = "JOIN asd_campaign_companies cc ON cc.company_id = c.id"
            where.append("cc.campaign_id = ?")
            params.append(campaign_id)
            score_filter = "AND s.campaign_id = ?"
            prefix_params.append(campaign_id)
        if query:
            escaped = query.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
            token = f"%{escaped}%"
            where.append(
                "(c.name LIKE ? ESCAPE '\\' OR c.normalized_domain LIKE ? ESCAPE '\\' "
                "OR c.industry LIKE ? ESCAPE '\\')"
            )
            params.extend((token, token, token))
        if crm_stage is not None:
            where.append("c.crm_stage = ?")
            params.append(crm_stage)
        if assigned_user_id is not None:
            where.append("c.assigned_user_id = ?")
            params.append(assigned_user_id)
        clause = f"WHERE {' AND '.join(where)}" if where else ""
        page, start = self._page(limit, offset)
        params.extend((page, start))
        return self._many(
            f"""
            WITH score_summary AS (
                SELECT s.company_id, s.id AS score_id,
                       s.campaign_id AS score_campaign_id,
                       campaign.name AS score_campaign_name,
                       MAX(campaign.score_threshold, 70) AS score_threshold,
                       s.total_score AS score, s.rationale AS score_rationale,
                       s.evidence_ids_json AS score_evidence_ids_json,
                       s.icp_fit AS score_icp_fit,
                       s.product_fit AS score_product_fit,
                       s.procurement_likelihood AS score_procurement_likelihood,
                       s.business_strength AS score_business_strength,
                       s.contact_reliability AS score_contact_reliability,
                       s.evidence_sufficiency AS score_evidence_sufficiency,
                       s.compliance_suitability AS score_compliance_suitability,
                       ROW_NUMBER() OVER (
                           PARTITION BY s.company_id
                           ORDER BY s.created_at DESC, s.id DESC
                       ) AS score_rank
                FROM asd_company_scores s
                JOIN asd_campaigns campaign ON campaign.id = s.campaign_id
                WHERE s.is_current = 1 {score_filter}
            ),
            evidence_summary AS (
                SELECT company_id, COUNT(*) AS evidence_count
                FROM asd_evidence_items
                GROUP BY company_id
            ),
            contact_summary AS (
                SELECT company_id, COUNT(*) AS contact_count,
                       SUM(CASE WHEN verification_status = 'valid' THEN 1 ELSE 0 END)
                           AS verified_email_count
                FROM asd_contacts
                GROUP BY company_id
            )
            SELECT c.*, s.score, s.score_id, s.score_campaign_id,
                   s.score_campaign_name, s.score_threshold, s.score_rationale,
                   s.score_evidence_ids_json, s.score_icp_fit, s.score_product_fit,
                   s.score_procurement_likelihood, s.score_business_strength,
                   s.score_contact_reliability, s.score_evidence_sufficiency,
                   s.score_compliance_suitability,
                   COALESCE(e.evidence_count, 0) AS evidence_count,
                   COALESCE(k.contact_count, 0) AS contact_count,
                   COALESCE(k.verified_email_count, 0) AS verified_email_count,
                   CASE
                       WHEN s.score IS NULL THEN '评分待完成'
                       WHEN s.score < s.score_threshold THEN '低于活动门槛'
                       WHEN s.score >= 85 THEN '重点客户'
                       ELSE '达到活动门槛'
                   END AS score_label,
                   CASE
                       WHEN COALESCE(e.evidence_count, 0) >= 3 THEN '证据充足'
                       WHEN COALESCE(e.evidence_count, 0) > 0 THEN '已有来源证据'
                       ELSE '来源待补充'
                   END AS evidence_level
            FROM asd_companies c
            {joins}
            LEFT JOIN score_summary s ON s.company_id = c.id AND s.score_rank = 1
            LEFT JOIN evidence_summary e ON e.company_id = c.id
            LEFT JOIN contact_summary k ON k.company_id = c.id
            {clause}
            ORDER BY c.updated_at DESC, c.id DESC LIMIT ? OFFSET ?
            """,
            (*prefix_params, *params),
        )

    def list_company_summaries(self, **filters: object) -> list[dict[str, Any]]:
        return self.list_companies(**filters)

    def get_contact(self, contact_id: int) -> dict[str, Any] | None:
        return self._one("SELECT * FROM asd_contacts WHERE id = ?", (contact_id,))

    def get_contact_by_email(self, normalized_email: str) -> dict[str, Any] | None:
        return self._one(
            "SELECT * FROM asd_contacts WHERE normalized_email = ?",
            (normalized_email,),
        )

    def list_contacts(
        self,
        *,
        company_id: int | None = None,
        verification_status: str | None = None,
        limit: int = 200,
    ) -> list[dict[str, Any]]:
        where: list[str] = []
        params: list[object] = []
        if company_id is not None:
            where.append("company_id = ?")
            params.append(company_id)
        if verification_status is not None:
            where.append("verification_status = ?")
            params.append(verification_status)
        clause = f"WHERE {' AND '.join(where)}" if where else ""
        page, _ = self._page(limit)
        params.append(page)
        return self._many(
            f"SELECT * FROM asd_contacts {clause} "
            "ORDER BY is_primary DESC, updated_at DESC, id DESC LIMIT ?",
            params,
        )

    def list_evidence(
        self,
        *,
        company_id: int | None = None,
        fact_kind: str | None = None,
        limit: int = 500,
    ) -> list[dict[str, Any]]:
        where: list[str] = []
        params: list[object] = []
        if company_id is not None:
            where.append("company_id = ?")
            params.append(company_id)
        if fact_kind is not None:
            where.append("fact_kind = ?")
            params.append(fact_kind)
        clause = f"WHERE {' AND '.join(where)}" if where else ""
        page, _ = self._page(limit)
        params.append(page)
        return self._many(
            f"SELECT * FROM asd_evidence_items {clause} "
            "ORDER BY observed_at DESC, id DESC LIMIT ?",
            params,
        )

    def get_current_score(self, campaign_id: int, company_id: int) -> dict[str, Any] | None:
        return self._one(
            """
            SELECT * FROM asd_company_scores
            WHERE campaign_id = ? AND company_id = ? AND is_current = 1
            """,
            (campaign_id, company_id),
        )

    def list_scores(
        self,
        *,
        campaign_id: int | None = None,
        company_id: int | None = None,
        current_only: bool = True,
        limit: int = 500,
    ) -> list[dict[str, Any]]:
        where: list[str] = []
        params: list[object] = []
        if campaign_id is not None:
            where.append("campaign_id = ?")
            params.append(campaign_id)
        if company_id is not None:
            where.append("company_id = ?")
            params.append(company_id)
        if current_only:
            where.append("is_current = 1")
        clause = f"WHERE {' AND '.join(where)}" if where else ""
        page, _ = self._page(limit)
        params.append(page)
        return self._many(
            f"SELECT * FROM asd_company_scores {clause} "
            "ORDER BY created_at DESC, id DESC LIMIT ?",
            params,
        )

    def get_product_profile(self, product_profile_id: int) -> dict[str, Any] | None:
        return self._one(
            "SELECT * FROM asd_product_profiles WHERE id = ?",
            (product_profile_id,),
        )

    def get_product_profile_by_code(self, product_code: str) -> dict[str, Any] | None:
        return self._one(
            "SELECT * FROM asd_product_profiles WHERE product_code = ? COLLATE NOCASE",
            (product_code,),
        )

    def list_product_profiles(
        self,
        *,
        approved_only: bool = False,
        review_status: str | None = None,
        limit: int = 500,
    ) -> list[dict[str, Any]]:
        where: list[str] = []
        params: list[object] = []
        if approved_only:
            where.append("review_status = 'approved'")
        elif review_status is not None:
            where.append("review_status = ?")
            params.append(review_status)
        clause = f"WHERE {' AND '.join(where)}" if where else ""
        page, _ = self._page(limit)
        params.append(page)
        return self._many(
            f"SELECT * FROM asd_product_profiles {clause} "
            "ORDER BY updated_at DESC, id DESC LIMIT ?",
            params,
        )

    def get_recommendation(self, recommendation_id: int) -> dict[str, Any] | None:
        return self._one(
            "SELECT * FROM asd_product_recommendations WHERE id = ?",
            (recommendation_id,),
        )

    def list_recommendations(
        self,
        *,
        company_id: int | None = None,
        campaign_id: int | None = None,
        status: str | None = None,
        limit: int = 200,
    ) -> list[dict[str, Any]]:
        where: list[str] = []
        params: list[object] = []
        if company_id is not None:
            where.append("r.company_id = ?")
            params.append(company_id)
        if campaign_id is not None:
            where.append("r.campaign_id = ?")
            params.append(campaign_id)
        if status is not None:
            where.append("r.status = ?")
            params.append(status)
        clause = f"WHERE {' AND '.join(where)}" if where else ""
        page, _ = self._page(limit)
        params.append(page)
        return self._many(
            f"""
            SELECT r.*, p.product_code, p.name_zh, p.name_en, p.review_status
            FROM asd_product_recommendations r
            JOIN asd_product_profiles p ON p.id = r.product_profile_id
            {clause}
            ORDER BY r.updated_at DESC, r.id DESC LIMIT ?
            """,
            params,
        )

    def get_email_draft(self, draft_id: int) -> dict[str, Any] | None:
        return self._one("SELECT * FROM asd_email_drafts WHERE id = ?", (draft_id,))

    def list_email_drafts(
        self,
        *,
        campaign_id: int | None = None,
        company_id: int | None = None,
        contact_id: int | None = None,
        status: str | None = None,
        limit: int = 500,
    ) -> list[dict[str, Any]]:
        where: list[str] = []
        params: list[object] = []
        for column, value in (
            ("campaign_id", campaign_id),
            ("company_id", company_id),
            ("contact_id", contact_id),
        ):
            if value is not None:
                where.append(f"{column} = ?")
                params.append(value)
        if status is not None:
            where.append("status = ?")
            params.append(status)
        clause = f"WHERE {' AND '.join(where)}" if where else ""
        page, _ = self._page(limit)
        params.append(page)
        return self._many(
            f"SELECT * FROM asd_email_drafts {clause} "
            "ORDER BY updated_at DESC, campaign_id, company_id, sequence_day LIMIT ?",
            params,
        )

    def list_email_draft_versions(
        self, draft_id: int, *, limit: int = 100
    ) -> list[dict[str, Any]]:
        page, _ = self._page(limit)
        return self._many(
            """
            SELECT * FROM asd_email_draft_versions
            WHERE draft_id = ?
            ORDER BY draft_version DESC, id DESC
            LIMIT ?
            """,
            (draft_id, page),
        )

    def get_outbound_message(self, message_id: int) -> dict[str, Any] | None:
        return self._one(
            "SELECT * FROM asd_outbound_messages WHERE id = ?",
            (message_id,),
        )

    def list_outbound_messages(
        self,
        *,
        campaign_id: int | None = None,
        company_id: int | None = None,
        state: str | None = None,
        limit: int = 500,
    ) -> list[dict[str, Any]]:
        where: list[str] = []
        params: list[object] = []
        if campaign_id is not None:
            where.append("campaign_id = ?")
            params.append(campaign_id)
        if company_id is not None:
            where.append("company_id = ?")
            params.append(company_id)
        if state is not None:
            where.append("state = ?")
            params.append(state)
        clause = f"WHERE {' AND '.join(where)}" if where else ""
        page, _ = self._page(limit)
        params.append(page)
        return self._many(
            f"SELECT * FROM asd_outbound_messages {clause} "
            "ORDER BY scheduled_at, id LIMIT ?",
            params,
        )

    def list_suppressions(
        self,
        *,
        active_only: bool = True,
        scope_type: str | None = None,
        limit: int = 500,
    ) -> list[dict[str, Any]]:
        where: list[str] = []
        params: list[object] = []
        if active_only:
            where.append("is_active = 1")
        if scope_type is not None:
            where.append("scope_type = ?")
            params.append(scope_type)
        clause = f"WHERE {' AND '.join(where)}" if where else ""
        page, _ = self._page(limit)
        params.append(page)
        return self._many(
            f"SELECT * FROM asd_suppressions {clause} "
            "ORDER BY created_at DESC, id DESC LIMIT ?",
            params,
        )

    def list_crm_activities(
        self,
        *,
        company_id: int | None = None,
        campaign_id: int | None = None,
        limit: int = 500,
    ) -> list[dict[str, Any]]:
        where: list[str] = []
        params: list[object] = []
        if company_id is not None:
            where.append("company_id = ?")
            params.append(company_id)
        if campaign_id is not None:
            where.append("campaign_id = ?")
            params.append(campaign_id)
        clause = f"WHERE {' AND '.join(where)}" if where else ""
        page, _ = self._page(limit)
        params.append(page)
        return self._many(
            f"SELECT * FROM asd_crm_activities {clause} "
            "ORDER BY created_at DESC, id DESC LIMIT ?",
            params,
        )

    def list_audit_events(
        self,
        *,
        action: str | None = None,
        target_type: str | None = None,
        target_id: int | None = None,
        limit: int = 500,
    ) -> list[dict[str, Any]]:
        where: list[str] = []
        params: list[object] = []
        if action is not None:
            where.append("action = ?")
            params.append(action)
        if target_type is not None:
            where.append("target_type = ?")
            params.append(target_type)
        if target_id is not None:
            where.append("target_id = ?")
            params.append(target_id)
        clause = f"WHERE {' AND '.join(where)}" if where else ""
        page, _ = self._page(limit)
        params.append(page)
        return self._many(
            f"SELECT * FROM asd_audit_events {clause} "
            "ORDER BY created_at DESC, id DESC LIMIT ?",
            params,
        )

    def overview_stats(self) -> dict[str, Any]:
        """Return small, exact counters for the module landing page."""

        with self.read_transaction() as connection:
            scalar = lambda sql, params=(): int(connection.execute(sql, params).fetchone()[0])
            settings = row_to_dict(
                connection.execute(
                    "SELECT * FROM asd_settings WHERE singleton_id = 1"
                ).fetchone()
            ) or {}
            return {
                "campaigns": scalar("SELECT COUNT(*) FROM asd_campaigns"),
                "pending_campaigns": scalar(
                    "SELECT COUNT(*) FROM asd_campaigns WHERE status = 'pending_approval'"
                ),
                "running_campaigns": scalar(
                    "SELECT COUNT(*) FROM asd_campaigns WHERE status = 'running'"
                ),
                "companies": scalar("SELECT COUNT(*) FROM asd_companies"),
                "qualified_companies": scalar(
                    """
                    SELECT COUNT(DISTINCT s.company_id) FROM asd_company_scores s
                    JOIN asd_campaigns c ON c.id = s.campaign_id
                    WHERE s.is_current = 1
                      AND s.total_score >= MAX(c.score_threshold, 70)
                    """
                ),
                "contacts": scalar("SELECT COUNT(*) FROM asd_contacts"),
                "approved_products": scalar(
                    "SELECT COUNT(*) FROM asd_product_profiles WHERE review_status = 'approved'"
                ),
                "drafts": scalar("SELECT COUNT(*) FROM asd_email_drafts"),
                "queued_messages": scalar(
                    "SELECT COUNT(*) FROM asd_outbound_messages WHERE state IN ('queued','locked','sending')"
                ),
                "active_suppressions": scalar(
                    "SELECT COUNT(*) FROM asd_suppressions WHERE is_active = 1"
                ),
                "overdue_follow_ups": scalar(
                    """
                    SELECT COUNT(*) FROM asd_companies
                    WHERE next_action_at IS NOT NULL AND next_action_at < ?
                      AND crm_stage NOT IN ('won', 'invalid_rejected')
                    """,
                    (utc_now_iso(),),
                ),
                "global_pause": settings,
            }


__all__ = [
    "AISalesDevelopmentStore",
    "AISalesDevelopmentStoreError",
    "RecordNotFoundError",
    "SCHEMA_VERSION",
    "StoreConfigurationError",
    "VersionConflictError",
    "ai_sales_db_path",
    "ensure_store",
    "row_to_dict",
    "utc_now_iso",
]
