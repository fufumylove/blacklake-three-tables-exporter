"""Pure validation and business rules for AI sales development.

This module intentionally performs no network access and sends no email.  It
accepts already-obtained/manual data, validates it, applies deterministic
workflow rules, and commits state plus audit events atomically.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
import hashlib
import ipaddress
import json
import re
from pathlib import Path
from typing import Any, Mapping, Sequence
from urllib.parse import urlsplit, urlunsplit
import uuid

from .store import (
    AISalesDevelopmentStore,
    RecordNotFoundError,
    VersionConflictError,
    ai_sales_db_path,
    row_to_dict,
    utc_now_iso,
)


CAMPAIGN_STATUSES = frozenset(
    {
        "draft",
        "pending_approval",
        "approved",
        "running",
        "paused",
        "completed",
        "error_stopped",
    }
)
SEARCH_DEPTHS = frozenset({"quick", "standard", "deep"})
COMPLIANCE_STATUSES = frozenset({"unconfirmed", "allowed", "prohibited"})
CONTACT_TYPES = frozenset({"named", "public_business"})
CONTACT_VERIFICATION_STATUSES = frozenset(
    {"unverified", "valid", "catch_all", "invalid", "risky"}
)
FACT_KINDS = frozenset({"source_fact", "ai_inference", "human_confirmed"})
SOURCE_KINDS = frozenset(
    {"manual", "company_website", "provider", "public_web", "authoritative"}
)
CREDIBILITY_LEVELS = frozenset({"low", "medium", "high"})
PRODUCT_REVIEW_STATUSES = frozenset(
    {"draft", "pending_review", "approved", "disabled"}
)
RECOMMENDATION_STATUSES = frozenset({"suggested", "confirmed", "rejected"})
EMAIL_DRAFT_STATUSES = frozenset({"draft", "ready", "approved", "queued", "cancelled"})
EMAIL_GENERATION_SOURCES = frozenset({"manual", "ai", "local_safe_fallback"})
OUTBOUND_STATES = frozenset(
    {
        "draft",
        "ready",
        "queued",
        "locked",
        "sending",
        "sent",
        "failed",
        "send_unknown",
        "cancelled",
    }
)
_OUTBOUND_DELIVERY_GUARD_STATES = (
    "queued",
    "locked",
    "sending",
    "sent",
    "send_unknown",
)
CRM_STAGES = frozenset(
    {
        "new",
        "contacted",
        "engaged",
        "replied",
        "qualified_inquiry",
        "quoting",
        "sample_negotiation",
        "won",
        "on_hold",
        "invalid_rejected",
    }
)
CRM_ACTIVITY_TYPES = frozenset(
    {"note", "stage_change", "assignment", "reply", "follow_up", "system"}
)
SEQUENCE_DAYS = (0, 3, 7, 14)
SCORE_DIMENSIONS: dict[str, int] = {
    "icp_fit": 25,
    "product_fit": 25,
    "procurement_likelihood": 15,
    "business_strength": 10,
    "contact_reliability": 10,
    "evidence_sufficiency": 10,
    "compliance_suitability": 5,
}
_CAMPAIGN_APPROVAL_BOUNDARY_FIELDS = frozenset(
    {
        "name",
        "country_code",
        "country_name",
        "target_customer_type",
        "target_industry",
        "product_direction",
        "language",
        "search_depth",
        "score_threshold",
        "daily_limit",
        "compliance_status",
        "sender_identity_ready",
        "budget_available",
        "automation_enabled",
    }
)

_CAMPAIGN_TRANSITIONS: dict[str, frozenset[str]] = {
    "draft": frozenset({"pending_approval"}),
    "pending_approval": frozenset({"draft", "approved", "paused"}),
    "approved": frozenset({"running", "paused"}),
    "running": frozenset({"paused", "completed", "error_stopped"}),
    "paused": frozenset({"draft", "approved", "running", "completed", "error_stopped"}),
    "error_stopped": frozenset({"paused"}),
    "completed": frozenset(),
}

_OUTBOUND_TRANSITIONS: dict[str, frozenset[str]] = {
    "draft": frozenset({"ready", "cancelled"}),
    "ready": frozenset({"queued", "cancelled"}),
    "queued": frozenset({"locked", "cancelled"}),
    "locked": frozenset({"sending", "queued", "cancelled"}),
    "sending": frozenset({"sent", "failed", "send_unknown"}),
    "failed": frozenset({"queued", "cancelled"}),
    # A provider timeout is not proof of failure.  It may only be reconciled to
    # a confirmed send or cancelled; allowing send_unknown -> failed -> queued
    # would risk sending the same message twice.
    "send_unknown": frozenset({"sent", "cancelled"}),
    "sent": frozenset(),
    "cancelled": frozenset(),
}

_EMAIL_LOCAL_RE = re.compile(r"^[A-Za-z0-9.!#$%&'*+/=?^_`{|}~-]+$")
_LANGUAGE_RE = re.compile(r"^[A-Za-z]{2,8}(?:-[A-Za-z0-9]{2,8})*$")
_IDEMPOTENCY_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:-]{0,127}$")


class AISalesDevelopmentRuleError(RuntimeError):
    """Base domain-rule error."""


class ValidationError(AISalesDevelopmentRuleError, ValueError):
    """User/provider input is malformed or outside safe limits."""


class StateTransitionError(AISalesDevelopmentRuleError):
    """A durable state machine transition is not allowed."""


class IdempotencyConflictError(AISalesDevelopmentRuleError):
    """One idempotency key was reused with a different request payload."""


class EligibilityError(AISalesDevelopmentRuleError):
    """A draft cannot enter the queue because one or more hard blocks apply."""


def _text(
    value: object,
    *,
    label: str,
    required: bool = False,
    limit: int = 240,
) -> str:
    text = str(value or "").strip()
    if required and not text:
        raise ValidationError(f"{label}不能为空。")
    if any(character in text for character in ("\x00", "\r")):
        raise ValidationError(f"{label}包含不允许的控制字符。")
    if len(text) > limit:
        raise ValidationError(f"{label}不能超过 {limit} 个字符。")
    return text


def _positive_id(value: object, *, label: str) -> int:
    return _strict_integer(value, label=label, minimum=1)


def _strict_boolean(value: object, *, label: str) -> bool:
    if not isinstance(value, bool):
        raise ValidationError(f"{label}必须是布尔值。")
    return value


def _strict_integer(
    value: object,
    *,
    label: str,
    minimum: int | None = None,
    maximum: int | None = None,
) -> int:
    """Parse an integer without silently truncating floats or accepting booleans."""

    if isinstance(value, bool):
        raise ValidationError(f"{label}必须是整数。")
    if isinstance(value, int):
        result = value
    elif isinstance(value, str) and re.fullmatch(r"[+-]?\d+", value.strip()):
        result = int(value.strip())
    else:
        raise ValidationError(f"{label}必须是整数。")
    if minimum is not None and result < minimum:
        raise ValidationError(f"{label}不能小于 {minimum}。")
    if maximum is not None and result > maximum:
        raise ValidationError(f"{label}不能大于 {maximum}。")
    return result


def _optional_user_id(value: object) -> int | None:
    return None if value in (None, "") else _positive_id(value, label="用户")


def _enum(value: object, *, label: str, allowed: frozenset[str]) -> str:
    text = _text(value, label=label, required=True, limit=80).lower()
    if text not in allowed:
        raise ValidationError(f"{label}不受支持。")
    return text


def _confidence(value: object, *, required: bool = False) -> float | None:
    if value in (None, ""):
        if required:
            raise ValidationError("置信度不能为空。")
        return None
    if isinstance(value, bool):
        raise ValidationError("置信度必须在 0 到 1 之间。")
    try:
        result = float(value)
    except (TypeError, ValueError) as exc:
        raise ValidationError("置信度必须在 0 到 1 之间。") from exc
    if not 0 <= result <= 1:
        raise ValidationError("置信度必须在 0 到 1 之间。")
    return result


def _country_code(value: object, *, required: bool = False) -> str:
    text = _text(value, label="国家代码", required=required, limit=2).upper()
    if text and (len(text) != 2 or not text.isalpha() or not text.isascii()):
        raise ValidationError("国家代码必须是两个英文字母。")
    return text


def _language(value: object) -> str:
    text = _text(value, label="语言", required=True, limit=24)
    if not _LANGUAGE_RE.fullmatch(text):
        raise ValidationError("语言代码格式无效。")
    return text.lower()


def _timestamp(value: object, *, label: str, required: bool = False) -> str | None:
    if value in (None, ""):
        if required:
            raise ValidationError(f"{label}不能为空。")
        return None
    if isinstance(value, datetime):
        moment = value
    else:
        text = _text(value, label=label, required=True, limit=80)
        try:
            moment = datetime.fromisoformat(text.replace("Z", "+00:00"))
        except ValueError as exc:
            raise ValidationError(f"{label}必须是 ISO 日期时间。") from exc
    if moment.tzinfo is None:
        raise ValidationError(f"{label}必须包含时区。")
    return moment.astimezone(timezone.utc).isoformat(timespec="microseconds")


def _string_list(
    values: Sequence[object] | None,
    *,
    label: str,
    item_limit: int = 120,
    count_limit: int = 100,
) -> list[str]:
    if values is None:
        return []
    if isinstance(values, (str, bytes, bytearray)) or not isinstance(values, Sequence):
        raise ValidationError(f"{label}必须是列表。")
    if len(values) > count_limit:
        raise ValidationError(f"{label}最多包含 {count_limit} 项。")
    result: list[str] = []
    seen: set[str] = set()
    for value in values:
        text = _text(value, label=label, required=True, limit=item_limit)
        folded = text.casefold()
        if folded not in seen:
            seen.add(folded)
            result.append(text)
    return result


def _json_dump(value: object, *, limit: int = 64_000) -> str:
    try:
        encoded = json.dumps(value, ensure_ascii=False, separators=(",", ":"), sort_keys=True)
    except (TypeError, ValueError) as exc:
        raise ValidationError("结构化数据不能序列化。") from exc
    if len(encoded.encode("utf-8")) > limit:
        raise ValidationError("结构化数据超过安全大小限制。")
    return encoded


def _canonical_hash(value: object) -> str:
    return hashlib.sha256(_json_dump(value, limit=256_000).encode("utf-8")).hexdigest()


def _idempotency_key(value: object | None) -> str | None:
    if value in (None, ""):
        return None
    text = str(value).strip()
    if not _IDEMPOTENCY_RE.fullmatch(text):
        raise ValidationError("幂等键格式无效。")
    return text


def _normalize_host(host: str) -> str:
    candidate = host.strip().rstrip(".").lower()
    if not candidate:
        raise ValidationError("URL 缺少主机名。")
    try:
        ascii_host = candidate.encode("idna").decode("ascii")
    except UnicodeError as exc:
        raise ValidationError("URL 主机名无效。") from exc
    if ascii_host == "localhost" or ascii_host.endswith(".localhost"):
        raise ValidationError("URL 不能指向本机。")
    try:
        address = ipaddress.ip_address(ascii_host)
    except ValueError:
        labels = ascii_host.split(".")
        if len(ascii_host) > 253 or any(
            not label
            or len(label) > 63
            or label.startswith("-")
            or label.endswith("-")
            or not re.fullmatch(r"[a-z0-9-]+", label)
            for label in labels
        ):
            raise ValidationError("URL 主机名无效。")
    else:
        if (
            address.is_private
            or address.is_loopback
            or address.is_link_local
            or address.is_reserved
            or address.is_multicast
            or address.is_unspecified
        ):
            raise ValidationError("URL 不能指向内网、回环或保留地址。")
    return ascii_host


def normalize_url(value: object, *, root_only: bool = False) -> str:
    raw = _text(value, label="URL", required=True, limit=2048)
    if "://" not in raw:
        raw = f"https://{raw}"
    try:
        parsed = urlsplit(raw)
        host = _normalize_host(parsed.hostname or "")
        port = parsed.port
    except ValueError as exc:
        raise ValidationError("URL 格式无效。") from exc
    scheme = parsed.scheme.lower()
    if scheme not in {"http", "https"}:
        raise ValidationError("URL 只允许 http 或 https。")
    if parsed.username or parsed.password:
        raise ValidationError("URL 不能包含账号或密码。")
    if port is not None and not 1 <= port <= 65535:
        raise ValidationError("URL 端口无效。")
    netloc = host
    if port is not None and not (
        (scheme == "http" and port == 80) or (scheme == "https" and port == 443)
    ):
        netloc = f"{host}:{port}"
    path = "" if root_only else (parsed.path or "")
    query = "" if root_only else (parsed.query or "")
    return urlunsplit((scheme, netloc, path, query, ""))


def normalize_domain(value: object) -> str:
    url = normalize_url(value, root_only=True)
    host = urlsplit(url).hostname or ""
    return host[4:] if host.startswith("www.") else host


def normalize_email(value: object) -> str:
    raw = _text(value, label="邮箱", required=True, limit=254)
    if raw.count("@") != 1 or any(character.isspace() for character in raw):
        raise ValidationError("邮箱格式无效。")
    local, domain = raw.rsplit("@", 1)
    if not local or len(local) > 64 or not _EMAIL_LOCAL_RE.fullmatch(local):
        raise ValidationError("邮箱格式无效。")
    host = _normalize_host(domain)
    if "." not in host:
        raise ValidationError("邮箱域名格式无效。")
    normalized = f"{local.casefold()}@{host}"
    if len(normalized) > 254:
        raise ValidationError("邮箱格式无效。")
    return normalized


def _row(connection, table: str, record_id: int, *, label: str) -> dict[str, Any]:
    allowed = {
        "campaign": "asd_campaigns",
        "company": "asd_companies",
        "contact": "asd_contacts",
        "evidence": "asd_evidence_items",
        "product": "asd_product_profiles",
        "recommendation": "asd_product_recommendations",
        "draft": "asd_email_drafts",
        "outbound": "asd_outbound_messages",
        "suppression": "asd_suppressions",
        "crm_activity": "asd_crm_activities",
    }
    table_name = allowed[table]
    found = connection.execute(
        f"SELECT * FROM {table_name} WHERE id = ?", (record_id,)
    ).fetchone()
    item = row_to_dict(found)
    if item is None:
        raise RecordNotFoundError(f"{label}不存在。")
    return item


class AISalesDevelopmentService:
    """Routes-facing transactional domain service."""

    def __init__(self, store: AISalesDevelopmentStore) -> None:
        self.store = store
        self.store.initialize()

    @classmethod
    def from_runtime(cls, runtime_dir: str | Path) -> "AISalesDevelopmentService":
        return cls(AISalesDevelopmentStore(ai_sales_db_path(runtime_dir)))

    def initialize(self) -> Path:
        return self.store.initialize()

    @staticmethod
    def _audit(
        connection,
        *,
        actor_user_id: int | None,
        action: str,
        target_type: str,
        target_id: int | None,
        details: Mapping[str, object] | None = None,
    ) -> None:
        connection.execute(
            """
            INSERT INTO asd_audit_events(
                actor_user_id, action, target_type, target_id, details_json, created_at
            ) VALUES (?, ?, ?, ?, ?, ?)
            """,
            (
                actor_user_id,
                _text(action, label="审计动作", required=True, limit=100),
                _text(target_type, label="审计对象", required=True, limit=80),
                target_id,
                _json_dump(dict(details or {}), limit=32_000),
                utc_now_iso(),
            ),
        )

    @staticmethod
    def _idempotent_lookup(
        connection,
        *,
        scope: str,
        key: str | None,
        payload: Mapping[str, object],
        target_type: str,
    ) -> dict[str, Any] | None:
        if key is None:
            return None
        digest = _canonical_hash(payload)
        existing = connection.execute(
            """
            SELECT request_hash, target_type, target_id
            FROM asd_idempotency_records
            WHERE scope = ? AND idempotency_key = ?
            """,
            (scope, key),
        ).fetchone()
        if existing is None:
            return None
        if str(existing["request_hash"]) != digest or str(existing["target_type"]) != target_type:
            raise IdempotencyConflictError("幂等键已被不同请求使用。")
        return _row(
            connection,
            target_type,
            int(existing["target_id"]),
            label="幂等请求目标",
        )

    @staticmethod
    def _record_idempotency(
        connection,
        *,
        scope: str,
        key: str | None,
        payload: Mapping[str, object],
        target_type: str,
        target_id: int,
    ) -> None:
        if key is None:
            return
        connection.execute(
            """
            INSERT INTO asd_idempotency_records(
                scope, idempotency_key, request_hash, target_type, target_id, created_at
            ) VALUES (?, ?, ?, ?, ?, ?)
            """,
            (scope, key, _canonical_hash(payload), target_type, target_id, utc_now_iso()),
        )

    @staticmethod
    def _require_link(connection, campaign_id: int, company_id: int) -> None:
        found = connection.execute(
            """
            SELECT 1 FROM asd_campaign_companies
            WHERE campaign_id = ? AND company_id = ?
            """,
            (campaign_id, company_id),
        ).fetchone()
        if found is None:
            raise ValidationError("企业尚未加入该活动。")

    def get_global_pause(self) -> dict[str, Any]:
        return self.store.get_global_pause()

    def set_global_pause(
        self,
        paused: bool,
        reason: str = "",
        actor_user_id: int | None = None,
    ) -> dict[str, Any]:
        actor = _optional_user_id(actor_user_id)
        note = _text(reason, label="全局暂停原因", required=bool(paused), limit=500)
        now = utc_now_iso()
        with self.store.transaction() as connection:
            current = connection.execute(
                "SELECT * FROM asd_settings WHERE singleton_id = 1"
            ).fetchone()
            if current is None:
                raise RuntimeError("全局设置不存在。")
            connection.execute(
                """
                UPDATE asd_settings
                SET global_paused = ?, pause_reason = ?, updated_by_user_id = ?,
                    updated_at = ?, revision = revision + 1
                WHERE singleton_id = 1
                """,
                (1 if paused else 0, note, actor, now),
            )
            self._audit(
                connection,
                actor_user_id=actor,
                action="global_pause.set",
                target_type="settings",
                target_id=1,
                details={"paused": bool(paused), "reason": note},
            )
            result = row_to_dict(
                connection.execute(
                    "SELECT * FROM asd_settings WHERE singleton_id = 1"
                ).fetchone()
            )
        return result or {}

    def create_campaign(
        self,
        *,
        name: str,
        country_code: str,
        target_customer_type: str,
        product_direction: str,
        country_name: str = "",
        target_industry: str = "",
        language: str = "en",
        search_depth: str = "deep",
        score_threshold: int = 70,
        daily_limit: int = 10,
        compliance_status: str = "unconfirmed",
        sender_identity_ready: bool = False,
        budget_available: bool = False,
        owner_user_id: int | None = None,
        created_by_user_id: int | None = None,
        idempotency_key: str | None = None,
    ) -> dict[str, Any]:
        payload: dict[str, object] = {
            "name": _text(name, label="活动名称", required=True, limit=120),
            "country_code": _country_code(country_code, required=True),
            "country_name": _text(country_name, label="国家名称", limit=80),
            "target_customer_type": _text(
                target_customer_type, label="客户类型", required=True, limit=200
            ),
            "target_industry": _text(target_industry, label="目标行业", limit=200),
            "product_direction": _text(
                product_direction, label="产品方向", required=True, limit=300
            ),
            "language": _language(language),
            "search_depth": _enum(
                search_depth, label="搜索深度", allowed=SEARCH_DEPTHS
            ),
            "compliance_status": _enum(
                compliance_status,
                label="合规状态",
                allowed=COMPLIANCE_STATUSES,
            ),
            "sender_identity_ready": _strict_boolean(
                sender_identity_ready, label="发件身份状态"
            ),
            "budget_available": _strict_boolean(
                budget_available, label="预算状态"
            ),
        }
        payload["score_threshold"] = _strict_integer(
            score_threshold, label="评分门槛", minimum=70, maximum=100
        )
        payload["daily_limit"] = _strict_integer(
            daily_limit, label="每日额度", minimum=1, maximum=500
        )
        payload["owner_user_id"] = _optional_user_id(owner_user_id)
        actor = _optional_user_id(created_by_user_id)
        key = _idempotency_key(idempotency_key)
        now = utc_now_iso()
        with self.store.transaction() as connection:
            prior = self._idempotent_lookup(
                connection,
                scope="campaign.create",
                key=key,
                payload=payload,
                target_type="campaign",
            )
            if prior is not None:
                return prior
            cursor = connection.execute(
                """
                INSERT INTO asd_campaigns(
                    name, country_code, country_name, target_customer_type,
                    target_industry, product_direction, language, search_depth,
                    score_threshold, daily_limit, compliance_status,
                    sender_identity_ready, budget_available, owner_user_id,
                    created_by_user_id, updated_by_user_id, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    payload["name"],
                    payload["country_code"],
                    payload["country_name"],
                    payload["target_customer_type"],
                    payload["target_industry"],
                    payload["product_direction"],
                    payload["language"],
                    payload["search_depth"],
                    payload["score_threshold"],
                    payload["daily_limit"],
                    payload["compliance_status"],
                    1 if payload["sender_identity_ready"] else 0,
                    1 if payload["budget_available"] else 0,
                    payload["owner_user_id"],
                    actor,
                    actor,
                    now,
                    now,
                ),
            )
            campaign_id = int(cursor.lastrowid)
            self._record_idempotency(
                connection,
                scope="campaign.create",
                key=key,
                payload=payload,
                target_type="campaign",
                target_id=campaign_id,
            )
            self._audit(
                connection,
                actor_user_id=actor,
                action="campaign.created",
                target_type="campaign",
                target_id=campaign_id,
                details={
                    "name": payload["name"],
                    "country_code": payload["country_code"],
                    "compliance_status": payload["compliance_status"],
                    "sender_identity_ready": payload["sender_identity_ready"],
                    "budget_available": payload["budget_available"],
                },
            )
            result = row_to_dict(
                connection.execute(
                    "SELECT * FROM asd_campaigns WHERE id = ?", (campaign_id,)
                ).fetchone()
            )
        return result or {}

    def get_campaign(self, campaign_id: int) -> dict[str, Any]:
        item = self.store.get_campaign(_positive_id(campaign_id, label="活动"))
        if item is None:
            raise RecordNotFoundError("活动不存在。")
        return item

    def list_campaigns(self, **filters: object) -> list[dict[str, Any]]:
        return self.store.list_campaigns(**filters)

    def update_campaign(
        self,
        campaign_id: int,
        *,
        expected_revision: int | None = None,
        actor_user_id: int | None = None,
        **fields: object,
    ) -> dict[str, Any]:
        campaign_key = _positive_id(campaign_id, label="活动")
        actor = _optional_user_id(actor_user_id)
        allowed = {
            "name",
            "country_code",
            "country_name",
            "target_customer_type",
            "target_industry",
            "product_direction",
            "language",
            "search_depth",
            "score_threshold",
            "daily_limit",
            "compliance_status",
            "sender_identity_ready",
            "budget_available",
            "automation_enabled",
            "owner_user_id",
        }
        unknown = set(fields) - allowed
        if unknown:
            raise ValidationError(f"活动字段不受支持：{', '.join(sorted(unknown))}")
        if not fields:
            return self.get_campaign(campaign_key)
        normalized: dict[str, object] = {}
        for key, value in fields.items():
            if key == "name":
                normalized[key] = _text(value, label="活动名称", required=True, limit=120)
            elif key == "country_code":
                normalized[key] = _country_code(value, required=True)
            elif key == "country_name":
                normalized[key] = _text(value, label="国家名称", limit=80)
            elif key == "target_customer_type":
                normalized[key] = _text(value, label="客户类型", required=True, limit=200)
            elif key == "target_industry":
                normalized[key] = _text(value, label="目标行业", limit=200)
            elif key == "product_direction":
                normalized[key] = _text(value, label="产品方向", required=True, limit=300)
            elif key == "language":
                normalized[key] = _language(value)
            elif key == "search_depth":
                normalized[key] = _enum(value, label="搜索深度", allowed=SEARCH_DEPTHS)
            elif key == "compliance_status":
                normalized[key] = _enum(value, label="合规状态", allowed=COMPLIANCE_STATUSES)
            elif key in {"score_threshold", "daily_limit"}:
                normalized[key] = _strict_integer(
                    value,
                    label="评分门槛" if key == "score_threshold" else "每日额度",
                    minimum=70 if key == "score_threshold" else 1,
                    maximum=100 if key == "score_threshold" else 500,
                )
            elif key in {"sender_identity_ready", "budget_available", "automation_enabled"}:
                normalized[key] = 1 if _strict_boolean(value, label=key) else 0
            elif key == "owner_user_id":
                normalized[key] = _optional_user_id(value)
        with self.store.transaction() as connection:
            current = _row(connection, "campaign", campaign_key, label="活动")
            if current["status"] in {"approved", "running", "completed", "error_stopped"}:
                raise StateTransitionError("请先暂停活动，再修改活动配置。")
            revision = int(current["revision"])
            if expected_revision is not None and int(expected_revision) != revision:
                raise VersionConflictError("活动已被其他请求更新。")
            now = utc_now_iso()
            assignments = [f"{key} = ?" for key in normalized]
            params = list(normalized.values())
            approval_boundary_changed = bool(
                set(normalized) & _CAMPAIGN_APPROVAL_BOUNDARY_FIELDS
            )
            reset_approval = current["status"] == "pending_approval" or (
                current["status"] == "paused" and approval_boundary_changed
            )
            if reset_approval:
                assignments.extend(
                    ["status = 'draft'", "approved_by_user_id = NULL", "approved_at = NULL"]
                )
            assignments.extend(
                ["updated_by_user_id = ?", "updated_at = ?", "revision = revision + 1"]
            )
            params.extend((actor, now, campaign_key, revision))
            cursor = connection.execute(
                f"UPDATE asd_campaigns SET {', '.join(assignments)} "
                "WHERE id = ? AND revision = ?",
                params,
            )
            if cursor.rowcount != 1:
                raise VersionConflictError("活动已被其他请求更新。")
            self._audit(
                connection,
                actor_user_id=actor,
                action="campaign.updated",
                target_type="campaign",
                target_id=campaign_key,
                details={
                    "fields": sorted(normalized),
                    "approval_reset": reset_approval,
                },
            )
            result = row_to_dict(
                connection.execute(
                    "SELECT * FROM asd_campaigns WHERE id = ?", (campaign_key,)
                ).fetchone()
            )
        return result or {}

    def transition_campaign(
        self,
        campaign_id: int,
        target_status: str,
        *,
        actor_user_id: int | None = None,
        reason: str = "",
        expected_revision: int | None = None,
    ) -> dict[str, Any]:
        campaign_key = _positive_id(campaign_id, label="活动")
        target = _enum(target_status, label="活动状态", allowed=CAMPAIGN_STATUSES)
        actor = _optional_user_id(actor_user_id)
        note = _text(reason, label="状态原因", limit=500)
        with self.store.transaction() as connection:
            current = _row(connection, "campaign", campaign_key, label="活动")
            source = str(current["status"])
            if target not in _CAMPAIGN_TRANSITIONS[source]:
                raise StateTransitionError(f"活动不能从 {source} 转换为 {target}。")
            if target in {"paused", "error_stopped"} and not note:
                raise ValidationError("暂停或异常停止必须填写原因。")
            revision = int(current["revision"])
            if expected_revision is not None and int(expected_revision) != revision:
                raise VersionConflictError("活动已被其他请求更新。")
            approved_by = current.get("approved_by_user_id")
            approved_at = current.get("approved_at")
            if target == "approved":
                if source == "pending_approval":
                    approved_by = actor
                    approved_at = utc_now_iso()
                elif not approved_by or not approved_at:
                    raise StateTransitionError(
                        "暂停活动缺少有效审批记录，必须回到草稿后重新提交审批。"
                    )
            if target == "draft":
                approved_by = None
                approved_at = None
            cursor = connection.execute(
                """
                UPDATE asd_campaigns
                SET status = ?, approved_by_user_id = ?, approved_at = ?,
                    paused_reason = ?, updated_by_user_id = ?, updated_at = ?,
                    revision = revision + 1
                WHERE id = ? AND revision = ?
                """,
                (
                    target,
                    approved_by,
                    approved_at,
                    note if target in {"paused", "error_stopped"} else "",
                    actor,
                    utc_now_iso(),
                    campaign_key,
                    revision,
                ),
            )
            if cursor.rowcount != 1:
                raise VersionConflictError("活动已被其他请求更新。")
            self._audit(
                connection,
                actor_user_id=actor,
                action="campaign.transitioned",
                target_type="campaign",
                target_id=campaign_key,
                details={"from": source, "to": target, "reason": note},
            )
            result = row_to_dict(
                connection.execute(
                    "SELECT * FROM asd_campaigns WHERE id = ?", (campaign_key,)
                ).fetchone()
            )
        return result or {}

    def submit_campaign(self, campaign_id: int, **kwargs: object) -> dict[str, Any]:
        return self.transition_campaign(campaign_id, "pending_approval", **kwargs)

    def approve_campaign(self, campaign_id: int, **kwargs: object) -> dict[str, Any]:
        return self.transition_campaign(campaign_id, "approved", **kwargs)

    def pause_campaign(
        self, campaign_id: int, *, reason: str, **kwargs: object
    ) -> dict[str, Any]:
        return self.transition_campaign(campaign_id, "paused", reason=reason, **kwargs)

    def resume_campaign(self, campaign_id: int, **kwargs: object) -> dict[str, Any]:
        campaign = self.get_campaign(campaign_id)
        target = "approved" if campaign.get("approved_at") else "draft"
        return self.transition_campaign(campaign_id, target, **kwargs)

    def upsert_company(
        self,
        *,
        name: str,
        website: str,
        country_code: str = "",
        city: str = "",
        industry: str = "",
        company_type: str = "",
        employee_range: str = "",
        revenue_range: str = "",
        business_summary: str = "",
        notes: str = "",
        assigned_user_id: int | None = None,
        actor_user_id: int | None = None,
        idempotency_key: str | None = None,
    ) -> dict[str, Any]:
        canonical_website = normalize_url(website, root_only=True)
        payload: dict[str, object] = {
            "name": _text(name, label="企业名称", required=True, limit=200),
            "website": canonical_website,
            "normalized_domain": normalize_domain(canonical_website),
            "country_code": _country_code(country_code),
            "city": _text(city, label="城市", limit=120),
            "industry": _text(industry, label="行业", limit=200),
            "company_type": _text(company_type, label="企业类型", limit=120),
            "employee_range": _text(employee_range, label="员工区间", limit=80),
            "revenue_range": _text(revenue_range, label="营收区间", limit=80),
            "business_summary": _text(business_summary, label="业务摘要", limit=4_000),
            "notes": _text(notes, label="备注", limit=4_000),
            "assigned_user_id": _optional_user_id(assigned_user_id),
        }
        actor = _optional_user_id(actor_user_id)
        key = _idempotency_key(idempotency_key)
        now = utc_now_iso()
        with self.store.transaction() as connection:
            prior = self._idempotent_lookup(
                connection,
                scope="company.upsert",
                key=key,
                payload=payload,
                target_type="company",
            )
            if prior is not None:
                prior["was_created"] = False
                return prior
            existing = connection.execute(
                "SELECT * FROM asd_companies WHERE normalized_domain = ?",
                (payload["normalized_domain"],),
            ).fetchone()
            if existing is None:
                cursor = connection.execute(
                    """
                    INSERT INTO asd_companies(
                        name, website, normalized_domain, country_code, city, industry,
                        company_type, employee_range, revenue_range, business_summary,
                        notes, assigned_user_id, created_by_user_id, updated_by_user_id,
                        created_at, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        payload["name"], payload["website"], payload["normalized_domain"],
                        payload["country_code"], payload["city"], payload["industry"],
                        payload["company_type"], payload["employee_range"],
                        payload["revenue_range"], payload["business_summary"],
                        payload["notes"], payload["assigned_user_id"], actor, actor, now, now,
                    ),
                )
                company_id = int(cursor.lastrowid)
                created = True
                action = "company.created"
            else:
                company_id = int(existing["id"])
                connection.execute(
                    """
                    UPDATE asd_companies
                    SET name = ?, website = ?, country_code = ?, city = ?, industry = ?,
                        company_type = ?, employee_range = ?, revenue_range = ?,
                        business_summary = ?, notes = ?, assigned_user_id = ?,
                        updated_by_user_id = ?, updated_at = ?, revision = revision + 1
                    WHERE id = ?
                    """,
                    (
                        payload["name"], payload["website"], payload["country_code"],
                        payload["city"], payload["industry"], payload["company_type"],
                        payload["employee_range"], payload["revenue_range"],
                        payload["business_summary"], payload["notes"],
                        payload["assigned_user_id"], actor, now, company_id,
                    ),
                )
                created = False
                action = "company.domain_merged"
            self._record_idempotency(
                connection,
                scope="company.upsert",
                key=key,
                payload=payload,
                target_type="company",
                target_id=company_id,
            )
            self._audit(
                connection,
                actor_user_id=actor,
                action=action,
                target_type="company",
                target_id=company_id,
                details={"normalized_domain": payload["normalized_domain"]},
            )
            result = row_to_dict(
                connection.execute(
                    "SELECT * FROM asd_companies WHERE id = ?", (company_id,)
                ).fetchone()
            ) or {}
            result["was_created"] = created
        return result

    def get_company(self, company_id: int) -> dict[str, Any]:
        item = self.store.get_company_summary(_positive_id(company_id, label="企业"))
        if item is None:
            raise RecordNotFoundError("企业不存在。")
        return item

    def get_company_summary(self, company_id: int) -> dict[str, Any]:
        return self.get_company(company_id)

    def get_company_by_domain(self, value: object) -> dict[str, Any] | None:
        """Return the canonical company for a URL/domain without mutating it."""

        return self.store.get_company_by_domain(normalize_domain(value))

    def list_companies(self, **filters: object) -> list[dict[str, Any]]:
        return self.store.list_company_summaries(**filters)

    def list_company_summaries(self, **filters: object) -> list[dict[str, Any]]:
        return self.list_companies(**filters)

    def link_company_to_campaign(
        self,
        *,
        campaign_id: int,
        company_id: int,
        discovery_source: str = "manual",
        owner_user_id: int | None = None,
        actor_user_id: int | None = None,
    ) -> dict[str, Any]:
        campaign_key = _positive_id(campaign_id, label="活动")
        company_key = _positive_id(company_id, label="企业")
        source = _text(discovery_source, label="发现来源", required=True, limit=80)
        owner = _optional_user_id(owner_user_id)
        actor = _optional_user_id(actor_user_id)
        now = utc_now_iso()
        with self.store.transaction() as connection:
            _row(connection, "campaign", campaign_key, label="活动")
            _row(connection, "company", company_key, label="企业")
            connection.execute(
                """
                INSERT INTO asd_campaign_companies(
                    campaign_id, company_id, discovery_source, owner_user_id,
                    created_by_user_id, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(campaign_id, company_id) DO UPDATE SET
                    discovery_source = excluded.discovery_source,
                    owner_user_id = COALESCE(excluded.owner_user_id, asd_campaign_companies.owner_user_id),
                    updated_at = excluded.updated_at,
                    revision = asd_campaign_companies.revision + 1
                """,
                (campaign_key, company_key, source, owner, actor, now, now),
            )
            self._audit(
                connection,
                actor_user_id=actor,
                action="campaign.company_linked",
                target_type="company",
                target_id=company_key,
                details={"campaign_id": campaign_key, "discovery_source": source},
            )
            result = row_to_dict(
                connection.execute(
                    """
                    SELECT * FROM asd_campaign_companies
                    WHERE campaign_id = ? AND company_id = ?
                    """,
                    (campaign_key, company_key),
                ).fetchone()
            )
        return result or {}

    def _write_company_profile_in_connection(
        self,
        connection,
        *,
        company_id: int,
        summary: str,
        structured: object,
        encoded: str,
        confidence: float | None,
        provider_name: str,
        model_name: str,
        actor_user_id: int | None,
        expected_revision: int | None,
    ) -> dict[str, Any]:
        current = _row(connection, "company", company_id, label="企业")
        if provider_name or model_name:
            if not isinstance(structured, Mapping):
                raise ValidationError("AI 企业画像必须是带证据引用的结构化对象。")
            raw_evidence = structured.get("evidence_ids")
            if not isinstance(raw_evidence, Sequence) or isinstance(
                raw_evidence, (str, bytes, bytearray)
            ):
                raise ValidationError("AI 企业画像必须提供 evidence_ids。")
            validated_evidence = self._validate_evidence_ids(
                connection, company_id, list(raw_evidence)
            )
            self._require_source_evidence(
                connection,
                company_id=company_id,
                evidence_ids=validated_evidence,
                label="AI 企业画像",
            )
        revision = int(current["revision"])
        if (
            expected_revision is not None
            and _strict_integer(expected_revision, label="企业画像版本", minimum=1)
            != revision
        ):
            raise VersionConflictError("企业画像已被其他请求更新。")
        cursor = connection.execute(
            """
            UPDATE asd_companies
            SET profile_summary = ?, ai_inferences_json = ?, profile_confidence = ?,
                profile_provider = ?, profile_model = ?, updated_by_user_id = ?,
                updated_at = ?, revision = revision + 1
            WHERE id = ? AND revision = ?
            """,
            (
                summary, encoded, confidence, provider_name, model_name, actor_user_id,
                utc_now_iso(), company_id, revision,
            ),
        )
        if cursor.rowcount != 1:
            raise VersionConflictError("企业画像已被其他请求更新。")
        self._audit(
            connection,
            actor_user_id=actor_user_id,
            action="company.profile_updated",
            target_type="company",
            target_id=company_id,
            details={"provider": provider_name, "model": model_name},
        )
        return row_to_dict(
            connection.execute(
                "SELECT * FROM asd_companies WHERE id = ?", (company_id,)
            ).fetchone()
        ) or {}

    def update_company_profile(
        self,
        company_id: int,
        *,
        profile_summary: str,
        ai_inferences: Mapping[str, object] | Sequence[object] | None = None,
        confidence: float | None = None,
        provider: str = "",
        model: str = "",
        actor_user_id: int | None = None,
        expected_revision: int | None = None,
    ) -> dict[str, Any]:
        company_key = _positive_id(company_id, label="企业")
        summary = _text(profile_summary, label="企业画像", required=True, limit=12_000)
        if ai_inferences is None:
            structured: object = {}
        elif isinstance(ai_inferences, Mapping):
            structured = dict(ai_inferences)
        elif isinstance(ai_inferences, Sequence) and not isinstance(
            ai_inferences, (str, bytes, bytearray)
        ):
            structured = list(ai_inferences)
        else:
            raise ValidationError("AI 推断必须是结构化对象或列表。")
        encoded = _json_dump(structured, limit=48_000)
        score = _confidence(confidence)
        provider_name = _text(provider, label="AI 提供方", limit=80)
        model_name = _text(model, label="AI 模型", limit=120)
        actor = _optional_user_id(actor_user_id)
        with self.store.transaction() as connection:
            return self._write_company_profile_in_connection(
                connection,
                company_id=company_key,
                summary=summary,
                structured=structured,
                encoded=encoded,
                confidence=score,
                provider_name=provider_name,
                model_name=model_name,
                actor_user_id=actor,
                expected_revision=expected_revision,
            )

    def upsert_contact(
        self,
        *,
        company_id: int,
        email: str,
        name: str = "",
        title: str = "",
        department: str = "",
        contact_type: str = "named",
        verification_status: str = "unverified",
        source_url: str = "",
        phone: str = "",
        is_primary: bool = False,
        actor_user_id: int | None = None,
        idempotency_key: str | None = None,
    ) -> dict[str, Any]:
        company_key = _positive_id(company_id, label="企业")
        normalized = normalize_email(email)
        raw_source = _text(source_url, label="联系人来源", limit=2048)
        payload: dict[str, object] = {
            "company_id": company_key,
            "email": normalized,
            "normalized_email": normalized,
            "name": _text(name, label="联系人姓名", limit=120),
            "title": _text(title, label="职位", limit=160),
            "department": _text(department, label="部门", limit=120),
            "contact_type": _enum(contact_type, label="联系人类型", allowed=CONTACT_TYPES),
            "verification_status": _enum(
                verification_status,
                label="邮箱验证状态",
                allowed=CONTACT_VERIFICATION_STATUSES,
            ),
            "source_url": normalize_url(raw_source) if raw_source else "",
            "phone": _text(phone, label="电话", limit=80),
            "is_primary": bool(is_primary),
        }
        actor = _optional_user_id(actor_user_id)
        key = _idempotency_key(idempotency_key)
        now = utc_now_iso()
        with self.store.transaction() as connection:
            _row(connection, "company", company_key, label="企业")
            prior = self._idempotent_lookup(
                connection,
                scope="contact.upsert",
                key=key,
                payload=payload,
                target_type="contact",
            )
            if prior is not None:
                prior["was_created"] = False
                return prior
            existing = connection.execute(
                "SELECT * FROM asd_contacts WHERE normalized_email = ?", (normalized,)
            ).fetchone()
            if existing is not None and int(existing["company_id"]) != company_key:
                raise ValidationError("该邮箱已归属于另一家企业，请先处理企业去重。")
            if payload["is_primary"]:
                connection.execute(
                    "UPDATE asd_contacts SET is_primary = 0 WHERE company_id = ?",
                    (company_key,),
                )
            if existing is None:
                cursor = connection.execute(
                    """
                    INSERT INTO asd_contacts(
                        company_id, name, title, department, email, normalized_email,
                        contact_type, verification_status, source_url, phone, is_primary,
                        created_by_user_id, updated_by_user_id, created_at, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        company_key, payload["name"], payload["title"], payload["department"],
                        payload["email"], normalized, payload["contact_type"],
                        payload["verification_status"], payload["source_url"], payload["phone"],
                        1 if payload["is_primary"] else 0, actor, actor, now, now,
                    ),
                )
                contact_id = int(cursor.lastrowid)
                created = True
            else:
                contact_id = int(existing["id"])
                connection.execute(
                    """
                    UPDATE asd_contacts
                    SET name = ?, title = ?, department = ?, contact_type = ?,
                        verification_status = ?, source_url = ?, phone = ?, is_primary = ?,
                        updated_by_user_id = ?, updated_at = ?, revision = revision + 1
                    WHERE id = ?
                    """,
                    (
                        payload["name"], payload["title"], payload["department"],
                        payload["contact_type"], payload["verification_status"],
                        payload["source_url"], payload["phone"],
                        1 if payload["is_primary"] else 0, actor, now, contact_id,
                    ),
                )
                created = False
            self._record_idempotency(
                connection,
                scope="contact.upsert",
                key=key,
                payload=payload,
                target_type="contact",
                target_id=contact_id,
            )
            self._audit(
                connection,
                actor_user_id=actor,
                action="contact.created" if created else "contact.email_merged",
                target_type="contact",
                target_id=contact_id,
                details={"company_id": company_key, "email": normalized},
            )
            result = row_to_dict(
                connection.execute(
                    "SELECT * FROM asd_contacts WHERE id = ?", (contact_id,)
                ).fetchone()
            ) or {}
            result["was_created"] = created
        return result

    def list_contacts(
        self,
        *,
        company_id: int | None = None,
        verification_status: str | None = None,
        limit: int = 200,
    ) -> list[dict[str, Any]]:
        return self.store.list_contacts(
            company_id=company_id,
            verification_status=verification_status,
            limit=limit,
        )

    def add_evidence(
        self,
        *,
        company_id: int,
        source_url: str,
        supported_field: str,
        excerpt: str,
        title: str = "",
        fact_kind: str = "source_fact",
        source_kind: str = "manual",
        credibility: str = "medium",
        observed_at: str | None = None,
        has_conflict: bool = False,
        actor_user_id: int | None = None,
        idempotency_key: str | None = None,
    ) -> dict[str, Any]:
        company_key = _positive_id(company_id, label="企业")
        canonical_url = normalize_url(source_url)
        evidence_excerpt = _text(excerpt, label="证据摘录", required=True, limit=4_000)
        payload: dict[str, object] = {
            "company_id": company_key,
            "source_url": canonical_url,
            "canonical_url": canonical_url,
            "title": _text(title, label="来源标题", limit=300),
            "supported_field": _text(
                supported_field, label="支持字段", required=True, limit=120
            ),
            "excerpt": evidence_excerpt,
            "excerpt_hash": hashlib.sha256(evidence_excerpt.encode("utf-8")).hexdigest(),
            "fact_kind": _enum(fact_kind, label="事实类型", allowed=FACT_KINDS),
            "source_kind": _enum(source_kind, label="来源类型", allowed=SOURCE_KINDS),
            "credibility": _enum(
                credibility, label="证据可信度", allowed=CREDIBILITY_LEVELS
            ),
            "observed_at": _timestamp(
                observed_at, label="观察时间"
            ) or utc_now_iso(),
            "has_conflict": bool(has_conflict),
        }
        actor = _optional_user_id(actor_user_id)
        key = _idempotency_key(idempotency_key)
        with self.store.transaction() as connection:
            _row(connection, "company", company_key, label="企业")
            prior = self._idempotent_lookup(
                connection,
                scope="evidence.add",
                key=key,
                payload=payload,
                target_type="evidence",
            )
            if prior is not None:
                prior["was_created"] = False
                return prior
            existing = connection.execute(
                """
                SELECT * FROM asd_evidence_items
                WHERE company_id = ? AND canonical_url = ?
                  AND supported_field = ? AND excerpt_hash = ?
                """,
                (
                    company_key, canonical_url, payload["supported_field"],
                    payload["excerpt_hash"],
                ),
            ).fetchone()
            if existing is None:
                cursor = connection.execute(
                    """
                    INSERT INTO asd_evidence_items(
                        company_id, source_url, canonical_url, title, supported_field,
                        excerpt, excerpt_hash, fact_kind, source_kind, credibility,
                        observed_at, has_conflict, created_by_user_id, created_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        company_key, canonical_url, canonical_url, payload["title"],
                        payload["supported_field"], evidence_excerpt, payload["excerpt_hash"],
                        payload["fact_kind"], payload["source_kind"], payload["credibility"],
                        payload["observed_at"], 1 if payload["has_conflict"] else 0,
                        actor, utc_now_iso(),
                    ),
                )
                evidence_id = int(cursor.lastrowid)
                created = True
            else:
                evidence_id = int(existing["id"])
                created = False
            if payload["has_conflict"]:
                connection.execute(
                    """
                    UPDATE asd_companies
                    SET evidence_conflict = 1, updated_by_user_id = ?, updated_at = ?,
                        revision = revision + 1
                    WHERE id = ? AND evidence_conflict = 0
                    """,
                    (actor, utc_now_iso(), company_key),
                )
            self._record_idempotency(
                connection,
                scope="evidence.add",
                key=key,
                payload=payload,
                target_type="evidence",
                target_id=evidence_id,
            )
            if created:
                self._audit(
                    connection,
                    actor_user_id=actor,
                    action="evidence.created",
                    target_type="evidence",
                    target_id=evidence_id,
                    details={"company_id": company_key, "fact_kind": payload["fact_kind"]},
                )
            result = row_to_dict(
                connection.execute(
                    "SELECT * FROM asd_evidence_items WHERE id = ?", (evidence_id,)
                ).fetchone()
            ) or {}
            result["was_created"] = created
        return result

    def list_evidence(
        self,
        *,
        company_id: int | None = None,
        fact_kind: str | None = None,
        limit: int = 500,
    ) -> list[dict[str, Any]]:
        return self.store.list_evidence(
            company_id=company_id, fact_kind=fact_kind, limit=limit
        )

    @staticmethod
    def _validate_evidence_ids(connection, company_id: int, evidence_ids: Sequence[int]) -> list[int]:
        if len(evidence_ids) > 100:
            raise ValidationError("证据引用最多 100 项。")
        normalized: list[int] = []
        seen: set[int] = set()
        for raw in evidence_ids:
            evidence_id = _positive_id(raw, label="证据")
            if evidence_id in seen:
                continue
            seen.add(evidence_id)
            found = connection.execute(
                "SELECT 1 FROM asd_evidence_items WHERE id = ? AND company_id = ?",
                (evidence_id, company_id),
            ).fetchone()
            if found is None:
                raise ValidationError("证据不存在或不属于当前企业。")
            normalized.append(evidence_id)
        return normalized

    @staticmethod
    def _require_source_evidence(
        connection,
        *,
        company_id: int,
        evidence_ids: Sequence[int],
        label: str,
    ) -> None:
        """Fail closed unless cited evidence contains a source or human-confirmed fact."""

        if not evidence_ids:
            raise ValidationError(f"{label}至少需要引用一条来源证据。")
        placeholders = ",".join("?" for _ in evidence_ids)
        found = connection.execute(
            f"""
            SELECT 1
            FROM asd_evidence_items
            WHERE company_id = ? AND id IN ({placeholders})
              AND fact_kind IN ('source_fact', 'human_confirmed')
            LIMIT 1
            """,
            (company_id, *evidence_ids),
        ).fetchone()
        if found is None:
            raise ValidationError(f"{label}至少需要引用一条来源证据。")

    def _write_company_score_in_connection(
        self,
        connection,
        *,
        campaign_id: int,
        company_id: int,
        normalized_scores: Mapping[str, int],
        explanation: str,
        score_confidence: float | None,
        evidence_ids: Sequence[int],
        rules_version: str,
        provider_name: str,
        model_name: str,
        actor_user_id: int | None,
    ) -> dict[str, Any]:
        campaign = _row(connection, "campaign", campaign_id, label="活动")
        _row(connection, "company", company_id, label="企业")
        self._require_link(connection, campaign_id, company_id)
        validated_evidence = self._validate_evidence_ids(
            connection, company_id, list(evidence_ids)
        )
        if provider_name or model_name:
            self._require_source_evidence(
                connection,
                company_id=company_id,
                evidence_ids=validated_evidence,
                label="AI 评分",
            )
        previous = connection.execute(
            """
            SELECT COALESCE(MAX(score_revision), 0)
            FROM asd_company_scores
            WHERE campaign_id = ? AND company_id = ?
            """,
            (campaign_id, company_id),
        ).fetchone()
        next_revision = int(previous[0]) + 1
        connection.execute(
            """
            UPDATE asd_company_scores SET is_current = 0
            WHERE campaign_id = ? AND company_id = ? AND is_current = 1
            """,
            (campaign_id, company_id),
        )
        total = sum(normalized_scores.values())
        cursor = connection.execute(
            """
            INSERT INTO asd_company_scores(
                campaign_id, company_id, icp_fit, product_fit,
                procurement_likelihood, business_strength, contact_reliability,
                evidence_sufficiency, compliance_suitability, total_score,
                rationale, confidence, evidence_ids_json, rules_version,
                provider, model, score_revision, created_by_user_id, created_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                campaign_id, company_id, normalized_scores["icp_fit"],
                normalized_scores["product_fit"],
                normalized_scores["procurement_likelihood"],
                normalized_scores["business_strength"],
                normalized_scores["contact_reliability"],
                normalized_scores["evidence_sufficiency"],
                normalized_scores["compliance_suitability"], total, explanation,
                score_confidence, _json_dump(validated_evidence), rules_version,
                provider_name, model_name, next_revision, actor_user_id, utc_now_iso(),
            ),
        )
        score_id = int(cursor.lastrowid)
        effective_threshold = max(70, int(campaign["score_threshold"]))
        link_status = "qualified" if total >= effective_threshold else "scored"
        connection.execute(
            """
            UPDATE asd_campaign_companies
            SET status = ?, updated_at = ?, revision = revision + 1
            WHERE campaign_id = ? AND company_id = ?
            """,
            (link_status, utc_now_iso(), campaign_id, company_id),
        )
        self._audit(
            connection,
            actor_user_id=actor_user_id,
            action="company.scored",
            target_type="company",
            target_id=company_id,
            details={
                "campaign_id": campaign_id,
                "score_id": score_id,
                "total_score": total,
                "rules_version": rules_version,
            },
        )
        return row_to_dict(
            connection.execute(
                "SELECT * FROM asd_company_scores WHERE id = ?", (score_id,)
            ).fetchone()
        ) or {}

    def score_company(
        self,
        campaign_id: int,
        company_id: int,
        *,
        scores: Mapping[str, object],
        rationale: str = "",
        confidence: float | None = None,
        evidence_ids: Sequence[int] = (),
        rules_version: str = "v1",
        provider: str = "",
        model: str = "",
        actor_user_id: int | None = None,
    ) -> dict[str, Any]:
        campaign_key = _positive_id(campaign_id, label="活动")
        company_key = _positive_id(company_id, label="企业")
        if not isinstance(scores, Mapping):
            raise ValidationError("评分必须是七维结构化对象。")
        if set(scores) != set(SCORE_DIMENSIONS):
            raise ValidationError("评分必须完整包含七个固定维度，且不能增加未知维度。")
        normalized_scores: dict[str, int] = {}
        for dimension, maximum in SCORE_DIMENSIONS.items():
            normalized_scores[dimension] = _strict_integer(
                scores[dimension],
                label=f"{dimension} 评分",
                minimum=0,
                maximum=maximum,
            )
        explanation = _text(rationale, label="评分理由", limit=8_000)
        score_confidence = _confidence(confidence)
        version = _text(rules_version, label="评分规则版本", required=True, limit=80)
        provider_name = _text(provider, label="评分提供方", limit=80)
        model_name = _text(model, label="评分模型", limit=120)
        actor = _optional_user_id(actor_user_id)
        with self.store.transaction() as connection:
            return self._write_company_score_in_connection(
                connection,
                campaign_id=campaign_key,
                company_id=company_key,
                normalized_scores=normalized_scores,
                explanation=explanation,
                score_confidence=score_confidence,
                evidence_ids=evidence_ids,
                rules_version=version,
                provider_name=provider_name,
                model_name=model_name,
                actor_user_id=actor,
            )

    def get_current_score(self, campaign_id: int, company_id: int) -> dict[str, Any] | None:
        return self.store.get_current_score(
            _positive_id(campaign_id, label="活动"),
            _positive_id(company_id, label="企业"),
        )

    def list_scores(self, **filters: object) -> list[dict[str, Any]]:
        return self.store.list_scores(**filters)

    def upsert_product_profile(
        self,
        *,
        product_code: str,
        name_zh: str = "",
        name_en: str = "",
        external_product_id: int | None = None,
        category: str = "",
        keywords: Sequence[str] = (),
        exclude_words: Sequence[str] = (),
        target_industries: Sequence[str] = (),
        customer_types: Sequence[str] = (),
        use_cases: Sequence[str] = (),
        specs: str = "",
        moq: str = "",
        lead_time: str = "",
        certifications: str = "",
        sales_countries: Sequence[str] = (),
        description: str = "",
        review_status: str = "draft",
        actor_user_id: int | None = None,
        idempotency_key: str | None = None,
    ) -> dict[str, Any]:
        code = _text(product_code, label="产品编号", required=True, limit=120)
        external_id = (
            None
            if external_product_id in (None, "")
            else _positive_id(external_product_id, label="产品库产品")
        )
        country_values = [_country_code(value, required=True) for value in sales_countries]
        payload: dict[str, object] = {
            "product_code": code,
            "name_zh": _text(name_zh, label="产品中文名", limit=200),
            "name_en": _text(name_en, label="产品英文名", limit=200),
            "external_product_id": external_id,
            "category": _text(category, label="产品类别", limit=120),
            "keywords": _string_list(keywords, label="产品关键词"),
            "exclude_words": _string_list(exclude_words, label="排除词"),
            "target_industries": _string_list(target_industries, label="目标行业"),
            "customer_types": _string_list(customer_types, label="客户类型"),
            "use_cases": _string_list(use_cases, label="应用场景", item_limit=240),
            "specs": _text(specs, label="规格", limit=4_000),
            "moq": _text(moq, label="MOQ", limit=200),
            "lead_time": _text(lead_time, label="交期", limit=200),
            "certifications": _text(certifications, label="认证", limit=1_000),
            "sales_countries": list(dict.fromkeys(country_values)),
            "description": _text(description, label="产品说明", limit=8_000),
            "review_status": _enum(
                review_status, label="产品审核状态", allowed=PRODUCT_REVIEW_STATUSES
            ),
        }
        if not payload["name_zh"] and not payload["name_en"]:
            raise ValidationError("产品中文名和英文名至少填写一项。")
        actor = _optional_user_id(actor_user_id)
        key = _idempotency_key(idempotency_key)
        now = utc_now_iso()
        with self.store.transaction() as connection:
            prior = self._idempotent_lookup(
                connection,
                scope="product.upsert",
                key=key,
                payload=payload,
                target_type="product",
            )
            if prior is not None:
                prior["was_created"] = False
                return prior
            existing = connection.execute(
                "SELECT * FROM asd_product_profiles WHERE product_code = ?", (code,)
            ).fetchone()
            if external_id is not None:
                by_external = connection.execute(
                    "SELECT * FROM asd_product_profiles WHERE external_product_id = ?",
                    (external_id,),
                ).fetchone()
                if by_external is not None and (
                    existing is None or int(by_external["id"]) != int(existing["id"])
                ):
                    raise ValidationError("该产品库产品已关联另一条外贸产品档案。")
            approved_by = actor if payload["review_status"] == "approved" else None
            approved_at = now if payload["review_status"] == "approved" else None
            values = (
                external_id, code, payload["name_zh"], payload["name_en"], payload["category"],
                _json_dump(payload["keywords"]), _json_dump(payload["exclude_words"]),
                _json_dump(payload["target_industries"]), _json_dump(payload["customer_types"]),
                _json_dump(payload["use_cases"]), payload["specs"], payload["moq"],
                payload["lead_time"], payload["certifications"],
                _json_dump(payload["sales_countries"]), payload["description"],
                payload["review_status"], approved_by, approved_at,
            )
            if existing is None:
                cursor = connection.execute(
                    """
                    INSERT INTO asd_product_profiles(
                        external_product_id, product_code, name_zh, name_en, category,
                        keywords_json, exclude_words_json, target_industries_json,
                        customer_types_json, use_cases_json, specs, moq, lead_time,
                        certifications, sales_countries_json, description, review_status,
                        approved_by_user_id, approved_at, created_by_user_id,
                        updated_by_user_id, created_at, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (*values, actor, actor, now, now),
                )
                product_id = int(cursor.lastrowid)
                created = True
            else:
                product_id = int(existing["id"])
                connection.execute(
                    """
                    UPDATE asd_product_profiles
                    SET external_product_id = ?, product_code = ?, name_zh = ?, name_en = ?,
                        category = ?, keywords_json = ?, exclude_words_json = ?,
                        target_industries_json = ?, customer_types_json = ?, use_cases_json = ?,
                        specs = ?, moq = ?, lead_time = ?, certifications = ?,
                        sales_countries_json = ?, description = ?, review_status = ?,
                        approved_by_user_id = ?, approved_at = ?,
                        profile_version = profile_version + 1, updated_by_user_id = ?,
                        updated_at = ?, revision = revision + 1
                    WHERE id = ?
                    """,
                    (*values, actor, now, product_id),
                )
                created = False
            self._record_idempotency(
                connection,
                scope="product.upsert",
                key=key,
                payload=payload,
                target_type="product",
                target_id=product_id,
            )
            self._audit(
                connection,
                actor_user_id=actor,
                action="product.created" if created else "product.updated",
                target_type="product",
                target_id=product_id,
                details={"review_status": payload["review_status"]},
            )
            result = row_to_dict(
                connection.execute(
                    "SELECT * FROM asd_product_profiles WHERE id = ?", (product_id,)
                ).fetchone()
            ) or {}
            result["was_created"] = created
        return result

    def review_product(
        self,
        product_profile_id: int,
        *,
        approved: bool | None = None,
        review_status: str | None = None,
        actor_user_id: int | None = None,
        expected_revision: int | None = None,
    ) -> dict[str, Any]:
        product_id = _positive_id(product_profile_id, label="产品")
        actor = _optional_user_id(actor_user_id)
        if review_status is not None:
            status = _enum(
                review_status,
                label="产品审核状态",
                allowed=PRODUCT_REVIEW_STATUSES,
            )
            if status not in {"approved", "draft", "disabled"}:
                raise ValidationError("审核操作只能批准、退回草稿或停用产品。")
        elif approved is not None:
            status = "approved" if approved else "draft"
        else:
            raise ValidationError("必须提供产品审核结果。")
        with self.store.transaction() as connection:
            current = _row(connection, "product", product_id, label="产品")
            revision = int(current["revision"])
            if expected_revision is not None and int(expected_revision) != revision:
                raise VersionConflictError("产品档案已被其他请求更新。")
            now = utc_now_iso()
            cursor = connection.execute(
                """
                UPDATE asd_product_profiles
                SET review_status = ?, approved_by_user_id = ?, approved_at = ?,
                    updated_by_user_id = ?, updated_at = ?, revision = revision + 1
                WHERE id = ? AND revision = ?
                """,
                (status, actor if status == "approved" else None,
                 now if status == "approved" else None,
                 actor, now, product_id, revision),
            )
            if cursor.rowcount != 1:
                raise VersionConflictError("产品档案已被其他请求更新。")
            self._audit(
                connection,
                actor_user_id=actor,
                action="product.reviewed",
                target_type="product",
                target_id=product_id,
                details={"review_status": status},
            )
            result = row_to_dict(
                connection.execute(
                    "SELECT * FROM asd_product_profiles WHERE id = ?", (product_id,)
                ).fetchone()
            )
        return result or {}

    def get_product_profile(self, product_profile_id: int) -> dict[str, Any]:
        item = self.store.get_product_profile(_positive_id(product_profile_id, label="产品"))
        if item is None:
            raise RecordNotFoundError("产品档案不存在。")
        return item

    def get_product_profile_by_code(self, code: object) -> dict[str, Any] | None:
        """Look up a trimmed product code case-insensitively without mutation."""

        normalized = _text(code, label="产品编号", required=True, limit=120)
        return self.store.get_product_profile_by_code(normalized)

    def list_product_profiles(self, **filters: object) -> list[dict[str, Any]]:
        return self.store.list_product_profiles(**filters)

    def _save_recommendation_in_connection(
        self,
        connection,
        *,
        payload: Mapping[str, object],
        evidence_ids: Sequence[int],
        actor_user_id: int | None,
        idempotency_key: str | None = None,
    ) -> dict[str, Any]:
        mutable_payload = dict(payload)
        campaign_id = int(mutable_payload["campaign_id"])
        company_id = int(mutable_payload["company_id"])
        product_id = int(mutable_payload["product_profile_id"])
        _row(connection, "campaign", campaign_id, label="活动")
        _row(connection, "company", company_id, label="企业")
        self._require_link(connection, campaign_id, company_id)
        product = _row(connection, "product", product_id, label="产品")
        if product["review_status"] != "approved":
            raise ValidationError("未审核产品不能用于推荐。")
        validated_evidence = self._validate_evidence_ids(
            connection, company_id, list(evidence_ids)
        )
        self._require_source_evidence(
            connection,
            company_id=company_id,
            evidence_ids=validated_evidence,
            label="产品推荐",
        )
        mutable_payload["evidence_ids"] = validated_evidence
        mutable_payload["product_profile_version"] = int(product["profile_version"])
        prior = self._idempotent_lookup(
            connection,
            scope="recommendation.create",
            key=idempotency_key,
            payload=mutable_payload,
            target_type="recommendation",
        )
        if prior is not None:
            return prior
        now = utc_now_iso()
        connection.execute(
            """
            INSERT INTO asd_product_recommendations(
                campaign_id, company_id, product_profile_id,
                product_profile_version, reason, confidence, evidence_ids_json,
                missing_information, status, created_by_user_id, created_at, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(campaign_id, company_id, product_profile_id, product_profile_version)
            DO UPDATE SET reason = excluded.reason, confidence = excluded.confidence,
                evidence_ids_json = excluded.evidence_ids_json,
                missing_information = excluded.missing_information,
                status = excluded.status, updated_at = excluded.updated_at,
                revision = asd_product_recommendations.revision + 1
            """,
            (
                campaign_id, company_id, product_id,
                mutable_payload["product_profile_version"], mutable_payload["reason"],
                mutable_payload["confidence"], _json_dump(validated_evidence),
                mutable_payload["missing_information"], mutable_payload["status"],
                actor_user_id, now, now,
            ),
        )
        recommendation = connection.execute(
            """
            SELECT * FROM asd_product_recommendations
            WHERE campaign_id = ? AND company_id = ? AND product_profile_id = ?
              AND product_profile_version = ?
            """,
            (
                campaign_id,
                company_id,
                product_id,
                mutable_payload["product_profile_version"],
            ),
        ).fetchone()
        recommendation_id = int(recommendation["id"])
        self._record_idempotency(
            connection,
            scope="recommendation.create",
            key=idempotency_key,
            payload=mutable_payload,
            target_type="recommendation",
            target_id=recommendation_id,
        )
        self._audit(
            connection,
            actor_user_id=actor_user_id,
            action="recommendation.saved",
            target_type="recommendation",
            target_id=recommendation_id,
            details={
                "campaign_id": campaign_id,
                "company_id": company_id,
                "product_profile_id": product_id,
            },
        )
        return row_to_dict(recommendation) or {}

    def create_recommendation(
        self,
        *,
        campaign_id: int,
        company_id: int,
        product_profile_id: int,
        reason: str,
        confidence: float,
        evidence_ids: Sequence[int] = (),
        missing_information: str = "",
        status: str = "suggested",
        actor_user_id: int | None = None,
        idempotency_key: str | None = None,
    ) -> dict[str, Any]:
        campaign_key = _positive_id(campaign_id, label="活动")
        company_key = _positive_id(company_id, label="企业")
        product_key = _positive_id(product_profile_id, label="产品")
        payload: dict[str, object] = {
            "campaign_id": campaign_key,
            "company_id": company_key,
            "product_profile_id": product_key,
            "reason": _text(reason, label="推荐理由", required=True, limit=8_000),
            "confidence": _confidence(confidence, required=True),
            "missing_information": _text(
                missing_information, label="缺失信息", limit=4_000
            ),
            "status": _enum(
                status, label="推荐状态", allowed=RECOMMENDATION_STATUSES
            ),
        }
        actor = _optional_user_id(actor_user_id)
        key = _idempotency_key(idempotency_key)
        with self.store.transaction() as connection:
            return self._save_recommendation_in_connection(
                connection,
                payload=payload,
                evidence_ids=evidence_ids,
                actor_user_id=actor,
                idempotency_key=key,
            )

    def list_recommendations(
        self,
        *,
        company_id: int | None = None,
        campaign_id: int | None = None,
        status: str | None = None,
        limit: int = 200,
    ) -> list[dict[str, Any]]:
        return self.store.list_recommendations(
            company_id=company_id,
            campaign_id=campaign_id,
            status=status,
            limit=limit,
        )

    @staticmethod
    def _draft_payload(
        *,
        campaign_id: int,
        company_id: int,
        contact_id: int,
        sequence_day: object,
        subject: object,
        body: object,
        language: object,
        recommendation_id: int | None,
        evidence_ids: Sequence[int],
        locked_sections: Sequence[str],
        generation_source: object,
        status: object,
    ) -> dict[str, object]:
        normalized_day = _strict_integer(sequence_day, label="邮件序列日期")
        if normalized_day not in SEQUENCE_DAYS:
            raise ValidationError("邮件序列日期必须是 0、3、7、14。")
        return {
            "campaign_id": campaign_id,
            "company_id": company_id,
            "contact_id": contact_id,
            "sequence_day": normalized_day,
            "subject": _text(subject, label="邮件主题", required=True, limit=300),
            "body": _text(body, label="邮件正文", required=True, limit=30_000),
            "language": _language(language),
            "recommendation_id": recommendation_id,
            "evidence_ids": list(evidence_ids),
            "locked_sections": _string_list(
                locked_sections,
                label="人工锁定段落",
                item_limit=4_000,
                count_limit=50,
            ),
            "generation_source": _enum(
                generation_source,
                label="草稿生成来源",
                allowed=EMAIL_GENERATION_SOURCES,
            ),
            "status": _enum(status, label="草稿状态", allowed=EMAIL_DRAFT_STATUSES),
        }

    def _save_email_draft_in_connection(
        self,
        connection,
        *,
        payload: dict[str, object],
        actor_user_id: int | None,
        expected_revision: int | None,
    ) -> dict[str, Any]:
        campaign_id = int(payload["campaign_id"])
        company_id = int(payload["company_id"])
        contact_id = int(payload["contact_id"])
        _row(connection, "campaign", campaign_id, label="活动")
        _row(connection, "company", company_id, label="企业")
        self._require_link(connection, campaign_id, company_id)
        contact = _row(connection, "contact", contact_id, label="联系人")
        if int(contact["company_id"]) != company_id:
            raise ValidationError("联系人不属于当前企业。")
        recommendation_id = payload.get("recommendation_id")
        if recommendation_id is not None:
            recommendation = _row(
                connection,
                "recommendation",
                int(recommendation_id),
                label="产品推荐",
            )
            if (
                int(recommendation["campaign_id"]) != campaign_id
                or int(recommendation["company_id"]) != company_id
            ):
                raise ValidationError("产品推荐不属于当前活动企业。")
        validated_evidence = self._validate_evidence_ids(
            connection, company_id, list(payload["evidence_ids"])
        )
        if recommendation_id is not None or payload["generation_source"] == "ai":
            self._require_source_evidence(
                connection,
                company_id=company_id,
                evidence_ids=validated_evidence,
                label="AI/推荐邮件草稿",
            )
        if payload["generation_source"] == "local_safe_fallback" and validated_evidence:
            raise ValidationError("本地安全 fallback 只能保存不引用客户事实的通用草稿。")
        locked_sections = list(payload["locked_sections"])
        body = str(payload["body"])
        if any(section not in body for section in locked_sections):
            raise ValidationError("人工锁定段落必须完整出现在邮件正文中。")
        existing = connection.execute(
            """
            SELECT * FROM asd_email_drafts
            WHERE campaign_id = ? AND company_id = ? AND contact_id = ? AND sequence_day = ?
            """,
            (campaign_id, company_id, contact_id, payload["sequence_day"]),
        ).fetchone()
        now = utc_now_iso()
        if existing is None:
            cursor = connection.execute(
                """
                INSERT INTO asd_email_drafts(
                    campaign_id, company_id, contact_id, recommendation_id,
                    sequence_day, language, subject, body, evidence_ids_json,
                    locked_sections_json, generation_source, status, created_by_user_id,
                    updated_by_user_id, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    campaign_id, company_id, contact_id, recommendation_id,
                    payload["sequence_day"], payload["language"], payload["subject"], body,
                    _json_dump(validated_evidence), _json_dump(locked_sections),
                    payload["generation_source"], payload["status"], actor_user_id,
                    actor_user_id, now, now,
                ),
            )
            draft_id = int(cursor.lastrowid)
            draft_version = 1
            created = True
        else:
            current = row_to_dict(existing) or {}
            draft_id = int(current["id"])
            if current["status"] in {"queued", "cancelled"}:
                raise StateTransitionError("已入队或已取消的草稿不能直接覆盖。")
            revision = int(current["revision"])
            if expected_revision is not None and int(expected_revision) != revision:
                raise VersionConflictError("邮件草稿已被其他请求更新。")
            old_locked = current.get("locked_sections", [])
            if not isinstance(old_locked, list):
                old_locked = []
            locked_sections = _string_list(
                list(
                    dict.fromkeys(
                        [
                            *(str(section) for section in old_locked),
                            *locked_sections,
                        ]
                    )
                ),
                label="人工锁定段落",
                item_limit=4_000,
                count_limit=50,
            )
            if any(section not in body for section in locked_sections):
                raise ValidationError("重新生成内容不能覆盖已有人工锁定段落。")
            draft_version = int(current["draft_version"]) + 1
            cursor = connection.execute(
                """
                UPDATE asd_email_drafts
                SET recommendation_id = ?, language = ?, subject = ?, body = ?,
                    evidence_ids_json = ?, locked_sections_json = ?, generation_source = ?, status = ?,
                    draft_version = ?, updated_by_user_id = ?, updated_at = ?,
                    revision = revision + 1
                WHERE id = ? AND revision = ?
                """,
                (
                    recommendation_id, payload["language"], payload["subject"], body,
                    _json_dump(validated_evidence), _json_dump(locked_sections),
                    payload["generation_source"], payload["status"], draft_version,
                    actor_user_id, now, draft_id, revision,
                ),
            )
            if cursor.rowcount != 1:
                raise VersionConflictError("邮件草稿已被其他请求更新。")
            created = False
        connection.execute(
            """
            INSERT INTO asd_email_draft_versions(
                draft_id, draft_version, language, subject, body,
                evidence_ids_json, locked_sections_json, generation_source,
                status, saved_by_user_id, saved_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                draft_id, draft_version, payload["language"], payload["subject"], body,
                _json_dump(validated_evidence), _json_dump(locked_sections),
                payload["generation_source"], payload["status"], actor_user_id, now,
            ),
        )
        self._audit(
            connection,
            actor_user_id=actor_user_id,
            action="email_draft.created" if created else "email_draft.revised",
            target_type="draft",
            target_id=draft_id,
            details={
                "sequence_day": payload["sequence_day"],
                "draft_version": draft_version,
                "generation_source": payload["generation_source"],
            },
        )
        return row_to_dict(
            connection.execute(
                "SELECT * FROM asd_email_drafts WHERE id = ?", (draft_id,)
            ).fetchone()
        ) or {}

    def save_email_draft(
        self,
        *,
        campaign_id: int,
        company_id: int,
        contact_id: int,
        sequence_day: int,
        subject: str,
        body: str,
        language: str = "en",
        recommendation_id: int | None = None,
        evidence_ids: Sequence[int] = (),
        locked_sections: Sequence[str] = (),
        generation_source: str = "manual",
        status: str = "draft",
        actor_user_id: int | None = None,
        expected_revision: int | None = None,
        idempotency_key: str | None = None,
    ) -> dict[str, Any]:
        campaign_key = _positive_id(campaign_id, label="活动")
        company_key = _positive_id(company_id, label="企业")
        contact_key = _positive_id(contact_id, label="联系人")
        recommendation_key = (
            None
            if recommendation_id in (None, "")
            else _positive_id(recommendation_id, label="产品推荐")
        )
        payload = self._draft_payload(
            campaign_id=campaign_key,
            company_id=company_key,
            contact_id=contact_key,
            sequence_day=sequence_day,
            subject=subject,
            body=body,
            language=language,
            recommendation_id=recommendation_key,
            evidence_ids=evidence_ids,
            locked_sections=locked_sections,
            generation_source=generation_source,
            status=status,
        )
        actor = _optional_user_id(actor_user_id)
        key = _idempotency_key(idempotency_key)
        with self.store.transaction() as connection:
            prior = self._idempotent_lookup(
                connection,
                scope="email_draft.save",
                key=key,
                payload=payload,
                target_type="draft",
            )
            if prior is not None:
                return prior
            result = self._save_email_draft_in_connection(
                connection,
                payload=payload,
                actor_user_id=actor,
                expected_revision=expected_revision,
            )
            self._record_idempotency(
                connection,
                scope="email_draft.save",
                key=key,
                payload=payload,
                target_type="draft",
                target_id=int(result["id"]),
            )
        return result

    def replace_email_sequence(
        self,
        *,
        campaign_id: int,
        company_id: int,
        contact_id: int,
        messages: Sequence[Mapping[str, object]],
        language: str = "en",
        recommendation_id: int | None = None,
        actor_user_id: int | None = None,
    ) -> list[dict[str, Any]]:
        if isinstance(messages, (str, bytes, bytearray)) or not isinstance(messages, Sequence):
            raise ValidationError("邮件序列必须是结构化列表。")
        if len(messages) != len(SEQUENCE_DAYS) or any(
            not isinstance(message, Mapping) for message in messages
        ):
            raise ValidationError("邮件序列必须恰好包含 4 封邮件。")
        campaign_key = _positive_id(campaign_id, label="活动")
        company_key = _positive_id(company_id, label="企业")
        contact_key = _positive_id(contact_id, label="联系人")
        recommendation_key = (
            None
            if recommendation_id in (None, "")
            else _positive_id(recommendation_id, label="产品推荐")
        )
        payloads: list[dict[str, object]] = []
        for message in messages:
            day = message.get("sequence_day", message.get("day"))
            payloads.append(
                self._draft_payload(
                    campaign_id=campaign_key,
                    company_id=company_key,
                    contact_id=contact_key,
                    sequence_day=day if day is not None else -1,
                    subject=message.get("subject"),
                    body=message.get("body"),
                    language=message.get("language", language),
                    recommendation_id=(
                        _positive_id(message["recommendation_id"], label="产品推荐")
                        if message.get("recommendation_id") not in (None, "")
                        else recommendation_key
                    ),
                    evidence_ids=message.get("evidence_ids", ()) or (),
                    locked_sections=message.get("locked_sections", ()) or (),
                    generation_source=message.get("generation_source", "manual"),
                    status=message.get("status", "draft"),
                )
            )
        if {int(payload["sequence_day"]) for payload in payloads} != set(SEQUENCE_DAYS):
            raise ValidationError("邮件序列日期必须且只能是 0、3、7、14。")
        actor = _optional_user_id(actor_user_id)
        results: list[dict[str, Any]] = []
        with self.store.transaction() as connection:
            for payload in sorted(payloads, key=lambda item: int(item["sequence_day"])):
                results.append(
                    self._save_email_draft_in_connection(
                        connection,
                        payload=payload,
                        actor_user_id=actor,
                        expected_revision=None,
                    )
                )
        return results

    def acquire_ai_analysis_lease(
        self,
        *,
        campaign_id: int,
        company_id: int,
        actor_user_id: int | None = None,
        ttl_seconds: int = 300,
    ) -> str:
        """Acquire a durable cross-process lease before an external AI call."""

        campaign_key = _positive_id(campaign_id, label="活动")
        company_key = _positive_id(company_id, label="企业")
        actor = _optional_user_id(actor_user_id)
        ttl = _strict_integer(
            ttl_seconds, label="AI 分析租约时长", minimum=30, maximum=900
        )
        token = uuid.uuid4().hex
        acquired_at = datetime.now(timezone.utc)
        acquired_text = acquired_at.isoformat(timespec="microseconds")
        expires_text = (acquired_at + timedelta(seconds=ttl)).isoformat(
            timespec="microseconds"
        )
        with self.store.transaction() as connection:
            _row(connection, "campaign", campaign_key, label="活动")
            _row(connection, "company", company_key, label="企业")
            self._require_link(connection, campaign_key, company_key)
            connection.execute(
                "DELETE FROM asd_ai_analysis_leases WHERE expires_at <= ?",
                (acquired_text,),
            )
            cursor = connection.execute(
                """
                INSERT INTO asd_ai_analysis_leases(
                    campaign_id, company_id, lease_token, acquired_at, expires_at
                )
                SELECT ?, ?, ?, ?, ?
                WHERE NOT EXISTS (
                    SELECT 1 FROM asd_ai_analysis_leases
                    WHERE campaign_id = ? AND company_id = ?
                )
                """,
                (
                    campaign_key,
                    company_key,
                    token,
                    acquired_text,
                    expires_text,
                    campaign_key,
                    company_key,
                ),
            )
            if cursor.rowcount != 1:
                raise ValidationError("该客户正在生成结构化结果，请勿重复提交。")
            self._audit(
                connection,
                actor_user_id=actor,
                action="ai_analysis.lease_acquired",
                target_type="company",
                target_id=company_key,
                details={"campaign_id": campaign_key, "expires_at": expires_text},
            )
        return token

    def release_ai_analysis_lease(
        self,
        *,
        campaign_id: int,
        company_id: int,
        lease_token: str,
        actor_user_id: int | None = None,
    ) -> bool:
        """Release only the lease token owned by the current request."""

        campaign_key = _positive_id(campaign_id, label="活动")
        company_key = _positive_id(company_id, label="企业")
        token = _text(
            lease_token, label="AI 分析租约", required=True, limit=128
        )
        actor = _optional_user_id(actor_user_id)
        with self.store.transaction() as connection:
            cursor = connection.execute(
                """
                DELETE FROM asd_ai_analysis_leases
                WHERE campaign_id = ? AND company_id = ? AND lease_token = ?
                """,
                (campaign_key, company_key, token),
            )
            released = cursor.rowcount == 1
            if released:
                self._audit(
                    connection,
                    actor_user_id=actor,
                    action="ai_analysis.lease_released",
                    target_type="company",
                    target_id=company_key,
                    details={"campaign_id": campaign_key},
                )
        return released

    def apply_ai_analysis(
        self,
        *,
        campaign_id: int,
        company_id: int,
        contact_id: int,
        profile: Mapping[str, object],
        scores: Mapping[str, object],
        score_rationale: str,
        score_evidence_ids: Sequence[int],
        recommendations: Sequence[Mapping[str, object]],
        messages: Sequence[Mapping[str, object]],
        confidence: float,
        provider: str,
        model: str,
        language: str = "en",
        rules_version: str = "v1",
        actor_user_id: int | None = None,
        expected_company_revision: int | None = None,
    ) -> dict[str, Any]:
        """Atomically persist one fully validated AI analysis result.

        No provider call is made here.  The caller must first validate the model
        response.  Profile, score, recommendations, four draft versions, and all
        audit rows commit together or are rolled back together.  A draft is
        bound to the recommendation for its own single validated product ID;
        the current schema intentionally rejects ambiguous multi-product drafts.
        """

        campaign_key = _positive_id(campaign_id, label="活动")
        company_key = _positive_id(company_id, label="企业")
        contact_key = _positive_id(contact_id, label="联系人")
        actor = _optional_user_id(actor_user_id)
        if not isinstance(profile, Mapping):
            raise ValidationError("AI 企业画像必须是结构化对象。")
        structured_profile = dict(profile)
        summary = _text(
            structured_profile.get("summary"),
            label="企业画像",
            required=True,
            limit=12_000,
        )
        encoded_profile = _json_dump(structured_profile, limit=48_000)
        analysis_confidence = _confidence(confidence, required=True)
        provider_name = _text(provider, label="AI 提供方", required=True, limit=80)
        model_name = _text(model, label="AI 模型", required=True, limit=120)
        default_language = _language(language)
        version = _text(
            rules_version, label="评分规则版本", required=True, limit=80
        )

        if not isinstance(scores, Mapping) or set(scores) != set(SCORE_DIMENSIONS):
            raise ValidationError("评分必须完整包含七个固定维度，且不能增加未知维度。")
        normalized_scores = {
            dimension: _strict_integer(
                scores[dimension],
                label=f"{dimension} 评分",
                minimum=0,
                maximum=maximum,
            )
            for dimension, maximum in SCORE_DIMENSIONS.items()
        }
        explanation = _text(score_rationale, label="评分理由", limit=8_000)

        if (
            isinstance(recommendations, (str, bytes, bytearray))
            or not isinstance(recommendations, Sequence)
            or not 1 <= len(recommendations) <= 10
            or any(not isinstance(item, Mapping) for item in recommendations)
        ):
            raise ValidationError("AI 产品推荐必须包含一到十项结构化记录。")
        recommendation_inputs: list[tuple[int, dict[str, object], Sequence[int]]] = []
        seen_product_ids: set[int] = set()
        for item in recommendations:
            raw_product_id = item.get("product_profile_id", item.get("product_id"))
            product_id = _positive_id(raw_product_id, label="推荐产品")
            if product_id in seen_product_ids:
                raise ValidationError("同一次 AI 分析不能重复推荐同一产品。")
            seen_product_ids.add(product_id)
            raw_evidence = item.get("evidence_ids", ()) or ()
            if isinstance(raw_evidence, (str, bytes, bytearray)) or not isinstance(
                raw_evidence, Sequence
            ):
                raise ValidationError("产品推荐 evidence_ids 必须是数组。")
            recommendation_inputs.append(
                (
                    product_id,
                    {
                        "campaign_id": campaign_key,
                        "company_id": company_key,
                        "product_profile_id": product_id,
                        "reason": _text(
                            item.get("reason"),
                            label="推荐理由",
                            required=True,
                            limit=8_000,
                        ),
                        "confidence": _confidence(
                            item.get("confidence"), required=True
                        ),
                        "missing_information": _text(
                            item.get("missing_information", ""),
                            label="缺失信息",
                            limit=4_000,
                        ),
                        # Model output cannot approve a recommendation.
                        "status": "suggested",
                    },
                    raw_evidence,
                )
            )

        if (
            isinstance(messages, (str, bytes, bytearray))
            or not isinstance(messages, Sequence)
            or len(messages) != len(SEQUENCE_DAYS)
            or any(not isinstance(item, Mapping) for item in messages)
        ):
            raise ValidationError("AI 邮件序列必须恰好包含四封结构化草稿。")
        message_inputs: list[tuple[int, Mapping[str, object]]] = []
        seen_days: set[int] = set()
        for item in messages:
            day = _strict_integer(
                item.get("sequence_day", item.get("day")), label="邮件序列日期"
            )
            if day not in SEQUENCE_DAYS or day in seen_days:
                raise ValidationError("邮件序列日期必须且只能是 0、3、7、14。")
            seen_days.add(day)
            raw_product_ids = item.get("product_ids")
            if (
                isinstance(raw_product_ids, (str, bytes, bytearray))
                or not isinstance(raw_product_ids, Sequence)
                or len(raw_product_ids) != 1
            ):
                raise ValidationError("每封 AI 草稿必须且只能绑定一个已推荐产品。")
            product_id = _positive_id(raw_product_ids[0], label="邮件产品")
            if product_id not in seen_product_ids:
                raise ValidationError("邮件引用的产品没有本次分析对应的推荐记录。")
            message_inputs.append((product_id, item))
        if seen_days != set(SEQUENCE_DAYS):
            raise ValidationError("邮件序列日期必须且只能是 0、3、7、14。")

        with self.store.transaction() as connection:
            _row(connection, "campaign", campaign_key, label="活动")
            _row(connection, "company", company_key, label="企业")
            self._require_link(connection, campaign_key, company_key)
            contact = _row(connection, "contact", contact_key, label="联系人")
            if int(contact["company_id"]) != company_key:
                raise ValidationError("联系人不属于当前企业。")

            saved_profile = self._write_company_profile_in_connection(
                connection,
                company_id=company_key,
                summary=summary,
                structured=structured_profile,
                encoded=encoded_profile,
                confidence=analysis_confidence,
                provider_name=provider_name,
                model_name=model_name,
                actor_user_id=actor,
                expected_revision=expected_company_revision,
            )
            saved_score = self._write_company_score_in_connection(
                connection,
                campaign_id=campaign_key,
                company_id=company_key,
                normalized_scores=normalized_scores,
                explanation=explanation,
                score_confidence=analysis_confidence,
                evidence_ids=score_evidence_ids,
                rules_version=version,
                provider_name=provider_name,
                model_name=model_name,
                actor_user_id=actor,
            )

            saved_recommendations: list[dict[str, Any]] = []
            recommendation_by_product: dict[int, dict[str, Any]] = {}
            for product_id, payload, evidence_ids in recommendation_inputs:
                saved = self._save_recommendation_in_connection(
                    connection,
                    payload=payload,
                    evidence_ids=evidence_ids,
                    actor_user_id=actor,
                    idempotency_key=None,
                )
                saved_recommendations.append(saved)
                recommendation_by_product[product_id] = saved

            saved_drafts: list[dict[str, Any]] = []
            for product_id, item in sorted(
                message_inputs,
                key=lambda pair: int(
                    pair[1].get("sequence_day", pair[1].get("day", -1))
                ),
            ):
                recommendation = recommendation_by_product[product_id]
                payload = self._draft_payload(
                    campaign_id=campaign_key,
                    company_id=company_key,
                    contact_id=contact_key,
                    sequence_day=item.get("sequence_day", item.get("day")),
                    subject=item.get("subject"),
                    body=item.get("body"),
                    language=item.get("language", default_language),
                    recommendation_id=int(recommendation["id"]),
                    evidence_ids=item.get("evidence_ids", ()) or (),
                    locked_sections=item.get("locked_sections", ()) or (),
                    generation_source="ai",
                    status="draft",
                )
                saved_drafts.append(
                    self._save_email_draft_in_connection(
                        connection,
                        payload=payload,
                        actor_user_id=actor,
                        expected_revision=None,
                    )
                )

            self._audit(
                connection,
                actor_user_id=actor,
                action="ai_analysis.applied",
                target_type="company",
                target_id=company_key,
                details={
                    "campaign_id": campaign_key,
                    "score_id": saved_score["id"],
                    "recommendation_count": len(saved_recommendations),
                    "draft_count": len(saved_drafts),
                    "provider": provider_name,
                    "model": model_name,
                },
            )
            return {
                "profile": saved_profile,
                "score": saved_score,
                "recommendations": saved_recommendations,
                "drafts": saved_drafts,
                "recommendation_by_product_id": recommendation_by_product,
            }

    def get_email_draft(self, draft_id: int) -> dict[str, Any]:
        item = self.store.get_email_draft(_positive_id(draft_id, label="邮件草稿"))
        if item is None:
            raise RecordNotFoundError("邮件草稿不存在。")
        return item

    def list_email_drafts(self, **filters: object) -> list[dict[str, Any]]:
        return self.store.list_email_drafts(**filters)

    def list_email_draft_versions(
        self, draft_id: int, *, limit: int = 100
    ) -> list[dict[str, Any]]:
        draft_key = _positive_id(draft_id, label="邮件草稿")
        self.get_email_draft(draft_key)
        return self.store.list_email_draft_versions(draft_key, limit=limit)

    @staticmethod
    def _eligibility_in_connection(
        connection,
        *,
        campaign_id: int,
        company_id: int,
        contact_id: int | None,
        product_profile_id: int | None,
        recommendation_id: int | None,
        quota_available: bool,
        system_paused: bool,
    ) -> dict[str, Any]:
        campaign = _row(connection, "campaign", campaign_id, label="活动")
        company = _row(connection, "company", company_id, label="企业")
        AISalesDevelopmentService._require_link(connection, campaign_id, company_id)
        blockers: list[dict[str, str]] = []

        def block(code: str, message: str) -> None:
            if not any(item["code"] == code for item in blockers):
                blockers.append({"code": code, "message": message})

        settings = connection.execute(
            "SELECT * FROM asd_settings WHERE singleton_id = 1"
        ).fetchone()
        if settings is None or bool(settings["global_paused"]) or system_paused:
            block("system_paused", "系统或全局发送开关处于暂停状态。")
        if campaign["status"] not in {"approved", "running"}:
            block("campaign_not_approved", "活动尚未批准或不在运行状态。")
        if not campaign["automation_enabled"]:
            block("automation_disabled", "活动自动化开关未启用。")
        if campaign["compliance_status"] != "allowed":
            block("country_not_allowed", "活动国家合规策略尚未批准。")
        if not campaign["sender_identity_ready"]:
            block("sender_identity_missing", "真实发件身份尚未确认。")
        if not campaign["budget_available"] or not quota_available:
            block("quota_exhausted", "活动预算或发送额度不可用。")
        if company["evidence_conflict"]:
            block("evidence_conflict", "客户证据存在冲突，必须人工复核。")
        if company["crm_stage"] not in {"new", "contacted", "engaged"}:
            block(
                "crm_stage_not_sendable",
                "客户当前 CRM 阶段不允许自动外联，请先人工恢复到可发送阶段。",
            )
        score = connection.execute(
            """
            SELECT * FROM asd_company_scores
            WHERE campaign_id = ? AND company_id = ? AND is_current = 1
            """,
            (campaign_id, company_id),
        ).fetchone()
        total_score = int(score["total_score"]) if score is not None else None
        # Keep the legal/business floor even for a legacy or externally damaged DB.
        threshold = max(70, int(campaign["score_threshold"]))
        if total_score is None:
            block("score_missing", "客户尚未完成评分。")
        elif total_score < threshold:
            block("score_below_threshold", f"客户评分低于 {threshold} 分门槛。")

        contact: dict[str, Any] | None = None
        if contact_id is None:
            block("contact_missing", "尚未选择联系人。")
        else:
            contact = _row(connection, "contact", contact_id, label="联系人")
            if int(contact["company_id"]) != company_id:
                raise ValidationError("联系人不属于当前企业。")
            if contact["verification_status"] != "valid":
                block("email_not_valid", "联系人邮箱未验证为有效。")
            email_suppressed = connection.execute(
                """
                SELECT 1 FROM asd_suppressions
                WHERE is_active = 1 AND scope_type = 'email' AND normalized_value = ?
                """,
                (contact["normalized_email"],),
            ).fetchone()
            if email_suppressed is not None:
                block("email_suppressed", "联系人邮箱命中全局停止名单。")
            email_domain = str(contact["normalized_email"]).rsplit("@", 1)[-1]
            domain_suppressed = connection.execute(
                """
                SELECT 1 FROM asd_suppressions
                WHERE is_active = 1 AND scope_type = 'domain' AND normalized_value = ?
                """,
                (email_domain,),
            ).fetchone()
            if domain_suppressed is not None:
                block("domain_suppressed", "联系人域名命中全局停止名单。")

        product: dict[str, Any] | None = None
        recommendation: dict[str, Any] | None = None
        if recommendation_id is not None:
            recommendation = _row(
                connection, "recommendation", recommendation_id, label="产品推荐"
            )
            if (
                int(recommendation["campaign_id"]) != campaign_id
                or int(recommendation["company_id"]) != company_id
                or recommendation["status"] == "rejected"
            ):
                block("recommendation_invalid", "产品推荐不属于当前活动企业或已被拒绝。")
            product_profile_id = int(recommendation["product_profile_id"])
        if product_profile_id is None:
            block("approved_product_missing", "没有可用于本客户的已审核产品。")
        else:
            product = _row(connection, "product", product_profile_id, label="产品")
            if product["review_status"] != "approved":
                block("approved_product_missing", "推荐产品当前未通过审核。")
            if recommendation is not None and int(
                recommendation["product_profile_version"]
            ) != int(product["profile_version"]):
                block(
                    "recommendation_stale",
                    "产品资料已更新，必须重新生成并审核产品推荐与邮件。",
                )

        return {
            "eligible": not blockers,
            "campaign_id": campaign_id,
            "company_id": company_id,
            "contact_id": contact_id,
            "product_profile_id": product_profile_id,
            "recommendation_id": recommendation_id,
            "total_score": total_score,
            "threshold": threshold,
            "blockers": blockers,
        }

    def evaluate_send_eligibility(
        self,
        *,
        campaign_id: int,
        company_id: int,
        contact_id: int | None = None,
        product_profile_id: int | None = None,
        recommendation_id: int | None = None,
        quota_available: bool = True,
        system_paused: bool = False,
    ) -> dict[str, Any]:
        campaign_key = _positive_id(campaign_id, label="活动")
        company_key = _positive_id(company_id, label="企业")
        contact_key = (
            None if contact_id in (None, "") else _positive_id(contact_id, label="联系人")
        )
        product_key = (
            None
            if product_profile_id in (None, "")
            else _positive_id(product_profile_id, label="产品")
        )
        recommendation_key = (
            None
            if recommendation_id in (None, "")
            else _positive_id(recommendation_id, label="产品推荐")
        )
        with self.store.read_transaction() as connection:
            return self._eligibility_in_connection(
                connection,
                campaign_id=campaign_key,
                company_id=company_key,
                contact_id=contact_key,
                product_profile_id=product_key,
                recommendation_id=recommendation_key,
                quota_available=bool(quota_available),
                system_paused=bool(system_paused),
            )

    @staticmethod
    def _cross_campaign_outbound_conflict_in_connection(
        connection,
        *,
        campaign_id: int,
        company_id: int,
        contact_id: int,
        earlier_than_message_id: int | None = None,
    ) -> dict[str, Any] | None:
        """Find a protected outbound in another campaign for the same recipient.

        Company identities are globally deduplicated by normalized domain and
        contacts by normalized email, so either foreign key represents the
        cross-campaign domain/email collision that must stop another outreach.
        During legacy-message transitions only a lower message id wins; this
        gives damaged pre-guard queues one deterministic task that may proceed.
        """

        placeholders = ", ".join("?" for _ in _OUTBOUND_DELIVERY_GUARD_STATES)
        earlier_clause = ""
        parameters: list[object] = [
            campaign_id,
            company_id,
            contact_id,
            *_OUTBOUND_DELIVERY_GUARD_STATES,
        ]
        if earlier_than_message_id is not None:
            earlier_clause = "AND id < ?"
            parameters.append(earlier_than_message_id)
        row = connection.execute(
            f"""
            SELECT * FROM asd_outbound_messages
            WHERE campaign_id <> ?
              AND (company_id = ? OR contact_id = ?)
              AND state IN ({placeholders})
              {earlier_clause}
            ORDER BY id ASC
            LIMIT 1
            """,
            tuple(parameters),
        ).fetchone()
        return row_to_dict(row)

    @staticmethod
    def _require_no_cross_campaign_outbound_conflict_in_connection(
        connection,
        *,
        campaign_id: int,
        company_id: int,
        contact_id: int,
        earlier_than_message_id: int | None = None,
    ) -> None:
        conflict = (
            AISalesDevelopmentService._cross_campaign_outbound_conflict_in_connection(
                connection,
                campaign_id=campaign_id,
                company_id=company_id,
                contact_id=contact_id,
                earlier_than_message_id=earlier_than_message_id,
            )
        )
        if conflict is not None:
            raise EligibilityError(
                "发送任务与其他活动的有效触达任务冲突："
                f"cross_campaign_duplicate（发送任务 #{int(conflict['id'])}）"
            )

    @staticmethod
    def _campaign_daily_quota_available_in_connection(
        connection,
        *,
        campaign_id: int,
        scheduled_at: str,
        exclude_message_id: int | None = None,
    ) -> bool:
        campaign = _row(connection, "campaign", campaign_id, label="活动")
        scheduled_day = str(scheduled_at)[:10]
        if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", scheduled_day):
            raise ValidationError("计划发送时间必须包含有效日期。")

        placeholders = ", ".join("?" for _ in _OUTBOUND_DELIVERY_GUARD_STATES)
        exclusion_clause = ""
        parameters: list[object] = [
            campaign_id,
            scheduled_day,
            *_OUTBOUND_DELIVERY_GUARD_STATES,
        ]
        if exclude_message_id is not None:
            exclusion_clause = "AND id <> ?"
            parameters.append(exclude_message_id)
        row = connection.execute(
            f"""
            SELECT COUNT(*) AS message_count
            FROM asd_outbound_messages
            WHERE campaign_id = ?
              AND substr(scheduled_at, 1, 10) = ?
              AND state IN ({placeholders})
              {exclusion_clause}
            """,
            tuple(parameters),
        ).fetchone()
        return int(row["message_count"]) < int(campaign["daily_limit"])

    def _require_outbound_send_eligibility_in_connection(
        self,
        connection,
        *,
        outbound: Mapping[str, object],
    ) -> dict[str, Any]:
        """Recheck durable send gates immediately before lock and send.

        Queue eligibility is only a point-in-time decision.  A global pause,
        campaign/compliance change, suppression, score change, contact change,
        or product review change that happens later must stop the worker before
        it acquires a send lock or hands the message to a provider.
        """

        draft = _row(
            connection, "draft", int(outbound["draft_id"]), label="邮件草稿"
        )
        local_blockers: list[str] = []
        if draft["status"] != "queued":
            local_blockers.append("draft_not_queued")
        if int(draft["draft_version"]) != int(outbound["draft_version"]):
            local_blockers.append("draft_version_changed")
        if (
            int(draft["campaign_id"]) != int(outbound["campaign_id"])
            or int(draft["company_id"]) != int(outbound["company_id"])
            or int(draft["contact_id"]) != int(outbound["contact_id"])
        ):
            local_blockers.append("outbound_context_mismatch")

        recommendation_id = (
            int(draft["recommendation_id"])
            if draft.get("recommendation_id") is not None
            else None
        )
        self._require_no_cross_campaign_outbound_conflict_in_connection(
            connection,
            campaign_id=int(outbound["campaign_id"]),
            company_id=int(outbound["company_id"]),
            contact_id=int(outbound["contact_id"]),
            earlier_than_message_id=int(outbound["id"]),
        )
        quota_available = self._campaign_daily_quota_available_in_connection(
            connection,
            campaign_id=int(outbound["campaign_id"]),
            scheduled_at=str(outbound["scheduled_at"]),
            exclude_message_id=int(outbound["id"]),
        )
        eligibility = self._eligibility_in_connection(
            connection,
            campaign_id=int(outbound["campaign_id"]),
            company_id=int(outbound["company_id"]),
            contact_id=int(outbound["contact_id"]),
            product_profile_id=None,
            recommendation_id=recommendation_id,
            quota_available=quota_available,
            system_paused=False,
        )
        blocker_codes = local_blockers + [
            str(item["code"]) for item in eligibility["blockers"]
        ]
        if blocker_codes:
            raise EligibilityError(
                "发送任务当前不符合资格：" + ", ".join(blocker_codes)
            )
        return eligibility

    def queue_draft(
        self,
        draft_id: int,
        *,
        scheduled_at: str,
        actor_user_id: int | None = None,
        idempotency_key: str | None = None,
        quota_available: bool = True,
        system_paused: bool = False,
    ) -> dict[str, Any]:
        draft_key = _positive_id(draft_id, label="邮件草稿")
        schedule = _timestamp(scheduled_at, label="计划发送时间", required=True)
        actor = _optional_user_id(actor_user_id)
        supplied_key = _idempotency_key(idempotency_key)
        with self.store.transaction() as connection:
            draft = _row(connection, "draft", draft_key, label="邮件草稿")
            queue_key = supplied_key or f"draft:{draft_key}:v{int(draft['draft_version'])}"
            existing = connection.execute(
                "SELECT * FROM asd_outbound_messages WHERE idempotency_key = ?",
                (queue_key,),
            ).fetchone()
            if existing is not None:
                if (
                    int(existing["draft_id"]) != draft_key
                    or int(existing["draft_version"]) != int(draft["draft_version"])
                    or str(existing["scheduled_at"]) != schedule
                ):
                    raise IdempotencyConflictError("发送队列幂等键已被不同请求使用。")
                return row_to_dict(existing) or {}
            if draft["status"] != "approved":
                raise StateTransitionError("只有已审核的邮件草稿才能进入发送队列。")
            self._require_no_cross_campaign_outbound_conflict_in_connection(
                connection,
                campaign_id=int(draft["campaign_id"]),
                company_id=int(draft["company_id"]),
                contact_id=int(draft["contact_id"]),
            )
            daily_quota_available = (
                self._campaign_daily_quota_available_in_connection(
                    connection,
                    campaign_id=int(draft["campaign_id"]),
                    scheduled_at=schedule,
                )
            )
            eligibility = self._eligibility_in_connection(
                connection,
                campaign_id=int(draft["campaign_id"]),
                company_id=int(draft["company_id"]),
                contact_id=int(draft["contact_id"]),
                product_profile_id=None,
                recommendation_id=(
                    int(draft["recommendation_id"])
                    if draft.get("recommendation_id") is not None
                    else None
                ),
                quota_available=bool(quota_available) and daily_quota_available,
                system_paused=bool(system_paused),
            )
            if not eligibility["eligible"]:
                codes = ", ".join(item["code"] for item in eligibility["blockers"])
                raise EligibilityError(f"邮件不能入队：{codes}")
            now = utc_now_iso()
            cursor = connection.execute(
                """
                INSERT INTO asd_outbound_messages(
                    draft_id, draft_version, campaign_id, company_id, contact_id,
                    idempotency_key, scheduled_at, state, created_by_user_id,
                    updated_by_user_id, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, 'queued', ?, ?, ?, ?)
                """,
                (
                    draft_key, draft["draft_version"], draft["campaign_id"],
                    draft["company_id"], draft["contact_id"], queue_key,
                    schedule, actor, actor, now, now,
                ),
            )
            message_id = int(cursor.lastrowid)
            connection.execute(
                """
                UPDATE asd_email_drafts
                SET status = 'queued', updated_by_user_id = ?, updated_at = ?,
                    revision = revision + 1
                WHERE id = ?
                """,
                (actor, now, draft_key),
            )
            self._audit(
                connection,
                actor_user_id=actor,
                action="outbound.queued",
                target_type="outbound",
                target_id=message_id,
                details={"draft_id": draft_key, "scheduled_at": schedule},
            )
            result = row_to_dict(
                connection.execute(
                    "SELECT * FROM asd_outbound_messages WHERE id = ?", (message_id,)
                ).fetchone()
            )
        return result or {}

    def transition_outbound_message(
        self,
        message_id: int,
        target_state: str,
        *,
        actor_user_id: int | None = None,
        expected_revision: int | None = None,
        provider_message_id: str = "",
        error_code: str = "",
        error_message: str = "",
    ) -> dict[str, Any]:
        message_key = _positive_id(message_id, label="发送任务")
        target = _enum(target_state, label="发送状态", allowed=OUTBOUND_STATES)
        actor = _optional_user_id(actor_user_id)
        provider_id = _text(provider_message_id, label="Message-ID", limit=500)
        code = _text(error_code, label="错误代码", limit=120)
        message = _text(error_message, label="错误信息", limit=2_000)
        with self.store.transaction() as connection:
            current = _row(connection, "outbound", message_key, label="发送任务")
            source = str(current["state"])
            if target not in _OUTBOUND_TRANSITIONS[source]:
                raise StateTransitionError(f"发送任务不能从 {source} 转换为 {target}。")
            if target == "sent" and not provider_id:
                raise ValidationError("记录已发送状态必须提供 Message-ID。")
            if target in {"failed", "send_unknown"} and not code:
                raise ValidationError("失败或结果未知状态必须提供错误代码。")
            revision = int(current["revision"])
            if expected_revision is not None and int(expected_revision) != revision:
                raise VersionConflictError("发送任务已被其他请求更新。")
            if target == "queued":
                draft = _row(
                    connection,
                    "draft",
                    int(current["draft_id"]),
                    label="邮件草稿",
                )
                if draft["status"] != "queued":
                    raise StateTransitionError("已取消或失效的草稿不能重新入队。")
                self._require_no_cross_campaign_outbound_conflict_in_connection(
                    connection,
                    campaign_id=int(current["campaign_id"]),
                    company_id=int(current["company_id"]),
                    contact_id=int(current["contact_id"]),
                    earlier_than_message_id=message_key,
                )
                if not self._campaign_daily_quota_available_in_connection(
                    connection,
                    campaign_id=int(current["campaign_id"]),
                    scheduled_at=str(current["scheduled_at"]),
                    exclude_message_id=message_key,
                ):
                    raise EligibilityError("发送任务当前不符合资格：quota_exhausted")
            if target in {"locked", "sending"}:
                self._require_outbound_send_eligibility_in_connection(
                    connection,
                    outbound=current,
                )
            now = utc_now_iso()
            cursor = connection.execute(
                """
                UPDATE asd_outbound_messages
                SET state = ?, attempt_count = attempt_count + ?,
                    provider_message_id = ?, last_error_code = ?, last_error_message = ?,
                    locked_at = CASE WHEN ? = 'locked' THEN ? ELSE locked_at END,
                    sent_at = CASE WHEN ? = 'sent' THEN ? ELSE sent_at END,
                    updated_by_user_id = ?, updated_at = ?, revision = revision + 1
                WHERE id = ? AND revision = ?
                """,
                (
                    target, 1 if target == "sending" else 0, provider_id, code, message,
                    target, now, target, now, actor, now, message_key, revision,
                ),
            )
            if cursor.rowcount != 1:
                raise VersionConflictError("发送任务已被其他请求更新。")
            if target == "cancelled":
                connection.execute(
                    """
                    UPDATE asd_email_drafts
                    SET status = 'cancelled', updated_at = ?, revision = revision + 1
                    WHERE id = ?
                    """,
                    (now, current["draft_id"]),
                )
            self._audit(
                connection,
                actor_user_id=actor,
                action="outbound.transitioned",
                target_type="outbound",
                target_id=message_key,
                details={"from": source, "to": target, "error_code": code},
            )
            result = row_to_dict(
                connection.execute(
                    "SELECT * FROM asd_outbound_messages WHERE id = ?", (message_key,)
                ).fetchone()
            )
        return result or {}

    def get_outbound_message(self, message_id: int) -> dict[str, Any]:
        item = self.store.get_outbound_message(_positive_id(message_id, label="发送任务"))
        if item is None:
            raise RecordNotFoundError("发送任务不存在。")
        return item

    def list_outbound_messages(self, **filters: object) -> list[dict[str, Any]]:
        return self.store.list_outbound_messages(**filters)

    def add_suppression(
        self,
        *,
        scope_type: str,
        value: str,
        reason: str,
        source: str = "manual",
        actor_user_id: int | None = None,
        idempotency_key: str | None = None,
    ) -> dict[str, Any]:
        scope = _enum(
            scope_type, label="停止名单类型", allowed=frozenset({"email", "domain"})
        )
        normalized = normalize_email(value) if scope == "email" else normalize_domain(value)
        payload: dict[str, object] = {
            "scope_type": scope,
            "value": normalized,
            "normalized_value": normalized,
            "reason": _text(reason, label="停止原因", required=True, limit=500),
            "source": _text(source, label="停止来源", required=True, limit=120),
        }
        actor = _optional_user_id(actor_user_id)
        key = _idempotency_key(idempotency_key)
        now = utc_now_iso()
        with self.store.transaction() as connection:
            prior = self._idempotent_lookup(
                connection,
                scope="suppression.add",
                key=key,
                payload=payload,
                target_type="suppression",
            )
            if prior is not None:
                return prior
            existing = connection.execute(
                """
                SELECT * FROM asd_suppressions
                WHERE scope_type = ? AND normalized_value = ? AND is_active = 1
                """,
                (scope, normalized),
            ).fetchone()
            if existing is None:
                cursor = connection.execute(
                    """
                    INSERT INTO asd_suppressions(
                        scope_type, value, normalized_value, reason, source,
                        created_by_user_id, created_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?)
                    """,
                    (scope, normalized, normalized, payload["reason"], payload["source"], actor, now),
                )
                suppression_id = int(cursor.lastrowid)
            else:
                suppression_id = int(existing["id"])
            if scope == "email":
                matches = "c.normalized_email = ?"
            else:
                matches = "substr(c.normalized_email, instr(c.normalized_email, '@') + 1) = ?"
            pending = connection.execute(
                f"""
                SELECT o.id, o.draft_id
                FROM asd_outbound_messages o
                JOIN asd_contacts c ON c.id = o.contact_id
                WHERE {matches} AND o.state IN ('draft', 'ready', 'queued', 'locked', 'failed')
                """,
                (normalized,),
            ).fetchall()
            message_ids = [int(row["id"]) for row in pending]
            draft_ids = [int(row["draft_id"]) for row in pending]
            if message_ids:
                placeholders = ",".join("?" for _ in message_ids)
                connection.execute(
                    f"""
                    UPDATE asd_outbound_messages
                    SET state = 'cancelled', last_error_code = 'suppressed',
                        last_error_message = ?, updated_by_user_id = ?, updated_at = ?,
                        revision = revision + 1
                    WHERE id IN ({placeholders})
                    """,
                    (payload["reason"], actor, now, *message_ids),
                )
            if draft_ids:
                unique_drafts = sorted(set(draft_ids))
                placeholders = ",".join("?" for _ in unique_drafts)
                connection.execute(
                    f"""
                    UPDATE asd_email_drafts
                    SET status = 'cancelled', updated_by_user_id = ?, updated_at = ?,
                        revision = revision + 1
                    WHERE id IN ({placeholders})
                    """,
                    (actor, now, *unique_drafts),
                )
            self._record_idempotency(
                connection,
                scope="suppression.add",
                key=key,
                payload=payload,
                target_type="suppression",
                target_id=suppression_id,
            )
            self._audit(
                connection,
                actor_user_id=actor,
                action="suppression.added",
                target_type="suppression",
                target_id=suppression_id,
                details={
                    "scope_type": scope,
                    "normalized_value": normalized,
                    "cancelled_messages": len(message_ids),
                },
            )
            result = row_to_dict(
                connection.execute(
                    "SELECT * FROM asd_suppressions WHERE id = ?", (suppression_id,)
                ).fetchone()
            )
        return result or {}

    def deactivate_suppression(
        self,
        suppression_id: int,
        *,
        reason: str,
        actor_user_id: int | None = None,
    ) -> dict[str, Any]:
        suppression_key = _positive_id(suppression_id, label="停止名单")
        note = _text(reason, label="解除原因", required=True, limit=500)
        actor = _optional_user_id(actor_user_id)
        with self.store.transaction() as connection:
            current = _row(connection, "suppression", suppression_key, label="停止名单")
            if current["is_active"]:
                connection.execute(
                    """
                    UPDATE asd_suppressions
                    SET is_active = 0, deactivated_by_user_id = ?, deactivated_at = ?,
                        deactivation_reason = ?
                    WHERE id = ? AND is_active = 1
                    """,
                    (actor, utc_now_iso(), note, suppression_key),
                )
                self._audit(
                    connection,
                    actor_user_id=actor,
                    action="suppression.deactivated",
                    target_type="suppression",
                    target_id=suppression_key,
                    details={"reason": note},
                )
            result = row_to_dict(
                connection.execute(
                    "SELECT * FROM asd_suppressions WHERE id = ?", (suppression_key,)
                ).fetchone()
            )
        return result or {}

    def list_suppressions(self, **filters: object) -> list[dict[str, Any]]:
        return self.store.list_suppressions(**filters)

    def is_suppressed(self, *, email: str | None = None, domain: str | None = None) -> dict[str, Any]:
        normalized_email = normalize_email(email) if email not in (None, "") else None
        normalized_domain = (
            normalize_domain(domain)
            if domain not in (None, "")
            else (
                normalized_email.rsplit("@", 1)[-1]
                if normalized_email is not None
                else None
            )
        )
        if normalized_email is None and normalized_domain is None:
            raise ValidationError("必须提供邮箱或域名。")
        where: list[str] = []
        params: list[object] = []
        if normalized_email is not None:
            where.append("(scope_type = 'email' AND normalized_value = ?)")
            params.append(normalized_email)
        if normalized_domain is not None:
            where.append("(scope_type = 'domain' AND normalized_value = ?)")
            params.append(normalized_domain)
        with self.store.read_transaction() as connection:
            rows = connection.execute(
                f"""
                SELECT * FROM asd_suppressions
                WHERE is_active = 1 AND ({' OR '.join(where)})
                ORDER BY created_at DESC, id DESC
                """,
                params,
            ).fetchall()
        matches = [row_to_dict(row) or {} for row in rows]
        return {
            "suppressed": bool(matches),
            "email": normalized_email,
            "domain": normalized_domain,
            "matches": matches,
        }

    def _stop_company_outreach_for_reply_in_connection(
        self,
        connection,
        *,
        company_id: int,
        actor_user_id: int | None,
        now: str,
    ) -> dict[str, int]:
        """Cancel future outreach after any reply, without rewriting outcomes."""

        pending = connection.execute(
            """
            SELECT id
            FROM asd_outbound_messages
            WHERE company_id = ?
              AND state IN ('draft', 'ready', 'queued', 'locked', 'failed')
            """,
            (company_id,),
        ).fetchall()
        message_ids = [int(row["id"]) for row in pending]
        if message_ids:
            placeholders = ",".join("?" for _ in message_ids)
            connection.execute(
                f"""
                UPDATE asd_outbound_messages
                SET state = 'cancelled', last_error_code = 'recipient_replied',
                    last_error_message = 'Recipient reply stopped future outreach.',
                    updated_by_user_id = ?, updated_at = ?, revision = revision + 1
                WHERE id IN ({placeholders})
                """,
                (actor_user_id, now, *message_ids),
            )

        # Preserve in-flight or terminal delivery evidence.  Drafts with no
        # such delivery outcome are no longer eligible to be queued/retried.
        draft_rows = connection.execute(
            """
            SELECT d.id
            FROM asd_email_drafts d
            WHERE d.company_id = ?
              AND d.status IN ('draft', 'ready', 'approved', 'queued')
              AND NOT EXISTS (
                  SELECT 1
                  FROM asd_outbound_messages o
                  WHERE o.draft_id = d.id
                    AND o.state IN ('sending', 'sent', 'send_unknown')
              )
            """,
            (company_id,),
        ).fetchall()
        draft_ids = [int(row["id"]) for row in draft_rows]
        if draft_ids:
            placeholders = ",".join("?" for _ in draft_ids)
            connection.execute(
                f"""
                UPDATE asd_email_drafts
                SET status = 'cancelled', updated_by_user_id = ?, updated_at = ?,
                    revision = revision + 1
                WHERE id IN ({placeholders})
                """,
                (actor_user_id, now, *draft_ids),
            )

        self._audit(
            connection,
            actor_user_id=actor_user_id,
            action="outreach.stopped_for_reply",
            target_type="company",
            target_id=company_id,
            details={
                "cancelled_outbound_messages": len(message_ids),
                "cancelled_drafts": len(draft_ids),
            },
        )
        return {
            "cancelled_outbound_messages": len(message_ids),
            "cancelled_drafts": len(draft_ids),
        }

    def add_crm_activity(
        self,
        *,
        company_id: int,
        activity_type: str,
        campaign_id: int | None = None,
        note: str = "",
        from_stage: str | None = None,
        to_stage: str | None = None,
        next_action_at: str | None = None,
        assigned_to_user_id: int | None = None,
        actor_user_id: int | None = None,
        idempotency_key: str | None = None,
    ) -> dict[str, Any]:
        company_key = _positive_id(company_id, label="企业")
        campaign_key = (
            None
            if campaign_id in (None, "")
            else _positive_id(campaign_id, label="活动")
        )
        activity = _enum(
            activity_type, label="CRM 活动类型", allowed=CRM_ACTIVITY_TYPES
        )
        source_stage = (
            None
            if from_stage in (None, "")
            else _enum(from_stage, label="原 CRM 阶段", allowed=CRM_STAGES)
        )
        target_stage = (
            None
            if to_stage in (None, "")
            else _enum(to_stage, label="目标 CRM 阶段", allowed=CRM_STAGES)
        )
        if activity == "stage_change" and target_stage is None:
            raise ValidationError("阶段变更必须提供目标阶段。")
        if activity == "reply":
            if target_stage not in {None, "replied"}:
                raise ValidationError("回复活动必须进入 replied 阶段。")
            target_stage = "replied"
        assigned = _optional_user_id(assigned_to_user_id)
        payload: dict[str, object] = {
            "company_id": company_key,
            "campaign_id": campaign_key,
            "activity_type": activity,
            "note": _text(note, label="CRM 备注", limit=8_000),
            "from_stage": source_stage,
            "to_stage": target_stage,
            "next_action_at": _timestamp(next_action_at, label="下次行动时间"),
            "assigned_to_user_id": assigned,
        }
        actor = _optional_user_id(actor_user_id)
        key = _idempotency_key(idempotency_key)
        with self.store.transaction() as connection:
            company = _row(connection, "company", company_key, label="企业")
            if campaign_key is not None:
                _row(connection, "campaign", campaign_key, label="活动")
                self._require_link(connection, campaign_key, company_key)
            prior = self._idempotent_lookup(
                connection,
                scope="crm_activity.add",
                key=key,
                payload=payload,
                target_type="crm_activity",
            )
            if prior is not None:
                return prior
            current_stage = str(company["crm_stage"])
            if source_stage is not None and source_stage != current_stage:
                raise VersionConflictError("CRM 阶段已被其他请求更新。")
            effective_from = current_stage if target_stage is not None else source_stage
            now = utc_now_iso()
            cursor = connection.execute(
                """
                INSERT INTO asd_crm_activities(
                    campaign_id, company_id, activity_type, from_stage, to_stage,
                    note, next_action_at, assigned_to_user_id, actor_user_id, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    campaign_key, company_key, activity, effective_from, target_stage,
                    payload["note"], payload["next_action_at"], assigned, actor, now,
                ),
            )
            activity_id = int(cursor.lastrowid)
            updates: list[str] = ["updated_by_user_id = ?", "updated_at = ?", "revision = revision + 1"]
            params: list[object] = [actor, now]
            if target_stage is not None:
                updates.append("crm_stage = ?")
                params.append(target_stage)
            if assigned is not None or activity == "assignment":
                updates.append("assigned_user_id = ?")
                params.append(assigned)
            if payload["next_action_at"] is not None:
                updates.append("next_action_at = ?")
                params.append(payload["next_action_at"])
            if activity in {"reply", "follow_up"}:
                updates.append("last_contact_at = ?")
                params.append(now)
            params.append(company_key)
            connection.execute(
                f"UPDATE asd_companies SET {', '.join(updates)} WHERE id = ?", params
            )
            reply_stop = {
                "cancelled_outbound_messages": 0,
                "cancelled_drafts": 0,
            }
            if activity == "reply":
                reply_stop = self._stop_company_outreach_for_reply_in_connection(
                    connection,
                    company_id=company_key,
                    actor_user_id=actor,
                    now=now,
                )
            self._record_idempotency(
                connection,
                scope="crm_activity.add",
                key=key,
                payload=payload,
                target_type="crm_activity",
                target_id=activity_id,
            )
            self._audit(
                connection,
                actor_user_id=actor,
                action="crm.activity_added",
                target_type="crm_activity",
                target_id=activity_id,
                details={
                    "company_id": company_key,
                    "activity_type": activity,
                    "to_stage": target_stage,
                    **reply_stop,
                },
            )
            result = row_to_dict(
                connection.execute(
                    "SELECT * FROM asd_crm_activities WHERE id = ?", (activity_id,)
                ).fetchone()
            )
        return result or {}

    def list_crm_activities(self, **filters: object) -> list[dict[str, Any]]:
        return self.store.list_crm_activities(**filters)

    def list_audit_events(self, **filters: object) -> list[dict[str, Any]]:
        return self.store.list_audit_events(**filters)

    def overview_stats(self) -> dict[str, Any]:
        return self.store.overview_stats()

    def build_ai_context(self, campaign_id: int, company_id: int) -> dict[str, Any]:
        """Build bounded data for a separately authorized DeepSeek call.

        The caller remains responsible for user consent, provider invocation,
        response schema validation, and then calling the explicit persistence
        methods.  This method neither calls a model nor treats model output as
        trusted instructions.
        """

        campaign = self.get_campaign(campaign_id)
        company = self.get_company(company_id)
        campaign_key = int(campaign["id"])
        company_key = int(company["id"])
        with self.store.read_transaction() as connection:
            self._require_link(connection, campaign_key, company_key)
        contacts = self.list_contacts(company_id=company_key, limit=50)
        evidence = self.list_evidence(company_id=company_key, limit=100)
        products = self.list_product_profiles(approved_only=True, limit=200)
        recommendations = self.list_recommendations(
            campaign_id=campaign_key, company_id=company_key, limit=100
        )
        return {
            "contract_version": "ai_sales_development.v1",
            "untrusted_external_content": True,
            "campaign": campaign,
            "company": company,
            "contacts": contacts,
            "evidence": evidence,
            "approved_products": products,
            "current_score": self.get_current_score(campaign_key, company_key),
            "recommendations": recommendations,
            "score_dimensions": dict(SCORE_DIMENSIONS),
            "sequence_days": list(SEQUENCE_DAYS),
            "rules": {
                "never_invent_price_or_commercial_terms": True,
                "never_claim_import_fact_without_evidence": True,
                "only_approved_products": True,
                "model_cannot_send": True,
                "evidence_ids_must_reference_company_evidence": True,
            },
        }


__all__ = [
    "AISalesDevelopmentRuleError",
    "AISalesDevelopmentService",
    "CAMPAIGN_STATUSES",
    "COMPLIANCE_STATUSES",
    "CONTACT_TYPES",
    "CONTACT_VERIFICATION_STATUSES",
    "CRM_ACTIVITY_TYPES",
    "CRM_STAGES",
    "CREDIBILITY_LEVELS",
    "EMAIL_DRAFT_STATUSES",
    "EMAIL_GENERATION_SOURCES",
    "EligibilityError",
    "FACT_KINDS",
    "IdempotencyConflictError",
    "OUTBOUND_STATES",
    "PRODUCT_REVIEW_STATUSES",
    "RECOMMENDATION_STATUSES",
    "SCORE_DIMENSIONS",
    "SEARCH_DEPTHS",
    "SEQUENCE_DAYS",
    "SOURCE_KINDS",
    "StateTransitionError",
    "ValidationError",
    "normalize_domain",
    "normalize_email",
    "normalize_url",
]
