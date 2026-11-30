from __future__ import annotations

import json
import re
import secrets
import shutil
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Callable

from flask import Flask, flash, g, redirect, render_template, request, send_file, session, url_for


EXCEL_MIMETYPE = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"


@dataclass(frozen=True)
class SalaryReconcileRouteDeps:
    script_directory: Callable[[], dict[str, object]]
    is_salary_reconcile_script: Callable[[dict[str, object]], bool]
    base_template_context: Callable[[dict[str, object]], dict[str, object]]
    catalog_entry_by_key: Callable[[dict[str, object], str], dict[str, object] | None]
    script_catalog_key: Callable[[object], str]
    script_tool_tags: Callable[[dict[str, object]], list[str]]
    script_usage_guide: Callable[[dict[str, object], dict[str, object] | None], dict[str, object]]
    set_audit_context: Callable[..., None]
    save_uploaded_workbook: Callable[..., Path]
    send_archived_file: Callable[..., object]
    download_generated_workbooks: Callable[..., object]
    load_salary_reconcile_module: Callable[[], object]
    load_salary_sheet_merge_module: Callable[[], object]
    state_dir: Path
    session_key: str


def register_salary_reconcile_routes(app: Flask, deps: SalaryReconcileRouteDeps) -> None:
    app.add_url_rule(
        "/script-tools/<script_id>/salary-reconcile/start",
        endpoint="start_salary_reconcile_job",
        view_func=lambda script_id: start_salary_reconcile_job(deps, script_id),
        methods=["POST"],
    )
    app.add_url_rule(
        "/script-tools/<script_id>/salary-reconcile/jobs/<job_id>/apply",
        endpoint="apply_salary_reconcile_job",
        view_func=lambda script_id, job_id: apply_salary_reconcile_job(deps, script_id, job_id),
        methods=["POST"],
    )
    app.add_url_rule(
        "/script-tools/<script_id>/salary-reconcile/jobs/<job_id>/download",
        endpoint="download_salary_reconcile_job",
        view_func=lambda script_id, job_id: download_salary_reconcile_job(deps, script_id, job_id),
        methods=["GET"],
    )
    app.add_url_rule(
        "/script-tools/<script_id>/salary-reconcile/jobs/<job_id>/cutting-detail/download",
        endpoint="download_salary_reconcile_cutting_detail",
        view_func=lambda script_id, job_id: download_salary_reconcile_cutting_detail(deps, script_id, job_id),
        methods=["GET"],
    )
    app.add_url_rule(
        "/script-tools/<script_id>/salary-reconcile/jobs/<job_id>/employee-salary",
        endpoint="run_salary_reconcile_employee_salary",
        view_func=lambda script_id, job_id: run_salary_reconcile_employee_salary(deps, script_id, job_id),
        methods=["POST"],
    )
    app.add_url_rule(
        "/script-tools/<script_id>/salary-reconcile/jobs/<job_id>/employee-salary/download",
        endpoint="download_salary_reconcile_employee_salary",
        view_func=lambda script_id, job_id: download_salary_reconcile_employee_salary(deps, script_id, job_id),
        methods=["GET"],
    )
    app.add_url_rule(
        "/script-tools/<script_id>/salary-reconcile/jobs/<job_id>/sheet-merge",
        endpoint="run_salary_reconcile_sheet_merge",
        view_func=lambda script_id, job_id: run_salary_reconcile_sheet_merge(deps, script_id, job_id),
        methods=["POST"],
    )
    app.add_url_rule(
        "/script-tools/<script_id>/salary-reconcile/jobs/<job_id>/employee-editor/<department_key>",
        endpoint="salary_reconcile_employee_editor",
        view_func=lambda script_id, job_id, department_key: salary_reconcile_employee_editor(
            deps,
            script_id,
            job_id,
            department_key,
        ),
        methods=["GET"],
    )
    app.add_url_rule(
        "/script-tools/<script_id>/salary-reconcile/jobs/<job_id>/employee-editor/<department_key>/save",
        endpoint="save_salary_reconcile_employee_editor",
        view_func=lambda script_id, job_id, department_key: save_salary_reconcile_employee_editor(
            deps,
            script_id,
            job_id,
            department_key,
        ),
        methods=["POST"],
    )
    app.add_url_rule(
        "/script-tools/<script_id>/salary-reconcile/jobs/<job_id>/employee-editor/<department_key>/draft",
        endpoint="save_salary_reconcile_employee_editor_draft",
        view_func=lambda script_id, job_id, department_key: save_salary_reconcile_employee_editor_draft(
            deps,
            script_id,
            job_id,
            department_key,
        ),
        methods=["POST"],
    )


def _salary_reconcile_state_dir(deps: SalaryReconcileRouteDeps) -> Path:
    deps.state_dir.mkdir(parents=True, exist_ok=True)
    return deps.state_dir


def _cleanup_salary_reconcile_jobs(deps: SalaryReconcileRouteDeps, max_age_seconds: int = 7 * 24 * 60 * 60) -> None:
    state_dir = _salary_reconcile_state_dir(deps)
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


def _salary_reconcile_status_path(job_dir: Path) -> Path:
    return job_dir / "status.json"


def _salary_reconcile_result_path(job_dir: Path) -> Path:
    return job_dir / "工资核算第一步_三方核对结果.xlsx"


def _salary_employee_salary_output_dir(job_dir: Path) -> Path:
    return job_dir / "按员工分别工资"


def _salary_cutting_detail_output_dir(job_dir: Path) -> Path:
    return job_dir / "裁剪明细底表"


def _salary_employee_salary_files(job_dir: Path) -> list[Path]:
    output_dir = _salary_employee_salary_output_dir(job_dir)
    if not output_dir.exists():
        return []
    return sorted(output_dir.glob("*.xlsx"))


def _salary_employee_editor_state_path(job_dir: Path) -> Path:
    return job_dir / "employee_salary_editor.json"


def _salary_employee_roster_path(deps: SalaryReconcileRouteDeps) -> Path:
    _salary_reconcile_state_dir(deps).mkdir(parents=True, exist_ok=True)
    return _salary_reconcile_state_dir(deps) / "employee_roster.json"


def _load_salary_employee_roster(deps: SalaryReconcileRouteDeps) -> dict[str, object]:
    roster_path = _salary_employee_roster_path(deps)
    if not roster_path.exists():
        return {"departments": {}}

    try:
        payload = json.loads(roster_path.read_text(encoding="utf-8"))
    except Exception:
        return {"departments": {}}

    if not isinstance(payload, dict):
        return {"departments": {}}
    if not isinstance(payload.get("departments"), dict):
        payload["departments"] = {}
    return payload


def _save_salary_employee_roster(
    deps: SalaryReconcileRouteDeps,
    payload: dict[str, object],
) -> dict[str, object]:
    roster_path = _salary_employee_roster_path(deps)
    roster_path.parent.mkdir(parents=True, exist_ok=True)
    temp_path = roster_path.with_suffix(".tmp")
    temp_path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    temp_path.replace(roster_path)
    return payload


def _salary_employee_name_key(value: object) -> str:
    return re.sub(r"\s+", "", str(value or "").strip()).lower()


def _salary_roster_department(roster: dict[str, object], department_key: str) -> dict[str, object]:
    departments = roster.setdefault("departments", {})
    if not isinstance(departments, dict):
        departments = {}
        roster["departments"] = departments
    department = departments.setdefault(department_key, {})
    if not isinstance(department, dict):
        department = {}
        departments[department_key] = department
    employees = department.get("employees")
    if not isinstance(employees, list):
        department["employees"] = []
    return department


def _salary_roster_employee_from_entry(entry: dict[str, object], department: dict[str, object]) -> dict[str, object]:
    return {
        "employee": str(entry.get("employee") or "").strip(),
        "source": "regular",
        "department_name": str(department.get("department_name") or ""),
        "period_text": str(department.get("period_text") or ""),
        "process_rows": [],
        "supplemental_process_rows": [],
        "attendance_qty": 0,
        "attendance_price": 0,
        "time_qty": 0,
        "time_price": str(entry.get("time_price") or "").strip(),
        "subsidy_label": "补贴",
        "subsidy_qty": 0,
        "subsidy_price": 0,
    }


def _augment_salary_employee_editor_state_with_roster(
    deps: SalaryReconcileRouteDeps,
    editor_state: dict[str, object],
) -> dict[str, object]:
    roster = _load_salary_employee_roster(deps)
    departments_by_key = roster.get("departments") if isinstance(roster.get("departments"), dict) else {}

    updated_departments: list[dict[str, object]] = []
    for department in list(editor_state.get("departments") or []):
        department_key = str(department.get("key") or "")
        roster_department = departments_by_key.get(department_key) if isinstance(departments_by_key, dict) else None
        roster_employees = (
            list(roster_department.get("employees") or [])
            if isinstance(roster_department, dict)
            else []
        )

        employees = list(department.get("employees") or [])
        existing_names = {
            _salary_employee_name_key(item.get("employee"))
            for item in employees
            if isinstance(item, dict)
        }
        for entry in roster_employees:
            if not isinstance(entry, dict):
                continue
            employee_name = str(entry.get("employee") or "").strip()
            if not employee_name:
                continue
            name_key = _salary_employee_name_key(employee_name)
            if name_key in existing_names:
                continue
            employees.append(_salary_roster_employee_from_entry(entry, department))
            existing_names.add(name_key)

        updated_departments.append({**department, "employees": employees})

    return {**editor_state, "departments": updated_departments}


def _update_salary_employee_roster_from_department(
    deps: SalaryReconcileRouteDeps,
    editor_state: dict[str, object],
    department_key: str,
    employees: list[dict[str, object]],
) -> None:
    department = None
    for item in list(editor_state.get("departments") or []):
        if str(item.get("key") or "") == department_key:
            department = item
            break
    if department is None:
        return

    roster = _load_salary_employee_roster(deps)
    roster_department = _salary_roster_department(roster, department_key)
    roster_department["label"] = str(department.get("label") or "")
    roster_department["department_name"] = str(department.get("department_name") or "")

    existing_entries = [
        entry
        for entry in list(roster_department.get("employees") or [])
        if isinstance(entry, dict) and str(entry.get("employee") or "").strip()
    ]
    entry_map = {
        _salary_employee_name_key(entry.get("employee")): dict(entry)
        for entry in existing_entries
    }

    current_state_names = {
        _salary_employee_name_key(item.get("employee"))
        for item in list(department.get("employees") or [])
        if isinstance(item, dict) and str(item.get("employee") or "").strip()
    }
    submitted_names = {
        _salary_employee_name_key(item.get("employee"))
        for item in employees
        if isinstance(item, dict) and str(item.get("employee") or "").strip()
    }

    for name_key in list(entry_map):
        if name_key in current_state_names and name_key not in submitted_names:
            entry_map.pop(name_key, None)

    now = time.time()
    for employee in employees:
        if not isinstance(employee, dict):
            continue
        employee_name = str(employee.get("employee") or "").strip()
        if not employee_name:
            continue
        source = str(employee.get("source") or "").strip()
        if source in {"manual", "temp"}:
            source = "temporary"
        name_key = _salary_employee_name_key(employee_name)
        if source == "temporary":
            entry_map.pop(name_key, None)
            continue
        if source == "regular" or (source == "existing" and name_key in entry_map):
            current = entry_map.get(name_key, {})
            entry_map[name_key] = {
                **current,
                "employee": employee_name,
                "time_price": str(employee.get("time_price") or "").strip(),
                "created_at": current.get("created_at") or now,
                "updated_at": now,
            }

    roster_department["employees"] = sorted(
        entry_map.values(),
        key=lambda item: str(item.get("employee") or ""),
    )
    _save_salary_employee_roster(deps, roster)


def _create_salary_reconcile_job(deps: SalaryReconcileRouteDeps) -> tuple[str, Path]:
    _cleanup_salary_reconcile_jobs(deps)
    state_dir = _salary_reconcile_state_dir(deps)
    while True:
        job_id = secrets.token_hex(12)
        job_dir = state_dir / job_id
        if not job_dir.exists():
            break
    job_dir.mkdir(parents=True, exist_ok=True)
    return job_id, job_dir


def _salary_reconcile_job_path(deps: SalaryReconcileRouteDeps, job_id: str) -> Path | None:
    normalized_job_id = (job_id or "").strip().lower()
    if not re.fullmatch(r"[0-9a-f]{24}", normalized_job_id):
        return None

    job_dir = _salary_reconcile_state_dir(deps) / normalized_job_id
    if not job_dir.exists():
        return None
    return job_dir


def _salary_reconcile_current_user() -> dict[str, object] | None:
    user = getattr(g, "auth_user", None)
    return user if isinstance(user, dict) else None


def _salary_reconcile_positive_user_id(value: object) -> int | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        user_id = value
    elif isinstance(value, str) and re.fullmatch(r"[1-9][0-9]*", value.strip()):
        user_id = int(value.strip())
    else:
        return None
    return user_id if user_id > 0 else None


def _salary_reconcile_current_user_id() -> int | None:
    user = _salary_reconcile_current_user()
    return _salary_reconcile_positive_user_id(user.get("id")) if user else None


def _salary_reconcile_current_user_is_admin() -> bool:
    user = _salary_reconcile_current_user()
    return (
        bool(user)
        and str(user.get("role") or "").strip().lower() == "admin"
        and str(user.get("account_type") or "").strip().lower() == "internal"
    )


def _salary_reconcile_current_user_is_guest() -> bool:
    user = _salary_reconcile_current_user()
    return bool(user) and str(user.get("account_type") or "").strip().lower() == "guest"


def _salary_reconcile_current_user_is_internal() -> bool:
    user = _salary_reconcile_current_user()
    return bool(user) and str(user.get("account_type") or "").strip().lower() == "internal"


def _load_salary_reconcile_status(job_dir: Path) -> dict[str, object]:
    status_path = _salary_reconcile_status_path(job_dir)
    if not status_path.exists():
        raise ValueError("这次工资核算缓存已经失效，请重新上传文件。")

    try:
        payload = json.loads(status_path.read_text(encoding="utf-8"))
    except Exception as exc:
        raise ValueError(f"工资核算缓存读取失败：{exc}") from exc

    if not isinstance(payload, dict):
        raise ValueError("工资核算缓存格式异常，请重新上传文件。")
    return payload


def _save_salary_reconcile_status(job_dir: Path, payload: dict[str, object]) -> dict[str, object]:
    status_path = _salary_reconcile_status_path(job_dir)
    current: dict[str, object] = {}
    if status_path.exists():
        try:
            loaded = json.loads(status_path.read_text(encoding="utf-8"))
            if isinstance(loaded, dict):
                current = loaded
        except Exception:
            current = {}

    normalized_payload = dict(payload)
    if "owner_user_id" in current:
        current_owner_user_id = _salary_reconcile_positive_user_id(current.get("owner_user_id"))
        if current_owner_user_id is None:
            raise ValueError("工资核算任务的账号归属信息无效。")
        if "owner_user_id" in normalized_payload:
            requested_owner_user_id = _salary_reconcile_positive_user_id(
                normalized_payload.get("owner_user_id")
            )
            if requested_owner_user_id != current_owner_user_id:
                raise ValueError("工资核算任务不能转移给其他账号。")
        normalized_payload["owner_user_id"] = current_owner_user_id
    elif "owner_user_id" in normalized_payload:
        owner_user_id = _salary_reconcile_positive_user_id(normalized_payload.get("owner_user_id"))
        if owner_user_id is None:
            raise ValueError("工资核算任务的账号归属信息无效。")
        normalized_payload["owner_user_id"] = owner_user_id

    merged = {
        **current,
        **normalized_payload,
        "updated_at": time.time(),
    }
    if "created_at" not in merged:
        merged["created_at"] = time.time()

    temp_path = status_path.with_suffix(".tmp")
    temp_path.write_text(json.dumps(merged, ensure_ascii=False, indent=2), encoding="utf-8")
    temp_path.replace(status_path)
    return merged


def _salary_reconcile_job_for_current_user(
    deps: SalaryReconcileRouteDeps,
    job_id: str,
) -> tuple[Path, dict[str, object]]:
    job_dir = _salary_reconcile_job_path(deps, job_id)
    if job_dir is None:
        raise ValueError("这次工资核算缓存已经过期，请重新上传三份文件。")

    status = _load_salary_reconcile_status(job_dir)
    current_user_id = _salary_reconcile_current_user_id()
    if current_user_id is None:
        raise PermissionError("无法确认当前账号，不能访问这次工资核算任务。")

    if _salary_reconcile_current_user_is_admin():
        return job_dir, status

    if "owner_user_id" in status:
        owner_user_id = _salary_reconcile_positive_user_id(status.get("owner_user_id"))
        if owner_user_id is not None and owner_user_id == current_user_id:
            return job_dir, status
        raise PermissionError("你无权访问这次工资核算任务。")

    # Legacy jobs predate owner_user_id. Guests must never inherit them. An
    # internal user may continue only when the old per-browser session still
    # points at this exact job; administrators retain their existing override.
    if _salary_reconcile_current_user_is_guest():
        raise PermissionError("你无权访问这次工资核算任务。")
    if not _salary_reconcile_current_user_is_internal():
        raise PermissionError("你无权访问这次工资核算任务。")
    session_job_id = str(session.get(deps.session_key) or "").strip().lower()
    if session_job_id and session_job_id == job_dir.name:
        return job_dir, status
    raise PermissionError("你无权访问这次工资核算任务。")


def _salary_reconcile_plain_value(value: object) -> object:
    if value is None:
        return ""
    if isinstance(value, bool):
        return value
    if isinstance(value, int):
        return value
    if isinstance(value, float):
        if value != value:
            return ""
        if value.is_integer():
            return int(value)
        return round(value, 6)
    if hasattr(value, "item"):
        try:
            return _salary_reconcile_plain_value(value.item())
        except Exception:
            return str(value)
    return str(value)


def _salary_reconcile_rows(df) -> list[dict[str, object]]:
    records: list[dict[str, object]] = []
    for row in df.to_dict(orient="records"):
        records.append(
            {str(key): _salary_reconcile_plain_value(value) for key, value in row.items()}
        )
    return records


def _salary_reconcile_summary_map(summary_df) -> dict[str, object]:
    summary: dict[str, object] = {}
    for row in summary_df.to_dict(orient="records"):
        summary[str(row.get("项目") or "")] = _salary_reconcile_plain_value(row.get("结果"))
    return summary


def _load_salary_employee_editor_state(job_dir: Path) -> dict[str, object]:
    state_path = _salary_employee_editor_state_path(job_dir)
    if not state_path.exists():
        raise ValueError("当前还没有员工工资网页编辑缓存，请先生成按员工分别工资。")

    try:
        payload = json.loads(state_path.read_text(encoding="utf-8"))
    except Exception as exc:
        raise ValueError(f"员工工资网页编辑缓存读取失败：{exc}") from exc

    if not isinstance(payload, dict):
        raise ValueError("员工工资网页编辑缓存格式异常，请重新生成。")
    return payload


def _save_salary_employee_editor_state(job_dir: Path, payload: dict[str, object]) -> dict[str, object]:
    state_path = _salary_employee_editor_state_path(job_dir)
    temp_path = state_path.with_suffix(".tmp")
    temp_path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    temp_path.replace(state_path)
    return payload


def _salary_editor_department_list(editor_state: dict[str, object]) -> list[dict[str, object]]:
    departments = list(editor_state.get("departments") or [])
    return [
        {
            "key": str(item.get("key") or ""),
            "label": str(item.get("label") or item.get("department_name") or ""),
            "department_name": str(item.get("department_name") or ""),
            "employee_count": len(list(item.get("employees") or [])),
            "period_text": str(item.get("period_text") or ""),
        }
        for item in departments
        if str(item.get("key") or "").strip()
    ]


def _salary_editor_department_view_model(
    deps: SalaryReconcileRouteDeps,
    script_id: str,
    job_id: str,
    *,
    department_key: str | None = None,
) -> dict[str, object] | None:
    try:
        job_dir, _status = _salary_reconcile_job_for_current_user(deps, job_id)
        editor_state = _load_salary_employee_editor_state(job_dir)
    except Exception:
        return None

    departments = _salary_editor_department_list(editor_state)
    current_department = None
    if department_key:
        for item in list(editor_state.get("departments") or []):
            if str(item.get("key") or "") == department_key:
                current_department = item
                break

    return {
        "departments": [
            {
                **item,
                "route": url_for(
                    "salary_reconcile_employee_editor",
                    script_id=script_id,
                    job_id=job_id,
                    department_key=item["key"],
                ),
            }
            for item in departments
        ],
        "current_department": current_department,
        "save_route": (
            url_for(
                "save_salary_reconcile_employee_editor",
                script_id=script_id,
                job_id=job_id,
                department_key=department_key,
            )
            if department_key
            else ""
        ),
        "draft_route": (
            url_for(
                "save_salary_reconcile_employee_editor_draft",
                script_id=script_id,
                job_id=job_id,
                department_key=department_key,
            )
            if department_key
            else ""
        ),
    }


def _preferred_salary_editor_department_key(editor_state: dict[str, object]) -> str:
    departments = _salary_editor_department_list(editor_state)
    available_keys = [item["key"] for item in departments if item.get("key")]
    for preferred in ("needle", "packing"):
        if preferred in available_keys:
            return preferred
    return available_keys[0] if available_keys else ""


def _ensure_salary_employee_editor_ready(deps: SalaryReconcileRouteDeps, job_dir: Path) -> str:
    module = deps.load_salary_reconcile_module()
    generated_files = module.generate_employee_salary_files(
        _salary_reconcile_result_path(job_dir),
        _salary_employee_salary_output_dir(job_dir),
    )
    if not generated_files:
        raise ValueError("当前核算底表没有可生成的员工工资数据。")

    editor_state = module.build_employee_salary_editor_state(
        _salary_employee_salary_output_dir(job_dir)
    )
    editor_state = _augment_salary_employee_editor_state_with_roster(deps, editor_state)
    _save_salary_employee_editor_state(job_dir, editor_state)
    editor_departments = _salary_editor_department_list(editor_state)
    _save_salary_reconcile_status(
        job_dir,
        {
            "employee_salary_ready": True,
            "employee_salary_file_count": len(generated_files),
            "employee_salary_generated_at": time.time(),
            "employee_editor_department_count": len(editor_departments),
        },
    )

    department_key = _preferred_salary_editor_department_key(editor_state)
    if not department_key:
        raise ValueError("当前没有可进入的部门网页编辑入口。")
    return department_key


def _run_salary_reconcile_job(
    deps: SalaryReconcileRouteDeps,
    job_id: str,
    job_dir: Path,
    *,
    process_path: Path,
    performance_path: Path,
    report_path: Path,
    temporary_prices: dict[str, object] | None = None,
) -> dict[str, object]:
    module = deps.load_salary_reconcile_module()
    result = module.run_salary_reconcile(
        process_path,
        performance_path,
        report_path,
        temporary_price_overrides=temporary_prices,
    )

    output_path = _salary_reconcile_result_path(job_dir)
    module.write_combined_output(
        output_path,
        result["process_summary_df"],
        result["process_result_df"],
        result["process_unmatched_df"],
        result["duplicate_df"],
        result["report_summary_df"],
        result["detail_df"],
        result["accounting_df"],
    )

    unmatched_rows = _salary_reconcile_rows(result["unmatched_override_df"])
    summary = _salary_reconcile_summary_map(result["report_summary_df"])
    payload = _save_salary_reconcile_status(
        job_dir,
        {
            "job_id": job_id,
            "status": "needs_input" if unmatched_rows else "completed",
            "process_file_name": process_path.name,
            "performance_file_name": performance_path.name,
            "report_file_name": report_path.name,
            "process_file_path": str(process_path),
            "performance_file_path": str(performance_path),
            "report_file_path": str(report_path),
            "temporary_prices": {
                str(key): _salary_reconcile_plain_value(value)
                for key, value in (temporary_prices or {}).items()
                if str(key).strip()
            },
            "summary": summary,
            "unmatched_rows": unmatched_rows,
            "unmatched_kind_count": len(unmatched_rows),
            "supplemented_row_count": int(summary.get("本次网页补价行数") or 0),
            "report_unmatched_row_count": int(summary.get("未匹配行数") or 0),
            "employee_salary_file_count": 0,
            "employee_salary_ready": False,
        },
    )
    return payload


def build_salary_reconcile_view_model(
    deps: SalaryReconcileRouteDeps,
    script_id: str,
    job_id: str | None,
) -> dict[str, object]:
    payload: dict[str, object] | None = None
    resolved_job_id = (job_id or "").strip().lower()
    if not resolved_job_id:
        resolved_job_id = str(session.get(deps.session_key) or "").strip().lower()

    if resolved_job_id:
        try:
            _job_dir, payload = _salary_reconcile_job_for_current_user(deps, resolved_job_id)
        except Exception:
            payload = None

    if payload is not None:
        editor_view = None
        if payload.get("employee_salary_ready"):
            editor_view = _salary_editor_department_view_model(
                deps,
                script_id,
                str(payload.get("job_id") or resolved_job_id),
            )
        payload = {
            **payload,
            "apply_route": url_for(
                "apply_salary_reconcile_job",
                script_id=script_id,
                job_id=str(payload.get("job_id") or resolved_job_id),
            ),
            "download_route": url_for(
                "download_salary_reconcile_job",
                script_id=script_id,
                job_id=str(payload.get("job_id") or resolved_job_id),
            ),
            "cutting_detail_download_route": url_for(
                "download_salary_reconcile_cutting_detail",
                script_id=script_id,
                job_id=str(payload.get("job_id") or resolved_job_id),
            ),
            "employee_salary_route": url_for(
                "run_salary_reconcile_employee_salary",
                script_id=script_id,
                job_id=str(payload.get("job_id") or resolved_job_id),
            ),
            "employee_salary_download_route": url_for(
                "download_salary_reconcile_employee_salary",
                script_id=script_id,
                job_id=str(payload.get("job_id") or resolved_job_id),
            ),
            "sheet_merge_route": url_for(
                "run_salary_reconcile_sheet_merge",
                script_id=script_id,
                job_id=str(payload.get("job_id") or resolved_job_id),
            ),
            "employee_editor": editor_view,
        }

    return {
        "start_route": url_for("start_salary_reconcile_job", script_id=script_id),
        "job": payload,
    }


def start_salary_reconcile_job(deps: SalaryReconcileRouteDeps, script_id: str):
    script_directory = deps.script_directory()
    script = script_directory["by_id"].get(script_id)
    if script is None or not deps.is_salary_reconcile_script(script):
        return redirect(url_for("index"))

    process_upload = request.files.get("process_file")
    performance_upload = request.files.get("performance_file")
    report_upload = request.files.get("report_file")

    if not process_upload or not str(getattr(process_upload, "filename", "") or "").strip():
        flash("请先上传工序文件。")
        return redirect(url_for("script_tool_page", script_id=script_id))
    if not performance_upload or not str(getattr(performance_upload, "filename", "") or "").strip():
        flash("请先上传绩效工资配置文件。")
        return redirect(url_for("script_tool_page", script_id=script_id))
    if not report_upload or not str(getattr(report_upload, "filename", "") or "").strip():
        flash("请先上传生产报表文件。")
        return redirect(url_for("script_tool_page", script_id=script_id))

    owner_user_id = _salary_reconcile_current_user_id()
    if owner_user_id is None:
        flash("无法确认当前账号，不能创建工资核算任务。")
        return redirect(url_for("script_tool_page", script_id=script_id))

    job_id, job_dir = _create_salary_reconcile_job(deps)
    try:
        _save_salary_reconcile_status(
            job_dir,
            {
                "job_id": job_id,
                "owner_user_id": owner_user_id,
                "status": "running",
            },
        )
        process_path = deps.save_uploaded_workbook(process_upload, job_dir, "工序文件")
        performance_path = deps.save_uploaded_workbook(
            performance_upload,
            job_dir,
            "绩效工资配置文件",
        )
        report_path = deps.save_uploaded_workbook(report_upload, job_dir, "生产报表文件")
        _run_salary_reconcile_job(
            deps,
            job_id,
            job_dir,
            process_path=process_path,
            performance_path=performance_path,
            report_path=report_path,
        )
    except Exception as exc:
        shutil.rmtree(job_dir, ignore_errors=True)
        flash(f"工资核算第一步运行失败：{exc}")
        return redirect(url_for("script_tool_page", script_id=script_id))

    session[deps.session_key] = job_id
    return redirect(url_for("script_tool_page", script_id=script_id, job_id=job_id))


def apply_salary_reconcile_job(deps: SalaryReconcileRouteDeps, script_id: str, job_id: str):
    script_directory = deps.script_directory()
    script = script_directory["by_id"].get(script_id)
    if script is None or not deps.is_salary_reconcile_script(script):
        return redirect(url_for("index"))

    try:
        job_dir, status = _salary_reconcile_job_for_current_user(deps, job_id)
    except Exception as exc:
        flash(str(exc))
        return redirect(url_for("script_tool_page", script_id=script_id))

    temporary_prices = {
        str(key): value
        for key, value in dict(status.get("temporary_prices") or {}).items()
        if str(key).strip()
    }
    override_keys = request.form.getlist("override_key")
    override_prices = request.form.getlist("override_price")
    for override_key, override_price in zip(override_keys, override_prices):
        key = str(override_key or "").strip()
        price_text = str(override_price or "").strip()
        if not key:
            continue
        if price_text:
            temporary_prices[key] = price_text

    try:
        payload = _run_salary_reconcile_job(
            deps,
            job_id,
            job_dir,
            process_path=Path(str(status["process_file_path"])),
            performance_path=Path(str(status["performance_file_path"])),
            report_path=Path(str(status["report_file_path"])),
            temporary_prices=temporary_prices,
        )
    except Exception as exc:
        flash(f"本次补价重算失败：{exc}")
        return redirect(url_for("script_tool_page", script_id=script_id, job_id=job_id))

    session[deps.session_key] = job_id

    if int(payload.get("report_unmatched_row_count") or 0) == 0:
        try:
            department_key = _ensure_salary_employee_editor_ready(deps, job_dir)
        except Exception as exc:
            flash(f"已全部匹配成功，但进入网页编辑失败：{exc}")
            return redirect(url_for("script_tool_page", script_id=script_id, job_id=job_id))

        return redirect(
            url_for(
                "salary_reconcile_employee_editor",
                script_id=script_id,
                job_id=job_id,
                department_key=department_key,
            )
        )

    return redirect(url_for("script_tool_page", script_id=script_id, job_id=job_id))


def download_salary_reconcile_job(deps: SalaryReconcileRouteDeps, script_id: str, job_id: str):
    script_directory = deps.script_directory()
    script = script_directory["by_id"].get(script_id)
    if script is None or not deps.is_salary_reconcile_script(script):
        return redirect(url_for("index"))

    try:
        job_dir, _status = _salary_reconcile_job_for_current_user(deps, job_id)
    except Exception as exc:
        flash(str(exc))
        return redirect(url_for("script_tool_page", script_id=script_id))
    deps.set_audit_context(tool_key=str(script["id"]), tool_name=str(script["name"]), source_kind="script_tool")

    result_path = _salary_reconcile_result_path(job_dir)
    if not result_path.exists():
        flash("当前缓存里还没有可下载的结果，请重新运行一次。")
        return redirect(url_for("script_tool_page", script_id=script_id, job_id=job_id))

    return deps.send_archived_file(
        result_path,
        download_name="工资核算第一步_三方核对结果.xlsx",
        mimetype=EXCEL_MIMETYPE,
    )


def download_salary_reconcile_cutting_detail(
    deps: SalaryReconcileRouteDeps,
    script_id: str,
    job_id: str,
):
    script_directory = deps.script_directory()
    script = script_directory["by_id"].get(script_id)
    if script is None or not deps.is_salary_reconcile_script(script):
        return redirect(url_for("index"))

    try:
        job_dir, _status = _salary_reconcile_job_for_current_user(deps, job_id)
    except Exception as exc:
        flash(str(exc))
        return redirect(url_for("script_tool_page", script_id=script_id))
    deps.set_audit_context(tool_key=str(script["id"]), tool_name=str(script["name"]), source_kind="script_tool")

    result_path = _salary_reconcile_result_path(job_dir)
    if not result_path.exists():
        flash("当前缓存里还没有可下载的结果，请重新运行一次。")
        return redirect(url_for("script_tool_page", script_id=script_id, job_id=job_id))

    try:
        module = deps.load_salary_reconcile_module()
        output_path = module.generate_cutting_salary_detail_file(
            result_path,
            _salary_cutting_detail_output_dir(job_dir),
        )
    except Exception as exc:
        flash(f"裁剪明细底表导出失败：{exc}")
        return redirect(url_for("script_tool_page", script_id=script_id, job_id=job_id))

    return deps.send_archived_file(
        output_path,
        download_name=Path(output_path).name,
        mimetype=EXCEL_MIMETYPE,
    )


def run_salary_reconcile_employee_salary(
    deps: SalaryReconcileRouteDeps,
    script_id: str,
    job_id: str,
):
    script_directory = deps.script_directory()
    script = script_directory["by_id"].get(script_id)
    if script is None or not deps.is_salary_reconcile_script(script):
        return redirect(url_for("index"))

    try:
        job_dir, status = _salary_reconcile_job_for_current_user(deps, job_id)
    except Exception as exc:
        flash(str(exc))
        return redirect(url_for("script_tool_page", script_id=script_id))

    if int(status.get("report_unmatched_row_count") or 0) > 0:
        flash("生产报表还没有全部对应成功，暂时不能进入按员工分别工资这一步。")
        return redirect(url_for("script_tool_page", script_id=script_id, job_id=job_id))

    try:
        department_key = _ensure_salary_employee_editor_ready(
            deps,
            job_dir,
        )
    except Exception as exc:
        flash(f"按员工分别工资失败：{exc}")
        return redirect(url_for("script_tool_page", script_id=script_id, job_id=job_id))

    return redirect(
        url_for(
            "salary_reconcile_employee_editor",
            script_id=script_id,
            job_id=job_id,
            department_key=department_key,
        )
    )


def download_salary_reconcile_employee_salary(
    deps: SalaryReconcileRouteDeps,
    script_id: str,
    job_id: str,
):
    script_directory = deps.script_directory()
    script = script_directory["by_id"].get(script_id)
    if script is None or not deps.is_salary_reconcile_script(script):
        return redirect(url_for("index"))

    try:
        job_dir, _status = _salary_reconcile_job_for_current_user(deps, job_id)
    except Exception as exc:
        flash(str(exc))
        return redirect(url_for("script_tool_page", script_id=script_id))
    deps.set_audit_context(tool_key=str(script["id"]), tool_name=str(script["name"]), source_kind="script_tool")

    generated_files = _salary_employee_salary_files(job_dir)
    if not generated_files:
        flash("当前还没有按员工分别工资的结果，请先开始下一步。")
        return redirect(url_for("script_tool_page", script_id=script_id, job_id=job_id))

    return deps.download_generated_workbooks(
        generated_files,
        [],
        "按员工分别工资结果",
    )


def run_salary_reconcile_sheet_merge(deps: SalaryReconcileRouteDeps, script_id: str, job_id: str):
    script_directory = deps.script_directory()
    script = script_directory["by_id"].get(script_id)
    if script is None or not deps.is_salary_reconcile_script(script):
        return redirect(url_for("index"))

    try:
        job_dir, _status = _salary_reconcile_job_for_current_user(deps, job_id)
    except Exception as exc:
        flash(str(exc))
        return redirect(url_for("script_tool_page", script_id=script_id))

    workbook_upload = request.files.get("workbook_file")
    if not workbook_upload or not str(getattr(workbook_upload, "filename", "") or "").strip():
        flash("请先上传你检查修改后的工资工作簿。")
        return redirect(url_for("script_tool_page", script_id=script_id, job_id=job_id))

    merge_dir = job_dir / "双栏总表"
    merge_dir.mkdir(parents=True, exist_ok=True)

    try:
        workbook_path = deps.save_uploaded_workbook(workbook_upload, merge_dir, "工资工作簿")
        output_path = merge_dir / f"{workbook_path.stem}_双栏总表.xlsx"
        module = deps.load_salary_sheet_merge_module()
        merged_path = module.merge_salary_workbook(workbook_path, output_path)
    except Exception as exc:
        flash(f"双栏总表生成失败：{exc}")
        return redirect(url_for("script_tool_page", script_id=script_id, job_id=job_id))

    return send_file(
        merged_path,
        as_attachment=True,
        download_name=Path(merged_path).name,
        mimetype=EXCEL_MIMETYPE,
    )


def salary_reconcile_employee_editor(
    deps: SalaryReconcileRouteDeps,
    script_id: str,
    job_id: str,
    department_key: str,
):
    script_directory = deps.script_directory()
    script = script_directory["by_id"].get(script_id)
    if script is None or not deps.is_salary_reconcile_script(script):
        return redirect(url_for("index"))

    try:
        job_dir, _status = _salary_reconcile_job_for_current_user(deps, job_id)
    except Exception as exc:
        flash(str(exc))
        return redirect(url_for("script_tool_page", script_id=script_id))

    editor_view = _salary_editor_department_view_model(
        deps,
        script_id,
        job_id,
        department_key=department_key,
    )
    if editor_view is None or editor_view.get("current_department") is None:
        flash("当前部门编辑页还没准备好，请先生成按员工分别工资。")
        return redirect(url_for("script_tool_page", script_id=script_id, job_id=job_id))

    context = deps.base_template_context(script_directory)
    catalog_tool = deps.catalog_entry_by_key(script_directory, deps.script_catalog_key(script["id"])) or {}
    context["tool"] = {
        "id": f"script-tool-{script['id']}",
        "name": script["name"],
        "status": "已上线",
        "summary": str(script["adapter"].get("summary") or script.get("note") or ""),
        "department_id": script["department_id"],
        "department_name": script["department_name"],
        "subsection_id": script.get("subsection_id", ""),
        "subsection_name": script.get("subsection_name", ""),
        "output_tags": deps.script_tool_tags(script),
        "route": f"/script-tools/{script['id']}",
        "run_route": url_for("run_script_tool", script_id=str(script["id"])),
        "source_kind": "script_tool",
        "fields": list(script["adapter"].get("fields", [])),
        "button_label": str(script["adapter"].get("action_label") or "开始运行"),
        **catalog_tool,
    }
    context["tool_usage"] = deps.script_usage_guide(script, None)
    context["salary_employee_editor"] = {
        **editor_view,
        "job_id": job_id,
        "script_id": script_id,
        "back_route": url_for("script_tool_page", script_id=script_id, job_id=job_id),
        "step2_download_route": url_for(
            "download_salary_reconcile_job",
            script_id=script_id,
            job_id=job_id,
        ),
        "download_all_route": url_for(
            "download_salary_reconcile_employee_salary",
            script_id=script_id,
            job_id=job_id,
        ),
    }
    return render_template("salary_employee_editor.html", **context)


def save_salary_reconcile_employee_editor(
    deps: SalaryReconcileRouteDeps,
    script_id: str,
    job_id: str,
    department_key: str,
):
    script_directory = deps.script_directory()
    script = script_directory["by_id"].get(script_id)
    if script is None or not deps.is_salary_reconcile_script(script):
        return redirect(url_for("index"))

    try:
        job_dir, _status = _salary_reconcile_job_for_current_user(deps, job_id)
    except Exception as exc:
        flash(str(exc))
        return redirect(url_for("script_tool_page", script_id=script_id))
    deps.set_audit_context(tool_key=str(script["id"]), tool_name=str(script["name"]), source_kind="script_tool")

    try:
        editor_state = _load_salary_employee_editor_state(job_dir)
    except Exception as exc:
        flash(str(exc))
        return redirect(url_for("script_tool_page", script_id=script_id, job_id=job_id))

    payload_text = (request.form.get("editor_payload") or "").strip()
    if not payload_text:
        flash("没有收到可保存的员工编辑数据。")
        return redirect(
            url_for(
                "salary_reconcile_employee_editor",
                script_id=script_id,
                job_id=job_id,
                department_key=department_key,
            )
        )

    try:
        payload = json.loads(payload_text)
    except Exception as exc:
        flash(f"员工编辑数据解析失败：{exc}")
        return redirect(
            url_for(
                "salary_reconcile_employee_editor",
                script_id=script_id,
                job_id=job_id,
                department_key=department_key,
            )
        )

    employees = list(payload.get("employees") or [])
    try:
        module = deps.load_salary_reconcile_module()
        updated_state, _output_path = module.save_employee_salary_editor_department(
            editor_state,
            department_key=department_key,
            employees=employees,
            output_dir=_salary_employee_salary_output_dir(job_dir),
        )
    except Exception as exc:
        flash(f"保存员工工资编辑内容失败：{exc}")
        return redirect(
            url_for(
                "salary_reconcile_employee_editor",
                script_id=script_id,
                job_id=job_id,
                department_key=department_key,
            )
        )

    _update_salary_employee_roster_from_department(deps, editor_state, department_key, employees)
    _save_salary_employee_editor_state(job_dir, updated_state)

    return deps.send_archived_file(
        _output_path,
        download_name=_output_path.name,
        mimetype=EXCEL_MIMETYPE,
    )


def save_salary_reconcile_employee_editor_draft(
    deps: SalaryReconcileRouteDeps,
    script_id: str,
    job_id: str,
    department_key: str,
):
    script_directory = deps.script_directory()
    script = script_directory["by_id"].get(script_id)
    if script is None or not deps.is_salary_reconcile_script(script):
        return redirect(url_for("index"))

    try:
        job_dir, _status = _salary_reconcile_job_for_current_user(deps, job_id)
    except Exception as exc:
        flash(str(exc))
        return redirect(url_for("script_tool_page", script_id=script_id))

    try:
        editor_state = _load_salary_employee_editor_state(job_dir)
    except Exception as exc:
        flash(str(exc))
        return redirect(url_for("script_tool_page", script_id=script_id, job_id=job_id))

    payload_text = (request.form.get("editor_payload") or "").strip()
    if not payload_text:
        flash("没有收到可临时保存的员工编辑数据。")
        return redirect(
            url_for(
                "salary_reconcile_employee_editor",
                script_id=script_id,
                job_id=job_id,
                department_key=department_key,
            )
        )

    try:
        payload = json.loads(payload_text)
    except Exception as exc:
        flash(f"员工编辑数据解析失败：{exc}")
        return redirect(
            url_for(
                "salary_reconcile_employee_editor",
                script_id=script_id,
                job_id=job_id,
                department_key=department_key,
            )
        )

    employees = list(payload.get("employees") or [])
    departments = list(editor_state.get("departments") or [])
    updated_departments: list[dict[str, object]] = []
    found = False
    for department in departments:
        if str(department.get("key") or "") == department_key:
            updated_departments.append({**department, "employees": employees})
            found = True
        else:
            updated_departments.append(department)

    if not found:
        flash("当前部门不存在，无法临时保存。")
        return redirect(
            url_for(
                "salary_reconcile_employee_editor",
                script_id=script_id,
                job_id=job_id,
                department_key=department_key,
            )
        )

    _update_salary_employee_roster_from_department(deps, editor_state, department_key, employees)
    _save_salary_employee_editor_state(job_dir, {"departments": updated_departments})
    flash("当前网页内容已经临时保存。")
    return redirect(
        url_for(
            "salary_reconcile_employee_editor",
            script_id=script_id,
            job_id=job_id,
            department_key=department_key,
        )
    )
