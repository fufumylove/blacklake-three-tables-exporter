"""Application service for the packaging approval lifecycle.

The four operations in this module form one vertical business slice:
create a project, upload a version, record a review decision, and archive the
project.  Flask request handling lives in ``routes.py``; persistence stays in
``packaging_approval_store``.  App-specific audit, upload and DingTalk
integrations are explicit ports instead of module-global bindings.
"""
from __future__ import annotations

import fcntl
import hashlib
import os
import re
import stat
import threading
import time
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Mapping

from packaging_approval_store import (
    add_version,
    archive_project,
    canonical_project_identity,
    create_project,
    delete_decision,
    find_active_project_by_identity,
    get_project,
    get_version,
    hard_delete_project,
    list_decisions,
    list_project_participants,
    list_versions,
    mark_sent_to_customer,
    rollback_archive,
    rollback_decision,
    rollback_sent_to_customer,
    rollback_version,
    set_decision,
    set_project_participants,
    update_project_status,
)


REVIEW_ROLES = (
    ("qa", "质检", "quality"),
    ("sales", "营销", "sales"),
    ("merchandiser", "采购", "purchase"),
    ("data", "数据", "data"),
)
REVIEW_ROLE_KEYS = {role_key for role_key, _label, _department in REVIEW_ROLES}
ROLE_LABELS = {
    "design": "设计",
    **{role_key: label for role_key, label, _department in REVIEW_ROLES},
}
DECISION_LABELS = {
    "approved": "已确认",
    "changes_requested": "需修改",
}

_LOCK_NAMESPACE_HELD = threading.local()
DEPARTMENT_REVIEW_ROLES = {
    "quality": {"qa"},
    "sales": {"sales"},
    "purchase": {"merchandiser"},
}


class PackagingApprovalWorkflowRejected(ValueError):
    """A user-facing workflow rejection with a stable redirect target."""

    def __init__(self, message: str, endpoint: str, **route_values: object) -> None:
        super().__init__(message)
        self.endpoint = endpoint
        self.route_values = route_values


@dataclass(frozen=True)
class PackagingApprovalWorkflowPorts:
    ensure_db: Callable[[], Path]
    current_user: Callable[[], dict[str, object] | None]
    current_user_id: Callable[[], int | None]
    display_name: Callable[[dict[str, object] | None], str]
    participants_from_request: Callable[[], list[dict[str, object]]]
    inspect_design_upload: Callable[[object], dict[str, str]]
    store_design_upload: Callable[[int, object], dict[str, object]]
    set_audit_context: Callable[..., None]
    record_tool_run_event: Callable[..., None]
    record_event: Callable[..., dict[str, object]]
    notify_dingtalk: Callable[..., object]
    sync_dingtalk_todos: Callable[..., None]
    decision_lock_dir: Path
    lock_anchor_dir: Path | None = None
    remove_design_upload: Callable[[int, dict[str, object]], None] | None = None


@dataclass(frozen=True)
class PackagingApprovalCreateResult:
    project: dict[str, object]
    version: dict[str, object]
    project_existed: bool
    review_scope_label: str


@dataclass(frozen=True)
class PackagingApprovalVersionResult:
    project: dict[str, object]
    version: dict[str, object]


@dataclass(frozen=True)
class PackagingApprovalDecisionResult:
    project: dict[str, object]
    role_key: str
    decision: str
    duplicate: bool
    message: str


@dataclass(frozen=True)
class PackagingApprovalParticipantsResult:
    project: dict[str, object]
    participants: list[dict[str, object]]
    changed: bool


@dataclass(frozen=True)
class PackagingApprovalWithdrawResult:
    project: dict[str, object]
    role_key: str
    removed: bool


@dataclass(frozen=True)
class PackagingApprovalCompleteResult:
    project: dict[str, object]
    review_scope_label: str


def _text(form: Mapping[str, object], key: str) -> str:
    value = form.get(key, "")
    return str(value or "")


def _project_identity(project: Mapping[str, object]) -> tuple[str, str, str]:
    return canonical_project_identity(
        title=project.get("title"),
        keycode=project.get("keycode"),
        customer=project.get("customer"),
    )


def _role_label(role_key: object) -> str:
    key = str(role_key or "").strip()
    return ROLE_LABELS.get(key, key or "未指定")


def _participant_role_keys(participants: list[dict[str, object]]) -> set[str]:
    return {
        str(participant.get("role_key") or "").strip()
        for participant in participants
        if str(participant.get("role_key") or "").strip() in REVIEW_ROLE_KEYS
    }


def _participant_signature(
    participants: list[dict[str, object]],
) -> tuple[tuple[str, int | str], ...]:
    signature: list[tuple[str, int | str]] = []
    for participant in participants:
        role_key = str(participant.get("role_key") or "").strip()
        if role_key not in REVIEW_ROLE_KEYS:
            continue
        raw_user_id = participant.get("user_id")
        try:
            marker: int | str = int(raw_user_id) if raw_user_id not in {None, ""} else ""
        except (TypeError, ValueError):
            marker = str(
                participant.get("username") or participant.get("display_name") or ""
            ).strip().lower()
        signature.append((role_key, marker))
    return tuple(sorted(signature))


def _review_scope_label(role_keys: set[str]) -> str:
    labels = [label for role_key, label, _department in REVIEW_ROLES if role_key in role_keys]
    return "、".join(labels) if labels else "指定审核人"


def _require_notification_delivery(result: object) -> None:
    """Turn an explicit gateway failure result into a retry-safe failure.

    The production DingTalk gateway reports delivery counters instead of
    raising.  A failed primary delivery must follow the same compensation path
    as an exception; skipped delivery (for a deliberately disabled gateway) is
    not treated as a workflow failure.
    """
    if not isinstance(result, Mapping):
        return
    try:
        failed = int(result.get("failed") or 0)
    except Exception:
        failed = 0
    if failed > 0:
        raise RuntimeError("包装审批通知发送失败，业务变更已回滚，可安全重试。")


def _is_admin(user: dict[str, object] | None) -> bool:
    return bool(user) and str(user.get("role") or "").strip().lower() == "admin"


def _is_design_user(user: dict[str, object] | None) -> bool:
    return str((user or {}).get("department_id") or "").strip().lower() == "design"


def _can_manage_project(project: dict[str, object], user: dict[str, object] | None) -> bool:
    if _is_admin(user) or _is_design_user(user):
        return True
    if not user or user.get("id") is None or project.get("created_by_user_id") is None:
        return False
    try:
        return int(user["id"]) == int(project["created_by_user_id"])
    except Exception:
        return False


def _can_edit_participants(user: dict[str, object] | None) -> bool:
    if _is_admin(user):
        return True
    return str((user or {}).get("department_id") or "").strip().lower() in {
        "design",
        "sales",
    }


def _allowed_review_role_keys(user: dict[str, object] | None) -> set[str]:
    if _is_admin(user):
        return set(REVIEW_ROLE_KEYS)
    department_id = str((user or {}).get("department_id") or "").strip().lower()
    return set(DEPARTMENT_REVIEW_ROLES.get(department_id, set()))


def _active_review_role_keys(
    participants: list[dict[str, object]],
    user: dict[str, object] | None,
) -> set[str]:
    assigned_role_keys = _participant_role_keys(participants)
    if _is_admin(user):
        return assigned_role_keys or set(REVIEW_ROLE_KEYS)
    if not assigned_role_keys or not user or user.get("id") is None:
        return set()
    try:
        user_id = int(user["id"])
    except Exception:
        return set()
    allowed_role_keys = _allowed_review_role_keys(user)
    return {
        str(participant.get("role_key") or "").strip()
        for participant in participants
        if str(participant.get("role_key") or "").strip() in allowed_role_keys
        and participant.get("user_id") not in {None, ""}
        and int(participant["user_id"]) == user_id
    }


def _decision_summary(
    project: dict[str, object],
    participants: list[dict[str, object]],
    decisions: list[dict[str, object]],
) -> dict[str, object]:
    version_id = int(project.get("current_version_id") or 0) or None
    assigned_role_keys = _participant_role_keys(participants)
    scoped_role_keys = [
        role_key
        for role_key, _label, _department in REVIEW_ROLES
        if not assigned_role_keys or role_key in assigned_role_keys
    ]
    by_role = {str(item.get("role_key") or ""): item for item in decisions}
    approved_count = sum(
        1 for role_key in scoped_role_keys if str((by_role.get(role_key) or {}).get("decision") or "") == "approved"
    )
    revision_count = sum(
        1
        for role_key in scoped_role_keys
        if str((by_role.get(role_key) or {}).get("decision") or "") == "changes_requested"
    )
    total = len(scoped_role_keys)
    return {
        "all_approved": bool(version_id) and total > 0 and approved_count == total and revision_count == 0,
        "has_revision": revision_count > 0,
        "approved_count": approved_count,
        "revision_count": revision_count,
        "total_count": total,
    }


def _absolute_lock_dir(lock_dir: Path) -> Path:
    absolute_dir = Path(os.path.abspath(os.fspath(lock_dir)))
    parts = absolute_dir.parts
    if len(parts) > 1:
        root_alias = Path(absolute_dir.anchor) / parts[1]
        try:
            alias_stat = os.lstat(root_alias)
        except OSError:
            alias_stat = None
        if alias_stat is not None and stat.S_ISLNK(alias_stat.st_mode):
            if alias_stat.st_uid != 0:
                raise RuntimeError("包装审批锁目录位于不可信的根级链接下")
            resolved_alias = Path(os.path.realpath(root_alias))
            absolute_dir = resolved_alias.joinpath(*parts[2:])
    return absolute_dir


def _lock_directory_fd(lock_dir: Path) -> int:
    nofollow = getattr(os, "O_NOFOLLOW", None)
    if nofollow is None:
        raise RuntimeError("当前平台不支持安全的包装审批文件锁")
    directory_flags = os.O_RDONLY | os.O_CLOEXEC | getattr(os, "O_DIRECTORY", 0) | nofollow
    absolute_dir = _absolute_lock_dir(lock_dir)
    current_fd = os.open(absolute_dir.anchor or os.sep, directory_flags)
    try:
        for component in absolute_dir.parts[1:]:
            try:
                next_fd = os.open(component, directory_flags, dir_fd=current_fd)
            except FileNotFoundError:
                try:
                    os.mkdir(component, 0o700, dir_fd=current_fd)
                except FileExistsError:
                    pass
                next_fd = os.open(component, directory_flags, dir_fd=current_fd)
            os.close(current_fd)
            current_fd = next_fd
        directory_stat = os.fstat(current_fd)
        if not stat.S_ISDIR(directory_stat.st_mode):
            raise RuntimeError("包装审批锁目录不是普通目录")
        return current_fd
    except Exception:
        os.close(current_fd)
        raise


def _validate_lock_entry(directory_fd: int, lock_fd: int, lock_name: str) -> None:
    opened = os.fstat(lock_fd)
    current = os.stat(lock_name, dir_fd=directory_fd, follow_symlinks=False)
    if not stat.S_ISREG(opened.st_mode):
        raise RuntimeError("包装审批锁必须是普通文件")
    if (
        not stat.S_ISREG(current.st_mode)
        or current.st_nlink != 1
        or (opened.st_dev, opened.st_ino) != (current.st_dev, current.st_ino)
    ):
        raise RuntimeError("包装审批锁在使用期间被替换")
    if opened.st_nlink != 1:
        raise RuntimeError("包装审批锁必须是单链接普通文件")


def _lock_file_generation(lock_fd: int) -> tuple[int, int, int, int, int, int]:
    opened = os.fstat(lock_fd)
    return (
        opened.st_dev,
        opened.st_ino,
        opened.st_nlink,
        opened.st_size,
        opened.st_mtime_ns,
        opened.st_ctime_ns,
    )


def _validate_lock_directory(lock_dir: Path, directory_fd: int) -> None:
    absolute_dir = _absolute_lock_dir(lock_dir)
    opened = os.fstat(directory_fd)
    current = os.stat(absolute_dir, follow_symlinks=False)
    if (
        not stat.S_ISDIR(opened.st_mode)
        or not stat.S_ISDIR(current.st_mode)
        or (opened.st_dev, opened.st_ino) != (current.st_dev, current.st_ino)
    ):
        raise RuntimeError("包装审批锁目录在使用期间被替换")


@contextmanager
def _lock_namespace(
    lock_dir: Path,
    lock_name: str,
    *,
    shared: bool,
    anchor_dir: Path,
):
    """Protect one logical lock name with a stable parent-level anchor.

    Locking the target directory itself serialized unrelated projects and was
    still vulnerable when that directory was renamed away and restored.  A
    deterministic anchor in the stable parent keeps the same logical key
    coordinated while the target entry or directory is under attack, without
    forcing different project keys through one global mutex.
    """

    absolute_dir = _absolute_lock_dir(lock_dir)
    key = f"{os.fspath(absolute_dir)}\0{lock_name}"
    held = getattr(_LOCK_NAMESPACE_HELD, "items", None)
    if held is None:
        held = {}
        _LOCK_NAMESPACE_HELD.items = held
    existing = held.get(key)
    if existing is not None:
        if bool(existing["shared"]) and not shared:
            raise RuntimeError("包装审批锁不支持在共享临界区内升级为排他锁")
        existing["depth"] += 1
        try:
            directory_fd = int(existing["directory_fd"])
            _validate_lock_directory(lock_dir, directory_fd)
            yield directory_fd
            _validate_lock_directory(lock_dir, directory_fd)
        finally:
            existing["depth"] -= 1
        return

    anchor_dir = _absolute_lock_dir(anchor_dir)
    anchor_name = f".packaging-lock-{hashlib.sha256(key.encode('utf-8')).hexdigest()}.anchor"
    anchor_directory_fd = _lock_directory_fd(anchor_dir)
    try:
        with _safe_process_lock_at(
            anchor_dir,
            anchor_directory_fd,
            anchor_name,
            shared=shared,
        ):
            directory_fd = _lock_directory_fd(lock_dir)
            held[key] = {
                "directory_fd": directory_fd,
                "depth": 1,
                "shared": shared,
            }
            try:
                yield directory_fd
                _validate_lock_directory(lock_dir, directory_fd)
            finally:
                held.pop(key, None)
                os.close(directory_fd)
    finally:
        os.close(anchor_directory_fd)


@contextmanager
def _safe_process_lock_at(
    lock_dir: Path,
    directory_fd: int,
    lock_name: str,
    *,
    shared: bool,
):
    nofollow = getattr(os, "O_NOFOLLOW", None)
    if nofollow is None:
        raise RuntimeError("当前平台不支持安全的包装审批文件锁")
    _validate_lock_directory(lock_dir, directory_fd)
    lock_fd = -1
    locked = False
    try:
        open_flags = os.O_RDWR | os.O_CLOEXEC | getattr(os, "O_NONBLOCK", 0) | nofollow
        try:
            # Darwin/APFS can transiently return ENOENT when two callers use
            # O_CREAT without O_EXCL for the same missing entry.  Make first
            # creation an explicit winner/loser operation; the loser then
            # opens the winner's entry without creation privileges.
            lock_fd = os.open(
                lock_name,
                open_flags | os.O_CREAT | os.O_EXCL,
                0o600,
                dir_fd=directory_fd,
            )
        except FileExistsError:
            lock_fd = os.open(
                lock_name,
                open_flags,
                dir_fd=directory_fd,
            )
        _validate_lock_entry(directory_fd, lock_fd, lock_name)
        fcntl.flock(lock_fd, fcntl.LOCK_SH if shared else fcntl.LOCK_EX)
        locked = True
        _validate_lock_directory(lock_dir, directory_fd)
        _validate_lock_entry(directory_fd, lock_fd, lock_name)
        generation = _lock_file_generation(lock_fd)
        try:
            yield
        finally:
            _validate_lock_directory(lock_dir, directory_fd)
            _validate_lock_entry(directory_fd, lock_fd, lock_name)
            if _lock_file_generation(lock_fd) != generation:
                raise RuntimeError("包装审批锁在临界区内被替换或改写")
    finally:
        if lock_fd >= 0:
            try:
                if locked:
                    fcntl.flock(lock_fd, fcntl.LOCK_UN)
            finally:
                os.close(lock_fd)


@contextmanager
def _safe_process_lock(
    lock_dir: Path,
    lock_name: str,
    *,
    shared: bool = False,
    namespace_guard: bool = True,
    anchor_dir: Path | None = None,
):
    if not namespace_guard:
        # Identity discovery intentionally permits peer uploads. The database
        # unique key remains the durable arbiter, while all mutating project
        # transitions below use the exclusive namespace guard.
        directory_fd = _lock_directory_fd(lock_dir)
        try:
            with _safe_process_lock_at(
                lock_dir,
                directory_fd,
                lock_name,
                shared=shared,
            ):
                yield
        finally:
            os.close(directory_fd)
        return
    absolute_dir = _absolute_lock_dir(lock_dir)
    if anchor_dir is None:
        # The default trust anchor sits above the mutable state subdirectory.
        # Production callers pass the runtime root explicitly; this fallback
        # preserves the same boundary for standalone helpers and tests.
        anchor_dir = absolute_dir.parents[1] if len(absolute_dir.parents) > 1 else absolute_dir.parent
    with _lock_namespace(
        lock_dir,
        lock_name,
        shared=shared,
        anchor_dir=anchor_dir,
    ) as directory_fd:
        with _safe_process_lock_at(
            lock_dir,
            directory_fd,
            lock_name,
            shared=shared,
        ):
            yield


@contextmanager
def _decision_process_lock(
    lock_dir: Path,
    project_id: int,
    version_id: int,
    role_key: str,
    *,
    anchor_dir: Path | None = None,
):
    safe_role = re.sub(r"[^a-zA-Z0-9_-]+", "_", str(role_key or "role"))[:40] or "role"
    lock_name = f"{int(project_id)}-{int(version_id)}-{safe_role}.lock"
    with _safe_process_lock(lock_dir, lock_name, anchor_dir=anchor_dir):
        yield


@contextmanager
def _workflow_process_lock(
    lock_dir: Path,
    lock_key: str,
    *,
    shared: bool = False,
    namespace_guard: bool = True,
    anchor_dir: Path | None = None,
):
    """Serialize cross-worker workflow transitions with a bounded lock name."""
    digest = hashlib.sha256(str(lock_key).encode("utf-8")).hexdigest()
    with _safe_process_lock(
        lock_dir / "workflow",
        f"workflow-{digest}.lock",
        shared=shared,
        namespace_guard=namespace_guard,
        anchor_dir=anchor_dir,
    ):
        yield


class PackagingApprovalWorkflowService:
    """Coordinate the complete packaging approval state-transition slice."""

    def __init__(self, ports: PackagingApprovalWorkflowPorts) -> None:
        self._ports = ports

    @property
    def ports(self) -> PackagingApprovalWorkflowPorts:
        return self._ports

    @staticmethod
    def role_label(role_key: object) -> str:
        return _role_label(role_key)

    def _find_active_project(self, *, title: object, keycode: object, customer: object) -> dict[str, object] | None:
        return find_active_project_by_identity(
            self._ports.ensure_db(),
            title=title,
            keycode=keycode,
            customer=customer,
        )

    def _next_version_label(self, project_id: int) -> str:
        highest = 0
        for version in list_versions(self._ports.ensure_db(), project_id=project_id):
            match = re.fullmatch(r"V(\d+)", str(version.get("version_label") or "").strip(), re.IGNORECASE)
            if match:
                highest = max(highest, int(match.group(1)))
        return f"V{highest + 1}"

    def _remove_design_upload(self, project_id: int, file_info: dict[str, object]) -> None:
        """Remove an upload that never became a durable workflow version."""
        if self._ports.remove_design_upload is not None:
            self._ports.remove_design_upload(int(project_id), dict(file_info))
            return

        relpath = Path(str(file_info.get("stored_relpath") or ""))
        if (
            not relpath.parts
            or relpath.is_absolute()
            or ".." in relpath.parts
            or relpath.parts[0] != str(int(project_id))
        ):
            raise RuntimeError("包装设计稿孤儿文件路径无效，已拒绝清理。")

        candidates: list[Path] = []
        raw_target = file_info.get("target")
        if raw_target:
            target = Path(str(raw_target)).resolve()
            if tuple(target.parts[-len(relpath.parts) :]) == relpath.parts:
                candidates.append(target)
        fallback_root = (self._ports.decision_lock_dir.parent / "files").resolve()
        fallback = (fallback_root / relpath).resolve()
        try:
            fallback.relative_to(fallback_root)
        except ValueError as exc:
            raise RuntimeError("包装设计稿孤儿文件路径越界，已拒绝清理。") from exc
        candidates.append(fallback)

        for candidate in dict.fromkeys(candidates):
            try:
                candidate.unlink(missing_ok=True)
            except TypeError:  # Python < 3.8 compatibility for older servers.
                if candidate.exists():
                    candidate.unlink()

    def _remove_design_upload_if_unreferenced(
        self,
        project_id: int,
        file_info: dict[str, object] | None,
    ) -> None:
        if not file_info:
            return
        relpath = str(file_info.get("stored_relpath") or "")
        if relpath and any(
            str(version.get("stored_relpath") or "") == relpath
            for version in list_versions(self._ports.ensure_db(), project_id=project_id)
        ):
            return
        self._remove_design_upload(project_id, file_info)

    def _compensate_todos(self, project_id: int, *, reason: str) -> None:
        """Best-effort reconciliation after rolling back a state transition."""
        try:
            self._ports.sync_dingtalk_todos(project_id, reason=reason)
        except Exception:
            # The original exception remains the actionable failure. The next
            # normal project refresh re-runs the idempotent todo synchronizer.
            return

    def _project_lock(self, project_id: int):
        return _workflow_process_lock(
            self._ports.decision_lock_dir,
            f"project:{int(project_id)}",
            anchor_dir=self._ports.lock_anchor_dir,
        )

    def _identity_lock(self, identity: tuple[str, str, str], *, shared: bool = False):
        return _workflow_process_lock(
            self._ports.decision_lock_dir,
            f"identity:{identity!r}",
            shared=shared,
            anchor_dir=self._ports.lock_anchor_dir,
        )

    def _refresh_status(self, project_id: int) -> dict[str, object] | None:
        db_path = self._ports.ensure_db()
        project = get_project(db_path, project_id)
        if project is None or project.get("archived_at") or project.get("deleted_at"):
            return project
        if str(project.get("status") or "") == "sent_to_customer":
            return project
        current_version_id = int(project.get("current_version_id") or 0)
        participants = list_project_participants(db_path, project_id=project_id)
        decisions = list_decisions(db_path, project_id=project_id, version_id=current_version_id or None)
        summary = _decision_summary(project, participants, decisions)
        next_status = "needs_revision" if summary["has_revision"] else (
            "approved_internal" if summary["all_approved"] else "reviewing"
        )
        if str(project.get("status") or "") != next_status:
            return update_project_status(db_path, project_id=project_id, status=next_status)
        return project

    def create_project_with_version(
        self,
        form: Mapping[str, object],
        upload: object,
    ) -> PackagingApprovalCreateResult:
        started_at = time.time()
        project: dict[str, object] | None = None
        created_project_id: int | None = None
        project_existed = False
        file_info: dict[str, object] | None = None
        self._ports.set_audit_context(
            tool_key="packaging_approval",
            tool_name="包装设计稿确认",
            source_kind="official_tool",
        )
        try:
            user = self._ports.current_user()
            if not _is_design_user(user):
                raise ValueError("只有设计部门可以新建包装设计稿确认流程。")
            self._ports.inspect_design_upload(upload)
            participants = self._ports.participants_from_request()
            if not participants:
                raise ValueError("请至少指定一个审核人。")
            review_scope_label = _review_scope_label(_participant_role_keys(participants))
            title = _text(form, "title")
            keycode = _text(form, "keycode")
            customer = _text(form, "customer")
            identity = _project_identity({"title": title, "keycode": keycode, "customer": customer})
            # The shared identity lock covers discovery through commit. Peer
            # uploads can still run together and the durable unique index
            # arbitrates creation, while exclusive cleanup cannot slip into
            # the discovery-before-upload window and delete their reservation.
            with self._identity_lock(identity, shared=True):
                existing = self._find_active_project(title=title, keycode=keycode, customer=customer)
                project_existed = existing is not None
                if existing is not None:
                    project = existing
                else:
                    try:
                        project = create_project(
                            self._ports.ensure_db(),
                            title=title,
                            keycode=keycode,
                            customer=customer,
                            description=_text(form, "description"),
                            created_by_user_id=self._ports.current_user_id(),
                        )
                        created_project_id = int(project["id"])
                    except ValueError as exc:
                        project = self._find_active_project(
                            title=title,
                            keycode=keycode,
                            customer=customer,
                        )
                        if project is None:
                            raise exc
                        project_existed = True

                project_id = int(project["id"])
                file_info = self._ports.store_design_upload(project_id, upload)
                return self._commit_home_upload(
                    started_at=started_at,
                    form=form,
                    project=project,
                    project_existed=project_existed,
                    participants=participants,
                    review_scope_label=review_scope_label,
                    file_info=file_info,
                )
        except Exception as exc:
            if project is not None:
                identity = _project_identity(project)
                with self._identity_lock(identity):
                    project_id = int(project["id"])
                    self._remove_design_upload_if_unreferenced(project_id, file_info)
                    with self._project_lock(project_id):
                        current = get_project(self._ports.ensure_db(), project_id)
                        if (
                            created_project_id == project_id
                            and current is not None
                            and not list_versions(self._ports.ensure_db(), project_id=project_id)
                        ):
                            hard_delete_project(self._ports.ensure_db(), project_id=project_id)
            self._ports.record_tool_run_event(
                tool_key="packaging_approval",
                tool_name="包装设计稿确认",
                source_kind="official_tool",
                status="failed",
                duration_ms=int((time.time() - started_at) * 1000),
                upload_count=0,
                output_names=[],
                error_message=str(exc),
                metadata={"action": "create_project", "project_id": (project or {}).get("id")},
            )
            raise

    def _commit_home_upload(
        self,
        *,
        started_at: float,
        form: Mapping[str, object],
        project: dict[str, object],
        project_existed: bool,
        participants: list[dict[str, object]],
        review_scope_label: str,
        file_info: dict[str, object],
    ) -> PackagingApprovalCreateResult:
        project_id = int(project["id"])
        with self._project_lock(project_id):
            current = get_project(self._ports.ensure_db(), project_id)
            if current is None:
                raise PackagingApprovalWorkflowRejected("包装设计稿确认项目不存在。", "packaging_approval_home")
            if current.get("deleted_at"):
                raise PackagingApprovalWorkflowRejected("这个项目已删除，不能上传新版。", "packaging_approval_home")
            if current.get("archived_at"):
                raise PackagingApprovalWorkflowRejected(
                    "这个项目已存档，不能上传新版。",
                    "packaging_approval_project_detail",
                    project_id=project_id,
                )
            previous_project = dict(current)
            had_versions = bool(list_versions(self._ports.ensure_db(), project_id=project_id))
            version: dict[str, object] | None = None
            try:
                # Only the first successful version establishes the participant
                # set. Re-uploading an existing project never replaces it.
                if not had_versions:
                    set_project_participants(
                        self._ports.ensure_db(),
                        project_id=project_id,
                        participants=participants,
                    )
                requested_version_label = _text(form, "version_label").strip()
                if had_versions and (not requested_version_label or requested_version_label.upper() == "V1"):
                    version_label = self._next_version_label(project_id)
                else:
                    version_label = requested_version_label or "V1"
                version = add_version(
                    self._ports.ensure_db(),
                    project_id=project_id,
                    version_label=version_label,
                    notes=_text(form, "version_notes"),
                    original_name=str(file_info["original_name"]),
                    stored_relpath=str(file_info["stored_relpath"]),
                    mimetype=str(file_info["mimetype"]),
                    size_bytes=int(file_info["size_bytes"]),
                    uploaded_by_user_id=self._ports.current_user_id(),
                )
                event_key = "version_uploaded" if had_versions else "project_created"
                # Todo synchronization is idempotent and compensable. Keep the
                # irreversible announcement last so a todo failure can never
                # announce a version that is subsequently rolled back.
                self._ports.sync_dingtalk_todos(project_id, reason=event_key)
                _require_notification_delivery(
                    self._ports.notify_dingtalk(
                        event_key,
                        project_id=project_id,
                        version=version,
                        note=_text(form, "version_notes").strip(),
                        extra_fields=[("AI预审", "进入稿件详情后可开始")],
                        source_event_key=f"packaging-version:{int(version['id'])}:{event_key}",
                    )
                )
            except Exception:
                rolled_back = version is None
                if version is not None:
                    rollback_version(
                        self._ports.ensure_db(),
                        project_id=project_id,
                        version_id=int(version["id"]),
                        previous_project=previous_project,
                    )
                    rolled_back = True
                    self._compensate_todos(project_id, reason="version_rolled_back")
                if rolled_back:
                    self._remove_design_upload(project_id, file_info)
                raise

            try:
                self._ports.record_event(
                    event_key,
                    project_id=project_id,
                    version_id=int(version["id"]),
                    message=str(current.get("title") or "新建确认流程"),
                    metadata={"participant_count": len(participants), "version_label": version.get("version_label")},
                )
            except Exception:
                # A timeline write is observational after the durable state and
                # notification commit. Do not tell the client to retry and send
                # the same irreversible notification twice.
                pass

            try:
                self._ports.record_tool_run_event(
                    tool_key="packaging_approval",
                    tool_name="包装设计稿确认",
                    source_kind="official_tool",
                    status="success",
                    duration_ms=int((time.time() - started_at) * 1000),
                    upload_count=1,
                    output_names=[],
                    metadata={
                        "action": "add_version_from_home" if had_versions else "create_project",
                        "project_id": project_id,
                        "version_id": version["id"],
                        "participant_count": len(participants),
                    },
                )
            except Exception:
                # The business transition and external announcement already
                # succeeded. Analytics failure must not turn that into a false
                # client-visible rollback or trigger a duplicate retry.
                pass
            refreshed = get_project(self._ports.ensure_db(), project_id) or project
            return PackagingApprovalCreateResult(refreshed, version, project_existed, review_scope_label)

    def add_version(
        self,
        project_id: int,
        form: Mapping[str, object],
        upload: object,
    ) -> PackagingApprovalVersionResult:
        db_path = self._ports.ensure_db()
        project = get_project(db_path, project_id)
        if project is None:
            raise PackagingApprovalWorkflowRejected("包装设计稿确认项目不存在。", "packaging_approval_home")
        if project.get("archived_at") or project.get("deleted_at") or not _is_design_user(self._ports.current_user()):
            raise PackagingApprovalWorkflowRejected(
                "只有设计部门可以上传新版。",
                "packaging_approval_project_detail",
                project_id=project_id,
            )
        started_at = time.time()
        self._ports.set_audit_context(
            tool_key="packaging_approval",
            tool_name="包装设计稿确认",
            source_kind="official_tool",
        )
        file_info: dict[str, object] | None = None
        try:
            file_info = self._ports.store_design_upload(project_id, upload)
            with self._project_lock(project_id):
                project = get_project(db_path, project_id)
                if project is None:
                    raise PackagingApprovalWorkflowRejected("包装设计稿确认项目不存在。", "packaging_approval_home")
                if project.get("deleted_at"):
                    raise PackagingApprovalWorkflowRejected(
                        "这个项目已删除，不能上传新版。",
                        "packaging_approval_home",
                    )
                if project.get("archived_at"):
                    raise PackagingApprovalWorkflowRejected(
                        "这个项目已存档，不能上传新版。",
                        "packaging_approval_project_detail",
                        project_id=project_id,
                    )
                if not _is_design_user(self._ports.current_user()):
                    raise PackagingApprovalWorkflowRejected(
                        "只有设计部门可以上传新版。",
                        "packaging_approval_project_detail",
                        project_id=project_id,
                    )
                previous_project = dict(project)
                version: dict[str, object] | None = None
                try:
                    version_label = _text(form, "version_label").strip() or self._next_version_label(project_id)
                    version = add_version(
                        db_path,
                        project_id=project_id,
                        version_label=version_label,
                        notes=_text(form, "version_notes"),
                        original_name=str(file_info["original_name"]),
                        stored_relpath=str(file_info["stored_relpath"]),
                        mimetype=str(file_info["mimetype"]),
                        size_bytes=int(file_info["size_bytes"]),
                        uploaded_by_user_id=self._ports.current_user_id(),
                    )
                    self._ports.sync_dingtalk_todos(project_id, reason="version_uploaded")
                    _require_notification_delivery(
                        self._ports.notify_dingtalk(
                            "version_uploaded",
                            project_id=project_id,
                            version=version,
                            note=_text(form, "version_notes").strip(),
                            extra_fields=[("AI预审", "正在检查，页面会自动显示结果")],
                            source_event_key=f"packaging-version:{int(version['id'])}:version_uploaded",
                        )
                    )
                except Exception:
                    rolled_back = version is None
                    if version is not None:
                        rollback_version(
                            db_path,
                            project_id=project_id,
                            version_id=int(version["id"]),
                            previous_project=previous_project,
                        )
                        rolled_back = True
                        self._compensate_todos(project_id, reason="version_rolled_back")
                    if rolled_back:
                        self._remove_design_upload(project_id, file_info)
                    raise

                try:
                    self._ports.record_event(
                        "version_uploaded",
                        project_id=project_id,
                        version_id=int(version["id"]),
                        message=str(version.get("version_label") or "新版本"),
                        metadata={"version_label": version.get("version_label"), "original_name": version.get("original_name")},
                    )
                except Exception:
                    pass

                try:
                    self._ports.record_tool_run_event(
                        tool_key="packaging_approval",
                        tool_name="包装设计稿确认",
                        source_kind="official_tool",
                        status="success",
                        duration_ms=int((time.time() - started_at) * 1000),
                        upload_count=1,
                        output_names=[],
                        metadata={"action": "add_version", "project_id": project_id, "version_id": version["id"]},
                    )
                except Exception:
                    pass
                refreshed_project = get_project(db_path, project_id) or project
            return PackagingApprovalVersionResult(refreshed_project, version)
        except Exception as exc:
            self._remove_design_upload_if_unreferenced(project_id, file_info)
            self._ports.record_tool_run_event(
                tool_key="packaging_approval",
                tool_name="包装设计稿确认",
                source_kind="official_tool",
                status="failed",
                duration_ms=int((time.time() - started_at) * 1000),
                upload_count=0,
                output_names=[],
                error_message=str(exc),
                metadata={"action": "add_version", "project_id": project_id},
            )
            raise

    def set_decision(
        self,
        project_id: int,
        form: Mapping[str, object],
    ) -> PackagingApprovalDecisionResult:
        with self._project_lock(project_id):
            return self._set_decision_locked(project_id, form)

    def _set_decision_locked(
        self,
        project_id: int,
        form: Mapping[str, object],
    ) -> PackagingApprovalDecisionResult:
        db_path = self._ports.ensure_db()
        project = get_project(db_path, project_id)
        if project is None:
            raise PackagingApprovalWorkflowRejected("包装设计稿确认项目不存在。", "packaging_approval_home")
        if project.get("deleted_at"):
            raise PackagingApprovalWorkflowRejected(
                "这个项目已删除，不能再提交确认。",
                "packaging_approval_home",
            )
        if project.get("archived_at"):
            raise PackagingApprovalWorkflowRejected(
                "这个项目已存档，不能再提交确认。",
                "packaging_approval_project_detail",
                project_id=project_id,
            )
        current_version_id = int(project.get("current_version_id") or 0)
        if not current_version_id:
            raise PackagingApprovalWorkflowRejected(
                "这个项目还没有可确认的设计稿版本。",
                "packaging_approval_project_detail",
                project_id=project_id,
            )
        user = self._ports.current_user()
        allowed_role_keys = _allowed_review_role_keys(user)
        if not allowed_role_keys:
            raise PackagingApprovalWorkflowRejected(
                "当前账号没有质检、营销或采购确认权限。",
                "packaging_approval_project_detail",
                project_id=project_id,
            )
        submitted_role_key = _text(form, "role_key").strip()
        role_key = submitted_role_key
        if role_key not in allowed_role_keys:
            if len(allowed_role_keys) == 1 and not submitted_role_key:
                role_key = next(iter(allowed_role_keys))
            else:
                raise PackagingApprovalWorkflowRejected(
                    "当前账号不能替其他部门确认。",
                    "packaging_approval_project_detail",
                    project_id=project_id,
                )
        if role_key not in REVIEW_ROLE_KEYS:
            raise PackagingApprovalWorkflowRejected(
                "请选择确认角色。",
                "packaging_approval_project_detail",
                project_id=project_id,
            )
        participants = list_project_participants(db_path, project_id=project_id)
        assigned_role_keys = _participant_role_keys(participants)
        active_role_keys = _active_review_role_keys(participants, user)
        if assigned_role_keys and role_key not in active_role_keys:
            message = (
                "当前账号不是这个稿件指定的审核人。"
                if role_key in assigned_role_keys
                else f"{_role_label(role_key)}未被指定参与本次审核。"
            )
            raise PackagingApprovalWorkflowRejected(
                message,
                "packaging_approval_project_detail",
                project_id=project_id,
            )
        decision = _text(form, "decision").strip()
        if decision not in {"approved", "changes_requested"}:
            raise PackagingApprovalWorkflowRejected(
                "请先选择确认通过或需要修改。",
                "packaging_approval_project_detail",
                project_id=project_id,
            )
        note = _text(form, "note").strip()[:1000]
        with _decision_process_lock(
            self._ports.decision_lock_dir,
            project_id,
            current_version_id,
            role_key,
            anchor_dir=self._ports.lock_anchor_dir,
        ):
            existing = next(
                (
                    item
                    for item in list_decisions(db_path, project_id=project_id, version_id=current_version_id)
                    if str(item.get("role_key") or "") == role_key
                ),
                None,
            )
            if (
                existing
                and str(existing.get("decision") or "") == decision
                and str(existing.get("note") or "").strip() == note
            ):
                return PackagingApprovalDecisionResult(
                    project,
                    role_key,
                    decision,
                    True,
                    f"{_role_label(role_key)}这个确认状态已经保存过，本次重复提交已跳过。",
                )
            previous_project = dict(project)
            committed_decision = set_decision(
                db_path,
                project_id=project_id,
                version_id=current_version_id,
                role_key=role_key,
                decision=decision,
                note=note,
                decided_by_user_id=self._ports.current_user_id(),
                decided_by_name=self._ports.display_name(user),
            )
            try:
                refreshed_project = self._refresh_status(project_id) or project
                refreshed_participants = list_project_participants(db_path, project_id=project_id)
                decisions = list_decisions(db_path, project_id=project_id, version_id=current_version_id)
                summary = _decision_summary(refreshed_project, refreshed_participants, decisions)
                self._ports.sync_dingtalk_todos(project_id, reason="decision_updated")
                if decision == "changes_requested" or bool(summary["all_approved"]):
                    status_note = "全部指定审核人已通过" if summary["all_approved"] else ""
                    _require_notification_delivery(
                        self._ports.notify_dingtalk(
                            "decision_updated",
                            project_id=project_id,
                            version=get_version(db_path, current_version_id),
                            note=note,
                            include_participants=False,
                            include_creator=True,
                            include_version_uploader=True,
                            extra_fields=[
                                ("确认角色", _role_label(role_key)),
                                ("确认结果", DECISION_LABELS.get(decision, decision)),
                                *((("审核状态", status_note),) if status_note else ()),
                            ],
                            notification_variant=(
                                "all_approved"
                                if bool(summary["all_approved"])
                                else "changes_requested"
                            ),
                            source_event_key=(
                                f"packaging-decision:{int(committed_decision['id'])}:"
                                f"{decision}:{float(committed_decision['decided_at'])}"
                            ),
                        )
                    )
            except Exception:
                rollback_decision(
                    db_path,
                    project_id=project_id,
                    version_id=current_version_id,
                    role_key=role_key,
                    committed_decision=committed_decision,
                    previous_decision=existing,
                    previous_project=previous_project,
                )
                self._compensate_todos(project_id, reason="decision_rolled_back")
                raise
            try:
                self._ports.record_event(
                    "decision_updated",
                    project_id=project_id,
                    version_id=current_version_id,
                    message=f"{_role_label(role_key)}：{DECISION_LABELS.get(decision, decision)}",
                    metadata={"role_key": role_key, "decision": decision, "note": note},
                )
            except Exception:
                pass
            message = (
                f"{_role_label(role_key)}已标记需要修改。"
                if decision == "changes_requested"
                else f"{_role_label(role_key)}已确认当前版本。"
            )
            return PackagingApprovalDecisionResult(refreshed_project, role_key, decision, False, message)

    def update_participants(self, project_id: int) -> PackagingApprovalParticipantsResult:
        with self._project_lock(project_id):
            db_path = self._ports.ensure_db()
            project = get_project(db_path, project_id)
            if project is None:
                raise PackagingApprovalWorkflowRejected(
                    "包装设计稿确认项目不存在。",
                    "packaging_approval_home",
                )
            if project.get("deleted_at") or project.get("archived_at") or str(project.get("status") or "") == "sent_to_customer":
                raise PackagingApprovalWorkflowRejected(
                    "这个稿件当前状态不能调整审核人。",
                    "packaging_approval_project_detail",
                    project_id=project_id,
                )
            if not _can_edit_participants(self._ports.current_user()):
                raise PackagingApprovalWorkflowRejected(
                    "只有设计部门和营销部门可以调整审核人。",
                    "packaging_approval_project_detail",
                    project_id=project_id,
                )
            participants = self._ports.participants_from_request()
            if not participants:
                raise PackagingApprovalWorkflowRejected(
                    "请至少指定一个审核人。",
                    "packaging_approval_project_detail",
                    project_id=project_id,
                )
            previous_participants = list_project_participants(db_path, project_id=project_id)
            if _participant_signature(previous_participants) == _participant_signature(participants):
                return PackagingApprovalParticipantsResult(project, previous_participants, False)

            previous_project = dict(project)
            updated_participants = set_project_participants(
                db_path,
                project_id=project_id,
                participants=participants,
            )
            updated_role_keys = sorted(_participant_role_keys(updated_participants))
            try:
                refreshed_project = self._refresh_status(project_id) or project
                self._ports.sync_dingtalk_todos(project_id, reason="participants_updated")
                _require_notification_delivery(
                    self._ports.notify_dingtalk(
                        "participants_updated",
                        project_id=project_id,
                        role_keys=updated_role_keys,
                        extra_fields=[
                            ("接收范围", _review_scope_label(set(updated_role_keys))),
                        ],
                        notification_variant="participants_changed",
                    )
                )
            except Exception:
                set_project_participants(
                    db_path,
                    project_id=project_id,
                    participants=previous_participants,
                )
                update_project_status(
                    db_path,
                    project_id=project_id,
                    status=str(previous_project.get("status") or "reviewing"),
                )
                self._compensate_todos(project_id, reason="participants_rolled_back")
                raise
            try:
                self._ports.record_event(
                    "participants_updated",
                    project_id=project_id,
                    message="内部接收人已更新",
                    metadata={"participant_count": len(updated_participants)},
                )
            except Exception:
                pass
            return PackagingApprovalParticipantsResult(
                refreshed_project,
                updated_participants,
                True,
            )

    def withdraw_decision(
        self,
        project_id: int,
        form: Mapping[str, object],
    ) -> PackagingApprovalWithdrawResult:
        with self._project_lock(project_id):
            db_path = self._ports.ensure_db()
            project = get_project(db_path, project_id)
            if project is None:
                raise PackagingApprovalWorkflowRejected(
                    "包装设计稿确认项目不存在。",
                    "packaging_approval_home",
                )
            if project.get("archived_at") or project.get("deleted_at") or str(project.get("status") or "") == "sent_to_customer":
                raise PackagingApprovalWorkflowRejected(
                    "这个稿件当前状态不能撤回确认。",
                    "packaging_approval_project_detail",
                    project_id=project_id,
                )
            current_version_id = int(project.get("current_version_id") or 0)
            if current_version_id <= 0:
                raise PackagingApprovalWorkflowRejected(
                    "这个项目还没有可撤回的设计稿版本。",
                    "packaging_approval_project_detail",
                    project_id=project_id,
                )
            user = self._ports.current_user()
            allowed_role_keys = _allowed_review_role_keys(user)
            if not allowed_role_keys:
                raise PackagingApprovalWorkflowRejected(
                    "当前账号没有质检、营销或采购确认权限。",
                    "packaging_approval_project_detail",
                    project_id=project_id,
                )
            submitted_role_key = _text(form, "role_key").strip()
            role_key = submitted_role_key
            if role_key not in allowed_role_keys:
                if len(allowed_role_keys) == 1 and not submitted_role_key:
                    role_key = next(iter(allowed_role_keys))
                else:
                    raise PackagingApprovalWorkflowRejected(
                        "当前账号不能替其他部门撤回确认。",
                        "packaging_approval_project_detail",
                        project_id=project_id,
                    )
            if role_key not in REVIEW_ROLE_KEYS:
                raise PackagingApprovalWorkflowRejected(
                    "请选择要撤回的确认角色。",
                    "packaging_approval_project_detail",
                    project_id=project_id,
                )
            participants = list_project_participants(db_path, project_id=project_id)
            assigned_role_keys = _participant_role_keys(participants)
            active_role_keys = _active_review_role_keys(participants, user)
            if assigned_role_keys and role_key not in active_role_keys:
                message = (
                    "当前账号不是这个稿件指定的审核人，不能撤回确认。"
                    if role_key in assigned_role_keys
                    else f"{_role_label(role_key)}未被指定参与本次审核。"
                )
                raise PackagingApprovalWorkflowRejected(
                    message,
                    "packaging_approval_project_detail",
                    project_id=project_id,
                )

            with _decision_process_lock(
                self._ports.decision_lock_dir,
                project_id,
                current_version_id,
                role_key,
                anchor_dir=self._ports.lock_anchor_dir,
            ):
                previous_decision = next(
                    (
                        item
                        for item in list_decisions(
                            db_path,
                            project_id=project_id,
                            version_id=current_version_id,
                        )
                        if str(item.get("role_key") or "") == role_key
                    ),
                    None,
                )
                if previous_decision is None:
                    return PackagingApprovalWithdrawResult(project, role_key, False)
                previous_project = dict(project)
                removed = delete_decision(
                    db_path,
                    project_id=project_id,
                    version_id=current_version_id,
                    role_key=role_key,
                )
                if not removed:
                    return PackagingApprovalWithdrawResult(project, role_key, False)
                try:
                    refreshed_project = self._refresh_status(project_id) or project
                    self._ports.sync_dingtalk_todos(project_id, reason="decision_withdrawn")
                    _require_notification_delivery(
                        self._ports.notify_dingtalk(
                            "decision_withdrawn",
                            project_id=project_id,
                            version=get_version(db_path, current_version_id),
                            include_participants=False,
                            include_creator=True,
                            include_version_uploader=True,
                            extra_fields=[("撤回角色", _role_label(role_key))],
                            source_event_key=(
                                f"packaging-decision-withdrawn:{int(previous_decision['id'])}:"
                                f"{float(previous_decision['decided_at'])}"
                            ),
                        )
                    )
                except Exception:
                    set_decision(
                        db_path,
                        project_id=project_id,
                        version_id=current_version_id,
                        role_key=role_key,
                        decision=str(previous_decision.get("decision") or "approved"),
                        note=str(previous_decision.get("note") or ""),
                        decided_by_user_id=previous_decision.get("decided_by_user_id"),
                        decided_by_name=str(previous_decision.get("decided_by_name") or ""),
                    )
                    update_project_status(
                        db_path,
                        project_id=project_id,
                        status=str(previous_project.get("status") or "reviewing"),
                    )
                    self._compensate_todos(project_id, reason="decision_withdraw_rolled_back")
                    raise
                try:
                    self._ports.record_event(
                        "decision_withdrawn",
                        project_id=project_id,
                        version_id=current_version_id,
                        message=f"{_role_label(role_key)}已撤回确认",
                        metadata={"role_key": role_key},
                    )
                except Exception:
                    pass
                return PackagingApprovalWithdrawResult(
                    refreshed_project,
                    role_key,
                    True,
                )

    def mark_internal_complete(self, project_id: int) -> PackagingApprovalCompleteResult:
        with self._project_lock(project_id):
            db_path = self._ports.ensure_db()
            project = get_project(db_path, project_id)
            if project is None:
                raise PackagingApprovalWorkflowRejected(
                    "包装设计稿确认项目不存在。",
                    "packaging_approval_home",
                )
            if project.get("deleted_at") or project.get("archived_at"):
                raise PackagingApprovalWorkflowRejected(
                    "这个稿件当前状态不能标记为内部完成。",
                    "packaging_approval_project_detail",
                    project_id=project_id,
                )
            if str(project.get("status") or "") == "sent_to_customer":
                participants = list_project_participants(db_path, project_id=project_id)
                return PackagingApprovalCompleteResult(
                    project,
                    _review_scope_label(_participant_role_keys(participants)),
                )
            if not _can_manage_project(project, self._ports.current_user()):
                raise PackagingApprovalWorkflowRejected(
                    "只有设计部门、创建人或管理员可以标记内部完成。",
                    "packaging_approval_project_detail",
                    project_id=project_id,
                )
            project = self._refresh_status(project_id) or project
            participants = list_project_participants(db_path, project_id=project_id)
            decisions = list_decisions(
                db_path,
                project_id=project_id,
                version_id=int(project.get("current_version_id") or 0) or None,
            )
            summary = _decision_summary(project, participants, decisions)
            review_scope_label = _review_scope_label(_participant_role_keys(participants))
            if not summary["all_approved"]:
                raise PackagingApprovalWorkflowRejected(
                    f"{review_scope_label}全部确认后，才能标记为内部完成。",
                    "packaging_approval_project_detail",
                    project_id=project_id,
                )
            previous_project = dict(project)
            committed_project = mark_sent_to_customer(
                db_path,
                project_id=project_id,
                sent_by_user_id=self._ports.current_user_id(),
            )
            try:
                self._ports.sync_dingtalk_todos(project_id, reason="completed")
                _require_notification_delivery(
                    self._ports.notify_dingtalk(
                        "completed",
                        project_id=project_id,
                        include_creator=True,
                        source_event_key=(
                            f"packaging-project:{project_id}:completed:"
                            f"{float(committed_project['sent_at'])}"
                        ),
                    )
                )
            except Exception:
                rollback_sent_to_customer(
                    db_path,
                    project_id=project_id,
                    committed_project=committed_project,
                    previous_project=previous_project,
                )
                self._compensate_todos(project_id, reason="completion_rolled_back")
                raise
            try:
                self._ports.record_event(
                    "completed",
                    project_id=project_id,
                    message=f"{review_scope_label}已全部确认，流程标记为内部完成",
                )
            except Exception:
                pass
            return PackagingApprovalCompleteResult(committed_project, review_scope_label)

    def archive_project(self, project_id: int) -> dict[str, object]:
        db_path = self._ports.ensure_db()
        with self._project_lock(project_id):
            project = get_project(db_path, project_id)
            if project is None:
                raise PackagingApprovalWorkflowRejected("包装设计稿确认项目不存在。", "packaging_approval_home")
            if project.get("deleted_at"):
                raise PackagingApprovalWorkflowRejected(
                    "这个项目已删除，不能再存档。",
                    "packaging_approval_home",
                )
            if not _can_manage_project(project, self._ports.current_user()):
                raise PackagingApprovalWorkflowRejected(
                    "只有设计部门、创建人或管理员可以存档校样。",
                    "packaging_approval_project_detail",
                    project_id=project_id,
                )
            if project.get("archived_at"):
                return project
            previous_project = dict(project)
            archived = archive_project(
                db_path,
                project_id=project_id,
                archived_by_user_id=self._ports.current_user_id(),
            )
            try:
                self._ports.sync_dingtalk_todos(project_id, reason="archived")
                _require_notification_delivery(
                    self._ports.notify_dingtalk(
                        "archived",
                        project_id=project_id,
                        include_creator=True,
                        source_event_key=(
                            f"packaging-project:{project_id}:archived:"
                            f"{float(archived['archived_at'])}"
                        ),
                    )
                )
            except Exception:
                rollback_archive(
                    db_path,
                    project_id=project_id,
                    committed_project=archived,
                    previous_project=previous_project,
                )
                self._compensate_todos(project_id, reason="archive_rolled_back")
                raise
            try:
                self._ports.record_event(
                    "archived",
                    project_id=project_id,
                    message="校样已软存档，普通列表不再显示",
                )
            except Exception:
                pass
            return archived
