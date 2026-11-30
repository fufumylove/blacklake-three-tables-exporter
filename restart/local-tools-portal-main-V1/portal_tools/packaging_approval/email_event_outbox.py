"""Replay durable packaging-email intents into the hourly digest ledger.

The hourly digest database deliberately remains independent from the packaging
workflow database.  Comments, replies, and project deletion are committed in
the workflow database first, so SQLite triggers create a small, recipient
snapshot intent in that same transaction.  This module is the only bridge to
the digest ledger: it claims an intent, materializes recipient-specific digest
events, and marks the intent complete only after every recipient has either
been accepted or was already present in the digest ledger.

There is intentionally no SMTP code here.  A crash after the digest insert and
before the acknowledgement is safe because the next replay receives the
digest ledger's stable-key ``duplicate`` result and can then acknowledge the
business intent without creating another email event.
"""

from __future__ import annotations

import os
import sqlite3
import stat
import time
import uuid
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Iterator
from urllib.parse import quote, urlsplit

from packaging_approval_store import (
    PackagingEmailEventOutboxSchemaError,
    validate_packaging_email_event_outbox_schema,
)
from portal_tools.sqlite_readonly import (
    ImmutableSQLiteReadOnlyError,
    connect_immutable_read_only,
)
from portal_tools.packaging_approval.email_digests import (
    PackagingEmailDigestConfig,
    PackagingEmailDigestEnqueueResult,
    PackagingEmailDigestEvent,
    default_packaging_email_digest_config,
    enqueue_packaging_email_digest_event,
)


_OUTBOX_TABLE = "packaging_email_event_outbox"
_OUTBOX_RECIPIENTS_TABLE = "packaging_email_event_outbox_recipients"


class PackagingEmailEventOutboxError(RuntimeError):
    """The business-side email intent outbox cannot be used safely."""


@dataclass(frozen=True, slots=True)
class PackagingEmailEventOutboxConfig:
    """Configuration for replaying business intents without importing Flask."""

    enabled: bool
    project_db_path: Path
    digest_config: PackagingEmailDigestConfig
    public_base_url: str = ""
    claim_ttl_seconds: float = 600.0
    max_events_per_run: int = 200


@dataclass(slots=True)
class PackagingEmailEventOutboxRunResult:
    enabled: bool
    ready: bool = False
    claimed: int = 0
    materialized: int = 0
    duplicate: int = 0
    failed: int = 0
    pending: int = 0
    recovered: int = 0
    error_code: str = ""

    def as_payload(self) -> dict[str, object]:
        return {
            "email_event_outbox_enabled": self.enabled,
            "email_event_outbox_ready": self.ready,
            "email_event_outbox_claimed": self.claimed,
            "email_event_outbox_materialized": self.materialized,
            "email_event_outbox_duplicate": self.duplicate,
            "email_event_outbox_failed": self.failed,
            "email_event_outbox_pending": self.pending,
            "email_event_outbox_recovered": self.recovered,
            "email_event_outbox_error_code": self.error_code,
        }


@dataclass(frozen=True, slots=True)
class _ClaimedIntent:
    intent_id: int
    claim_token: str


def default_packaging_email_event_outbox_config() -> PackagingEmailEventOutboxConfig:
    """Build the independent replay configuration from the runtime settings."""

    from portal_settings import PORTAL_RUNTIME_DIR, PUBLIC_BASE_URL

    digest_config = default_packaging_email_digest_config()
    runtime_dir = (
        Path(PORTAL_RUNTIME_DIR).expanduser()
        if PORTAL_RUNTIME_DIR
        else Path(__file__).resolve().parents[2] / ".runtime"
    )
    project_db_path = digest_config.project_db_path or (
        runtime_dir / "packaging_approval" / "packaging_approval.db"
    )
    return PackagingEmailEventOutboxConfig(
        enabled=bool(digest_config.enabled),
        project_db_path=Path(project_db_path),
        digest_config=digest_config,
        public_base_url=str(PUBLIC_BASE_URL or ""),
    )


def check_packaging_email_event_outbox_readiness(
    *,
    config: PackagingEmailEventOutboxConfig | None = None,
) -> PackagingEmailEventOutboxRunResult:
    """Read-only schema and arming check for the business intent outbox.

    It never invokes the store migration, claims work, creates files, or
    contacts SMTP.  The desired arming state must match the hourly email flag:
    matching false prevents events created while delivery is disabled from
    being backfilled on a future enablement.
    """

    try:
        selected_config = config or default_packaging_email_event_outbox_config()
    except Exception:
        return PackagingEmailEventOutboxRunResult(
            enabled=False,
            failed=1,
            error_code="invalid_config",
        )

    result = PackagingEmailEventOutboxRunResult(enabled=bool(selected_config.enabled))
    try:
        _validate_config(selected_config)
        with _connect_read_only(
            Path(selected_config.project_db_path),
            strict_read_only=True,
        ) as connection:
            _check_schema(connection, expected_enabled=bool(selected_config.enabled))
    except PackagingEmailEventOutboxError as exc:
        result.failed = 1
        result.error_code = _error_code(exc)
        return result
    except Exception:
        result.failed = 1
        result.error_code = "event_outbox_check_failed"
        return result
    result.ready = True
    return result


def replay_packaging_email_event_outbox(
    *,
    now: float | None = None,
    config: PackagingEmailEventOutboxConfig | None = None,
    enqueue_event: Callable[..., PackagingEmailDigestEnqueueResult] = enqueue_packaging_email_digest_event,
) -> PackagingEmailEventOutboxRunResult:
    """Materialize pending business intents into the digest event ledger.

    The replay deliberately accepts a per-event enqueue seam for focused tests.
    Production calls the existing durable digest enqueue implementation.  A
    failed enqueue releases the claim back to ``pending``; an interrupted
    process leaves it ``materializing`` until its lease expires.
    """

    try:
        selected_config = config or default_packaging_email_event_outbox_config()
    except Exception:
        return PackagingEmailEventOutboxRunResult(
            enabled=False,
            failed=1,
            error_code="invalid_config",
        )
    result = PackagingEmailEventOutboxRunResult(enabled=bool(selected_config.enabled))
    if not selected_config.enabled:
        return result

    # ``--check`` deliberately uses immutable SQLite and refuses WAL/journal
    # sidecars so that it cannot alter any runtime file.  A live replay worker
    # must instead read the current WAL state: sharing the strict preflight
    # path here would make normal five-minute delivery fail whenever the web
    # application has an active WAL sidecar.
    try:
        _check_runtime_readiness(selected_config)
    except PackagingEmailEventOutboxError as exc:
        result.failed = 1
        result.error_code = _error_code(exc)
        return result
    except Exception:
        result.failed = 1
        result.error_code = "event_outbox_runtime_check_failed"
        return result
    result.ready = True
    current_time = float(time.time() if now is None else now)
    if current_time <= 0:
        result.failed = 1
        result.error_code = "invalid_run_time"
        return result

    try:
        claimed, recovered = _claim_pending_intents(selected_config, now=current_time)
        result.claimed = len(claimed)
        result.recovered = recovered
        for claim in claimed:
            try:
                event_row, recipients = _load_claimed_intent(selected_config, claim)
                if not recipients:
                    if _mark_materialized(selected_config, claim, now=current_time):
                        result.materialized += 1
                    continue
                duplicate_count = 0
                for recipient in recipients:
                    event = _digest_event_from_claim(
                        event_row,
                        recipient=recipient,
                        public_base_url=selected_config.public_base_url,
                    )
                    enqueue_result = enqueue_event(
                        event,
                        config=selected_config.digest_config,
                        now=current_time,
                    )
                    if bool(getattr(enqueue_result, "accepted", False)):
                        continue
                    if bool(getattr(enqueue_result, "duplicate", False)):
                        duplicate_count += 1
                        continue
                    raise PackagingEmailEventOutboxError(
                        _enqueue_error_code(enqueue_result)
                    )
                if _mark_materialized(selected_config, claim, now=current_time):
                    result.materialized += 1
                    result.duplicate += duplicate_count
            except Exception as exc:
                # Do not catch BaseException: KeyboardInterrupt/SystemExit must
                # leave the lease in place so the next worker recovers it using
                # the stable digest event key rather than guessing delivery.
                _release_claim(selected_config, claim, error_code=_error_code(exc))
                result.failed += 1
                result.error_code = result.error_code or "event_outbox_materialization_failed"
        result.pending = _pending_count(selected_config)
    except PackagingEmailEventOutboxError as exc:
        result.failed += 1
        result.error_code = result.error_code or _error_code(exc)
    except Exception:
        result.failed += 1
        result.error_code = result.error_code or "event_outbox_worker_failed"
    return result


def _validate_config(config: PackagingEmailEventOutboxConfig) -> None:
    path = Path(config.project_db_path)
    if not path.is_absolute():
        raise PackagingEmailEventOutboxError("event_outbox_invalid_path")
    if float(config.claim_ttl_seconds) < 1 or float(config.claim_ttl_seconds) > 86400:
        raise PackagingEmailEventOutboxError("event_outbox_invalid_claim_ttl")
    if int(config.max_events_per_run) < 1 or int(config.max_events_per_run) > 1000:
        raise PackagingEmailEventOutboxError("event_outbox_invalid_limit")
    if bool(config.enabled) != bool(config.digest_config.enabled):
        raise PackagingEmailEventOutboxError("event_outbox_flag_mismatch")
    if config.enabled:
        _project_detail_url(project_id=1, base=config.public_base_url)


def _check_runtime_readiness(config: PackagingEmailEventOutboxConfig) -> None:
    """Validate a live worker against the current SQLite state.

    This is intentionally separate from the strict ``--check`` preflight.  A
    normal read-only connection is allowed to follow a live WAL, while the
    immutable preflight connection must reject one to remain non-mutating.
    ``_claim_pending_intents`` repeats the schema assertion inside its write
    transaction so a post-check change cannot silently claim an invalid queue.
    """

    _validate_config(config)
    with _connect_read_only(Path(config.project_db_path)) as connection:
        _check_schema(connection, expected_enabled=bool(config.enabled))


def _assert_safe_database_path(path: Path) -> None:
    try:
        linked = os.lstat(path)
    except OSError as exc:
        raise PackagingEmailEventOutboxError("event_outbox_database_unavailable") from exc
    if (
        not path.is_absolute()
        or stat.S_ISLNK(linked.st_mode)
        or not stat.S_ISREG(linked.st_mode)
        or linked.st_nlink != 1
    ):
        raise PackagingEmailEventOutboxError("event_outbox_database_unsafe")


@contextmanager
def _connect_read_only(
    path: Path,
    *,
    strict_read_only: bool = False,
) -> Iterator[sqlite3.Connection]:
    _assert_safe_database_path(path)
    if strict_read_only:
        try:
            with connect_immutable_read_only(path, timeout=5) as connection:
                connection.row_factory = sqlite3.Row
                connection.execute("PRAGMA query_only = ON")
                connection.execute("PRAGMA busy_timeout = 5000")
                yield connection
        except ImmutableSQLiteReadOnlyError as exc:
            raise PackagingEmailEventOutboxError("event_outbox_database_strict_read_failed") from exc
        except PackagingEmailEventOutboxError:
            raise
        except sqlite3.Error as exc:
            raise PackagingEmailEventOutboxError("event_outbox_database_read_failed") from exc
        return
    uri_path = quote(str(path), safe="/")
    try:
        connection = sqlite3.connect(f"file:{uri_path}?mode=ro", uri=True, timeout=5)
    except sqlite3.Error as exc:
        raise PackagingEmailEventOutboxError("event_outbox_database_read_failed") from exc
    try:
        connection.row_factory = sqlite3.Row
        connection.execute("PRAGMA query_only = ON")
        connection.execute("PRAGMA busy_timeout = 5000")
        yield connection
    except PackagingEmailEventOutboxError:
        raise
    except sqlite3.Error as exc:
        raise PackagingEmailEventOutboxError("event_outbox_database_read_failed") from exc
    finally:
        connection.close()


@contextmanager
def _connect_writable(path: Path) -> Iterator[sqlite3.Connection]:
    _assert_safe_database_path(path)
    try:
        connection = sqlite3.connect(str(path), timeout=5)
    except sqlite3.Error as exc:
        raise PackagingEmailEventOutboxError("event_outbox_database_write_failed") from exc
    try:
        connection.row_factory = sqlite3.Row
        connection.execute("PRAGMA foreign_keys = ON")
        connection.execute("PRAGMA busy_timeout = 5000")
        yield connection
        connection.commit()
    except PackagingEmailEventOutboxError:
        connection.rollback()
        raise
    except sqlite3.Error as exc:
        connection.rollback()
        raise PackagingEmailEventOutboxError("event_outbox_database_write_failed") from exc
    except Exception:
        connection.rollback()
        raise
    finally:
        connection.close()


def _check_schema(connection: sqlite3.Connection, *, expected_enabled: bool) -> None:
    try:
        validate_packaging_email_event_outbox_schema(
            connection,
            expected_enabled=bool(expected_enabled),
        )
    except PackagingEmailEventOutboxSchemaError as exc:
        raise PackagingEmailEventOutboxError(str(exc)) from exc


def _claim_pending_intents(
    config: PackagingEmailEventOutboxConfig,
    *,
    now: float,
) -> tuple[list[_ClaimedIntent], int]:
    claims: list[_ClaimedIntent] = []
    recovered = 0
    with _connect_writable(Path(config.project_db_path)) as connection:
        connection.execute("BEGIN IMMEDIATE")
        _check_schema(connection, expected_enabled=True)
        stale_before = now - float(config.claim_ttl_seconds)
        cursor = connection.execute(
            f"""
            UPDATE {_OUTBOX_TABLE}
            SET status = 'pending', claim_token = '', claimed_at = NULL,
                last_error = CASE
                    WHEN last_error = '' THEN 'claim_expired'
                    ELSE last_error
                END
            WHERE status = 'materializing'
              AND claimed_at IS NOT NULL
              AND claimed_at < ?
            """,
            (stale_before,),
        )
        recovered = int(cursor.rowcount or 0)
        rows = connection.execute(
            f"""
            SELECT id
            FROM {_OUTBOX_TABLE}
            WHERE status = 'pending'
            ORDER BY occurred_at ASC, id ASC
            LIMIT ?
            """,
            (int(config.max_events_per_run),),
        ).fetchall()
        for row in rows:
            token = uuid.uuid4().hex
            updated = connection.execute(
                f"""
                UPDATE {_OUTBOX_TABLE}
                SET status = 'materializing', claim_token = ?, claimed_at = ?,
                    attempt_count = attempt_count + 1, last_error = ''
                WHERE id = ? AND status = 'pending'
                """,
                (token, now, int(row["id"])),
            )
            if int(updated.rowcount or 0) == 1:
                claims.append(_ClaimedIntent(intent_id=int(row["id"]), claim_token=token))
    return claims, recovered


def _load_claimed_intent(
    config: PackagingEmailEventOutboxConfig,
    claim: _ClaimedIntent,
) -> tuple[sqlite3.Row, list[sqlite3.Row]]:
    with _connect_read_only(Path(config.project_db_path)) as connection:
        row = connection.execute(
            f"""
            SELECT outbox.id, outbox.source_event_key, outbox.event_key,
                   outbox.notification_variant, outbox.project_id, outbox.version_id,
                   outbox.comment_id, outbox.occurred_at,
                   project.title AS project_title, project.status AS project_status,
                   project.archived_at AS project_archived_at,
                   project.deleted_at AS project_deleted_at,
                   version.version_label AS version_label,
                   comment.comment_text AS comment_text,
                   comment.role_key AS comment_role_key,
                   comment.parent_comment_id AS comment_parent_comment_id,
                   comment.created_by_name AS actor_name
            FROM {_OUTBOX_TABLE} AS outbox
            INNER JOIN packaging_projects AS project ON project.id = outbox.project_id
            LEFT JOIN packaging_versions AS version ON version.id = outbox.version_id
            LEFT JOIN packaging_comments AS comment ON comment.id = outbox.comment_id
            WHERE outbox.id = ?
              AND outbox.status = 'materializing'
              AND outbox.claim_token = ?
            """,
            (claim.intent_id, claim.claim_token),
        ).fetchone()
        if row is None:
            raise PackagingEmailEventOutboxError("event_outbox_claim_lost")
        recipients = connection.execute(
            f"""
            SELECT recipient_user_id, recipient_name
            FROM {_OUTBOX_RECIPIENTS_TABLE}
            WHERE outbox_id = ?
            ORDER BY recipient_user_id ASC
            """,
            (claim.intent_id,),
        ).fetchall()
    return row, recipients


def _mark_materialized(
    config: PackagingEmailEventOutboxConfig,
    claim: _ClaimedIntent,
    *,
    now: float,
) -> bool:
    with _connect_writable(Path(config.project_db_path)) as connection:
        cursor = connection.execute(
            f"""
            UPDATE {_OUTBOX_TABLE}
            SET status = 'materialized', materialized_at = ?, claim_token = '',
                claimed_at = NULL, last_error = ''
            WHERE id = ? AND status = 'materializing' AND claim_token = ?
            """,
            (now, claim.intent_id, claim.claim_token),
        )
    return int(cursor.rowcount or 0) == 1


def _release_claim(
    config: PackagingEmailEventOutboxConfig,
    claim: _ClaimedIntent,
    *,
    error_code: str,
) -> None:
    try:
        with _connect_writable(Path(config.project_db_path)) as connection:
            connection.execute(
                f"""
                UPDATE {_OUTBOX_TABLE}
                SET status = 'pending', claim_token = '', claimed_at = ?, last_error = ?
                WHERE id = ? AND status = 'materializing' AND claim_token = ?
                """,
                (None, str(error_code or "event_outbox_materialization_failed")[:160], claim.intent_id, claim.claim_token),
            )
    except Exception:
        # Preserve the original materialization failure; the lease will still
        # expire and be reclaimed by a future worker.
        return


def _pending_count(config: PackagingEmailEventOutboxConfig) -> int:
    with _connect_read_only(Path(config.project_db_path)) as connection:
        row = connection.execute(
            f"SELECT COUNT(*) AS count FROM {_OUTBOX_TABLE} WHERE status != 'materialized'"
        ).fetchone()
    return int(row["count"] if row is not None else 0)


def _digest_event_from_claim(
    row: sqlite3.Row,
    *,
    recipient: sqlite3.Row,
    public_base_url: str,
) -> PackagingEmailDigestEvent:
    event_key = str(row["event_key"] or "").strip()
    variant = str(row["notification_variant"] or "").strip()
    event_type = "reply_added" if event_key == "comment_added" and variant == "reply_added" else event_key
    project_id = int(row["project_id"])
    version_id = int(row["version_id"]) if row["version_id"] is not None else None
    version_label = str(row["version_label"] or "").strip()
    comment_text = str(row["comment_text"] or "").strip()
    role_key = str(row["comment_role_key"] or "").strip()
    summary = comment_text
    if role_key:
        summary = f"{summary}；留言角色：{role_key}" if summary else f"留言角色：{role_key}"
    if event_type == "deleted":
        summary = "校样已删除。"
    action = {
        "comment_added": "请查看最新留言并按需处理。",
        "reply_added": "请查看最新评论回复并按需处理。",
    }.get(event_type, "")
    return PackagingEmailDigestEvent(
        source_event_key=str(row["source_event_key"] or ""),
        recipient_user_id=int(recipient["recipient_user_id"]),
        recipient_name=str(recipient["recipient_name"] or ""),
        project_id=project_id,
        project_title=str(row["project_title"] or "").strip() or f"包装设计稿 #{project_id}",
        version_id=version_id,
        version_label=version_label,
        event_type=event_type,
        actor_name=str(row["actor_name"] or "").strip() or "系统",
        summary=summary,
        detail_url=_project_detail_url(
            project_id=project_id,
            base=public_base_url,
        ),
        requires_action=bool(action),
        action_text=action,
        current_state=_project_state_label(row),
        occurred_at=float(row["occurred_at"]),
    )


def _project_state_label(row: sqlite3.Row) -> str:
    if row["project_deleted_at"] is not None:
        return "已删除"
    if row["project_archived_at"] is not None:
        return "已存档"
    return {
        "reviewing": "内部审核中",
        "needs_revision": "需修改",
        "approved_internal": "内部已定稿",
        "sent_to_customer": "内部完成",
    }.get(str(row["project_status"] or "").strip(), "")


def _project_detail_url(*, project_id: int, base: str) -> str:
    normalized = str(base or "").strip().rstrip("/")
    parsed = urlsplit(normalized)
    if (
        parsed.scheme.casefold() != "https"
        or not parsed.hostname
        or parsed.username is not None
        or parsed.password is not None
    ):
        raise PackagingEmailEventOutboxError("event_outbox_public_url_invalid")
    return f"{normalized}/packaging-approval/{int(project_id)}"


def _enqueue_error_code(result: object) -> str:
    code = str(getattr(result, "error_code", "") or "").strip()
    return code[:120] or "digest_enqueue_failed"


def _error_code(exc: BaseException) -> str:
    text = str(exc or "").strip()
    if text and all(character.islower() or character.isdigit() or character == "_" for character in text):
        return text[:120]
    return "event_outbox_failure"


__all__ = [
    "PackagingEmailEventOutboxConfig",
    "PackagingEmailEventOutboxError",
    "PackagingEmailEventOutboxRunResult",
    "check_packaging_email_event_outbox_readiness",
    "default_packaging_email_event_outbox_config",
    "replay_packaging_email_event_outbox",
]
