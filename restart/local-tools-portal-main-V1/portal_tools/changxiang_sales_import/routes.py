from __future__ import annotations

import hashlib
import tempfile
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Callable

from flask import Flask, flash, redirect, request, send_file, session, url_for

from processors.changxiang_sales_import import (
    EXCEL_MIMETYPE,
    MissingCustomerMappingsError,
    MissingTargetMappingsError,
    SOURCE_FORMAT_TARGET_LYNX,
    build_final_workbook,
    build_stage_one_workbook,
    read_customer_mapping_upload,
    read_target_mapping_upload,
)

from .service import (
    CUSTOMER_PREVIEW_SESSION_KEY,
    MAIN_NOTICE_SESSION_KEY,
    TARGET_PREVIEW_SESSION_KEY,
    ChangxiangSalesImportRuntimeDeps,
)
from .store import (
    MappingSpec,
    append_missing_mapping_rows,
    apply_mapping_update,
    ensure_mapping_path,
    load_mapping_rows,
    mapping_digest,
    preview_mapping_update,
)


@dataclass(frozen=True)
class ChangxiangSalesImportRouteDeps:
    runtime: ChangxiangSalesImportRuntimeDeps
    tool_map: dict[str, dict[str, object]]
    set_audit_context: Callable[..., None]
    save_uploaded_workbook: Callable[..., Path]
    record_tool_run_event: Callable[..., None]
    send_archived_bytes: Callable[..., object]


def register_changxiang_sales_import_routes(
    app: Flask,
    deps: ChangxiangSalesImportRouteDeps,
) -> None:
    app.add_url_rule(
        "/run/changxiang-sales-import/stage-one",
        endpoint="run_changxiang_sales_import_stage_one",
        view_func=lambda: run_stage_one(deps),
        methods=["POST"],
    )
    app.add_url_rule(
        "/run/changxiang-sales-import/stage-two",
        endpoint="run_changxiang_sales_import_stage_two",
        view_func=lambda: run_stage_two(deps),
        methods=["POST"],
    )
    app.add_url_rule(
        "/tools/changxiang-sales-import/customer-map/download",
        endpoint="download_changxiang_customer_map",
        view_func=lambda: download_mapping(deps, "customer"),
        methods=["GET"],
    )
    app.add_url_rule(
        "/tools/changxiang-sales-import/target-map/download",
        endpoint="download_changxiang_target_map",
        view_func=lambda: download_mapping(deps, "target"),
        methods=["GET"],
    )
    app.add_url_rule(
        "/run/changxiang-sales-import/customer-map/update",
        endpoint="update_changxiang_customer_map",
        view_func=lambda: update_mapping(deps, "customer"),
        methods=["POST"],
    )
    app.add_url_rule(
        "/run/changxiang-sales-import/target-map/update",
        endpoint="update_changxiang_target_map",
        view_func=lambda: update_mapping(deps, "target"),
        methods=["POST"],
    )


def _tool_name(deps: ChangxiangSalesImportRouteDeps, tool_key: str) -> str:
    return str(deps.tool_map.get(tool_key, {}).get("name") or tool_key)


def _record_failure(
    deps: ChangxiangSalesImportRouteDeps,
    *,
    tool_key: str,
    started_at: float,
    upload_count: int,
    error: Exception | str,
) -> None:
    deps.record_tool_run_event(
        tool_key=tool_key,
        tool_name=_tool_name(deps, tool_key),
        source_kind="official_tool",
        status="failed",
        duration_ms=int((time.time() - started_at) * 1000),
        upload_count=upload_count,
        output_names=[],
        error_message=str(error),
    )


def _main_redirect():
    return redirect(url_for("tool_page", tool_id="changxiang_sales_import"))


def run_stage_one(deps: ChangxiangSalesImportRouteDeps):
    started_at = time.time()
    tool_key = "changxiang_sales_import"
    tool_name = _tool_name(deps, tool_key)
    deps.set_audit_context(tool_key=tool_key, tool_name=tool_name, source_kind="official_tool")
    upload = request.files.get("source_file")
    upload_count = int(bool(upload and getattr(upload, "filename", "")))
    target_append = None

    with tempfile.TemporaryDirectory(prefix="changxiang_sales_import_stage1_") as temporary_dir:
        try:
            source_path = deps.save_uploaded_workbook(upload, Path(temporary_dir), "原始订单 Excel")
            customer_rows = load_mapping_rows(deps.runtime.customer_spec)
            result = build_stage_one_workbook(source_path, customer_rows)
            if result.source_format == SOURCE_FORMAT_TARGET_LYNX:
                target_append = append_missing_mapping_rows(
                    deps.runtime.target_spec,
                    (
                        {
                            "KMART_KEYCODE": row.kmart_keycode,
                            "TARGET_KEYCODE": row.target_keycode,
                        }
                        for row in result.source_target_rows
                    ),
                )
        except MissingCustomerMappingsError as exc:
            session[MAIN_NOTICE_SESSION_KEY] = {
                "kind": "missing_customer",
                "title": "客户信息尚未维护完整",
                "message": "第一步没有生成文件，请先补齐下面的客户信息后重新上传原始订单表。",
                "customer_keys": list(exc.customer_keys),
            }
            _record_failure(
                deps,
                tool_key=tool_key,
                started_at=started_at,
                upload_count=upload_count,
                error=exc,
            )
            flash(str(exc))
            return _main_redirect()
        except Exception as exc:
            session[MAIN_NOTICE_SESSION_KEY] = {
                "kind": "error",
                "title": "第一步生成失败",
                "message": str(exc),
            }
            _record_failure(
                deps,
                tool_key=tool_key,
                started_at=started_at,
                upload_count=upload_count,
                error=exc,
            )
            flash(f"第一步生成失败：{exc}")
            return _main_redirect()

    target_append_metadata = {
        "target_mapping_incoming_count": target_append.incoming_count if target_append else 0,
        "target_mapping_added_count": target_append.added_count if target_append else 0,
        "target_mapping_unchanged_count": target_append.unchanged_count if target_append else 0,
        "target_mapping_conflict_count": len(target_append.conflicts) if target_append else 0,
        "target_mapping_total_count": target_append.total_count if target_append else 0,
        "target_mapping_backup_created": bool(target_append and target_append.backup_path),
    }
    if target_append and target_append.incoming_count:
        session[MAIN_NOTICE_SESSION_KEY] = {
            "kind": "target_auto_update",
            "title": "Target 编号维护已自动补充",
            "message": (
                f"本次从 Target 原单读取 {target_append.incoming_count} 组编号，"
                f"自动新增 {target_append.added_count} 条，已有相同关系 "
                f"{target_append.unchanged_count} 条，冲突未覆盖 {len(target_append.conflicts)} 条。"
            ),
            "added_count": target_append.added_count,
            "unchanged_count": target_append.unchanged_count,
            "conflict_count": len(target_append.conflicts),
            "total_count": target_append.total_count,
            "conflicts": list(target_append.conflicts[:20]),
            "conflicts_truncated": len(target_append.conflicts) > 20,
        }
    else:
        session.pop(MAIN_NOTICE_SESSION_KEY, None)
    deps.record_tool_run_event(
        tool_key=tool_key,
        tool_name=tool_name,
        source_kind="official_tool",
        status="success",
        duration_ms=int((time.time() - started_at) * 1000),
        upload_count=upload_count,
        output_names=[result.output_name],
        metadata={
            "stage": 1,
            "source_format": result.source_format,
            "sales_contract_count": result.sales_contract_count,
            "product_row_count": result.product_row_count,
            "total_quantity": result.total_quantity,
            **target_append_metadata,
        },
    )
    return deps.send_archived_bytes(
        result.workbook_bytes,
        download_name=result.output_name,
        mimetype=EXCEL_MIMETYPE,
        metadata={
            "tool_key": tool_key,
            "stage": 1,
            "source_format": result.source_format,
            "sales_contract_count": result.sales_contract_count,
            "product_row_count": result.product_row_count,
            **target_append_metadata,
        },
    )


def run_stage_two(deps: ChangxiangSalesImportRouteDeps):
    started_at = time.time()
    tool_key = "changxiang_sales_import"
    tool_name = _tool_name(deps, tool_key)
    deps.set_audit_context(tool_key=tool_key, tool_name=tool_name, source_kind="official_tool")
    upload = request.files.get("stage_file")
    upload_count = int(bool(upload and getattr(upload, "filename", "")))

    with tempfile.TemporaryDirectory(prefix="changxiang_sales_import_stage2_") as temporary_dir:
        try:
            stage_path = deps.save_uploaded_workbook(upload, Path(temporary_dir), "填写后的第一步 Excel")
            target_rows = load_mapping_rows(deps.runtime.target_spec)
            result = build_final_workbook(stage_path, target_rows)
        except MissingTargetMappingsError as exc:
            missing_rows = [
                {
                    "kmart_keycode": row.kmart_keycode,
                    "row_count": row.row_count,
                    "customer_contracts": list(row.customer_contracts),
                    "total_quantity": row.total_quantity,
                }
                for row in exc.rows[:50]
            ]
            session[MAIN_NOTICE_SESSION_KEY] = {
                "kind": "missing_target",
                "title": "Target 编号没有全部匹配",
                "message": "本次没有生成最终文件。请先更新 Target 编号维护表，再重新上传填写后的文件。",
                "missing_key_count": len(exc.rows),
                "affected_row_count": sum(row.row_count for row in exc.rows),
                "total_quantity": sum(row.total_quantity for row in exc.rows),
                "rows": missing_rows,
                "truncated": len(exc.rows) > len(missing_rows),
            }
            _record_failure(
                deps,
                tool_key=tool_key,
                started_at=started_at,
                upload_count=upload_count,
                error=exc,
            )
            flash(str(exc))
            return _main_redirect()
        except Exception as exc:
            session[MAIN_NOTICE_SESSION_KEY] = {
                "kind": "error",
                "title": "第二步校验失败",
                "message": str(exc),
            }
            _record_failure(
                deps,
                tool_key=tool_key,
                started_at=started_at,
                upload_count=upload_count,
                error=exc,
            )
            flash(f"第二步校验失败：{exc}")
            return _main_redirect()

    session.pop(MAIN_NOTICE_SESSION_KEY, None)
    deps.record_tool_run_event(
        tool_key=tool_key,
        tool_name=tool_name,
        source_kind="official_tool",
        status="success",
        duration_ms=int((time.time() - started_at) * 1000),
        upload_count=upload_count,
        output_names=[result.output_name],
        metadata={
            "stage": 2,
            "sales_contract_count": result.sales_contract_count,
            "product_row_count": result.product_row_count,
            "total_quantity": result.total_quantity,
            "unmatched_target_key_count": len(result.unmatched_target_keys),
            "unmatched_target_row_count": result.unmatched_target_row_count,
            "unmatched_target_keys": list(result.unmatched_target_keys),
        },
    )
    return deps.send_archived_bytes(
        result.workbook_bytes,
        download_name=result.output_name,
        mimetype=EXCEL_MIMETYPE,
        metadata={
            "tool_key": tool_key,
            "stage": 2,
            "sales_contract_count": result.sales_contract_count,
            "product_row_count": result.product_row_count,
            "unmatched_target_key_count": len(result.unmatched_target_keys),
            "unmatched_target_row_count": result.unmatched_target_row_count,
            "unmatched_target_keys": list(result.unmatched_target_keys),
        },
    )


def _mapping_context(
    deps: ChangxiangSalesImportRouteDeps,
    kind: str,
) -> tuple[str, MappingSpec, str, str, str]:
    if kind == "customer":
        return (
            "changxiang_customer_map",
            deps.runtime.customer_spec,
            CUSTOMER_PREVIEW_SESSION_KEY,
            "customer_file",
            "客户信息维护表",
        )
    if kind == "target":
        return (
            "changxiang_target_map",
            deps.runtime.target_spec,
            TARGET_PREVIEW_SESSION_KEY,
            "target_file",
            "Target 编号维护表",
        )
    raise KeyError("不支持的维护表类型。")


def download_mapping(deps: ChangxiangSalesImportRouteDeps, kind: str):
    tool_key, spec, _session_key, _field_name, download_name = _mapping_context(deps, kind)
    deps.set_audit_context(
        tool_key=tool_key,
        tool_name=_tool_name(deps, tool_key),
        source_kind="official_tool",
    )
    return send_file(
        ensure_mapping_path(spec),
        as_attachment=True,
        download_name=f"{download_name}.xlsx",
        mimetype=EXCEL_MIMETYPE,
    )


def _preview_payload(
    *,
    filename: str,
    upload_digest: str,
    current_digest: str,
    parsed,
    preview,
) -> dict[str, object]:
    return {
        "filename": filename,
        "upload_digest": upload_digest,
        "current_digest": current_digest,
        "incoming_count": preview.incoming_count,
        "added_count": preview.added_count,
        "changed_count": preview.changed_count,
        "unchanged_count": preview.unchanged_count,
        "duplicate_count": parsed.duplicate_count,
        "skipped_count": parsed.skipped_count,
        "requires_confirmation": preview.requires_confirmation,
        "changes": [
            {"key": change.key, "old_value": change.old_value, "new_value": change.new_value}
            for change in preview.changes[:30]
        ],
        "changes_truncated": len(preview.changes) > 30,
        "reverse_conflicts": list(preview.reverse_conflicts[:20]),
        "reverse_conflicts_truncated": len(preview.reverse_conflicts) > 20,
    }


def update_mapping(deps: ChangxiangSalesImportRouteDeps, kind: str):
    started_at = time.time()
    tool_key, spec, preview_session_key, field_name, label = _mapping_context(deps, kind)
    tool_name = _tool_name(deps, tool_key)
    deps.set_audit_context(tool_key=tool_key, tool_name=tool_name, source_kind="official_tool")
    upload = request.files.get(field_name)
    upload_count = int(bool(upload and getattr(upload, "filename", "")))
    confirm = str(request.form.get("confirm_changes") or "") == "1"

    with tempfile.TemporaryDirectory(prefix=f"changxiang_{kind}_mapping_") as temporary_dir:
        try:
            upload_path = deps.save_uploaded_workbook(upload, Path(temporary_dir), label)
            parsed = (
                read_customer_mapping_upload(upload_path)
                if kind == "customer"
                else read_target_mapping_upload(upload_path)
            )
            if parsed.conflicts:
                raise ValueError("上传文件内部存在冲突：" + "；".join(parsed.conflicts[:10]))
            if parsed.invalid_rows:
                raise ValueError("上传文件存在无效行：" + "；".join(parsed.invalid_rows[:10]))
            if not parsed.rows:
                raise ValueError("上传文件没有可更新的有效数据。")

            current_rows = load_mapping_rows(spec)
            current_digest = mapping_digest(spec)
            upload_digest = hashlib.sha256(upload_path.read_bytes()).hexdigest()
            preview = preview_mapping_update(spec, current_rows, parsed.rows)
            payload = _preview_payload(
                filename=str(getattr(upload, "filename", "") or upload_path.name),
                upload_digest=upload_digest,
                current_digest=current_digest,
                parsed=parsed,
                preview=preview,
            )

            previous_preview = session.get(preview_session_key)
            confirmation_matches = bool(
                confirm
                and isinstance(previous_preview, dict)
                and previous_preview.get("upload_digest") == upload_digest
                and previous_preview.get("current_digest") == current_digest
            )
            if preview.requires_confirmation and not confirmation_matches:
                session[preview_session_key] = payload
                deps.record_tool_run_event(
                    tool_key=tool_key,
                    tool_name=tool_name,
                    source_kind="official_tool",
                    status="success",
                    duration_ms=int((time.time() - started_at) * 1000),
                    upload_count=upload_count,
                    output_names=[],
                    metadata={
                        "preview_only": True,
                        "added_count": preview.added_count,
                        "changed_count": preview.changed_count,
                        "unchanged_count": preview.unchanged_count,
                        "reverse_conflict_count": len(preview.reverse_conflicts),
                    },
                )
                flash("检测到前后不一致或重复对应，当前尚未覆盖。请核对预览后勾选确认并重新选择同一文件上传。")
                return redirect(url_for("tool_page", tool_id=tool_key))

            result = apply_mapping_update(
                spec,
                parsed.rows,
                expected_digest=current_digest,
            )
        except Exception as exc:
            _record_failure(
                deps,
                tool_key=tool_key,
                started_at=started_at,
                upload_count=upload_count,
                error=exc,
            )
            flash(f"{label}更新失败：{exc}")
            return redirect(url_for("tool_page", tool_id=tool_key))

    session.pop(preview_session_key, None)
    deps.record_tool_run_event(
        tool_key=tool_key,
        tool_name=tool_name,
        source_kind="official_tool",
        status="success",
        duration_ms=int((time.time() - started_at) * 1000),
        upload_count=upload_count,
        output_names=[f"{label}.xlsx"],
        metadata={
            "added_count": result.preview.added_count,
            "changed_count": result.preview.changed_count,
            "unchanged_count": result.preview.unchanged_count,
            "total_count": result.total_count,
            "backup_created": result.backup_path is not None,
        },
    )
    flash(
        f"{label}已更新：新增 {result.preview.added_count} 条，覆盖 {result.preview.changed_count} 条，"
        f"未变化 {result.preview.unchanged_count} 条，当前共 {result.total_count} 条。"
    )
    return redirect(url_for("tool_page", tool_id=tool_key))
