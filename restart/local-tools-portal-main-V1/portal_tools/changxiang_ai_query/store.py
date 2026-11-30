"""Account-scoped conversation history for Changxiang AI query."""

from __future__ import annotations

import json
import sqlite3
import uuid
from collections.abc import Mapping
from datetime import datetime
from pathlib import Path
from typing import Any

from .business_policy import GENERAL_SOURCE_BINDING_VERSION


MAX_CONVERSATIONS = 500
MAX_MESSAGES_PER_CONVERSATION = 500
MAX_TITLE_LENGTH = 54
MAX_USER_MESSAGE_LENGTH = 2_000
MAX_ASSISTANT_MESSAGE_LENGTH = 12_000
MAX_RESULT_JSON_BYTES = 512 * 1024
VERIFICATION_LABELS = {
    "verified": "已按业务口径计算",
    "partial": "部分结果，尚未完整核验",
    "insufficient": "证据不足，未形成结论",
    "error": "本项查询未完成",
}
SOURCE_BINDING_HISTORY_NOTICE = (
    "这条历史通用回答尚未逐行核对数字、明细与来源归属。原内容仅作历史记录，"
    "不作为已核验结论，也不用于后续追问；请重新查询。"
)


def _unbound_general_result(result):
    return (result.get("intent") == "general_database_agent"
            and result.get("source_binding_version") != GENERAL_SOURCE_BINDING_VERSION)


def _present_sections(result, *, business_policy_version, access_policy_fingerprint, administrator, legacy):
    sections = []
    supplied = result.get("report_sections") or ()
    if not isinstance(supplied, (tuple, list)):
        supplied = [None]
    bounded = list(supplied[:6]) + ([None] if len(supplied) > 6 else [])
    for index, raw in enumerate(bounded):
        section = dict(raw) if isinstance(raw, Mapping) else {}
        raw_child = section.get("result")
        child = dict(raw_child) if isinstance(raw_child, Mapping) else {}
        forbidden = (not administrator and child.get("access_policy_fingerprint", access_policy_fingerprint) != access_policy_fingerprint)
        if forbidden or child.get("report_sections") or not isinstance(raw_child, Mapping):
            section = {"id": str(index + 1), "title": f"结果 {index + 1}", "question": "", "status": "insufficient", "error_code": ""}
            child = {"answer": "此分项的资料范围无法确认，请重新提问。", "verification_status": "insufficient", "context_excluded": True}
        child_legacy = legacy or child.get("business_policy_version") != business_policy_version
        source_legacy = _unbound_general_result(child)
        status = section.get("status")
        if status not in VERIFICATION_LABELS or status != child.get("verification_status"):
            status = "insufficient"
        if source_legacy:
            status = "insufficient"
            child.update(context_excluded=True, is_legacy_source_binding=True,
                         history_notice=SOURCE_BINDING_HISTORY_NOTICE)
        section["status"] = status
        section["verification_label"] = ("历史来源未核验，请重新查询" if source_legacy
                                          else "历史口径，请重新查询" if child_legacy else VERIFICATION_LABELS[status])
        if status == "error":
            child.update(facts=(), records=(), record_columns=(), record_count=0)
        warnings = child.get("warnings") or ()
        warnings = warnings if isinstance(warnings, (list, tuple)) else ()
        if source_legacy:
            warnings = (*warnings, SOURCE_BINDING_HISTORY_NOTICE)
        child.update(verification_status=status, is_legacy_policy=child_legacy,
                     verification_label=section["verification_label"],
                     visible_warnings=list(dict.fromkeys(str(value) for value in warnings if str(value).strip())))
        child.pop("report_sections", None)
        section["result"] = child
        sections.append(section)
    return sections


def present_messages(messages, *, business_policy_version: str,
                     access_policy_fingerprint: str, administrator: bool):
    """Annotate history without mutating or replacing the persisted answer.

    A historical administrator response must not outlive the account's current
    read permission. Unversioned historical evidence has no reliable access
    provenance and is therefore withheld from non-administrators as well.
    """
    output = []
    for message in messages:
        item = dict(message)
        if item.get("role") != "assistant" or item.get("is_error"):
            output.append(item)
            continue
        result = dict(item.get("result") or {})
        if not administrator and result.get("access_policy_fingerprint") != access_policy_fingerprint:
            item.update(content="这条历史回答的资料权限无法按当前账号确认，请重新提问。", result=None,
                        context_excluded=True)
            output.append(item)
            continue
        legacy = result.get("business_policy_version") != business_policy_version
        source_legacy = _unbound_general_result(result)
        status = str(result.get("verification_status") or "insufficient")
        result["report_sections"] = _present_sections(result, business_policy_version=business_policy_version,
                access_policy_fingerprint=access_policy_fingerprint, administrator=administrator, legacy=legacy)
        if result["report_sections"] and status == "verified" and any(section["status"] != "verified" or section["result"].get("is_legacy_policy") for section in result["report_sections"]):
            status = result["verification_status"] = "partial"
        child_source_legacy = any(section["result"].get("is_legacy_source_binding") for section in result["report_sections"])
        if source_legacy:
            status = result["verification_status"] = "insufficient"
        if source_legacy or child_source_legacy:
            # A compound parent summary can repeat an unbound child's numbers.
            # Keep visible history, but never inherit that entire old summary.
            item["context_excluded"] = True
            result.update(context_excluded=True, is_legacy_source_binding=True)
        result["verification_label"] = ("历史来源未核验，请重新查询" if source_legacy or child_source_legacy
                                          else "历史口径，请重新查询" if legacy else VERIFICATION_LABELS.get(status, VERIFICATION_LABELS["insufficient"]))
        result["history_notice"] = (
            "这条回答生成于旧业务口径。原内容仅作历史记录，不代表现行出货统计；请重新提问，按采购计划交货日期、产品数量及客户 PO 去重重新计算。"
            if legacy else ""
        )
        if source_legacy or child_source_legacy:
            result["history_notice"] = " ".join(filter(None, (result["history_notice"], SOURCE_BINDING_HISTORY_NOTICE)))
        result["is_legacy_policy"] = legacy
        item["result"] = result
        output.append(item)
    return tuple(output)


def _connect(path: Path) -> sqlite3.Connection:
    connection = sqlite3.connect(str(path), timeout=10.0)
    connection.row_factory = sqlite3.Row
    connection.execute("PRAGMA foreign_keys = ON")
    connection.execute("PRAGMA busy_timeout = 10000")
    return connection


def _connect_read_only(path: Path) -> sqlite3.Connection:
    """Open an existing store without creating or migrating it on a GET."""

    connection = sqlite3.connect(
        f"{path.resolve().as_uri()}?mode=ro",
        uri=True,
        timeout=10.0,
    )
    connection.row_factory = sqlite3.Row
    connection.execute("PRAGMA foreign_keys = ON")
    connection.execute("PRAGMA busy_timeout = 10000")
    return connection


def _is_uninitialized_store_error(error: sqlite3.OperationalError) -> bool:
    message = str(error).casefold()
    return "unable to open database file" in message or "no such table" in message


def _iso(value: datetime) -> str:
    return value.astimezone().isoformat(timespec="seconds")


def _title(question: str) -> str:
    compact = " ".join(str(question or "").split())
    if len(compact) <= MAX_TITLE_LENGTH:
        return compact
    return compact[: MAX_TITLE_LENGTH - 1].rstrip() + "…"


def _conversation_id(value: object) -> str:
    text = str(value or "").strip()
    if not text:
        return ""
    try:
        parsed = uuid.UUID(text)
    except (TypeError, ValueError, AttributeError):
        return ""
    return str(parsed)


def ensure_store(path: Path | str) -> Path:
    """Initialize the store at the explicit application bootstrap boundary."""

    db_path = Path(path)
    db_path.parent.mkdir(parents=True, exist_ok=True)
    with _connect(db_path) as connection:
        connection.execute("PRAGMA journal_mode = WAL")
        connection.executescript(
            """
            CREATE TABLE IF NOT EXISTS conversations (
                id TEXT PRIMARY KEY,
                user_id INTEGER NOT NULL,
                title TEXT NOT NULL,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL
            );

            CREATE INDEX IF NOT EXISTS idx_changxiang_ai_conversations_user_updated
                ON conversations(user_id, updated_at DESC);

            CREATE UNIQUE INDEX IF NOT EXISTS idx_changxiang_ai_conversations_owner
                ON conversations(id, user_id);

            CREATE TABLE IF NOT EXISTS messages (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                conversation_id TEXT NOT NULL,
                user_id INTEGER NOT NULL,
                role TEXT NOT NULL CHECK(role IN ('user', 'assistant')),
                content TEXT NOT NULL,
                result_json TEXT NOT NULL DEFAULT '',
                is_error INTEGER NOT NULL DEFAULT 0 CHECK(is_error IN (0, 1)),
                created_at TEXT NOT NULL,
                FOREIGN KEY(conversation_id) REFERENCES conversations(id) ON DELETE CASCADE,
                FOREIGN KEY(conversation_id, user_id)
                    REFERENCES conversations(id, user_id) ON DELETE CASCADE
            );

            CREATE INDEX IF NOT EXISTS idx_changxiang_ai_messages_conversation_id
                ON messages(conversation_id, id);
            """
        )
    return db_path


class ConversationStore:
    """Persist chat history without granting any database access to the model."""

    def __init__(self, path: Path | str) -> None:
        self.path = Path(path)

    def list_conversations(
        self,
        *,
        user_id: int,
        limit: int = MAX_CONVERSATIONS,
    ) -> tuple[dict[str, object], ...]:
        bounded_limit = max(1, min(int(limit), MAX_CONVERSATIONS))
        try:
            with _connect_read_only(self.path) as connection:
                rows = connection.execute(
                    """
                    SELECT conversations.id,
                           conversations.title,
                           conversations.created_at,
                           conversations.updated_at,
                           COUNT(messages.id) AS message_count
                      FROM conversations
                 LEFT JOIN messages
                        ON messages.conversation_id = conversations.id
                       AND messages.user_id = conversations.user_id
                     WHERE conversations.user_id = ?
                  GROUP BY conversations.id
                  ORDER BY conversations.updated_at DESC
                     LIMIT ?
                    """,
                    (int(user_id), bounded_limit),
                ).fetchall()
        except sqlite3.OperationalError as error:
            if _is_uninitialized_store_error(error):
                return ()
            raise
        return tuple(dict(row) for row in rows)

    def get_conversation(
        self,
        *,
        user_id: int,
        conversation_id: object,
    ) -> dict[str, object] | None:
        normalized_id = _conversation_id(conversation_id)
        if not normalized_id:
            return None
        try:
            with _connect_read_only(self.path) as connection:
                row = connection.execute(
                    """
                    SELECT id, title, created_at, updated_at
                      FROM conversations
                     WHERE id = ? AND user_id = ?
                    """,
                    (normalized_id, int(user_id)),
                ).fetchone()
        except sqlite3.OperationalError as error:
            if _is_uninitialized_store_error(error):
                return None
            raise
        return dict(row) if row is not None else None

    def list_messages(
        self,
        *,
        user_id: int,
        conversation_id: object,
        limit: int = MAX_MESSAGES_PER_CONVERSATION,
    ) -> tuple[dict[str, object], ...]:
        normalized_id = _conversation_id(conversation_id)
        if not normalized_id:
            return ()
        bounded_limit = max(1, min(int(limit), MAX_MESSAGES_PER_CONVERSATION))
        try:
            with _connect_read_only(self.path) as connection:
                rows = connection.execute(
                    """
                    SELECT id, role, content, result_json, is_error, created_at
                      FROM (
                            SELECT messages.id,
                                   messages.role,
                                   messages.content,
                                   messages.result_json,
                                   messages.is_error,
                                   messages.created_at
                              FROM messages
                              JOIN conversations
                                ON conversations.id = messages.conversation_id
                               AND conversations.user_id = messages.user_id
                             WHERE messages.conversation_id = ?
                               AND messages.user_id = ?
                          ORDER BY messages.id DESC
                             LIMIT ?
                           ) recent_messages
                  ORDER BY id ASC
                    """,
                    (normalized_id, int(user_id), bounded_limit),
                ).fetchall()
        except sqlite3.OperationalError as error:
            if _is_uninitialized_store_error(error):
                return ()
            raise
        messages: list[dict[str, object]] = []
        for row in rows:
            result: dict[str, object] | None = None
            raw_result = str(row["result_json"] or "")
            if raw_result:
                try:
                    decoded = json.loads(raw_result)
                except (json.JSONDecodeError, TypeError):
                    decoded = None
                if isinstance(decoded, dict):
                    result = decoded
            messages.append(
                {
                    "id": int(row["id"]),
                    "role": str(row["role"]),
                    "content": str(row["content"]),
                    "result": result,
                    "is_error": bool(row["is_error"]),
                    "created_at": str(row["created_at"]),
                }
            )
        return tuple(messages)

    def delete_conversation(
        self,
        *,
        user_id: int,
        conversation_id: object,
    ) -> bool:
        """Delete one account-owned conversation and its cascaded messages."""

        normalized_id = _conversation_id(conversation_id)
        if not normalized_id:
            return False
        with _connect(self.path) as connection:
            connection.execute("BEGIN IMMEDIATE")
            cursor = connection.execute(
                "DELETE FROM conversations WHERE id = ? AND user_id = ?",
                (normalized_id, int(user_id)),
            )
        return cursor.rowcount == 1

    def start_turn(
        self,
        *,
        user_id: int,
        conversation_id: object,
        question: str,
        now: datetime,
    ) -> str:
        content = str(question or "").strip()
        if not content or len(content) > MAX_USER_MESSAGE_LENGTH:
            raise ValueError("invalid conversation message")
        supplied_id = str(conversation_id or "").strip()
        normalized_id = _conversation_id(conversation_id)
        if supplied_id and not normalized_id:
            raise LookupError("conversation not found")
        timestamp = _iso(now)
        with _connect(self.path) as connection:
            connection.execute("BEGIN IMMEDIATE")
            if normalized_id:
                owned = connection.execute(
                    "SELECT 1 FROM conversations WHERE id = ? AND user_id = ?",
                    (normalized_id, int(user_id)),
                ).fetchone()
                if owned is None:
                    raise LookupError("conversation not found")
            else:
                normalized_id = str(uuid.uuid4())
                connection.execute(
                    """
                    INSERT INTO conversations(id, user_id, title, created_at, updated_at)
                    VALUES (?, ?, ?, ?, ?)
                    """,
                    (normalized_id, int(user_id), _title(content), timestamp, timestamp),
                )
            connection.execute(
                """
                INSERT INTO messages(
                    conversation_id, user_id, role, content, result_json, is_error, created_at
                ) VALUES (?, ?, 'user', ?, '', 0, ?)
                """,
                (normalized_id, int(user_id), content, timestamp),
            )
            connection.execute(
                "UPDATE conversations SET updated_at = ? WHERE id = ? AND user_id = ?",
                (timestamp, normalized_id, int(user_id)),
            )
        return normalized_id

    def append_assistant(
        self,
        *,
        user_id: int,
        conversation_id: object,
        content: str,
        now: datetime,
        result: dict[str, object] | None = None,
        is_error: bool = False,
    ) -> None:
        normalized_id = _conversation_id(conversation_id)
        message = str(content or "").strip()
        if (
            not normalized_id
            or not message
            or len(message) > MAX_ASSISTANT_MESSAGE_LENGTH
        ):
            raise ValueError("invalid assistant message")
        encoded_result = ""
        if result is not None:
            encoded_result = json.dumps(
                result,
                ensure_ascii=False,
                separators=(",", ":"),
            )
            if len(encoded_result.encode("utf-8")) > MAX_RESULT_JSON_BYTES:
                raise ValueError("assistant result is too large")
        timestamp = _iso(now)
        with _connect(self.path) as connection:
            connection.execute("BEGIN IMMEDIATE")
            owned = connection.execute(
                "SELECT 1 FROM conversations WHERE id = ? AND user_id = ?",
                (normalized_id, int(user_id)),
            ).fetchone()
            if owned is None:
                raise LookupError("conversation not found")
            connection.execute(
                """
                INSERT INTO messages(
                    conversation_id, user_id, role, content, result_json, is_error, created_at
                ) VALUES (?, ?, 'assistant', ?, ?, ?, ?)
                """,
                (
                    normalized_id,
                    int(user_id),
                    message,
                    encoded_result,
                    1 if is_error else 0,
                    timestamp,
                ),
            )
            connection.execute(
                "UPDATE conversations SET updated_at = ? WHERE id = ? AND user_id = ?",
                (timestamp, normalized_id, int(user_id)),
            )
