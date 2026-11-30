from __future__ import annotations

from contextlib import contextmanager
from dataclasses import dataclass
import fcntl
import hashlib
import io
import json
import math
import os
from pathlib import Path
import re
import secrets
import shutil
import stat
import tempfile
import threading
import time
from typing import Any, BinaryIO, Callable, Iterator, Mapping

from flask import url_for

from processors import (
    AUDITOR_REGISTRY_HEADERS,
    auditor_registry_stats,
    default_auditor_registry_rows,
    load_auditor_registry_rows,
    save_auditor_registry_rows,
)


CHECKLIST_SPEC_REFERENCE_EXTENSIONS = {".xlsx", ".xlsm", ".pdf", ".docx", ".txt", ".csv", ".tsv", ".md"}
CHECKLIST_SPEC_TEMPLATE_EXTENSIONS = {".xlsx", ".xlsm"}
CHECKLIST_SPEC_CATEGORIES = {"bottle", "lunch_bag", "bento_box", "tableware", "other"}
QUALITY_CHECKLIST_IMAGE_EXTENSIONS = {".png", ".jpg", ".jpeg", ".webp", ".gif", ".bmp", ".heic", ".heif"}
JOB_ID_RE = re.compile(r"[0-9a-f]{24}")
QUALITY_JOB_ACTIVE_STATES = frozenset({"queued", "running"})
QUALITY_JOB_TERMINAL_STATES = frozenset({"completed", "failed", "cancelled"})
QUALITY_JOB_WORKER_LOCK_NAME = "worker.lock"
QUALITY_JOB_STATE_LOCK_NAME = "state.lock"
QUALITY_JOB_STATUS_NAME = "status.json"
QUALITY_JOB_ORPHAN_GRACE_SECONDS = 30.0
QUALITY_JOB_DEFAULT_LEASE_SECONDS = 60.0
QUALITY_JOB_MAX_LEASE_SECONDS = 15 * 60.0
QUALITY_JOB_DEFAULT_POLL_SECONDS = 1.0
QUALITY_JOB_REQUEST_SCHEMA_VERSION = 3
QUALITY_JOB_TYPES = frozenset({"translation", "checklist_spec"})
QUALITY_JOB_FILE_IDENTITY_INTEGER_FIELDS = frozenset(
    {"device", "inode", "size", "mtime_ns", "ctime_ns"}
)
QUALITY_JOB_FILE_IDENTITY_FIELDS = QUALITY_JOB_FILE_IDENTITY_INTEGER_FIELDS | {"sha256"}
QUALITY_JOB_HASH_CHUNK_BYTES = 1024 * 1024
QUALITY_TRANSLATION_REQUEST_FIELDS = frozenset(
    {
        "source_relpath",
        "source_identity",
        "target_language",
        "translation_purpose",
        "tone",
        "glossary_text",
        "extra_requirements",
        "output_name",
    }
)
QUALITY_CHECKLIST_REQUEST_FIELDS = frozenset(
    {
        "source_relpaths",
        "source_identities",
        "image_relpaths",
        "image_identities",
        "product_info",
        "output_mode",
        "product_category",
        "extra_requirements",
    }
)


class QualityJobCancelled(RuntimeError):
    """Stop a claimed job without turning an explicit cancellation into failure."""


@dataclass(frozen=True)
class QualityTranslationViewModelDeps:
    assistant_ready_status: Callable[[], tuple[bool, str]]
    assistant_provider_name: Callable[[], str]
    assistant_model: Callable[[], str]
    start_route: str


@dataclass(frozen=True)
class QualityChecklistSpecViewModelDeps:
    assistant_ready_status: Callable[[], tuple[bool, str]]
    assistant_provider_name: Callable[[], str]
    assistant_model: Callable[[], str]
    start_route: str
    learning_upload_route: str
    template_root: Path
    template_knowledge_path: Path
    learning_upload_dir: Path


@dataclass(frozen=True)
class QualityTranslationJobDeps:
    state_dir: Path


@dataclass(frozen=True)
class QualityTranslationWorkerDeps:
    job_deps: QualityTranslationJobDeps
    assistant_api_key: Callable[[], str]
    assistant_base_url: Callable[[], str]
    assistant_model: Callable[[], str]
    build_translation_pdf_bytes: Callable[..., bytes]


@dataclass(frozen=True)
class QualityChecklistSpecJobDeps:
    state_dir: Path
    learning_upload_dir: Path
    safe_upload_name: Callable[[str], str]
    log_saved_upload: Callable[..., None]


@dataclass(frozen=True)
class QualityChecklistSpecWorkerDeps:
    job_deps: QualityChecklistSpecJobDeps
    tool_map: Mapping[str, dict[str, object]]
    template_root: Path
    learning_upload_dir: Path
    assistant_api_key: Callable[[], str]
    assistant_base_url: Callable[[], str]
    assistant_model: Callable[[], str]
    build_checklist_spec_package: Callable[..., Any]
    record_tool_run_event: Callable[..., None]
    ensure_analytics_db: Callable[[], Any]
    log_ai_event: Callable[..., None]


@dataclass(frozen=True)
class QualityJobWorkerRuntime:
    translation: QualityTranslationWorkerDeps
    checklist: QualityChecklistSpecWorkerDeps
    poll_seconds: float = QUALITY_JOB_DEFAULT_POLL_SECONDS
    lease_seconds: float = QUALITY_JOB_DEFAULT_LEASE_SECONDS


@dataclass(frozen=True)
class InspectionSpotRuntimeDeps:
    state_dir: Path
    auditor_registry_path: Path
    factory_auditor_path: Path
    template_path: Path
    template_seed_path: Path
    result_dir: Path
    ensure_seeded_runtime_file: Callable[[Path, Path], Path | None]
    archive_generated_bytes: Callable[[bytes, str], tuple[Path, str]]
    log_generated_download: Callable[..., None]
    current_user_id: Callable[[], int | None]
    portal_now: Callable[[], Any]


@dataclass(frozen=True)
class InspectionSpotViewModelDeps:
    runtime: InspectionSpotRuntimeDeps


def ensure_inspection_spot_auditor_registry_path(deps: InspectionSpotRuntimeDeps) -> Path:
    deps.state_dir.mkdir(parents=True, exist_ok=True)
    if not deps.auditor_registry_path.exists():
        save_auditor_registry_rows(
            deps.auditor_registry_path,
            default_auditor_registry_rows(),
        )
    return deps.auditor_registry_path


def ensure_inspection_spot_template_path(deps: InspectionSpotRuntimeDeps) -> Path | None:
    return deps.ensure_seeded_runtime_file(deps.template_path, deps.template_seed_path)


def load_inspection_spot_auditor_rows(deps: InspectionSpotRuntimeDeps) -> list[dict[str, str]]:
    return load_auditor_registry_rows(ensure_inspection_spot_auditor_registry_path(deps))


def save_inspection_spot_auditor_rows(deps: InspectionSpotRuntimeDeps, rows: list[dict[str, str]]) -> None:
    save_auditor_registry_rows(deps.auditor_registry_path, rows)


def inspection_spot_clean_text(value: object) -> str:
    text = str(value or "").replace("\u00a0", " ").strip()
    return re.sub(r"[ \t\r\f\v]+", " ", text)


def inspection_spot_factory_key(factory_code: object, factory_name: object) -> str:
    code = inspection_spot_clean_text(factory_code).upper()
    if code:
        return f"code:{code}"
    name = re.sub(r"[^0-9a-z\u4e00-\u9fff]+", "", inspection_spot_clean_text(factory_name).lower())
    return f"name:{name}" if name else ""


def inspection_spot_auditor_key(inspector: object, certificate_no: object) -> str:
    inspector_key = re.sub(r"\s+", " ", inspection_spot_clean_text(inspector)).lower()
    certificate_key = inspection_spot_clean_text(certificate_no).upper()
    return f"{inspector_key}|{certificate_key}"


def load_inspection_spot_factory_auditor_rows(deps: InspectionSpotRuntimeDeps) -> list[dict[str, str]]:
    if not deps.factory_auditor_path.exists():
        return []
    try:
        payload = json.loads(deps.factory_auditor_path.read_text(encoding="utf-8"))
    except Exception:
        return []
    if not isinstance(payload, list):
        return []

    fields = (
        "factory_key",
        "factory_code",
        "factory_name",
        "inspector",
        "certificate_no",
        "source",
        "last_report_no",
        "updated_at",
    )
    rows: list[dict[str, str]] = []
    for item in payload:
        if not isinstance(item, dict):
            continue
        row = {field: inspection_spot_clean_text(item.get(field)) for field in fields}
        if inspection_spot_factory_key(row["factory_code"], row["factory_name"]) and row["inspector"] and row["certificate_no"]:
            rows.append(row)
    return rows


def save_inspection_spot_factory_auditor_rows(deps: InspectionSpotRuntimeDeps, rows: list[dict[str, str]]) -> None:
    deps.state_dir.mkdir(parents=True, exist_ok=True)
    tmp_path = deps.factory_auditor_path.with_suffix(".json.tmp")
    tmp_path.write_text(json.dumps(rows, ensure_ascii=False, indent=2), encoding="utf-8")
    tmp_path.replace(deps.factory_auditor_path)


def merge_inspection_spot_factory_auditor_rows(
    existing_rows: list[dict[str, str]],
    records: list[dict[str, str]],
    *,
    now_text: str,
) -> list[dict[str, str]]:
    merged: dict[tuple[str, str], dict[str, str]] = {}
    for row in existing_rows:
        factory_key = inspection_spot_factory_key(row.get("factory_code"), row.get("factory_name"))
        inspector = inspection_spot_clean_text(row.get("inspector"))
        certificate_no = inspection_spot_clean_text(row.get("certificate_no"))
        auditor_key = inspection_spot_auditor_key(inspector, certificate_no)
        if not factory_key or not inspector or not certificate_no:
            continue
        merged[(factory_key, auditor_key)] = {
            "factory_key": factory_key,
            "factory_code": inspection_spot_clean_text(row.get("factory_code")).upper(),
            "factory_name": inspection_spot_clean_text(row.get("factory_name")),
            "inspector": inspector,
            "certificate_no": certificate_no,
            "source": inspection_spot_clean_text(row.get("source")) or "历史工厂绑定",
            "last_report_no": inspection_spot_clean_text(row.get("last_report_no")),
            "updated_at": inspection_spot_clean_text(row.get("updated_at")),
        }

    for record in records:
        if inspection_spot_clean_text(record.get("inspector_source")) != "PDF姓名匹配":
            continue
        factory_key = inspection_spot_factory_key(record.get("factory_code"), record.get("factory_name"))
        inspector = inspection_spot_clean_text(record.get("inspector"))
        certificate_no = inspection_spot_clean_text(record.get("certificate_no"))
        auditor_key = inspection_spot_auditor_key(inspector, certificate_no)
        if not factory_key or not inspector or not certificate_no:
            continue
        merged[(factory_key, auditor_key)] = {
            "factory_key": factory_key,
            "factory_code": inspection_spot_clean_text(record.get("factory_code")).upper(),
            "factory_name": inspection_spot_clean_text(record.get("factory_name")),
            "inspector": inspector,
            "certificate_no": certificate_no,
            "source": "PDF姓名匹配",
            "last_report_no": inspection_spot_clean_text(record.get("report_no")),
            "updated_at": now_text,
        }

    return sorted(
        merged.values(),
        key=lambda row: (
            row.get("factory_code", ""),
            row.get("factory_name", ""),
            row.get("inspector", ""),
            row.get("certificate_no", ""),
        ),
    )


def remember_inspection_spot_factory_auditors(
    deps: InspectionSpotRuntimeDeps,
    records: list[dict[str, str]],
) -> None:
    rows = merge_inspection_spot_factory_auditor_rows(
        load_inspection_spot_factory_auditor_rows(deps),
        records,
        now_text=deps.portal_now().isoformat(timespec="seconds"),
    )
    save_inspection_spot_factory_auditor_rows(deps, rows)


def inspection_spot_auditor_form_rows(
    rows: list[dict[str, str]],
    extra_blank_rows: int = 4,
) -> list[dict[str, str]]:
    form_rows: list[dict[str, str]] = []
    for row in rows:
        form_rows.append({header: str(row.get(header) or "").strip() for header in AUDITOR_REGISTRY_HEADERS})

    for _ in range(extra_blank_rows):
        form_rows.append({header: "" for header in AUDITOR_REGISTRY_HEADERS})

    return form_rows


def build_inspection_spot_auditors_view_model(deps: InspectionSpotViewModelDeps) -> dict[str, object]:
    rows = load_inspection_spot_auditor_rows(deps.runtime)
    return {
        "rows": inspection_spot_auditor_form_rows(rows),
        "stats": auditor_registry_stats(rows),
        "headers": AUDITOR_REGISTRY_HEADERS,
        "download_route": url_for("download_inspection_spot_auditors"),
        "generate_route": url_for("tool_page", tool_id="inspection_spot_report"),
    }


def build_inspection_spot_report_view_model(deps: InspectionSpotViewModelDeps) -> dict[str, object]:
    rows = load_inspection_spot_auditor_rows(deps.runtime)
    template_path = ensure_inspection_spot_template_path(deps.runtime)
    return {
        "auditor_stats": auditor_registry_stats(rows),
        "auditor_map_route": url_for("tool_page", tool_id="inspection_spot_auditors"),
        "auditor_download_route": url_for("download_inspection_spot_auditors"),
        "template_ready": template_path is not None,
        "template_download_route": url_for("download_inspection_spot_template"),
    }


def inspection_spot_result_meta_path(deps: InspectionSpotRuntimeDeps, token: str) -> Path | None:
    if not re.fullmatch(r"[A-Za-z0-9_-]{12,80}", str(token or "")):
        return None
    return deps.result_dir / f"{token}.json"


def cleanup_inspection_spot_results(deps: InspectionSpotRuntimeDeps, max_age_hours: int = 24) -> None:
    if not deps.result_dir.exists():
        return
    cutoff = time.time() - max_age_hours * 3600
    for path in deps.result_dir.glob("*.json"):
        try:
            if path.stat().st_mtime < cutoff:
                path.unlink()
        except Exception:
            pass


def store_inspection_spot_result(deps: InspectionSpotRuntimeDeps, result: Any) -> dict[str, object]:
    deps.result_dir.mkdir(parents=True, exist_ok=True)
    cleanup_inspection_spot_results(deps)
    token = secrets.token_urlsafe(18)
    archive_path, archive_relpath = deps.archive_generated_bytes(result.workbook_bytes, result.output_name)
    metadata = {
        "report_count": result.report_count,
        "unresolved_auditor_count": len(result.unresolved_auditors),
    }
    deps.log_generated_download(
        download_name=result.output_name,
        archive_relpath=archive_relpath,
        size_bytes=len(result.workbook_bytes),
        mimetype="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        metadata=metadata,
    )
    payload = {
        "token": token,
        "output_name": result.output_name,
        "archive_relpath": archive_relpath,
        "archive_name": archive_path.name,
        "report_count": result.report_count,
        "unresolved_auditors": result.unresolved_auditors,
        "user_id": deps.current_user_id(),
        "created_at": deps.portal_now().isoformat(timespec="seconds"),
    }
    meta_path = inspection_spot_result_meta_path(deps, token)
    if meta_path is None:
        raise ValueError("结果文件标识生成失败。")
    meta_path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    return {
        **payload,
        "download_route": url_for("download_inspection_spot_result", token=token),
        "auditor_map_route": url_for("tool_page", tool_id="inspection_spot_auditors"),
        "generate_route": url_for("tool_page", tool_id="inspection_spot_report"),
    }


def load_inspection_spot_result(deps: InspectionSpotRuntimeDeps, token: str) -> dict[str, object] | None:
    meta_path = inspection_spot_result_meta_path(deps, token)
    if meta_path is None or not meta_path.exists():
        return None
    try:
        payload = json.loads(meta_path.read_text(encoding="utf-8"))
    except Exception:
        return None
    return payload if isinstance(payload, dict) else None


def build_quality_translation_agent_view_model(deps: QualityTranslationViewModelDeps) -> dict[str, object]:
    ready, reason = deps.assistant_ready_status()
    return {
        "ready": ready,
        "reason": reason,
        "mode_label": f"{deps.assistant_provider_name()} 专业翻译" if ready else "待配置翻译模型",
        "model": deps.assistant_model(),
        "provider_name": deps.assistant_provider_name(),
        "start_route": deps.start_route,
        "starter_prompts": [
            "术语表示例：REACH=REACH 法规；slash card=斜插卡；fragile=易碎",
            "用途示例：给质检同事内部使用，要求准确、正式、不要口语化。",
            "补充要求示例：编号和标准号保留原文，首次出现的法规缩写可补中文。",
        ],
    }


def quality_checklist_spec_template_file_count(root: Path) -> int:
    if not root.exists():
        return 0
    return sum(
        1
        for path in root.rglob("*")
        if path.suffix.lower() in CHECKLIST_SPEC_TEMPLATE_EXTENSIONS and not path.name.startswith("~$")
    )


def build_quality_checklist_spec_learning_view_model(deps: QualityChecklistSpecViewModelDeps) -> dict[str, object]:
    learned_count = 0
    last_built = ""
    if deps.template_knowledge_path.exists():
        try:
            payload = json.loads(deps.template_knowledge_path.read_text(encoding="utf-8"))
            learned_count = int(payload.get("template_count") or 0)
            last_built = time.strftime(
                "%Y-%m-%d %H:%M",
                time.localtime(deps.template_knowledge_path.stat().st_mtime),
            )
        except Exception:
            learned_count = 0
    if learned_count <= 0:
        learned_count = quality_checklist_spec_template_file_count(
            deps.template_root
        ) + quality_checklist_spec_template_file_count(deps.learning_upload_dir)

    return {
        "upload_route": deps.learning_upload_route,
        "learned_count": learned_count,
        "uploaded_count": quality_checklist_spec_template_file_count(deps.learning_upload_dir),
        "last_built": last_built or "等待首次生成",
    }


def build_quality_checklist_spec_agent_view_model(deps: QualityChecklistSpecViewModelDeps) -> dict[str, object]:
    ready, reason = deps.assistant_ready_status()
    return {
        "ready": ready,
        "reason": reason,
        "mode_label": f"{deps.assistant_provider_name()} 文件生成" if ready else "待配置生成模型",
        "model": deps.assistant_model(),
        "provider_name": deps.assistant_provider_name(),
        "start_route": deps.start_route,
        "learning": build_quality_checklist_spec_learning_view_model(deps),
        "output_modes": [
            {"value": "both", "label": "Checklist + Specification"},
            {"value": "checklist", "label": "只生成 Checklist"},
            {"value": "specification", "label": "只生成 Specification"},
        ],
        "product_categories": [
            {"value": "bottle", "label": "水杯 / 保温杯 / Bottle"},
            {"value": "lunch_bag", "label": "午餐包 / 冷藏包 / Top loader"},
            {"value": "bento_box", "label": "饭盒 / 便当盒 / Container"},
            {"value": "tableware", "label": "餐厨 / 收纳 / Bowl"},
            {"value": "other", "label": "其他，按资料自动靠近"},
        ],
        "starter_prompts": [
            "keycode、英文品名、工厂名、尺寸、重量、容量、颜色最好先写清楚。",
            "APN、HS Code、测试报告没有来源时可以空着，系统会列为待确认。",
            "如果要像某个旧文件，上传旧文件或在补充要求里写明参考哪一款。",
        ],
    }


def quality_translation_job_state_dir(deps: QualityTranslationJobDeps) -> Path:
    return _quality_job_ensure_state_dir(deps.state_dir)


def cleanup_quality_translation_jobs(deps: QualityTranslationJobDeps, max_age_seconds: int = 24 * 60 * 60) -> None:
    _cleanup_job_dirs(quality_translation_job_state_dir(deps), max_age_seconds=max_age_seconds)


def quality_translation_job_status_path(job_dir: Path) -> Path:
    return job_dir / "status.json"


def quality_translation_job_result_path(job_dir: Path) -> Path:
    return job_dir / "translated.pdf"


def create_quality_translation_job(deps: QualityTranslationJobDeps) -> tuple[str, Path]:
    cleanup_quality_translation_jobs(deps)
    job_id, job_dir = _create_job_dir(quality_translation_job_state_dir(deps))
    _quality_job_initialize_lock(job_dir, QUALITY_JOB_WORKER_LOCK_NAME)
    _quality_job_initialize_lock(job_dir, QUALITY_JOB_STATE_LOCK_NAME)
    _quality_job_ensure_subdir(job_dir, "outputs")
    _quality_job_ensure_subdir(job_dir, "work")
    return job_id, job_dir


def quality_translation_job_path(deps: QualityTranslationJobDeps, job_id: str) -> Path | None:
    return _job_path(quality_translation_job_state_dir(deps), job_id)


def load_quality_translation_job_status(
    job_dir: Path,
    *,
    now: float | None = None,
    orphan_grace_seconds: float = QUALITY_JOB_ORPHAN_GRACE_SECONDS,
) -> dict[str, object]:
    return _load_reconciled_job_status(
        job_dir,
        quality_translation_job_status_path(job_dir),
        missing_message="当前任务状态不存在，请重新提交翻译。",
        invalid_message="任务状态格式异常，请重新提交翻译。",
        read_error_prefix="任务状态读取失败",
        interrupted_message="翻译任务因服务重启或工作进程中断，未能完成，请重新提交。",
        now=now,
        orphan_grace_seconds=orphan_grace_seconds,
    )


def save_quality_translation_job_status(job_dir: Path, payload: dict[str, object]) -> dict[str, object]:
    return _save_job_status(quality_translation_job_status_path(job_dir), payload)


def enqueue_quality_translation_job(
    job_dir: Path,
    *,
    job_id: str,
    source_path: Path,
    target_language: str,
    translation_purpose: str,
    tone: str,
    glossary_text: str,
    extra_requirements: str,
    output_name: str,
    created_by_user_id: int | None = None,
) -> dict[str, object]:
    """Persist every execution input before making a translation job visible."""

    source_relpath, source_identity = _quality_job_input_contract(
        job_dir,
        source_path,
        expected_parent=Path("."),
        allowed_suffixes={".pdf"},
    )
    request_payload = {
        "source_relpath": source_relpath,
        "source_identity": source_identity,
        "target_language": str(target_language),
        "translation_purpose": str(translation_purpose),
        "tone": str(tone),
        "glossary_text": str(glossary_text),
        "extra_requirements": str(extra_requirements),
        "output_name": str(output_name),
    }
    return save_quality_translation_job_status(
        job_dir,
        {
            "job_id": job_id,
            "job_type": "translation",
            "created_by_user_id": _quality_job_owner_id(created_by_user_id),
            "request_schema_version": QUALITY_JOB_REQUEST_SCHEMA_VERSION,
            "request": request_payload,
            "status": "queued",
            "progress": 2,
            "step_text": "文件已上传，等待开始翻译...",
            "error": "",
            "error_code": "",
            "download_url": "",
            "result_relpath": "",
            "result_attempt": 0,
            "mimetype": "",
            "output_name": output_name,
            "source_name": source_path.name,
            "attempt": 0,
            "lease_owner": "",
            "lease_token": "",
            "lease_expires_at": 0.0,
        },
    )


def run_quality_translation_job(
    deps: QualityTranslationWorkerDeps,
    job_id: str,
    job_dir: Path,
    *,
    source_path: Path,
    target_language: str,
    translation_purpose: str,
    tone: str,
    glossary_text: str,
    extra_requirements: str,
    output_name: str,
) -> None:
    status_path = quality_translation_job_status_path(job_dir)
    try:
        payload = _load_job_status(
            status_path,
            missing_message="任务状态不存在，拒绝启动翻译任务。",
            invalid_message="任务状态格式异常，拒绝启动翻译任务。",
            read_error_prefix="任务状态读取失败，拒绝启动翻译任务",
        )
    except ValueError:
        return
    if str(payload.get("status") or "").strip().lower() not in QUALITY_JOB_ACTIVE_STATES:
        return
    if not isinstance(payload.get("request"), dict):
        try:
            enqueue_quality_translation_job(
                job_dir,
                job_id=job_id,
                source_path=source_path,
                target_language=target_language,
                translation_purpose=translation_purpose,
                tone=tone,
                glossary_text=glossary_text,
                extra_requirements=extra_requirements,
                output_name=output_name,
            )
        except (OSError, ValueError):
            return
    execute_quality_translation_queued_job(deps, job_id, job_dir, worker_id=f"direct:{os.getpid()}")


def quality_checklist_spec_job_state_dir(deps: QualityChecklistSpecJobDeps) -> Path:
    return _quality_job_ensure_state_dir(deps.state_dir)


def cleanup_quality_checklist_spec_jobs(
    deps: QualityChecklistSpecJobDeps,
    max_age_seconds: int = 24 * 60 * 60,
) -> None:
    _cleanup_job_dirs(quality_checklist_spec_job_state_dir(deps), max_age_seconds=max_age_seconds)


def quality_checklist_spec_job_status_path(job_dir: Path) -> Path:
    return job_dir / "status.json"


def create_quality_checklist_spec_job(deps: QualityChecklistSpecJobDeps) -> tuple[str, Path]:
    cleanup_quality_checklist_spec_jobs(deps)
    job_id, job_dir = _create_job_dir(quality_checklist_spec_job_state_dir(deps))
    _quality_job_initialize_lock(job_dir, QUALITY_JOB_WORKER_LOCK_NAME)
    _quality_job_initialize_lock(job_dir, QUALITY_JOB_STATE_LOCK_NAME)
    for dirname in ("uploads", "images", "outputs", "work"):
        _quality_job_ensure_subdir(job_dir, dirname)
    return job_id, job_dir


def quality_checklist_spec_job_path(deps: QualityChecklistSpecJobDeps, job_id: str) -> Path | None:
    return _job_path(quality_checklist_spec_job_state_dir(deps), job_id)


def load_quality_checklist_spec_job_status(
    job_dir: Path,
    *,
    now: float | None = None,
    orphan_grace_seconds: float = QUALITY_JOB_ORPHAN_GRACE_SECONDS,
) -> dict[str, object]:
    return _load_reconciled_job_status(
        job_dir,
        quality_checklist_spec_job_status_path(job_dir),
        missing_message="当前任务状态不存在，请重新提交。",
        invalid_message="任务状态格式异常，请重新提交。",
        read_error_prefix="任务状态读取失败",
        interrupted_message="Checklist / 规格书任务因服务重启或工作进程中断，未能完成，请重新提交。",
        now=now,
        orphan_grace_seconds=orphan_grace_seconds,
    )


def save_quality_checklist_spec_job_status(job_dir: Path, payload: dict[str, object]) -> dict[str, object]:
    return _save_job_status(quality_checklist_spec_job_status_path(job_dir), payload)


def load_quality_job_access_status(job_dir: Path) -> dict[str, object]:
    """Load the minimal durable record used by route-level owner checks."""

    return _load_job_status(
        job_dir / "status.json",
        missing_message="当前任务状态不存在。",
        invalid_message="任务状态格式异常。",
        read_error_prefix="任务状态读取失败",
    )


def enqueue_quality_checklist_spec_job(
    job_dir: Path,
    *,
    job_id: str,
    source_paths: list[Path],
    image_paths: list[Path],
    product_info: str,
    output_mode: str,
    product_category: str,
    extra_requirements: str,
    created_by_user_id: int | None = None,
) -> dict[str, object]:
    """Persist Checklist inputs and parameters as one durable enqueue record."""

    source_contracts = [
        _quality_job_input_contract(
            job_dir,
            path,
            expected_parent=Path("uploads"),
            allowed_suffixes=CHECKLIST_SPEC_REFERENCE_EXTENSIONS,
        )
        for path in source_paths
    ]
    image_contracts = [
        _quality_job_input_contract(
            job_dir,
            path,
            expected_parent=Path("images"),
            allowed_suffixes=QUALITY_CHECKLIST_IMAGE_EXTENSIONS,
        )
        for path in image_paths
    ]
    request_payload = {
        "source_relpaths": [relpath for relpath, _identity in source_contracts],
        "source_identities": [identity for _relpath, identity in source_contracts],
        "image_relpaths": [relpath for relpath, _identity in image_contracts],
        "image_identities": [identity for _relpath, identity in image_contracts],
        "product_info": str(product_info),
        "output_mode": str(output_mode),
        "product_category": str(product_category),
        "extra_requirements": str(extra_requirements),
    }
    return save_quality_checklist_spec_job_status(
        job_dir,
        {
            "job_id": job_id,
            "job_type": "checklist_spec",
            "created_by_user_id": _quality_job_owner_id(created_by_user_id),
            "request_schema_version": QUALITY_JOB_REQUEST_SCHEMA_VERSION,
            "request": request_payload,
            "status": "queued",
            "progress": 2,
            "step_text": "资料已上传，等待 AI 模型开始整理字段...",
            "error": "",
            "error_code": "",
            "download_url": "",
            "result_relpath": "",
            "result_attempt": 0,
            "mimetype": "",
            "download_name": "",
            "source_names": [path.name for path in source_paths],
            "image_names": [path.name for path in image_paths],
            "attempt": 0,
            "lease_owner": "",
            "lease_token": "",
            "lease_expires_at": 0.0,
        },
    )


def save_quality_checklist_spec_reference_upload(
    deps: QualityChecklistSpecJobDeps,
    upload: object,
    target_dir: Path,
    label: str,
) -> Path:
    filename = str(getattr(upload, "filename", "") or "").strip()
    if not filename:
        raise ValueError(f"请先选择{label}。")
    suffix = Path(filename).suffix.lower()
    if suffix not in CHECKLIST_SPEC_REFERENCE_EXTENSIONS:
        raise ValueError(f"{filename} 不是支持的资料文件，请上传 Excel、PDF、Word 或文本文件。")

    return _save_upload_to_unique_path(deps, upload, target_dir, filename, label)


def save_quality_checklist_spec_learning_template(deps: QualityChecklistSpecJobDeps, upload: object, category: str) -> Path:
    filename = str(getattr(upload, "filename", "") or "").strip()
    if not filename:
        raise ValueError("请先选择要学习的模板文件。")
    suffix = Path(filename).suffix.lower()
    if suffix not in CHECKLIST_SPEC_TEMPLATE_EXTENSIONS:
        raise ValueError(f"{filename} 不是支持的模板文件，请上传 Checklist / Specification Excel。")

    safe_category = category if category in CHECKLIST_SPEC_CATEGORIES else "other"
    dated_dir = deps.learning_upload_dir / safe_category / time.strftime("%Y%m%d")
    return _save_upload_to_unique_path(deps, upload, dated_dir, filename, "Checklist/规格书学习模板")


def run_quality_checklist_spec_agent_job(
    deps: QualityChecklistSpecWorkerDeps,
    job_id: str,
    job_dir: Path,
    *,
    source_paths: list[Path],
    image_paths: list[Path],
    product_info: str,
    output_mode: str,
    product_category: str,
    extra_requirements: str,
) -> None:
    status_path = quality_checklist_spec_job_status_path(job_dir)
    try:
        payload = _load_job_status(
            status_path,
            missing_message="任务状态不存在，拒绝启动 Checklist 任务。",
            invalid_message="任务状态格式异常，拒绝启动 Checklist 任务。",
            read_error_prefix="任务状态读取失败，拒绝启动 Checklist 任务",
        )
    except ValueError:
        return
    if str(payload.get("status") or "").strip().lower() not in QUALITY_JOB_ACTIVE_STATES:
        return
    if not isinstance(payload.get("request"), dict):
        try:
            enqueue_quality_checklist_spec_job(
                job_dir,
                job_id=job_id,
                source_paths=source_paths,
                image_paths=image_paths,
                product_info=product_info,
                output_mode=output_mode,
                product_category=product_category,
                extra_requirements=extra_requirements,
            )
        except (OSError, ValueError):
            return
    execute_quality_checklist_spec_queued_job(deps, job_id, job_dir, worker_id=f"direct:{os.getpid()}")


def request_quality_job_cancellation(job_dir: Path, status_path: Path) -> dict[str, object]:
    """Linearize cancellation against status commits without blocking execution."""

    if not job_dir.is_dir():
        raise ValueError("当前任务不存在或已过期。")
    with _quality_job_state_lock(job_dir) as acquired:
        if not acquired:
            raise ValueError("当前任务不存在或已过期。")
        payload = _load_job_status(
            status_path,
            missing_message="当前任务状态不存在。",
            invalid_message="任务状态格式异常。",
            read_error_prefix="任务状态读取失败",
        )
        status = str(payload.get("status") or "").strip().lower()
        if status in QUALITY_JOB_TERMINAL_STATES:
            return payload
        if status not in QUALITY_JOB_ACTIVE_STATES:
            raise ValueError("当前任务状态不允许取消。")

        requested_at = time.time()
        _atomic_write_bytes_existing_parent(job_dir / "cancel.requested", b"cancel\n")
        if status == "queued":
            return _save_job_status_unlocked(
                status_path,
                _quality_job_cancelled_status(requested_at),
                now=requested_at,
            )

        persisted = _save_job_status_unlocked(
            status_path,
            {"cancellation_requested_at": requested_at},
            now=requested_at,
        )
        return {**persisted, "status": "cancellation_requested"}


def execute_quality_translation_queued_job(
    deps: QualityTranslationWorkerDeps,
    job_id: str,
    job_dir: Path,
    *,
    worker_id: str,
    lease_seconds: float = QUALITY_JOB_DEFAULT_LEASE_SECONDS,
    now: float | None = None,
) -> bool:
    status_path = quality_translation_job_status_path(job_dir)
    with _quality_job_worker_lock(job_dir) as acquired:
        if not acquired:
            return False
        _quality_job_validate_worker_layout(job_dir)
        claim = _quality_job_claim_locked(
            job_dir,
            status_path,
            expected_type="translation",
            worker_id=worker_id,
            lease_seconds=lease_seconds,
            now=now,
        )
        if claim is None:
            return False
        lease_token = str(claim["lease_token"])
        request_payload = claim["request"]
        assert isinstance(request_payload, dict)
        attempt = int(claim["attempt"])
        output_name = str(request_payload.get("output_name") or claim.get("output_name") or "translated.pdf")
        attempt_dir = job_dir / "work" / lease_token
        published_result: Path | None = None
        completed = False

        _quality_job_unlink_job_entry(job_dir, quality_translation_job_result_path(job_dir).name)

        def update_status(progress: int, step_text: str) -> None:
            _quality_job_update_claimed(
                job_dir,
                status_path,
                lease_token=lease_token,
                lease_seconds=lease_seconds,
                payload={
                    "status": "running",
                    "progress": max(0, min(int(progress), 99)),
                    "step_text": str(step_text),
                    "error": "",
                    "error_code": "",
                    "download_url": "",
                    "output_name": output_name,
                },
            )

        try:
            _quality_job_prepare_attempt_tree(job_dir, lease_token, checklist=False)
            update_status(4, "文件已上传，正在准备翻译任务...")
            source_path = _quality_job_snapshot_input(
                job_dir,
                request_payload.get("source_relpath"),
                request_payload.get("source_identity"),
                expected_parent=Path("."),
                allowed_suffixes={".pdf"},
                target_path=attempt_dir / "inputs" / "source.pdf",
            )
            pdf_bytes = deps.build_translation_pdf_bytes(
                source_path,
                api_key=deps.assistant_api_key(),
                base_url=deps.assistant_base_url(),
                model=deps.assistant_model(),
                target_language=str(request_payload.get("target_language") or "中文（简体）"),
                translation_purpose=str(request_payload.get("translation_purpose") or ""),
                tone=str(request_payload.get("tone") or ""),
                glossary_text=str(request_payload.get("glossary_text") or ""),
                extra_requirements=str(request_payload.get("extra_requirements") or ""),
                progress_callback=update_status,
            )
            _quality_job_raise_if_cancelled(job_dir)
            attempt_result = attempt_dir / "translated.pdf"
            _quality_job_write_relative_bytes(
                job_dir,
                attempt_result.relative_to(job_dir),
                bytes(pdf_bytes),
            )
            published_result = _quality_job_publish_file(
                job_dir,
                attempt_result,
                f"translation-a{attempt}-{lease_token}.pdf",
            )
            _quality_job_raise_if_cancelled(job_dir)
            _quality_job_finish_claimed(
                job_dir,
                status_path,
                lease_token=lease_token,
                payload={
                    "status": "completed",
                    "progress": 100,
                    "step_text": "翻译完成，可以下载中文 PDF 了。",
                    "error": "",
                    "error_code": "",
                    "download_url": f"/api/quality-translation/jobs/{job_id}/download",
                    "output_name": output_name,
                    "result_relpath": published_result.relative_to(job_dir).as_posix(),
                    "result_attempt": attempt,
                    "mimetype": "application/pdf",
                    "completed_at": time.time(),
                },
            )
            completed = True
            return True
        except QualityJobCancelled:
            _quality_job_cancel_claimed(job_dir, status_path, lease_token=lease_token)
            return True
        except Exception as exc:
            _quality_job_fail_claimed(
                status_path,
                lease_token=lease_token,
                step_text="翻译失败，请检查文件内容或稍后重试。",
                error=exc,
                output_fields={"output_name": output_name},
            )
            return True
        finally:
            _quality_job_remove_attempt_dir(job_dir, lease_token)
            if published_result is not None and not completed:
                if _quality_job_result_commit_survived_error(
                    status_path,
                    published_result,
                    attempt=attempt,
                ):
                    completed = True
                else:
                    _quality_job_unlink_output(job_dir, published_result.name)


def execute_quality_checklist_spec_queued_job(
    deps: QualityChecklistSpecWorkerDeps,
    job_id: str,
    job_dir: Path,
    *,
    worker_id: str,
    lease_seconds: float = QUALITY_JOB_DEFAULT_LEASE_SECONDS,
    now: float | None = None,
) -> bool:
    status_path = quality_checklist_spec_job_status_path(job_dir)
    with _quality_job_worker_lock(job_dir) as acquired:
        if not acquired:
            return False
        _quality_job_validate_worker_layout(job_dir)
        claim = _quality_job_claim_locked(
            job_dir,
            status_path,
            expected_type="checklist_spec",
            worker_id=worker_id,
            lease_seconds=lease_seconds,
            now=now,
        )
        if claim is None:
            return False
        lease_token = str(claim["lease_token"])
        request_payload = claim["request"]
        assert isinstance(request_payload, dict)
        attempt = int(claim["attempt"])
        tool = deps.tool_map["quality_checklist_spec_agent"]
        attempt_dir = job_dir / "work" / lease_token
        published_result: Path | None = None
        completed = False

        def update_status(progress: int, step_text: str) -> None:
            _quality_job_update_claimed(
                job_dir,
                status_path,
                lease_token=lease_token,
                lease_seconds=lease_seconds,
                payload={
                    "status": "running",
                    "progress": max(0, min(int(progress), 99)),
                    "step_text": str(step_text),
                    "error": "",
                    "error_code": "",
                    "download_url": "",
                    "download_name": "",
                },
            )

        source_paths: list[Path] = []
        image_paths: list[Path] = []
        output_mode = str(request_payload.get("output_mode") or "both")
        product_category = str(request_payload.get("product_category") or "other")
        product_info = str(request_payload.get("product_info") or "")
        extra_requirements = str(request_payload.get("extra_requirements") or "")
        try:
            _quality_job_prepare_attempt_tree(job_dir, lease_token, checklist=True)
            update_status(4, "文件已上传，正在准备 Checklist / Specification 生成任务...")
            raw_source_relpaths = request_payload.get("source_relpaths")
            raw_source_identities = request_payload.get("source_identities")
            raw_image_relpaths = request_payload.get("image_relpaths")
            raw_image_identities = request_payload.get("image_identities")
            assert isinstance(raw_source_relpaths, list)
            assert isinstance(raw_source_identities, list)
            assert isinstance(raw_image_relpaths, list)
            assert isinstance(raw_image_identities, list)
            source_paths = [
                _quality_job_snapshot_input(
                    job_dir,
                    relpath,
                    identity,
                    expected_parent=Path("uploads"),
                    allowed_suffixes=CHECKLIST_SPEC_REFERENCE_EXTENSIONS,
                    target_path=attempt_dir / "inputs" / "uploads" / Path(str(relpath)).name,
                )
                for relpath, identity in zip(raw_source_relpaths, raw_source_identities)
            ]
            image_paths = [
                _quality_job_snapshot_input(
                    job_dir,
                    relpath,
                    identity,
                    expected_parent=Path("images"),
                    allowed_suffixes=QUALITY_CHECKLIST_IMAGE_EXTENSIONS,
                    target_path=attempt_dir / "inputs" / "images" / Path(str(relpath)).name,
                )
                for relpath, identity in zip(raw_image_relpaths, raw_image_identities)
            ]
            package = deps.build_checklist_spec_package(
                output_dir=attempt_dir,
                template_root=deps.template_root,
                extra_template_roots=[deps.learning_upload_dir],
                source_paths=source_paths,
                image_paths=image_paths,
                product_info=product_info,
                output_mode=output_mode,
                product_category=product_category,
                extra_requirements=extra_requirements,
                api_key=deps.assistant_api_key(),
                base_url=deps.assistant_base_url(),
                model=deps.assistant_model(),
                progress_callback=update_status,
            )
            _quality_job_raise_if_cancelled(job_dir)
            package_path = Path(package.output_path).resolve()
            try:
                package_path.relative_to(attempt_dir.resolve())
            except ValueError as exc:
                raise ValueError("生成器返回了任务目录之外的结果文件。") from exc
            if not package_path.is_file():
                raise ValueError("生成器没有返回可下载的结果文件。")
            suffix = package_path.suffix if re.fullmatch(r"\.[A-Za-z0-9]{1,10}", package_path.suffix) else ".bin"
            published_result = _quality_job_publish_file(
                job_dir,
                package_path,
                f"checklist-a{attempt}-{lease_token}{suffix.lower()}",
            )
            _quality_job_raise_if_cancelled(job_dir)
            metadata = package.metadata if isinstance(package.metadata, dict) else {}
            _quality_job_finish_claimed(
                job_dir,
                status_path,
                lease_token=lease_token,
                payload={
                    "status": "completed",
                    "progress": 100,
                    "step_text": "文件已生成，可以下载并人工复核待确认字段了。",
                    "error": "",
                    "error_code": "",
                    "download_url": f"/api/quality-checklist-spec/jobs/{job_id}/download",
                    "download_name": str(package.download_name),
                    "result_relpath": published_result.relative_to(job_dir).as_posix(),
                    "result_attempt": attempt,
                    "mimetype": str(package.mimetype),
                    "metadata": metadata,
                    "completed_at": time.time(),
                },
            )
            completed = True
            try:
                deps.record_tool_run_event(
                    tool_key=str(tool["id"]),
                    tool_name=str(tool["name"]),
                    source_kind="official_tool",
                    status="success",
                    duration_ms=0,
                    upload_count=len(source_paths) + len(image_paths),
                    output_names=[str(package.download_name)],
                    metadata={
                        "mode": output_mode,
                        "product_category": product_category,
                        "model": deps.assistant_model(),
                        "uncertain_fields": metadata.get("uncertain_fields", []),
                    },
                )
                deps.log_ai_event(
                    deps.ensure_analytics_db(),
                    actor=None,
                    channel="quality_checklist_spec_agent",
                    model=deps.assistant_model(),
                    provider_ready=True,
                    prompt_text=f"{output_mode} / {product_category}\n{product_info}\n{extra_requirements}",
                    answer_text=str(metadata.get("ai_answer") or ""),
                    response_id="",
                    metadata={
                        "job_id": job_id,
                        "template_names": metadata.get("template_names", []),
                        "source_names": metadata.get("source_names", []),
                    },
                )
            except Exception:
                pass
            return True
        except QualityJobCancelled:
            _quality_job_cancel_claimed(job_dir, status_path, lease_token=lease_token)
            return True
        except Exception as exc:
            _quality_job_fail_claimed(
                status_path,
                lease_token=lease_token,
                step_text="生成失败，请检查上传资料、模板目录或 AI 配置。",
                error=exc,
                output_fields={"download_name": ""},
            )
            try:
                deps.record_tool_run_event(
                    tool_key=str(tool["id"]),
                    tool_name=str(tool["name"]),
                    source_kind="official_tool",
                    status="failed",
                    duration_ms=0,
                    upload_count=len(source_paths) + len(image_paths),
                    output_names=[],
                    error_message=str(exc),
                    metadata={"mode": output_mode, "product_category": product_category},
                )
            except Exception:
                pass
            return True
        finally:
            _quality_job_remove_attempt_dir(job_dir, lease_token)
            if published_result is not None and not completed:
                if _quality_job_result_commit_survived_error(
                    status_path,
                    published_result,
                    attempt=attempt,
                ):
                    completed = True
                else:
                    _quality_job_unlink_output(job_dir, published_result.name)


def run_quality_job_worker_once(
    runtime: QualityJobWorkerRuntime,
    *,
    worker_id: str,
    now: float | None = None,
) -> int:
    """Claim and execute all currently available jobs; lock contention is normal."""

    completed_claims = 0
    roots = (
        (quality_translation_job_state_dir(runtime.translation.job_deps), "translation"),
        (quality_checklist_spec_job_state_dir(runtime.checklist.job_deps), "checklist_spec"),
    )
    candidates: list[tuple[Path, str]] = []
    for root, job_type in roots:
        for child in root.iterdir():
            if JOB_ID_RE.fullmatch(child.name) and _quality_job_is_real_child(root, child):
                candidates.append((child, job_type))
    def candidate_order(item: tuple[Path, str]) -> tuple[float, str]:
        try:
            modified_at = item[0].lstat().st_mtime
        except OSError:
            modified_at = float("inf")
        return modified_at, item[0].name

    for job_dir, job_type in sorted(candidates, key=candidate_order):
        try:
            if job_type == "translation":
                claimed = execute_quality_translation_queued_job(
                    runtime.translation,
                    job_dir.name,
                    job_dir,
                    worker_id=worker_id,
                    lease_seconds=runtime.lease_seconds,
                    now=now,
                )
            else:
                claimed = execute_quality_checklist_spec_queued_job(
                    runtime.checklist,
                    job_dir.name,
                    job_dir,
                    worker_id=worker_id,
                    lease_seconds=runtime.lease_seconds,
                    now=now,
                )
            completed_claims += int(claimed)
        except Exception as exc:
            # A single unreadable or concurrently removed job must never starve
            # later queue entries. Unexpected executor failures are persisted
            # on that job when possible, then the scanner keeps moving.
            try:
                _quality_job_fail_scanner_isolated(job_dir, exc)
            except Exception:
                pass
            continue
    return completed_claims


_QUALITY_WORKER_STATE_LOCK = threading.Lock()
_QUALITY_WORKER_WAKE = threading.Event()
_QUALITY_WORKER_STOP = threading.Event()
_QUALITY_WORKER_THREAD: threading.Thread | None = None
_QUALITY_WORKER_PID = 0
_QUALITY_WORKER_GENERATION = 0
_QUALITY_WORKER_STATE: dict[str, object] = {}


def start_quality_job_worker_services(runtime: QualityJobWorkerRuntime) -> bool:
    """Start one restart-safe queue scanner in the current WSGI process."""

    global _QUALITY_WORKER_THREAD, _QUALITY_WORKER_PID, _QUALITY_WORKER_WAKE, _QUALITY_WORKER_STOP
    global _QUALITY_WORKER_GENERATION
    current_pid = os.getpid()
    with _QUALITY_WORKER_STATE_LOCK:
        current_thread = _QUALITY_WORKER_THREAD
        current_is_alive = bool(
            _QUALITY_WORKER_PID == current_pid
            and current_thread
            and current_thread.is_alive()
        )
        if current_is_alive and not _QUALITY_WORKER_STOP.is_set():
            return False
        wake_event = threading.Event()
        stop_event = threading.Event()
        _QUALITY_WORKER_WAKE = wake_event
        _QUALITY_WORKER_STOP = stop_event
        _QUALITY_WORKER_GENERATION += 1
        generation = _QUALITY_WORKER_GENERATION
        worker_id = f"quality:{current_pid}:{secrets.token_hex(6)}"
        _QUALITY_WORKER_PID = current_pid
        _QUALITY_WORKER_STATE.clear()
        _QUALITY_WORKER_STATE.update(
            {
                "started": True,
                "worker_id": worker_id,
                "generation": generation,
                "started_at": time.time(),
                "last_poll_at": 0.0,
                "last_error": "",
                "last_error_at": 0.0,
                "claimed_total": 0,
            }
        )

        def update_current_state(**values: object) -> bool:
            with _QUALITY_WORKER_STATE_LOCK:
                if (
                    _QUALITY_WORKER_PID != current_pid
                    or _QUALITY_WORKER_GENERATION != generation
                    or _QUALITY_WORKER_THREAD is not threading.current_thread()
                ):
                    return False
                _QUALITY_WORKER_STATE.update(values)
                return True

        def worker_loop() -> None:
            while not stop_event.is_set():
                try:
                    claimed = run_quality_job_worker_once(runtime, worker_id=worker_id)
                    with _QUALITY_WORKER_STATE_LOCK:
                        if (
                            _QUALITY_WORKER_PID == current_pid
                            and _QUALITY_WORKER_GENERATION == generation
                            and _QUALITY_WORKER_THREAD is threading.current_thread()
                        ):
                            _QUALITY_WORKER_STATE["last_poll_at"] = time.time()
                            _QUALITY_WORKER_STATE["last_error"] = ""
                            _QUALITY_WORKER_STATE["claimed_total"] = (
                                int(_QUALITY_WORKER_STATE.get("claimed_total") or 0) + claimed
                            )
                except Exception as exc:
                    update_current_state(
                        last_error=f"{type(exc).__name__}: {exc}",
                        last_error_at=time.time(),
                    )
                wake_event.wait(timeout=max(float(runtime.poll_seconds), 0.05))
                wake_event.clear()
            update_current_state(stopped_at=time.time())

        thread = threading.Thread(
            target=worker_loop,
            name=f"quality-job-worker-{current_pid}-g{generation}",
            daemon=True,
        )
        _QUALITY_WORKER_THREAD = thread
        thread.start()
        return True


def wake_quality_job_worker() -> None:
    with _QUALITY_WORKER_STATE_LOCK:
        wake_event = _QUALITY_WORKER_WAKE
    wake_event.set()


def quality_job_worker_health() -> dict[str, object]:
    current_pid = os.getpid()
    with _QUALITY_WORKER_STATE_LOCK:
        started = _QUALITY_WORKER_PID == current_pid and bool(_QUALITY_WORKER_STATE.get("started"))
        alive = bool(started and _QUALITY_WORKER_THREAD and _QUALITY_WORKER_THREAD.is_alive())
        stopping = bool(started and _QUALITY_WORKER_STOP.is_set())
        state = dict(_QUALITY_WORKER_STATE)
    last_poll_at = float(state.get("last_poll_at") or 0.0)
    last_error_at = float(state.get("last_error_at") or 0.0)
    last_error = str(state.get("last_error") or "")
    ready = bool(started and alive and not stopping and last_poll_at > 0 and not last_error)
    return {
        "started": started,
        "healthy": ready,
        "alive": alive,
        "stopping": stopping,
        "worker_id": state.get("worker_id", ""),
        "generation": state.get("generation", 0),
        "started_at": state.get("started_at", 0.0),
        "last_poll_at": last_poll_at,
        "last_error": last_error,
        "last_error_at": last_error_at,
        "claimed_total": state.get("claimed_total", 0),
    }


def stop_quality_job_worker_for_tests(timeout: float = 2.0) -> None:
    with _QUALITY_WORKER_STATE_LOCK:
        stop_event = _QUALITY_WORKER_STOP
        wake_event = _QUALITY_WORKER_WAKE
        thread = _QUALITY_WORKER_THREAD
        stop_event.set()
        wake_event.set()
    if thread and thread.is_alive():
        thread.join(timeout=timeout)


def _quality_job_owner_id(value: object) -> int:
    if value is None:
        return 0
    if isinstance(value, bool) or not isinstance(value, int) or not 0 <= value <= 2**63 - 1:
        raise ValueError("任务创建用户标识异常。")
    return value


def _quality_job_input_contract(
    job_dir: Path,
    input_path: Path,
    *,
    expected_parent: Path,
    allowed_suffixes: set[str],
) -> tuple[str, dict[str, object]]:
    candidate = Path(input_path)
    try:
        relative = candidate.absolute().relative_to(job_dir.absolute())
    except ValueError as exc:
        raise ValueError("任务输入文件不在任务目录内。") from exc
    relpath = relative.as_posix()
    _quality_job_validate_input_reference(
        job_dir,
        relpath,
        expected_parent=expected_parent,
        allowed_suffixes=allowed_suffixes,
    )
    with _quality_job_open_verified_input(job_dir, relpath) as (_source_file, identity):
        return relpath, identity


def _quality_job_input_relpath(
    job_dir: Path,
    input_path: Path,
    *,
    expected_parent: Path,
    allowed_suffixes: set[str],
) -> str:
    """Compatibility wrapper for callers that only need the durable relpath."""

    relpath, _identity = _quality_job_input_contract(
        job_dir,
        input_path,
        expected_parent=expected_parent,
        allowed_suffixes=allowed_suffixes,
    )
    return relpath


def _quality_job_resolve_input(
    job_dir: Path,
    raw_relpath: object,
    *,
    expected_parent: Path,
    allowed_suffixes: set[str],
) -> Path:
    return _quality_job_validate_input_reference(
        job_dir,
        raw_relpath,
        expected_parent=expected_parent,
        allowed_suffixes=allowed_suffixes,
    )


def _quality_job_resolve_input_list(
    job_dir: Path,
    raw_relpaths: object,
    *,
    expected_parent: Path,
    allowed_suffixes: set[str],
) -> list[Path]:
    if not isinstance(raw_relpaths, list) or not all(isinstance(item, str) for item in raw_relpaths):
        raise ValueError("任务输入文件列表格式异常。")
    return [
        _quality_job_resolve_input(
            job_dir,
            item,
            expected_parent=expected_parent,
            allowed_suffixes=allowed_suffixes,
        )
        for item in raw_relpaths
    ]


def _quality_job_file_stat_identity(file_stat: os.stat_result) -> dict[str, int]:
    if not stat.S_ISREG(file_stat.st_mode) or file_stat.st_nlink != 1:
        raise ValueError("任务输入文件必须是唯一链接的普通文件。")
    return {
        "device": int(file_stat.st_dev),
        "inode": int(file_stat.st_ino),
        "size": int(file_stat.st_size),
        "mtime_ns": int(file_stat.st_mtime_ns),
        "ctime_ns": int(file_stat.st_ctime_ns),
    }


def _quality_job_hash_file(source_file: BinaryIO) -> str:
    digest = hashlib.sha256()
    source_file.seek(0)
    while True:
        chunk = source_file.read(QUALITY_JOB_HASH_CHUNK_BYTES)
        if not chunk:
            break
        digest.update(chunk)
    source_file.seek(0)
    return digest.hexdigest()


def _quality_job_capture_file_identity(source_file: BinaryIO) -> dict[str, object]:
    before = _quality_job_file_stat_identity(os.fstat(source_file.fileno()))
    digest = _quality_job_hash_file(source_file)
    after = _quality_job_file_stat_identity(os.fstat(source_file.fileno()))
    if before != after:
        raise ValueError("任务输入文件在校验期间发生变化，已拒绝读取。")
    return {**after, "sha256": digest}


def _validate_quality_job_file_identity(value: object) -> dict[str, object]:
    if not isinstance(value, dict) or frozenset(value) != QUALITY_JOB_FILE_IDENTITY_FIELDS:
        raise ValueError("任务输入文件身份格式异常。")
    identity: dict[str, object] = {}
    for field in QUALITY_JOB_FILE_IDENTITY_INTEGER_FIELDS:
        raw_value = value.get(field)
        if isinstance(raw_value, bool) or not isinstance(raw_value, int) or raw_value < 0:
            raise ValueError("任务输入文件身份格式异常。")
        identity[field] = raw_value
    raw_digest = value.get("sha256")
    if not isinstance(raw_digest, str) or re.fullmatch(r"[0-9a-f]{64}", raw_digest) is None:
        raise ValueError("任务输入文件身份格式异常。")
    identity["sha256"] = raw_digest
    return identity


@contextmanager
def _quality_job_open_verified_input(
    job_dir: Path,
    raw_relpath: object,
    expected_identity: object | None = None,
) -> Iterator[tuple[BinaryIO, dict[str, object]]]:
    relpath = _validate_quality_job_relpath(raw_relpath)
    relative = Path(relpath)
    job_fd = parent_fd = file_descriptor = -1
    try:
        job_fd = _quality_job_open_job_dir_fd(job_dir)
        parent_fd = os.dup(job_fd)
        for raw_part in relative.parent.parts:
            if raw_part == ".":
                continue
            part = _quality_job_validate_component(raw_part)
            next_fd = os.open(part, _quality_job_directory_open_flags(), dir_fd=parent_fd)
            opened_parent = os.fstat(next_fd)
            entry_parent = os.stat(part, dir_fd=parent_fd, follow_symlinks=False)
            if (
                not stat.S_ISDIR(opened_parent.st_mode)
                or stat.S_ISLNK(entry_parent.st_mode)
                or opened_parent.st_dev != entry_parent.st_dev
                or opened_parent.st_ino != entry_parent.st_ino
            ):
                os.close(next_fd)
                raise ValueError("任务输入文件父目录不安全。")
            os.close(parent_fd)
            parent_fd = next_fd
        filename = _quality_job_validate_component(relative.name)
        file_descriptor = os.open(
            filename,
            os.O_RDONLY
            | getattr(os, "O_CLOEXEC", 0)
            | getattr(os, "O_NOFOLLOW", 0)
            | getattr(os, "O_NONBLOCK", 0),
            dir_fd=parent_fd,
        )
        opened_file = os.fstat(file_descriptor)
        entry_file = os.stat(filename, dir_fd=parent_fd, follow_symlinks=False)
        if (
            stat.S_ISLNK(entry_file.st_mode)
            or not stat.S_ISREG(opened_file.st_mode)
            or not stat.S_ISREG(entry_file.st_mode)
            or opened_file.st_nlink != 1
            or entry_file.st_nlink != 1
            or opened_file.st_dev != entry_file.st_dev
            or opened_file.st_ino != entry_file.st_ino
            or not _quality_job_fd_matches_path(job_dir, job_fd)
        ):
            raise ValueError("任务输入文件已经不存在或不安全。")
    except (OSError, ValueError) as exc:
        if file_descriptor >= 0:
            os.close(file_descriptor)
            file_descriptor = -1
        if parent_fd >= 0:
            os.close(parent_fd)
            parent_fd = -1
        if job_fd >= 0:
            os.close(job_fd)
            job_fd = -1
        raise ValueError("任务输入文件已经不存在或不安全。") from exc
    try:
        with os.fdopen(file_descriptor, "rb") as source_file:
            file_descriptor = -1
            current_identity = _quality_job_capture_file_identity(source_file)
            if expected_identity is not None:
                durable_identity = _validate_quality_job_file_identity(expected_identity)
                if current_identity != durable_identity:
                    raise ValueError("任务输入文件在入队后发生变化，已拒绝读取。")
            yield source_file, current_identity
            final_stat_identity = _quality_job_file_stat_identity(os.fstat(source_file.fileno()))
            expected_stat_identity = {
                field: current_identity[field]
                for field in QUALITY_JOB_FILE_IDENTITY_INTEGER_FIELDS
            }
            if final_stat_identity != expected_stat_identity:
                raise ValueError("任务输入文件在读取期间发生变化，已拒绝使用。")
    finally:
        if file_descriptor >= 0:
            os.close(file_descriptor)
        if parent_fd >= 0:
            os.close(parent_fd)
        if job_fd >= 0:
            os.close(job_fd)


def _quality_job_snapshot_input(
    job_dir: Path,
    raw_relpath: object,
    raw_identity: object,
    *,
    expected_parent: Path,
    allowed_suffixes: set[str],
    target_path: Path,
) -> Path:
    _quality_job_validate_input_reference(
        job_dir,
        raw_relpath,
        expected_parent=expected_parent,
        allowed_suffixes=allowed_suffixes,
    )
    try:
        target_relative = target_path.absolute().relative_to(job_dir.absolute())
    except ValueError as exc:
        raise ValueError("任务快照目标不在任务目录内。") from exc
    with _quality_job_open_verified_input(job_dir, raw_relpath, raw_identity) as (source_file, _identity):
        _quality_job_copy_fileobj_to_relative(job_dir, source_file, target_relative)
    return target_path


def _quality_job_validate_input_reference(
    job_dir: Path,
    raw_relpath: object,
    *,
    expected_parent: Path,
    allowed_suffixes: set[str],
) -> Path:
    relpath = _validate_quality_job_relpath(raw_relpath)
    relative = Path(relpath)
    if relative.parent != expected_parent or relative.suffix.lower() not in allowed_suffixes:
        raise ValueError("任务输入文件目录或类型异常。")

    job_root = job_dir.resolve()
    lexical_path = job_dir / relative
    current = job_dir
    for part in relative.parts:
        current = current / part
        try:
            file_stat = current.lstat()
        except OSError as exc:
            raise ValueError("任务输入文件已经不存在。") from exc
        if stat.S_ISLNK(file_stat.st_mode):
            raise ValueError("任务输入文件不能是符号链接。")

    try:
        resolved = lexical_path.resolve(strict=True)
        resolved.relative_to(job_root)
        result_stat = resolved.stat()
    except (OSError, ValueError) as exc:
        raise ValueError("任务输入文件引用越界或已经不存在。") from exc
    if not stat.S_ISREG(result_stat.st_mode) or result_stat.st_nlink != 1:
        raise ValueError("任务输入文件不存在、不是普通文件或存在额外硬链接。")
    return resolved


def _validate_quality_job_relpath(value: object) -> str:
    if not isinstance(value, str):
        raise ValueError("任务输入文件引用格式异常。")
    relpath = value.strip()
    candidate = Path(relpath)
    if (
        not relpath
        or len(relpath) > 512
        or candidate.is_absolute()
        or any(part in {"", ".", ".."} for part in candidate.parts)
    ):
        raise ValueError("任务输入文件引用格式异常。")
    return relpath


def _validate_quality_job_text(value: object, *, max_length: int, allow_empty: bool = True) -> str:
    if not isinstance(value, str) or len(value) > max_length or (not allow_empty and not value.strip()):
        raise ValueError("任务持久化文本字段格式异常。")
    return value


def _validate_quality_job_payload(
    payload: Mapping[str, object],
    *,
    job_dir: Path,
    expected_type: str,
    expected_job_id: str,
) -> tuple[dict[str, object], int]:
    """Validate the complete durable execution contract before a claim."""

    if expected_type not in QUALITY_JOB_TYPES:
        raise ValueError("未知任务类型。")
    if payload.get("job_id") != expected_job_id or payload.get("job_type") != expected_type:
        raise ValueError("任务标识或类型异常。")
    if "created_by_user_id" not in payload:
        raise ValueError("任务创建用户标识缺失。")
    _quality_job_owner_id(payload.get("created_by_user_id"))
    schema_version = payload.get("request_schema_version")
    if isinstance(schema_version, bool) or schema_version != QUALITY_JOB_REQUEST_SCHEMA_VERSION:
        raise ValueError("任务参数版本异常。")
    attempt = payload.get("attempt", 0)
    if isinstance(attempt, bool) or not isinstance(attempt, int) or not 0 <= attempt <= 1_000_000:
        raise ValueError("任务执行次数异常。")
    request_payload = payload.get("request")
    if not isinstance(request_payload, dict):
        raise ValueError("任务参数格式异常。")

    if expected_type == "translation":
        if frozenset(request_payload) != QUALITY_TRANSLATION_REQUEST_FIELDS:
            raise ValueError("翻译任务参数字段异常。")
        _quality_job_validate_input_reference(
            job_dir,
            request_payload.get("source_relpath"),
            expected_parent=Path("."),
            allowed_suffixes={".pdf"},
        )
        with _quality_job_open_verified_input(
            job_dir,
            request_payload.get("source_relpath"),
            request_payload.get("source_identity"),
        ):
            pass
        _validate_quality_job_text(request_payload.get("target_language"), max_length=200, allow_empty=False)
        _validate_quality_job_text(request_payload.get("translation_purpose"), max_length=20_000)
        _validate_quality_job_text(request_payload.get("tone"), max_length=2_000)
        _validate_quality_job_text(request_payload.get("glossary_text"), max_length=200_000)
        _validate_quality_job_text(request_payload.get("extra_requirements"), max_length=200_000)
        output_name = _validate_quality_job_text(
            request_payload.get("output_name"),
            max_length=255,
            allow_empty=False,
        )
        if Path(output_name).name != output_name or not output_name.lower().endswith(".pdf"):
            raise ValueError("翻译任务输出名异常。")
    else:
        if frozenset(request_payload) != QUALITY_CHECKLIST_REQUEST_FIELDS:
            raise ValueError("Checklist 任务参数字段异常。")
        source_relpaths = request_payload.get("source_relpaths")
        source_identities = request_payload.get("source_identities")
        image_relpaths = request_payload.get("image_relpaths")
        image_identities = request_payload.get("image_identities")
        if (
            not isinstance(source_relpaths, list)
            or len(source_relpaths) > 20
            or not isinstance(source_identities, list)
            or len(source_identities) != len(source_relpaths)
            or not isinstance(image_relpaths, list)
            or len(image_relpaths) > 12
            or not isinstance(image_identities, list)
            or len(image_identities) != len(image_relpaths)
        ):
            raise ValueError("Checklist 输入列表格式异常。")
        for relpath, identity in zip(source_relpaths, source_identities):
            _quality_job_validate_input_reference(
                job_dir,
                relpath,
                expected_parent=Path("uploads"),
                allowed_suffixes=CHECKLIST_SPEC_REFERENCE_EXTENSIONS,
            )
            with _quality_job_open_verified_input(job_dir, relpath, identity):
                pass
        for relpath, identity in zip(image_relpaths, image_identities):
            _quality_job_validate_input_reference(
                job_dir,
                relpath,
                expected_parent=Path("images"),
                allowed_suffixes=QUALITY_CHECKLIST_IMAGE_EXTENSIONS,
            )
            with _quality_job_open_verified_input(job_dir, relpath, identity):
                pass
        product_info = _validate_quality_job_text(
            request_payload.get("product_info"),
            max_length=200_000,
        )
        if not product_info.strip() and not source_relpaths:
            raise ValueError("Checklist 任务缺少产品资料。")
        if request_payload.get("output_mode") not in {"both", "checklist", "specification"}:
            raise ValueError("Checklist 输出模式异常。")
        if request_payload.get("product_category") not in {
            "bottle",
            "lunch_bag",
            "bento_box",
            "tableware",
            "other",
        }:
            raise ValueError("Checklist 产品类型异常。")
        _validate_quality_job_text(request_payload.get("extra_requirements"), max_length=200_000)

    if str(payload.get("status") or "").strip().lower() == "running":
        lease_expires_at = payload.get("lease_expires_at")
        if isinstance(lease_expires_at, bool) or not isinstance(lease_expires_at, (int, float)):
            raise ValueError("任务租约格式异常。")
        lease_value = float(lease_expires_at)
        if not math.isfinite(lease_value) or lease_value < 0:
            raise ValueError("任务租约格式异常。")

    return request_payload, attempt


def _quality_job_commit_failed_or_cancelled(
    status_path: Path,
    failed_payload: dict[str, object],
    *,
    allowed_statuses: frozenset[str],
    lease_token: str | None = None,
    now: float | None = None,
) -> dict[str, object] | None:
    """Linearize every failure terminal against cancellation and peer commits."""

    try:
        with _quality_job_state_lock(status_path.parent) as acquired:
            if not acquired:
                return None
            current = _load_job_status(
                status_path,
                missing_message="任务状态不存在。",
                invalid_message="任务状态格式异常。",
                read_error_prefix="任务状态读取失败",
            )
            status = str(current.get("status") or "").strip().lower()
            if status not in allowed_statuses:
                return None
            if lease_token is not None and current.get("lease_token") != lease_token:
                return None
            if (status_path.parent / "cancel.requested").exists():
                cancelled_at = time.time() if now is None else float(now)
                return _save_job_status_unlocked(
                    status_path,
                    _quality_job_cancelled_status(cancelled_at),
                    now=cancelled_at,
                )
            return _save_job_status_unlocked(status_path, failed_payload, now=now)
    except ValueError:
        return None


def _quality_job_mark_payload_invalid(status_path: Path, *, now: float) -> None:
    _quality_job_commit_failed_or_cancelled(
        status_path,
        {
            "status": "failed",
            "progress": 100,
            "step_text": "任务持久化参数损坏，无法安全恢复，请重新提交。",
            "error": "任务持久化参数损坏，无法安全恢复，请重新提交。",
            "error_code": "job_payload_invalid",
            "download_url": "",
            "result_relpath": "",
            "result_attempt": 0,
            "mimetype": "",
            "failed_at": now,
            "lease_owner": "",
            "lease_token": "",
            "lease_expires_at": 0.0,
        },
        allowed_statuses=QUALITY_JOB_ACTIVE_STATES,
        now=now,
    )


def _quality_job_lease_duration(value: object) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError("任务租约时长格式异常。")
    lease_seconds = float(value)
    if not math.isfinite(lease_seconds) or not 1.0 <= lease_seconds <= QUALITY_JOB_MAX_LEASE_SECONDS:
        raise ValueError("任务租约时长超出安全范围。")
    return lease_seconds


def _quality_job_claim_locked(
    job_dir: Path,
    status_path: Path,
    *,
    expected_type: str,
    worker_id: str,
    lease_seconds: float,
    now: float | None,
) -> dict[str, object] | None:
    try:
        payload = _load_job_status(
            status_path,
            missing_message="任务状态不存在，拒绝 claim。",
            invalid_message="任务状态格式异常，拒绝 claim。",
            read_error_prefix="任务状态读取失败，拒绝 claim",
        )
    except ValueError:
        return None
    status = str(payload.get("status") or "").strip().lower()
    if status not in QUALITY_JOB_ACTIVE_STATES:
        return None
    now_value = time.time() if now is None else float(now)
    if not math.isfinite(now_value):
        raise ValueError("任务执行时间异常。")
    lease_duration = _quality_job_lease_duration(lease_seconds)
    try:
        request_payload, attempt = _validate_quality_job_payload(
            payload,
            job_dir=job_dir,
            expected_type=expected_type,
            expected_job_id=job_dir.name,
        )
    except (TypeError, ValueError):
        _quality_job_mark_payload_invalid(status_path, now=now_value)
        return None
    if (job_dir / "cancel.requested").exists():
        _quality_job_cancel_unclaimed(status_path)
        return None
    if status == "running":
        lease_expires_at = float(payload["lease_expires_at"])
        lease_is_plausible = lease_expires_at <= now_value + QUALITY_JOB_MAX_LEASE_SECONDS
        if lease_is_plausible and lease_expires_at > now_value:
            return None
    lease_token = secrets.token_hex(12)
    attempt += 1
    return _save_job_status(
        status_path,
        {
            "status": "running",
            "attempt": attempt,
            "lease_owner": str(worker_id),
            "lease_token": lease_token,
            "lease_expires_at": now_value + lease_duration,
            "heartbeat_at": now_value,
            "started_at": payload.get("started_at") or now_value,
            "recovered": status == "running",
            "download_url": "",
            "result_relpath": "",
            "result_attempt": 0,
            "mimetype": "",
            "completed_at": 0.0,
        },
        now=now_value,
    )


def _quality_job_update_claimed(
    job_dir: Path,
    status_path: Path,
    *,
    lease_token: str,
    lease_seconds: float,
    payload: dict[str, object],
) -> dict[str, object]:
    lease_duration = _quality_job_lease_duration(lease_seconds)
    _quality_job_raise_if_cancelled(job_dir)
    current = _load_job_status(
        status_path,
        missing_message="任务状态不存在。",
        invalid_message="任务状态格式异常。",
        read_error_prefix="任务状态读取失败",
    )
    if current.get("lease_token") != lease_token or current.get("status") != "running":
        raise RuntimeError("任务租约已经失效。")
    now_value = time.time()
    return _save_job_status(
        status_path,
        {
            **payload,
            "heartbeat_at": now_value,
            "lease_expires_at": now_value + lease_duration,
        },
        now=now_value,
    )


def _quality_job_finish_claimed(
    job_dir: Path,
    status_path: Path,
    *,
    lease_token: str,
    payload: dict[str, object],
) -> dict[str, object]:
    _quality_job_raise_if_cancelled(job_dir)
    current = _load_job_status(
        status_path,
        missing_message="任务状态不存在。",
        invalid_message="任务状态格式异常。",
        read_error_prefix="任务状态读取失败",
    )
    if current.get("lease_token") != lease_token or current.get("status") != "running":
        raise RuntimeError("任务租约已经失效。")
    return _save_job_status(
        status_path,
        {
            **payload,
            "lease_owner": "",
            "lease_token": "",
            "lease_expires_at": 0.0,
        },
    )


def _quality_job_fail_claimed(
    status_path: Path,
    *,
    lease_token: str,
    step_text: str,
    error: Exception,
    output_fields: dict[str, object],
) -> None:
    _quality_job_commit_failed_or_cancelled(
        status_path,
        {
            "status": "failed",
            "progress": 100,
            "step_text": step_text,
            "error": str(error),
            "error_code": "worker_failed",
            "download_url": "",
            "result_relpath": "",
            "result_attempt": 0,
            "mimetype": "",
            "failed_at": time.time(),
            "lease_owner": "",
            "lease_token": "",
            "lease_expires_at": 0.0,
            **output_fields,
        },
        allowed_statuses=frozenset({"running"}),
        lease_token=lease_token,
    )


def _quality_job_fail_scanner_isolated(job_dir: Path, error: Exception) -> None:
    with _quality_job_worker_lock(job_dir) as acquired:
        if not acquired:
            return
        status_path = job_dir / "status.json"
        _quality_job_commit_failed_or_cancelled(
            status_path,
            {
                "status": "failed",
                "progress": 100,
                "step_text": "任务执行器异常，已隔离当前任务，请重新提交。",
                "error": str(error),
                "error_code": "worker_failed",
                "download_url": "",
                "result_relpath": "",
                "result_attempt": 0,
                "mimetype": "",
                "failed_at": time.time(),
                "lease_owner": "",
                "lease_token": "",
                "lease_expires_at": 0.0,
            },
            allowed_statuses=QUALITY_JOB_ACTIVE_STATES,
        )


def _quality_job_raise_if_cancelled(job_dir: Path) -> None:
    if (job_dir / "cancel.requested").exists():
        raise QualityJobCancelled("任务已取消。")


def _quality_job_cancelled_status(cancelled_at: float | None = None) -> dict[str, object]:
    return {
        "status": "cancelled",
        "progress": 100,
        "step_text": "任务已取消。",
        "error": "",
        "error_code": "cancelled",
        "download_url": "",
        "result_relpath": "",
        "result_attempt": 0,
        "mimetype": "",
        "lease_owner": "",
        "lease_token": "",
        "lease_expires_at": 0.0,
        "cancelled_at": time.time() if cancelled_at is None else cancelled_at,
    }


def _quality_job_cancel_unclaimed(status_path: Path) -> dict[str, object]:
    return _save_job_status(status_path, _quality_job_cancelled_status())


def _quality_job_cancel_claimed(job_dir: Path, status_path: Path, *, lease_token: str) -> None:
    try:
        with _quality_job_state_lock(job_dir) as acquired:
            if not acquired:
                return
            current = _load_job_status(
                status_path,
                missing_message="任务状态不存在。",
                invalid_message="任务状态格式异常。",
                read_error_prefix="任务状态读取失败",
            )
            if current.get("lease_token") == lease_token and current.get("status") == "running":
                _save_job_status_unlocked(status_path, _quality_job_cancelled_status())
    except ValueError:
        return


def _quality_job_result_commit_survived_error(
    status_path: Path,
    published_result: Path,
    *,
    attempt: int,
) -> bool:
    """Keep a result when status replace succeeded but its durability report failed."""

    try:
        payload = _load_job_status(
            status_path,
            missing_message="任务状态不存在。",
            invalid_message="任务状态格式异常。",
            read_error_prefix="任务状态读取失败",
        )
        if (
            payload.get("status") != "completed"
            or payload.get("attempt") != attempt
            or payload.get("result_attempt") != attempt
            or payload.get("result_relpath") != published_result.relative_to(status_path.parent).as_posix()
        ):
            return False
        result_stat = published_result.lstat()
    except (OSError, ValueError):
        return False
    return (
        stat.S_ISREG(result_stat.st_mode)
        and not stat.S_ISLNK(result_stat.st_mode)
        and result_stat.st_nlink == 1
    )


def _atomic_copy_file(source_path: Path, target_path: Path) -> None:
    """Publish a potentially large result without buffering it in memory."""

    source_fd = os.open(
        source_path,
        os.O_RDONLY
        | getattr(os, "O_CLOEXEC", 0)
        | getattr(os, "O_NOFOLLOW", 0)
        | getattr(os, "O_NONBLOCK", 0),
    )
    try:
        source_stat = os.fstat(source_fd)
        if not stat.S_ISREG(source_stat.st_mode) or source_stat.st_nlink != 1:
            raise ValueError("质量任务复制源必须是唯一链接的普通文件。")
        with os.fdopen(source_fd, "rb") as source_file:
            source_fd = -1
            _atomic_copy_fileobj(source_file, target_path)
    finally:
        if source_fd >= 0:
            os.close(source_fd)


def _atomic_copy_fileobj(source_file: BinaryIO, target_path: Path) -> None:
    """Atomically publish bytes read from an already-open source descriptor."""

    target_path.parent.mkdir(parents=True, exist_ok=True)
    file_descriptor, temp_name = tempfile.mkstemp(
        prefix=f".{target_path.name}.",
        suffix=".tmp",
        dir=target_path.parent,
    )
    temp_path = Path(temp_name)
    try:
        with os.fdopen(file_descriptor, "wb") as temp_file:
            shutil.copyfileobj(source_file, temp_file, length=1024 * 1024)
            temp_file.flush()
            os.fsync(temp_file.fileno())
        os.replace(temp_path, target_path)
        directory_fd = os.open(target_path.parent, os.O_RDONLY)
        try:
            os.fsync(directory_fd)
        finally:
            os.close(directory_fd)
    except Exception:
        try:
            temp_path.unlink()
        except FileNotFoundError:
            pass
        raise


def _quality_job_directory_open_flags() -> int:
    return (
        os.O_RDONLY
        | getattr(os, "O_CLOEXEC", 0)
        | getattr(os, "O_DIRECTORY", 0)
        | getattr(os, "O_NOFOLLOW", 0)
    )


def _quality_job_ensure_state_dir(state_dir: Path) -> Path:
    """Create the configured queue root, but never accept a symlink root."""

    state_dir.mkdir(parents=True, exist_ok=True)
    try:
        root_stat = state_dir.lstat()
    except OSError as exc:
        raise ValueError("质量任务状态目录不可用。") from exc
    if stat.S_ISLNK(root_stat.st_mode) or not stat.S_ISDIR(root_stat.st_mode):
        raise ValueError("质量任务状态目录必须是真实目录。")
    try:
        descriptor = os.open(state_dir, _quality_job_directory_open_flags())
    except OSError as exc:
        raise ValueError("质量任务状态目录不安全。") from exc
    else:
        os.close(descriptor)
    return state_dir


def _quality_job_is_real_child(state_dir: Path, job_dir: Path) -> bool:
    """Accept only one real job directory directly contained by its queue root."""

    if not JOB_ID_RE.fullmatch(job_dir.name):
        return False
    try:
        if job_dir.absolute().parent != state_dir.absolute():
            return False
        root_stat = state_dir.lstat()
        child_stat = job_dir.lstat()
        if (
            stat.S_ISLNK(root_stat.st_mode)
            or not stat.S_ISDIR(root_stat.st_mode)
            or stat.S_ISLNK(child_stat.st_mode)
            or not stat.S_ISDIR(child_stat.st_mode)
        ):
            return False
        root_resolved = state_dir.resolve(strict=True)
        child_resolved = job_dir.resolve(strict=True)
    except (OSError, ValueError):
        return False
    return child_resolved.parent == root_resolved


def _quality_job_open_job_dir_fd(job_dir: Path) -> int:
    state_dir = job_dir.parent
    if not _quality_job_is_real_child(state_dir, job_dir):
        raise ValueError("质量任务目录不安全或已过期。")
    root_fd = -1
    job_fd = -1
    try:
        root_fd = os.open(state_dir, _quality_job_directory_open_flags())
        expected = job_dir.lstat()
        job_fd = os.open(job_dir.name, _quality_job_directory_open_flags(), dir_fd=root_fd)
        opened = os.fstat(job_fd)
        if (
            not stat.S_ISDIR(opened.st_mode)
            or opened.st_dev != expected.st_dev
            or opened.st_ino != expected.st_ino
        ):
            raise ValueError("质量任务目录在校验期间发生变化。")
        return job_fd
    except Exception:
        if job_fd >= 0:
            os.close(job_fd)
        raise
    finally:
        if root_fd >= 0:
            os.close(root_fd)


def _quality_job_fd_matches_path(job_dir: Path, job_fd: int) -> bool:
    fresh_fd = -1
    try:
        fresh_fd = _quality_job_open_job_dir_fd(job_dir)
        current = os.fstat(job_fd)
        fresh = os.fstat(fresh_fd)
        return current.st_dev == fresh.st_dev and current.st_ino == fresh.st_ino
    except (OSError, ValueError):
        return False
    finally:
        if fresh_fd >= 0:
            os.close(fresh_fd)


def _quality_job_validate_component(value: str) -> str:
    if not value or value in {".", ".."} or Path(value).name != value or "/" in value or "\x00" in value:
        raise ValueError("质量任务目录组件格式异常。")
    return value


def _quality_job_open_relative_dir_fd(
    job_dir: Path,
    parts: tuple[str, ...],
    *,
    create: bool = False,
) -> int:
    current_fd = _quality_job_open_job_dir_fd(job_dir)
    try:
        for raw_part in parts:
            part = _quality_job_validate_component(raw_part)
            if create:
                try:
                    os.mkdir(part, 0o700, dir_fd=current_fd)
                except FileExistsError:
                    pass
            next_fd = os.open(part, _quality_job_directory_open_flags(), dir_fd=current_fd)
            opened = os.fstat(next_fd)
            entry = os.stat(part, dir_fd=current_fd, follow_symlinks=False)
            if (
                not stat.S_ISDIR(opened.st_mode)
                or stat.S_ISLNK(entry.st_mode)
                or opened.st_dev != entry.st_dev
                or opened.st_ino != entry.st_ino
            ):
                os.close(next_fd)
                raise ValueError("质量任务子目录不安全。")
            os.close(current_fd)
            current_fd = next_fd
        return current_fd
    except Exception:
        os.close(current_fd)
        raise


def _quality_job_ensure_subdir(job_dir: Path, dirname: str) -> Path:
    descriptor = _quality_job_open_relative_dir_fd(job_dir, (_quality_job_validate_component(dirname),), create=True)
    os.close(descriptor)
    return job_dir / dirname


def _quality_job_validate_worker_layout(job_dir: Path) -> None:
    if not _quality_job_is_real_child(job_dir.parent, job_dir):
        raise ValueError("质量任务目录不安全或已过期。")
    for dirname in ("outputs", "work"):
        descriptor = _quality_job_open_relative_dir_fd(job_dir, (dirname,), create=True)
        os.close(descriptor)


def _quality_job_prepare_attempt_tree(job_dir: Path, lease_token: str, *, checklist: bool) -> Path:
    if not re.fullmatch(r"[0-9a-f]{24}", lease_token):
        raise ValueError("质量任务尝试标识异常。")
    work_fd = _quality_job_open_relative_dir_fd(job_dir, ("work",))
    try:
        os.mkdir(lease_token, 0o700, dir_fd=work_fd)
        os.fsync(work_fd)
    finally:
        os.close(work_fd)
    directories = [("work", lease_token, "inputs")]
    if checklist:
        directories.extend(
            [
                ("work", lease_token, "inputs", "uploads"),
                ("work", lease_token, "inputs", "images"),
            ]
        )
    for parts in directories:
        descriptor = _quality_job_open_relative_dir_fd(job_dir, parts, create=True)
        os.close(descriptor)
    return job_dir / "work" / lease_token


def _quality_job_atomic_copy_to_fd(source_file: BinaryIO, directory_fd: int, target_name: str) -> None:
    target_name = _quality_job_validate_component(target_name)
    temp_name = f".{target_name}.{secrets.token_hex(8)}.tmp"
    temp_fd = -1
    try:
        temp_fd = os.open(
            temp_name,
            os.O_WRONLY
            | os.O_CREAT
            | os.O_EXCL
            | getattr(os, "O_CLOEXEC", 0)
            | getattr(os, "O_NOFOLLOW", 0),
            0o600,
            dir_fd=directory_fd,
        )
        with os.fdopen(temp_fd, "wb") as temp_file:
            temp_fd = -1
            shutil.copyfileobj(source_file, temp_file, length=1024 * 1024)
            temp_file.flush()
            os.fsync(temp_file.fileno())
        os.replace(temp_name, target_name, src_dir_fd=directory_fd, dst_dir_fd=directory_fd)
        os.fsync(directory_fd)
    except Exception:
        try:
            os.unlink(temp_name, dir_fd=directory_fd)
        except FileNotFoundError:
            pass
        raise
    finally:
        if temp_fd >= 0:
            os.close(temp_fd)


def _quality_job_copy_fileobj_to_relative(
    job_dir: Path,
    source_file: BinaryIO,
    relative_target: Path,
) -> Path:
    if relative_target.is_absolute() or any(part in {"", ".", ".."} for part in relative_target.parts):
        raise ValueError("质量任务写入目标格式异常。")
    parent_parts = tuple(relative_target.parent.parts)
    parent_fd = _quality_job_open_relative_dir_fd(job_dir, parent_parts)
    try:
        _quality_job_atomic_copy_to_fd(source_file, parent_fd, relative_target.name)
    finally:
        os.close(parent_fd)
    return job_dir / relative_target


def _quality_job_write_relative_bytes(job_dir: Path, relative_target: Path, content: bytes) -> Path:
    with io.BytesIO(content) as source_file:
        return _quality_job_copy_fileobj_to_relative(job_dir, source_file, relative_target)


def _quality_job_publish_file(job_dir: Path, source_path: Path, output_name: str) -> Path:
    source_fd = -1
    outputs_fd = -1
    try:
        source_fd = os.open(
            source_path,
            os.O_RDONLY
            | getattr(os, "O_CLOEXEC", 0)
            | getattr(os, "O_NOFOLLOW", 0)
            | getattr(os, "O_NONBLOCK", 0),
        )
        source_stat = os.fstat(source_fd)
        if not stat.S_ISREG(source_stat.st_mode) or source_stat.st_nlink != 1:
            raise ValueError("质量任务生成结果必须是唯一链接的普通文件。")
        outputs_fd = _quality_job_open_relative_dir_fd(job_dir, ("outputs",))
        with os.fdopen(source_fd, "rb") as source_file:
            source_fd = -1
            _quality_job_atomic_copy_to_fd(source_file, outputs_fd, output_name)
    finally:
        if source_fd >= 0:
            os.close(source_fd)
        if outputs_fd >= 0:
            os.close(outputs_fd)
    return job_dir / "outputs" / output_name


def _quality_job_unlink_job_entry(job_dir: Path, filename: str) -> None:
    job_fd = -1
    try:
        job_fd = _quality_job_open_job_dir_fd(job_dir)
        os.unlink(_quality_job_validate_component(filename), dir_fd=job_fd)
        os.fsync(job_fd)
    except (FileNotFoundError, OSError, ValueError):
        return
    finally:
        if job_fd >= 0:
            os.close(job_fd)


def _quality_job_unlink_output(job_dir: Path, filename: str) -> None:
    outputs_fd = -1
    try:
        outputs_fd = _quality_job_open_relative_dir_fd(job_dir, ("outputs",))
        os.unlink(_quality_job_validate_component(filename), dir_fd=outputs_fd)
        os.fsync(outputs_fd)
    except (FileNotFoundError, OSError, ValueError):
        return
    finally:
        if outputs_fd >= 0:
            os.close(outputs_fd)


def _quality_job_remove_attempt_dir(job_dir: Path, lease_token: str) -> None:
    if not re.fullmatch(r"[0-9a-f]{24}", lease_token):
        return
    work_fd = -1
    try:
        work_fd = _quality_job_open_relative_dir_fd(job_dir, ("work",))
        entry = os.stat(lease_token, dir_fd=work_fd, follow_symlinks=False)
        if stat.S_ISLNK(entry.st_mode) or not stat.S_ISDIR(entry.st_mode):
            return
        quarantine = f".cleanup-{lease_token}-{secrets.token_hex(4)}"
        os.rename(lease_token, quarantine, src_dir_fd=work_fd, dst_dir_fd=work_fd)
        shutil.rmtree(quarantine, ignore_errors=True, dir_fd=work_fd)
        os.fsync(work_fd)
    except (FileNotFoundError, OSError, ValueError):
        return
    finally:
        if work_fd >= 0:
            os.close(work_fd)


def _quality_job_remove_job_dir(state_dir: Path, job_dir: Path) -> bool:
    if not _quality_job_is_real_child(state_dir, job_dir):
        return False
    root_fd = job_fd = -1
    try:
        root_fd = os.open(state_dir, _quality_job_directory_open_flags())
        job_fd = _quality_job_open_job_dir_fd(job_dir)
        expected = os.fstat(job_fd)
        current = os.stat(job_dir.name, dir_fd=root_fd, follow_symlinks=False)
        if (
            not stat.S_ISDIR(current.st_mode)
            or current.st_dev != expected.st_dev
            or current.st_ino != expected.st_ino
        ):
            return False
        quarantine = f".cleanup-{job_dir.name}-{secrets.token_hex(4)}"
        os.rename(job_dir.name, quarantine, src_dir_fd=root_fd, dst_dir_fd=root_fd)
        shutil.rmtree(quarantine, ignore_errors=True, dir_fd=root_fd)
        os.fsync(root_fd)
        return True
    except (FileNotFoundError, OSError, ValueError):
        return False
    finally:
        if job_fd >= 0:
            os.close(job_fd)
        if root_fd >= 0:
            os.close(root_fd)


def _cleanup_job_dirs(state_dir: Path, *, max_age_seconds: int) -> None:
    now = time.time()
    for child in state_dir.iterdir():
        if not _quality_job_is_real_child(state_dir, child):
            continue
        try:
            age_seconds = now - child.lstat().st_mtime
        except OSError:
            continue
        if age_seconds <= max_age_seconds:
            continue
        with _quality_job_worker_lock(child) as acquired:
            if not acquired:
                continue
            with _quality_job_state_lock(child) as state_acquired:
                if not state_acquired:
                    continue
                status_path = child / "status.json"
                try:
                    payload = _load_job_status(
                        status_path,
                        missing_message="任务状态不存在。",
                        invalid_message="任务状态格式异常。",
                        read_error_prefix="任务状态读取失败",
                    )
                except ValueError:
                    # Corrupt or incomplete durable state is evidence; never erase it
                    # as an age-based cleanup side effect.
                    continue
                if str(payload.get("status") or "").strip().lower() not in QUALITY_JOB_TERMINAL_STATES:
                    continue
                _quality_job_remove_job_dir(state_dir, child)


def _create_job_dir(state_dir: Path) -> tuple[str, Path]:
    state_dir = _quality_job_ensure_state_dir(state_dir)
    root_fd = os.open(state_dir, _quality_job_directory_open_flags())
    try:
        while True:
            job_id = secrets.token_hex(12)
            try:
                os.mkdir(job_id, 0o700, dir_fd=root_fd)
            except FileExistsError:
                continue
            os.fsync(root_fd)
            return job_id, state_dir / job_id
    finally:
        os.close(root_fd)


def _job_path(state_dir: Path, job_id: str) -> Path | None:
    normalized_job_id = (job_id or "").strip().lower()
    if not JOB_ID_RE.fullmatch(normalized_job_id):
        return None

    job_dir = state_dir / normalized_job_id
    if not _quality_job_is_real_child(state_dir, job_dir):
        return None
    return job_dir


def _quality_job_status_stat_identity(file_stat: os.stat_result) -> tuple[int, int, int, int, int]:
    if not stat.S_ISREG(file_stat.st_mode) or file_stat.st_nlink != 1:
        raise ValueError("质量任务状态文件必须是唯一链接的普通文件。")
    return (
        int(file_stat.st_dev),
        int(file_stat.st_ino),
        int(file_stat.st_size),
        int(file_stat.st_mtime_ns),
        int(file_stat.st_ctime_ns),
    )


def _quality_job_status_entry_identity(
    job_fd: int,
    *,
    missing_ok: bool = False,
) -> tuple[int, int, int, int, int] | None:
    try:
        entry = os.stat(QUALITY_JOB_STATUS_NAME, dir_fd=job_fd, follow_symlinks=False)
    except FileNotFoundError:
        if missing_ok:
            return None
        raise
    if stat.S_ISLNK(entry.st_mode):
        raise ValueError("质量任务状态文件不能是符号链接。")
    return _quality_job_status_stat_identity(entry)


def _quality_job_open_status_fd(
    status_path: Path,
) -> tuple[int, int, tuple[int, int, int, int, int]]:
    if status_path.name != QUALITY_JOB_STATUS_NAME:
        raise ValueError("质量任务状态文件名异常。")
    job_fd = _quality_job_open_job_dir_fd(status_path.parent)
    status_fd = -1
    try:
        status_fd = os.open(
            QUALITY_JOB_STATUS_NAME,
            os.O_RDONLY
            | getattr(os, "O_CLOEXEC", 0)
            | getattr(os, "O_NOFOLLOW", 0)
            | getattr(os, "O_NONBLOCK", 0),
            dir_fd=job_fd,
        )
        opened_identity = _quality_job_status_stat_identity(os.fstat(status_fd))
        entry_identity = _quality_job_status_entry_identity(job_fd)
        if opened_identity != entry_identity:
            raise ValueError("质量任务状态文件在打开期间发生变化。")
        return status_fd, job_fd, opened_identity
    except Exception:
        if status_fd >= 0:
            os.close(status_fd)
        os.close(job_fd)
        raise


def _quality_job_read_status_bytes(
    status_path: Path,
) -> tuple[bytes, tuple[int, int, int, int, int]]:
    status_fd, job_fd, opened_identity = _quality_job_open_status_fd(status_path)
    try:
        chunks: list[bytes] = []
        while True:
            chunk = os.read(status_fd, 1024 * 1024)
            if not chunk:
                break
            chunks.append(chunk)
        final_identity = _quality_job_status_stat_identity(os.fstat(status_fd))
        entry_identity = _quality_job_status_entry_identity(job_fd)
        if (
            final_identity != opened_identity
            or entry_identity != opened_identity
            or not _quality_job_fd_matches_path(status_path.parent, job_fd)
        ):
            raise ValueError("质量任务状态文件在读取期间发生变化。")
        return b"".join(chunks), opened_identity
    finally:
        os.close(status_fd)
        os.close(job_fd)


def _load_job_status(
    status_path: Path,
    *,
    missing_message: str,
    invalid_message: str,
    read_error_prefix: str,
) -> dict[str, object]:
    try:
        content, _identity = _quality_job_read_status_bytes(status_path)
    except FileNotFoundError as exc:
        raise ValueError(missing_message) from exc
    except Exception as exc:
        raise ValueError(f"{read_error_prefix}：{exc}") from exc

    try:
        payload = json.loads(content.decode("utf-8"))
    except Exception as exc:
        raise ValueError(f"{read_error_prefix}：{exc}") from exc

    if not isinstance(payload, dict):
        raise ValueError(invalid_message)
    return payload


def _load_reconciled_job_status(
    job_dir: Path,
    status_path: Path,
    *,
    missing_message: str,
    invalid_message: str,
    read_error_prefix: str,
    interrupted_message: str,
    now: float | None,
    orphan_grace_seconds: float,
) -> dict[str, object]:
    payload = _load_job_status(
        status_path,
        missing_message=missing_message,
        invalid_message=invalid_message,
        read_error_prefix=read_error_prefix,
    )
    # Active jobs are now durable queue entries. A stale heartbeat means the
    # lease may be reclaimed by a worker; a read-only status poll must never
    # convert recoverable work into a terminal failure.
    _ = job_dir, interrupted_message, now, orphan_grace_seconds, invalid_message
    return payload


def _quality_job_status_updated_at(payload: Mapping[str, object], invalid_message: str) -> float:
    raw_value = payload.get("updated_at", payload.get("created_at"))
    if isinstance(raw_value, bool):
        raise ValueError(invalid_message)
    try:
        value = float(raw_value)
    except (TypeError, ValueError) as exc:
        raise ValueError(invalid_message) from exc
    if not math.isfinite(value):
        raise ValueError(invalid_message)
    return value


def _quality_job_worker_lock_path(job_dir: Path) -> Path:
    return job_dir / QUALITY_JOB_WORKER_LOCK_NAME


def _quality_job_state_lock_path(job_dir: Path) -> Path:
    return job_dir / QUALITY_JOB_STATE_LOCK_NAME


def _quality_job_open_lock_fd(job_dir: Path, lock_name: str) -> tuple[int, int]:
    lock_name = _quality_job_validate_component(lock_name)
    job_fd = _quality_job_open_job_dir_fd(job_dir)
    lock_fd = -1
    try:
        lock_fd = os.open(
            lock_name,
            os.O_RDWR
            | os.O_CREAT
            | getattr(os, "O_CLOEXEC", 0)
            | getattr(os, "O_NOFOLLOW", 0),
            0o600,
            dir_fd=job_fd,
        )
        opened = os.fstat(lock_fd)
        entry = os.stat(lock_name, dir_fd=job_fd, follow_symlinks=False)
        if (
            not stat.S_ISREG(opened.st_mode)
            or stat.S_ISLNK(entry.st_mode)
            or opened.st_nlink != 1
            or entry.st_nlink != 1
            or opened.st_dev != entry.st_dev
            or opened.st_ino != entry.st_ino
        ):
            raise ValueError("质量任务锁文件不安全。")
        return lock_fd, job_fd
    except Exception:
        if lock_fd >= 0:
            os.close(lock_fd)
        os.close(job_fd)
        raise


def _quality_job_lock_fd_matches_entry(
    job_dir: Path,
    job_fd: int,
    lock_fd: int,
    lock_name: str,
) -> bool:
    try:
        if not _quality_job_fd_matches_path(job_dir, job_fd):
            return False
        opened = os.fstat(lock_fd)
        entry = os.stat(
            _quality_job_validate_component(lock_name),
            dir_fd=job_fd,
            follow_symlinks=False,
        )
        return bool(
            stat.S_ISREG(opened.st_mode)
            and stat.S_ISREG(entry.st_mode)
            and not stat.S_ISLNK(entry.st_mode)
            and opened.st_nlink == 1
            and entry.st_nlink == 1
            and opened.st_dev == entry.st_dev
            and opened.st_ino == entry.st_ino
        )
    except (OSError, ValueError):
        return False


def _quality_job_initialize_lock(job_dir: Path, lock_name: str) -> None:
    lock_fd, job_fd = _quality_job_open_lock_fd(job_dir, lock_name)
    os.close(lock_fd)
    os.close(job_fd)


@contextmanager
def _quality_job_lock(job_dir: Path, lock_name: str, *, blocking: bool) -> Iterator[bool]:
    lock_fd = job_fd = -1
    try:
        lock_fd, job_fd = _quality_job_open_lock_fd(job_dir, lock_name)
    except (OSError, ValueError):
        yield False
        return
    acquired = False
    try:
        operation = fcntl.LOCK_EX if blocking else fcntl.LOCK_EX | fcntl.LOCK_NB
        try:
            fcntl.flock(lock_fd, operation)
            acquired = _quality_job_lock_fd_matches_entry(
                job_dir,
                job_fd,
                lock_fd,
                lock_name,
            )
        except BlockingIOError:
            acquired = False
        if not acquired:
            try:
                fcntl.flock(lock_fd, fcntl.LOCK_UN)
            except OSError:
                pass
        yield acquired
    finally:
        lock_replaced = bool(
            acquired
            and not _quality_job_lock_fd_matches_entry(
                job_dir,
                job_fd,
                lock_fd,
                lock_name,
            )
        )
        if acquired:
            fcntl.flock(lock_fd, fcntl.LOCK_UN)
        os.close(lock_fd)
        os.close(job_fd)
        if lock_replaced:
            raise ValueError("质量任务锁在临界区内被替换。")


@contextmanager
def _quality_job_state_lock(job_dir: Path) -> Iterator[bool]:
    with _quality_job_lock(job_dir, QUALITY_JOB_STATE_LOCK_NAME, blocking=True) as acquired:
        yield acquired


@contextmanager
def _quality_job_worker_lock(job_dir: Path) -> Iterator[bool]:
    with _quality_job_lock(job_dir, QUALITY_JOB_WORKER_LOCK_NAME, blocking=False) as acquired:
        yield acquired


@contextmanager
def quality_job_download_lease(job_dir: Path) -> Iterator[bool]:
    """Prevent age cleanup while a completed result is opened for sending."""

    with _quality_job_worker_lock(job_dir) as acquired:
        yield acquired


def _quality_job_worker_may_run(status_path: Path) -> bool:
    try:
        payload = _load_job_status(
            status_path,
            missing_message="任务状态不存在，拒绝启动工作线程。",
            invalid_message="任务状态格式异常，拒绝启动工作线程。",
            read_error_prefix="任务状态读取失败，拒绝启动工作线程",
        )
    except ValueError:
        return False
    return str(payload.get("status") or "").strip().lower() in QUALITY_JOB_ACTIVE_STATES


def _save_job_status(
    status_path: Path,
    payload: dict[str, object],
    *,
    now: float | None = None,
) -> dict[str, object]:
    with _quality_job_state_lock(status_path.parent) as acquired:
        if not acquired:
            raise ValueError("当前任务不存在或已过期。")
        requested_status = str(payload.get("status") or "").strip().lower()
        if requested_status in {"running", "completed"} and (status_path.parent / "cancel.requested").exists():
            raise QualityJobCancelled("任务已取消。")
        return _save_job_status_unlocked(status_path, payload, now=now)


def _save_job_status_unlocked(
    status_path: Path,
    payload: dict[str, object],
    *,
    now: float | None = None,
) -> dict[str, object]:
    current: dict[str, object] = {}
    expected_identity: tuple[int, int, int, int, int] | None = None
    try:
        content, expected_identity = _quality_job_read_status_bytes(status_path)
    except FileNotFoundError:
        content = b""
    except Exception as exc:
        raise ValueError("任务状态文件损坏或不安全，拒绝覆盖。") from exc
    if expected_identity is not None:
        try:
            loaded = json.loads(content.decode("utf-8"))
        except Exception as exc:
            raise ValueError("任务状态文件损坏，拒绝覆盖。") from exc
        if not isinstance(loaded, dict):
            raise ValueError("任务状态文件格式异常，拒绝覆盖。")
        current = loaded

    now_value = time.time() if now is None else float(now)
    merged = {
        **current,
        **payload,
        "updated_at": now_value,
    }
    if "created_at" not in merged:
        merged["created_at"] = now_value

    _quality_job_atomic_write_status(
        status_path,
        json.dumps(merged, ensure_ascii=False, indent=2).encode("utf-8"),
        expected_identity=expected_identity,
    )
    return merged


def _quality_job_atomic_write_status(
    status_path: Path,
    content: bytes,
    *,
    expected_identity: tuple[int, int, int, int, int] | None,
) -> None:
    """Replace status.json only while its validated directory entry is unchanged."""

    if status_path.name != QUALITY_JOB_STATUS_NAME:
        raise ValueError("质量任务状态文件名异常。")
    job_fd = _quality_job_open_job_dir_fd(status_path.parent)
    temp_name = f".{QUALITY_JOB_STATUS_NAME}.{secrets.token_hex(8)}.tmp"
    temp_fd = -1
    try:
        current_identity = _quality_job_status_entry_identity(job_fd, missing_ok=True)
        if current_identity != expected_identity:
            raise ValueError("质量任务状态文件在写入前发生变化。")
        temp_fd = os.open(
            temp_name,
            os.O_WRONLY
            | os.O_CREAT
            | os.O_EXCL
            | getattr(os, "O_CLOEXEC", 0)
            | getattr(os, "O_NOFOLLOW", 0),
            0o600,
            dir_fd=job_fd,
        )
        with os.fdopen(temp_fd, "wb") as temp_file:
            temp_fd = -1
            temp_file.write(content)
            temp_file.flush()
            os.fsync(temp_file.fileno())
            temp_stat = os.fstat(temp_file.fileno())
            temp_identity = _quality_job_status_stat_identity(temp_stat)

        current_identity = _quality_job_status_entry_identity(job_fd, missing_ok=True)
        if (
            current_identity != expected_identity
            or not _quality_job_fd_matches_path(status_path.parent, job_fd)
        ):
            raise ValueError("质量任务状态文件在提交前发生变化。")
        os.replace(
            temp_name,
            QUALITY_JOB_STATUS_NAME,
            src_dir_fd=job_fd,
            dst_dir_fd=job_fd,
        )
        final_identity = _quality_job_status_entry_identity(job_fd)
        if final_identity[:2] != temp_identity[:2]:
            raise ValueError("质量任务状态文件提交结果不安全。")
        os.fsync(job_fd)
    except Exception:
        try:
            os.unlink(temp_name, dir_fd=job_fd)
        except FileNotFoundError:
            pass
        raise
    finally:
        if temp_fd >= 0:
            os.close(temp_fd)
        os.close(job_fd)


def _atomic_write_bytes(target_path: Path, content: bytes) -> None:
    target_path.parent.mkdir(parents=True, exist_ok=True)
    _atomic_write_bytes_existing_parent(target_path, content)


def _atomic_write_bytes_existing_parent(target_path: Path, content: bytes) -> None:
    """Atomically write without recreating a job directory lost to cleanup."""

    file_descriptor, temp_name = tempfile.mkstemp(
        prefix=f".{target_path.name}.",
        suffix=".tmp",
        dir=target_path.parent,
    )
    temp_path = Path(temp_name)
    try:
        with os.fdopen(file_descriptor, "wb") as temp_file:
            temp_file.write(content)
            temp_file.flush()
            os.fsync(temp_file.fileno())
        os.replace(temp_path, target_path)
        directory_fd = os.open(target_path.parent, os.O_RDONLY)
        try:
            os.fsync(directory_fd)
        finally:
            os.close(directory_fd)
    except Exception:
        try:
            temp_path.unlink()
        except FileNotFoundError:
            pass
        raise


def _save_upload_to_unique_path(
    deps: QualityChecklistSpecJobDeps,
    upload: object,
    target_dir: Path,
    filename: str,
    label: str,
) -> Path:
    target_dir.mkdir(parents=True, exist_ok=True)
    safe_name = deps.safe_upload_name(filename)
    target_path = target_dir / safe_name
    counter = 2
    while target_path.exists():
        target_path = target_dir / f"{Path(safe_name).stem}-{counter}{Path(safe_name).suffix}"
        counter += 1
    upload.save(target_path)
    deps.log_saved_upload(target_path, field_name=label, original_name=filename)
    return target_path
