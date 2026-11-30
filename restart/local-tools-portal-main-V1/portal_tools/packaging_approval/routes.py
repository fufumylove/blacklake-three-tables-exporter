"""Flask route ownership for the packaging approval workflow slice."""
from __future__ import annotations

from pathlib import Path

from flask import Flask, flash, redirect, request, url_for

from .workflow import PackagingApprovalWorkflowRejected, PackagingApprovalWorkflowService


PACKAGING_APPROVAL_HOME_UPLOAD_LIMIT = 20


def register_packaging_approval_workflow_routes(
    app: Flask,
    service: PackagingApprovalWorkflowService,
) -> None:
    app.add_url_rule(
        "/packaging-approval/projects",
        endpoint="create_packaging_approval_project_route",
        view_func=lambda: create_packaging_approval_project_route(service),
        methods=["POST"],
    )
    app.add_url_rule(
        "/packaging-approval/projects/<int:project_id>/versions",
        endpoint="add_packaging_approval_version_route",
        view_func=lambda project_id: add_packaging_approval_version_route(service, project_id),
        methods=["POST"],
    )
    app.add_url_rule(
        "/packaging-approval/projects/<int:project_id>/decisions",
        endpoint="set_packaging_approval_decision_route",
        view_func=lambda project_id: set_packaging_approval_decision_route(service, project_id),
        methods=["POST"],
    )
    app.add_url_rule(
        "/packaging-approval/projects/<int:project_id>/archive",
        endpoint="archive_packaging_approval_project_route",
        view_func=lambda project_id: archive_packaging_approval_project_route(service, project_id),
        methods=["POST"],
    )
    app.add_url_rule(
        "/packaging-approval/projects/<int:project_id>/participants",
        endpoint="set_packaging_approval_participants_route",
        view_func=lambda project_id: set_packaging_approval_participants_route(service, project_id),
        methods=["POST"],
    )
    app.add_url_rule(
        "/packaging-approval/projects/<int:project_id>/decisions/withdraw",
        endpoint="withdraw_packaging_approval_decision_route",
        view_func=lambda project_id: withdraw_packaging_approval_decision_route(service, project_id),
        methods=["POST"],
    )
    app.add_url_rule(
        "/packaging-approval/projects/<int:project_id>/send-to-customer",
        endpoint="send_packaging_approval_to_customer_route",
        view_func=lambda project_id: send_packaging_approval_to_customer_route(service, project_id),
        methods=["POST"],
    )


def _rejected_response(exc: PackagingApprovalWorkflowRejected):
    flash(str(exc))
    return redirect(url_for(exc.endpoint, **exc.route_values))


def _home_upload_filename(upload: object) -> str:
    raw_name = str(getattr(upload, "filename", "") or "").replace("\\", "/")
    return Path(raw_name).name.strip()


def _home_upload_title(upload: object, requested_title: str, *, is_batch: bool) -> str:
    filename = _home_upload_filename(upload)
    file_title = Path(filename).stem.strip() if filename else ""
    if not is_batch and requested_title.strip():
        return requested_title.strip()
    return file_title or "未命名包装设计稿"


def create_packaging_approval_project_route(service: PackagingApprovalWorkflowService):
    uploads = [
        upload
        for upload in request.files.getlist("version_file")
        if _home_upload_filename(upload)
    ]
    if not uploads:
        flash("包装设计稿流程建立失败：请先选择 PDF 或 AI 文件。")
        return redirect(url_for("packaging_approval_home"))
    if len(uploads) > PACKAGING_APPROVAL_HOME_UPLOAD_LIMIT:
        flash(
            f"一次最多上传 {PACKAGING_APPROVAL_HOME_UPLOAD_LIMIT} 个文件；"
            f"本次选择了 {len(uploads)} 个，请分批上传。"
        )
        return redirect(url_for("packaging_approval_home"))

    is_batch = len(uploads) > 1
    requested_title = str(request.form.get("title") or "")
    successes = []
    failures: list[tuple[str, str]] = []
    for upload in uploads:
        form_payload = request.form.to_dict(flat=True)
        form_payload["title"] = _home_upload_title(
            upload,
            requested_title,
            is_batch=is_batch,
        )
        try:
            successes.append(service.create_project_with_version(form_payload, upload))
        except Exception as exc:
            failures.append((_home_upload_filename(upload), str(exc) or "上传失败"))

    if not is_batch:
        if failures:
            flash(f"包装设计稿流程建立失败：{failures[0][1]}")
            return redirect(url_for("packaging_approval_home"))
        result = successes[0]
        if result.project_existed:
            flash(
                f"新版本已上传，已返回工具首页。当前版本等待{result.review_scope_label}内部确认；"
                "进入稿件详情后可运行 AI 预审。"
            )
        else:
            flash(
                f"流程已建立，已返回工具首页。当前版本等待{result.review_scope_label}内部确认；"
                "进入稿件详情后可运行 AI 预审。"
            )
        return redirect(url_for("packaging_approval_home"))

    created_count = sum(not result.project_existed for result in successes)
    updated_count = len(successes) - created_count
    summary = (
        f"批量上传完成：成功 {len(successes)} 个（新建 {created_count}、更新 {updated_count}），"
        f"失败 {len(failures)} 个。已返回工具首页；进入稿件详情后可运行 AI 预审。"
    )
    if failures:
        failure_preview = "；".join(
            f"{filename}：{message}" for filename, message in failures[:3]
        )
        if len(failures) > 3:
            failure_preview += f"；另有 {len(failures) - 3} 个失败文件"
        summary += f" 失败明细：{failure_preview}"
    flash(summary)
    return redirect(url_for("packaging_approval_home"))


def add_packaging_approval_version_route(service: PackagingApprovalWorkflowService, project_id: int):
    try:
        result = service.add_version(project_id, request.form, request.files.get("version_file"))
    except PackagingApprovalWorkflowRejected as exc:
        return _rejected_response(exc)
    except Exception as exc:
        flash(f"新版本上传失败：{exc}")
        return redirect(url_for("packaging_approval_project_detail", project_id=project_id))
    flash("新版本已上传，页面已先打开；AI 正在检查文字内容，完成后会自动显示结果。确认状态已重新开始。")
    return redirect(
        url_for(
            "packaging_approval_project_detail",
            project_id=project_id,
            version_id=result.version["id"],
            ai_review="auto",
        )
    )


def set_packaging_approval_decision_route(service: PackagingApprovalWorkflowService, project_id: int):
    try:
        result = service.set_decision(project_id, request.form)
    except PackagingApprovalWorkflowRejected as exc:
        return _rejected_response(exc)
    except Exception as exc:
        flash(f"确认状态保存失败：{exc}")
        return redirect(url_for("packaging_approval_project_detail", project_id=project_id))
    flash(result.message)
    return redirect(url_for("packaging_approval_project_detail", project_id=project_id))


def archive_packaging_approval_project_route(service: PackagingApprovalWorkflowService, project_id: int):
    try:
        service.archive_project(project_id)
    except PackagingApprovalWorkflowRejected as exc:
        return _rejected_response(exc)
    except Exception as exc:
        flash(f"校样存档失败：{exc}")
        return redirect(url_for("packaging_approval_project_detail", project_id=project_id))
    flash("校样已存档。")
    return redirect(url_for("packaging_approval_home", status="archived"))


def set_packaging_approval_participants_route(
    service: PackagingApprovalWorkflowService,
    project_id: int,
):
    try:
        result = service.update_participants(project_id)
    except PackagingApprovalWorkflowRejected as exc:
        return _rejected_response(exc)
    except Exception as exc:
        flash(f"审核人更新失败：{exc}")
        return redirect(url_for("packaging_approval_project_detail", project_id=project_id))
    flash("审核人已更新。" if result.changed else "审核人没有变化。")
    return redirect(url_for("packaging_approval_project_detail", project_id=project_id))


def withdraw_packaging_approval_decision_route(
    service: PackagingApprovalWorkflowService,
    project_id: int,
):
    try:
        result = service.withdraw_decision(project_id, request.form)
    except PackagingApprovalWorkflowRejected as exc:
        return _rejected_response(exc)
    except Exception as exc:
        flash(f"撤回确认失败：{exc}")
        return redirect(url_for("packaging_approval_project_detail", project_id=project_id))
    role_label = service.role_label(result.role_key)
    if result.removed:
        flash(f"{role_label}已撤回确认，状态已回到待确认。")
    else:
        flash(f"{role_label}当前没有可撤回的确认记录。")
    return redirect(url_for("packaging_approval_project_detail", project_id=project_id))


def send_packaging_approval_to_customer_route(
    service: PackagingApprovalWorkflowService,
    project_id: int,
):
    try:
        service.mark_internal_complete(project_id)
    except PackagingApprovalWorkflowRejected as exc:
        return _rejected_response(exc)
    except Exception as exc:
        flash(f"内部完成状态保存失败：{exc}")
        return redirect(url_for("packaging_approval_project_detail", project_id=project_id))
    flash("已标记为内部完成。")
    return redirect(url_for("packaging_approval_project_detail", project_id=project_id))
