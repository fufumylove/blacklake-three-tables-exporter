# app.py 是工具站的 Flask 主入口，负责站点初始化、工具目录、权限守卫、路由注册和少量历史胶水逻辑。
# 业务处理优先放在 processors、store、模板或独立路由模块；这里的注释用于帮助定位现有集中入口里的职责边界。
from __future__ import annotations

# 标准库：文件、进程、时间、并发和归档等基础能力。
import fcntl
import csv
import hmac
import io
import hashlib
import importlib.util
import json
import math
import mimetypes
import os
import random
import re
import secrets
import shutil
import socket
import stat as stat_module
import subprocess
import tempfile
import threading
import time
import zipfile
from collections.abc import Callable, Iterable
from contextlib import ExitStack, contextmanager
from datetime import datetime, timedelta
from pathlib import Path
from urllib.parse import quote, urlsplit
from zoneinfo import ZoneInfo

# 第三方库：Flask Web 层、Excel 读写和 Werkzeug 安全工具。
from flask import Flask, flash, g, jsonify, redirect, render_template, request, send_file, session, url_for
from openpyxl import Workbook, load_workbook
from werkzeug.middleware.proxy_fix import ProxyFix
from werkzeug.security import check_password_hash
from werkzeug.utils import secure_filename

# 统一把进程时区固定到上海，避免线上线下日志、审批倒计时和日期标签错位。
PORTAL_TIMEZONE_NAME = "Asia/Shanghai"
PORTAL_TIMEZONE = ZoneInfo(PORTAL_TIMEZONE_NAME)
os.environ["TZ"] = PORTAL_TIMEZONE_NAME
if hasattr(time, "tzset"):
    time.tzset()

# 本项目模块：数据层、业务处理器、外部服务客户端、功能蓝图和站点配置。
from portal_tools.tool_feedback import feedback_download_catalog_key, feedback_response, register_tool_feedback
from analytics_store import (
    count_ai_events,
    count_generated_file_events,
    count_upload_events,
    ensure_store as ensure_analytics_store,
    get_generated_file_event,
    get_upload_event,
    list_ai_events,
    list_generated_file_events,
    list_tool_run_events,
    list_upload_events,
    log_ai_event,
    log_generated_file,
    log_tool_run,
    log_upload,
    user_tool_usage_matrix,
    user_tool_usage_summary,
    user_usage_summary,
)
from auth_store import (
    ACCOUNT_TYPE_GUEST,
    ACCOUNT_TYPE_VALUES,
    ROLE_ADMIN,
    ROLE_USER,
    count_users,
    create_user,
    ensure_store,
    get_user_by_id,
    is_guest_account,
    is_user_expired,
    list_users,
    record_login,
    update_user_password,
    validate_password,
    validate_username,
    verify_user_password,
)
from portal_tools.guest_access import (
    GUEST_PORTAL_ENDPOINTS,
    allowed_catalog_keys,
    can_access_catalog_key,
    request_catalog_key,
)
from portal_tools.guest_endpoint_owners import EXTRA_TOOL_ENDPOINTS
from werkzeug.exceptions import RequestEntityTooLarge
from catalog.official_tools import TOOL_CATALOG
from catalog.renderers import ToolRenderer, get_tool_renderer
from department_catalog import DEPARTMENTS, get_department, get_department_subsections, get_subsection
from portal_tools.ai_sales_development.routes import (
    AiSalesDevelopmentDeps,
    create_ai_sales_development_blueprint,
)
from portal_tools.ai_sales_development.store import ensure_store as ensure_ai_sales_development_store
from portal_tools.design_brainstorm.routes import DesignBrainstormDeps, create_design_brainstorm_blueprint
from portal_tools.design_brainstorm.store import ensure_store as ensure_design_brainstorm_store
from portal_tools.mailbox import (
    CredentialCipher as MailboxCredentialCipher,
    CredentialKeyError as MailboxCredentialKeyError,
    MailboxStore,
    ensure_store as ensure_mailbox_store,
    mailbox_db_path,
)
from portal_tools.mailbox.ai_service import MailboxAIService
from portal_tools.mailbox.provider_263 import Mailbox263Config, Mailbox263Gateway, MessageDetail as MailboxMessageDetail
from portal_tools.mailbox.routes import (
    GeneratedMailboxReply,
    MailboxRouteDeps,
    build_workbench_mailbox_summary,
    register_mailbox_routes,
)
from portal_tools.dingtalk.notifier import DingTalkBotConfig, send_markdown_message
from portal_tools.app_bootstrap import ApplicationBootstrap, BootstrapStep
from portal_tools.shared_files import initialize as initialize_shared_files
from portal_tools.shared_files.store import Store as SharedFilesStore
from portal_tools.shared_files.routes import create_blueprint as create_shared_files_blueprint
from portal_tools.packaging_approval.view_model import (
    configure_packaging_approval_view_model_service,
    _packaging_approval_deadline_view,
    _packaging_approval_decision_summary,
    _packaging_approval_dedupe_project_views,
    _packaging_approval_has_pending_review,
    _packaging_approval_pending_people_for_user,
    _packaging_approval_personal_todo_home_view,
    _packaging_approval_personal_todo_projects,
    _packaging_approval_project_identity,
    _packaging_approval_project_view,
    _packaging_approval_reviewer_people,
    _packaging_approval_timestamp,
    _packaging_approval_version_view,
    _packaging_approval_version_views,
    _packaging_approval_view_model,
    _portal_add_work_seconds,
    _portal_is_weekend,
    _portal_next_midnight,
    _portal_next_work_moment,
    _portal_work_seconds_between,
)
from portal_tools.packaging_approval.pdf_metadata import (
    PdfPageMetadata,
    pdf_source_fingerprint,
    read_pdf_page_metadata,
)
from portal_tools.packaging_approval.preview_cache import (
    PREVIEW_CACHE_SCHEMA,
    PREVIEW_DPI_TIERS,
    PREVIEW_MAX_AXIS_PIXELS,
    build_preview_cache_path,
    preview_cache_maintenance_lock,
    resolve_version_source_path,
)
from portal_tools.packaging_approval.notifications import (
    configure_packaging_approval_notification_service,
    _dingtalk_bot_config,
    _dingtalk_bot_log_path,
    _dingtalk_bot_runtime_state,
    _dingtalk_bot_state_path,
    _packaging_approval_decision_process_lock,
    _packaging_approval_dingtalk_display_name,
    _packaging_approval_dingtalk_log,
    _packaging_approval_dingtalk_mobile,
    _packaging_approval_notify_dingtalk,
    _packaging_approval_pending_reviewer_reminder_items,
    _packaging_approval_read_reminder_state,
    _packaging_approval_reminder_item_due,
    _packaging_approval_send_manual_reviewer_reminder,
    _packaging_approval_send_due_reviewer_reminders,
    _packaging_approval_sync_dingtalk_todos,
    _packaging_approval_user_contact,
    _ensure_packaging_approval_reminder_scheduler_started,
)
from portal_tools.packaging_approval.routes import register_packaging_approval_workflow_routes
from portal_tools.packaging_approval.product_context import PackagingProductReader, review_product_context
from portal_tools.packaging_approval.product_routes import register_packaging_product_routes
from packaging_approval_store import get_product_association

from portal_tools.packaging_approval.workflow import (
    PackagingApprovalWorkflowPorts,
    PackagingApprovalWorkflowService,
)
from portal_tools.admin_console.routes import (
    AdminManagementRouteDeps,
    AdminObservationRouteDeps,
    admin_dingtalk_bot_view,
    admin_ops_line_count,
    admin_ops_short_time,
    register_admin_management_routes,
    register_admin_observation_routes,
)
from portal_tools.admin_console.storage import (
    StorageMonitor,
    StoragePaths,
    storage_deployment_parent,
)
from portal_tools.site_analytics.corporate import register_corporate_analytics
from portal_tools.site_analytics.corporate_store import initialize as initialize_corporate_analytics
from portal_tools.site_analytics.service import (
    SiteAnalyticsTrackingDeps,
    register_site_analytics_tracking,
)
from portal_tools.site_analytics.store import (
    build_site_analytics_summary,
    ensure_store as ensure_site_analytics_store,
)
from portal_tools.changxiang_ai_query.routes import (
    ChangxiangAIQueryRouteDeps,
    register_changxiang_ai_query_routes,
)
from portal_tools.changxiang_ai_query.store import (
    ensure_store as ensure_changxiang_ai_conversation_store,
)
from portal_tools.ecosurety_components.routes import (
    EcosuretyComponentsRouteDeps,
    register_ecosurety_components_routes,
)
from portal_tools.finance.routes import FinanceToolRouteDeps, register_finance_tool_routes
from portal_tools.miscellaneous.routes import (
    MiscellaneousRouteDeps,
    register_miscellaneous_routes,
)
from portal_tools.label_splitter.routes import LabelSplitterRouteDeps, register_label_splitter_routes
from portal_tools.bts_mark.routes import BtsMarkRouteDeps, register_bts_mark_routes
from portal_tools.label_splitter.service import (
    LabelSplitterRuntimeDeps,
    LabelSplitterViewModelDeps,
    build_label_splitter_view_model,
)
from portal_tools.assistant_chat.service import ChatService, ChatError
from portal_tools.assistant_chat.routes import ChatDeps, atomic_save as save_chat_state, append_messages as append_chat_messages, run_chat, reset_chat
from portal_tools.assistant_guidance import (
    ASSISTANT_FILE_GUIDE_SUFFIXES,
    FileGuideResult,
    extract_file_guide_text,
    guess_file_guides,
)
from portal_tools.materials_erp.routes import (
    MaterialsErpRouteDeps,
    register_materials_erp_routes,
)
from portal_tools.materials_erp.service import (
    MaterialsErpOperationDeps,
    record_materials_erp_operation,
)
from portal_tools.materials_erp.view_model import (
    MaterialsErpViewModelDeps,
    build_materials_erp_view_model,
    load_materials_erp_tabs as _load_materials_erp_tabs,
    materials_erp_csv_bytes as _materials_erp_csv_bytes,
    materials_erp_current_mode as _materials_erp_current_mode,
    materials_erp_current_order_id as _materials_erp_current_order_id,
    materials_erp_current_view as _materials_erp_current_view,
    materials_erp_default_tabs as _materials_erp_default_tabs,
    materials_erp_redirect as _materials_erp_redirect,
    materials_erp_search_value as _materials_erp_search_value,
    materials_erp_status_value as _materials_erp_status_value,
    materials_erp_tab_href as _materials_erp_tab_href,
    materials_erp_url as _materials_erp_url,
    materials_erp_low_only as _materials_erp_low_only,
    materials_filter_rows as _materials_filter_rows,
    matches_search as _matches_search,
    save_materials_erp_tabs as _save_materials_erp_tabs,
)
from portal_tools.product_library.routes import (
    ProductLibraryRouteDeps,
    register_product_library_routes,
)
from portal_tools.product_import_conversion.routes import (
    ProductImportConversionRouteDeps,
    register_product_import_conversion_routes,
)
from portal_tools.product_library.candidate_routes import (
    CandidatePoolRouteDeps,
    register_candidate_pool_routes,
)
from portal_tools.product_library.candidate_intake_store import (
    candidate_intake_stats,
    ensure_candidate_intake_store,
    get_candidate_intake_item,
    list_candidate_intake_batches,
    safe_candidate_intake_source_path,
)
from portal_tools.product_library.candidate_upload import save_candidate_intake_uploads
from portal_tools.product_library.candidate_service import promote_candidate_to_product
from portal_tools.product_library.inbox import save_product_library_inbox_files
from portal_tools.product_library.importer import (
    ProductLibraryImportDeps,
    import_product_library_from_workbook,
)
from portal_tools.product_library.permissions import ProductLibraryPermissionDeps, product_library_can_edit, product_library_editor_map
from portal_tools.product_library.view_model import (
    PRODUCT_LIBRARY_PUBLIC_FIELD_LABELS,
    PRODUCT_LIBRARY_TEMPLATE_HEADERS,
    PRODUCT_LIBRARY_WORKBOOK_EXTENSIONS,
    ProductLibraryPdfDeps,
    ProductLibraryRuntimeDeps,
    ProductLibraryViewModelDeps,
    build_product_library_view_model,
    product_library_asset_path,
    product_library_assets_by_product,
    product_library_public_field_keys as _product_library_public_field_keys,
    product_library_public_fields_from_form as _product_library_public_fields_from_form,
    product_library_public_pdf_bytes,
    product_library_public_pdf_url,
    product_library_qr_pdf_bytes as _product_library_qr_pdf_bytes,
    product_library_safe_filename as _product_library_safe_filename,
    product_library_safe_path_component as _product_library_safe_path_component,
    product_library_save_upload_as_asset,
    product_library_store_asset_file,
    product_library_xlsx_bytes as _product_library_xlsx_bytes,
)
from portal_tools.product_matcher.ai import (
    OpenAIProductMatcherAI,
    ProductMatcherAIConfig,
    ProductMatcherAIError,
)
from portal_tools.product_matcher.routes import (
    PRODUCT_MATCHER_ENDPOINTS,
    ProductMatcherRouteDeps,
    register_product_matcher_routes,
)
from portal_tools.product_matcher.selection_report_routes import (
    SelectionReportRouteDeps,
    register_selection_report_routes,
)
from portal_tools.product_matcher.service import ProductMatcherService, ProductMatcherWorker
from portal_tools.product_matcher.store import (
    ensure_matcher_store,
    list_category_suggestions as list_product_category_suggestions,
    queue_product_reindex,
    resolve_category_suggestion as resolve_product_category_suggestion,
)
from portal_tools.purchase.routes import PurchaseToolRouteDeps, register_purchase_tool_routes
from portal_tools.salary_reconcile.routes import (
    SalaryReconcileRouteDeps,
    build_salary_reconcile_view_model,
    register_salary_reconcile_routes,
)
from portal_tools.purchase.service import (
    PurchaseInboundRuntimeDeps,
    PurchaseInboundViewModelDeps,
    build_purchase_inbound_view_model,
    build_purchase_supplier_address_view_model,
    build_purchase_supplier_map_view_model,
)
from portal_tools.changxiang_sales_import.routes import (
    ChangxiangSalesImportRouteDeps,
    register_changxiang_sales_import_routes,
)
from portal_tools.changxiang_sales_import.service import (
    ChangxiangSalesImportRuntimeDeps,
    ChangxiangSalesImportViewModelDeps,
    build_changxiang_customer_map_view_model,
    build_changxiang_sales_import_view_model,
    build_changxiang_target_map_view_model,
)
from portal_tools.quality.routes import (
    QualityAiRouteDeps,
    QualityToolRouteDeps,
    register_quality_ai_routes,
    register_quality_tool_routes,
)
from portal_tools.quality.service import (
    InspectionSpotRuntimeDeps,
    InspectionSpotViewModelDeps,
    QualityChecklistSpecJobDeps,
    QualityChecklistSpecViewModelDeps,
    QualityChecklistSpecWorkerDeps,
    QualityJobWorkerRuntime,
    QualityTranslationJobDeps,
    QualityTranslationViewModelDeps,
    QualityTranslationWorkerDeps,
    build_inspection_spot_auditors_view_model,
    build_inspection_spot_report_view_model,
    build_quality_checklist_spec_agent_view_model,
    build_quality_translation_agent_view_model,
    create_quality_checklist_spec_job,
    create_quality_translation_job,
    enqueue_quality_checklist_spec_job,
    enqueue_quality_translation_job,
    load_quality_checklist_spec_job_status,
    load_quality_translation_job_status,
    quality_checklist_spec_job_path,
    quality_checklist_spec_job_status_path,
    quality_job_worker_health,
    quality_translation_job_path,
    quality_translation_job_result_path,
    quality_translation_job_status_path,
    request_quality_job_cancellation,
    save_quality_checklist_spec_learning_template,
    save_quality_checklist_spec_reference_upload,
    start_quality_job_worker_services,
    wake_quality_job_worker,
)
from usage_dashboard import build_dingtalk_usage_markdown, build_usage_dashboard
from portal_preferences_store import (
    ensure_store as ensure_preferences_store,
    list_feature_access_permissions,
    list_tool_catalog_overrides,
    list_user_tool_preferences,
    set_tool_pinned,
)
from packaging_approval_store import (
    add_comment as add_packaging_approval_comment,
    add_comment_attachment as add_packaging_approval_comment_attachment,
    add_event as add_packaging_approval_event,
    add_ai_review as add_packaging_approval_ai_review,
    add_version as add_packaging_approval_version,
    archive_project as archive_packaging_approval_project,
    build_latest_reference_payload as build_packaging_reference_payload,
    create_project as create_packaging_approval_project,
    delete_comment as delete_packaging_approval_comment,
    ensure_store as ensure_packaging_approval_store,
    get_comment as get_packaging_approval_comment,
    get_comment_attachment as get_packaging_approval_comment_attachment,
    get_ai_review as get_packaging_approval_ai_review,
    get_event as get_packaging_approval_event,
    get_project as get_packaging_approval_project,
    get_version as get_packaging_approval_version,
    list_comment_attachments as list_packaging_approval_comment_attachments,
    list_ai_review_ignores as list_packaging_approval_ai_review_ignores,
    list_ai_reviews as list_packaging_approval_ai_reviews,
    list_comments as list_packaging_approval_comments,
    list_decisions as list_packaging_approval_decisions,
    list_event_read_ids as list_packaging_approval_event_read_ids,
    list_events as list_packaging_approval_events,
    list_page_bookmarks as list_packaging_approval_page_bookmarks,
    list_project_participants as list_packaging_approval_participants,
    list_projects as list_packaging_approval_projects,
    list_reviewer_role_member_orders as list_packaging_approval_reviewer_role_member_orders,
    list_reviewer_role_members as list_packaging_approval_reviewer_role_members,
    list_reviewer_role_settings as list_packaging_approval_reviewer_role_settings,
    list_versions as list_packaging_approval_versions,
    mark_events_read as mark_packaging_approval_events_read,
    packaging_email_event_outbox_status,
    restore_project as restore_packaging_approval_project,
    set_comment_resolved as set_packaging_approval_comment_resolved,
    set_comment_starred as set_packaging_approval_comment_starred,
    set_ai_review_issue_ignored as set_packaging_approval_ai_review_issue_ignored,
    set_decision as set_packaging_approval_decision,
    set_page_bookmark as set_packaging_approval_page_bookmark,
    set_reviewer_role_members as set_packaging_approval_reviewer_role_members,
    set_reviewer_role_sort_orders as set_packaging_approval_reviewer_role_sort_orders,
    soft_delete_project as soft_delete_packaging_approval_project,
    save_reference_upload as save_packaging_reference_upload_record,
    update_project_status as update_packaging_approval_status,
)
from processors.packaging_ai_review import (
    PackagingAiReviewError,
    augment_extraction_with_reference_barcode_hints,
    build_packaging_ai_review_messages,
    extract_pdf_text_for_ai_review,
    normalize_ai_review_payload,
    run_packaging_ai_review,
)
from processors.packaging_reference import (
    DISPLAY_LABELS,
    PackagingReferenceError,
    match_packaging_reference_rows,
    parse_packaging_reference_workbook,
)
from product_library_store import (
    add_asset as add_product_library_asset,
    create_import_batch as create_product_library_import_batch,
    delete_asset as delete_product_library_asset,
    ensure_store as ensure_product_library_store,
    get_asset as get_product_library_asset,
    get_product as get_product_library_product,
    get_product_by_public_token as get_product_library_product_by_public_token,
    create_category as create_product_library_category,
    list_categories as list_product_library_categories,
    list_assets as list_product_library_assets,
    list_editor_permissions as list_product_library_editor_permissions,
    list_import_batches as list_product_library_import_batches,
    list_products as list_product_library_products,
    product_stats as product_library_stats,
    merge_category as merge_product_library_category,
    resolve_category as resolve_product_library_category,
    set_product_category as set_product_library_category,
    set_editor_permission as set_product_library_editor_permission,
    soft_delete_product as soft_delete_product_library_product,
    update_all_public_fields as update_all_product_library_public_fields,
    update_import_batch as update_product_library_import_batch,
    update_product as update_product_library_product,
    update_category as update_product_library_category,
    upsert_product as upsert_product_library_product,
)
from portal_settings import (
    AI_SYSTEM_PROMPT,
    COMPANY_NAME,
    DEBUG,
    DINGTALK_BOT_AT_ALL,
    DINGTALK_BOT_ENABLED,
    DINGTALK_BOT_SECRET,
    DINGTALK_BOT_TIMEOUT_SECONDS,
    DINGTALK_BOT_WEBHOOK,
    DINGTALK_TEST_BOT_AT_ALL,
    DINGTALK_TEST_BOT_ENABLED,
    DINGTALK_TEST_BOT_SECRET,
    DINGTALK_TEST_BOT_TIMEOUT_SECONDS,
    DINGTALK_TEST_BOT_WEBHOOK,
    DINGTALK_USAGE_BOT_AT_ALL,
    DINGTALK_USAGE_BOT_ENABLED,
    DINGTALK_USAGE_BOT_SECRET,
    DINGTALK_USAGE_BOT_TIMEOUT_SECONDS,
    DINGTALK_USAGE_BOT_WEBHOOK,
    DINGTALK_TODO_APP_KEY,
    DINGTALK_TODO_APP_SECRET,
    DINGTALK_TODO_BASE_URL,
    DINGTALK_TODO_CREATOR_UNION_ID,
    DINGTALK_TODO_ENABLED,
    DINGTALK_TODO_TIMEOUT_SECONDS,
    HOST,
    HOMEPAGE_BRAND_ALT,
    HOMEPAGE_BRAND_IMAGE,
    MAILBOX_ALLOWED_DOMAINS,
    MAILBOX_CREDENTIAL_KEY,
    MAILBOX_ENABLED,
    MAILBOX_IMAP_HOST,
    MAILBOX_IMAP_PORT,
    MAILBOX_MAX_MESSAGE_BYTES,
    MAILBOX_RECENT_LIMIT,
    MAILBOX_SMTP_HOST,
    MAILBOX_SMTP_PORT,
    MAILBOX_TIMEOUT_SECONDS,
    OPENAI_API_KEY,
    OPENAI_BASE_URL,
    OPENAI_MODEL,
    PRODUCT_MATCHER_ALLOW_INSECURE_LOCALHOST,
    PRODUCT_MATCHER_API_KEY,
    PRODUCT_MATCHER_API_TOKEN,
    PRODUCT_MATCHER_BASE_URL,
    PRODUCT_MATCHER_EMBEDDING_MODEL,
    PRODUCT_MATCHER_MAX_BYTES,
    PRODUCT_MATCHER_MAX_PAGES,
    PRODUCT_MATCHER_VISION_MODEL,
    PRODUCT_MATCHER_WORKER_ENABLED,
    PACKAGING_APPROVAL_SUPERVISOR_MOBILE,
    PACKAGING_EMAIL_HOURLY_DIGESTS_ENABLED,
    PORT,
    PORTAL_TITLE,
    PORTAL_RUNTIME_DIR,
    PUBLIC_ACCESS_URLS,
    PUBLIC_BASE_URL,
    SALES_EMAIL_AGENT_SYSTEM_PROMPT,
    SECRET_KEY,
    MAX_CONTENT_LENGTH_MB,
    TRUST_PROXY,
)
from ecosurety_components_tool import (
    build_view_model as build_ecosurety_components_view_model,
)
from materials_erp_store import (
    create_bom as create_materials_erp_bom,
    create_material as create_materials_erp_material,
    create_outbound_batch as create_materials_erp_outbound_batch,
    create_purchase_receipt as create_materials_erp_purchase_receipt,
    create_sales_order as create_materials_erp_sales_order,
    create_supplier as create_materials_erp_supplier,
    create_unit as create_materials_erp_unit,
    dashboard_metrics as materials_erp_dashboard_metrics,
    ensure_store as ensure_materials_erp_store,
    list_boms as list_materials_erp_boms,
    list_materials as list_materials_erp_materials,
    list_operation_logs as list_materials_erp_operation_logs,
    list_outbound_batches as list_materials_erp_outbound_batches,
    list_purchase_receipts as list_materials_erp_purchase_receipts,
    list_sales_orders as list_materials_erp_sales_orders,
    list_suppliers as list_materials_erp_suppliers,
    list_units as list_materials_erp_units,
    log_operation as log_materials_erp_operation,
    update_material as update_materials_erp_material,
)
from script_adapters import RUNNER_PYTHON
from script_catalog import SHARED_SCRIPT_ROOT, load_script_directory


# 基础路径和上传格式限制：后续所有模板、脚本、runtime 路径都从项目根目录派生。
BASE_DIR = Path(__file__).resolve().parent
ALLOWED_EXTENSIONS = {".pdf"}
# 正式网页工具目录在 catalog/official_tools.py 中维护，app.py 只负责补充部门字段和派生索引。
for tool in TOOL_CATALOG:
    department = get_department(str(tool.get("department") or ""))
    tool["department_id"] = department["id"]
    tool["department_name"] = department["name"]
    subsection = get_subsection(str(tool.get("department") or ""), str(tool.get("subsection") or ""))
    tool["subsection_id"] = subsection["id"]
    tool["subsection_name"] = subsection["name"]

# 从正式工具目录派生快速查找表，供页面渲染、权限判断和脚本接管关系复用。
TOOL_MAP = {tool["id"]: tool for tool in TOOL_CATALOG}
INTEGRATED_RELATIVE_PATHS = {
    relative_path: {
        "id": tool["id"],
        "name": tool["name"],
        "department_id": tool["department_id"],
        "department_name": tool["department_name"],
        "subsection_id": tool["subsection_id"],
        "subsection_name": tool["subsection_name"],
    }
    for tool in TOOL_CATALOG
    for relative_path in tool.get("source_paths", [])
}

# Flask 应用实例和反向代理设置：线上经 Nginx/Gunicorn 进入时需要信任代理头。
app = Flask(__name__)
app.secret_key = SECRET_KEY
register_tool_feedback(app)
app.config["MAX_CONTENT_LENGTH"] = MAX_CONTENT_LENGTH_MB * 1024 * 1024
if TRUST_PROXY:
    app.wsgi_app = ProxyFix(app.wsgi_app, x_for=1, x_proto=1, x_host=1, x_port=1)
from portal_tools.path_mount import install_path_mount

install_path_mount(app, prefix=os.environ.get("PORTAL_PATH_PREFIX", ""), trust_proxy=TRUST_PROXY,
                   canonical_paths=(f"/tools/{tool_id}" for tool_id in TOOL_MAP))
# 发布健康门禁需要确认每个 Gunicorn worker 都已经就绪。对外只暴露不含
# PID/主机信息的随机实例标识；记录创建它的 PID，确保未来即使启用 preload
# 后发生 fork，每个子进程也会在首次探活时重新生成自己的标识。
PORTAL_WORKER_INSTANCE_LOCK = threading.Lock()
PORTAL_WORKER_INSTANCE_PID = 0
PORTAL_WORKER_INSTANCE_ID = ""
# Runtime 路径集中区：本地默认 .runtime，线上通常由 PORTAL_RUNTIME_DIR 指向 /var/lib/local-tools-portal。
RUNTIME_DIR = Path(PORTAL_RUNTIME_DIR).expanduser() if PORTAL_RUNTIME_DIR else BASE_DIR / ".runtime"
AUTH_STATE_DIR = RUNTIME_DIR / "auth"
AUTH_DB_PATH = AUTH_STATE_DIR / "users.db"
ANALYTICS_DB_PATH = AUTH_STATE_DIR / "analytics.db"
SITE_ANALYTICS_DB_PATH = AUTH_STATE_DIR / "site_analytics.db"
PREFERENCES_DB_PATH = AUTH_STATE_DIR / "portal_preferences.db"
CHANGXIANG_AI_CONVERSATION_DB_PATH = AUTH_STATE_DIR / "changxiang_ai_conversations.db"
UPLOAD_ARCHIVE_DIR = AUTH_STATE_DIR / "uploaded_files"
GENERATED_FILE_ARCHIVE_DIR = AUTH_STATE_DIR / "generated_files"
ASSISTANT_STATE_DIR = RUNTIME_DIR / "assistant_sessions"
SALES_EMAIL_AGENT_STATE_DIR = RUNTIME_DIR / "sales_email_agent_sessions"
PURCHASE_INBOUND_STATE_DIR = RUNTIME_DIR / "purchase_inbound"
CHANGXIANG_SALES_IMPORT_STATE_DIR = RUNTIME_DIR / "changxiang_sales_import"
LABEL_SPLIT_STATE_DIR = RUNTIME_DIR / "label_split_jobs"
LABEL_SPLIT_DATA_DIR = RUNTIME_DIR / "label_splitter"
TRANSLATION_JOB_STATE_DIR = RUNTIME_DIR / "translation_jobs"
CHECKLIST_SPEC_JOB_STATE_DIR = RUNTIME_DIR / "checklist_spec_jobs"
CHECKLIST_SPEC_LEARNING_STATE_DIR = RUNTIME_DIR / "checklist_spec_template_learning"
CHECKLIST_SPEC_LEARNING_UPLOAD_DIR = CHECKLIST_SPEC_LEARNING_STATE_DIR / "uploads"
CHECKLIST_SPEC_TEMPLATE_KNOWLEDGE_PATH = CHECKLIST_SPEC_LEARNING_STATE_DIR / "MiniMax_Template_Knowledge.json"
INSPECTION_SPOT_STATE_DIR = RUNTIME_DIR / "inspection_spot_report"
SALARY_RECONCILE_STATE_DIR = RUNTIME_DIR / "salary_reconcile_jobs"
MATERIALS_ERP_STATE_DIR = RUNTIME_DIR / "materials_erp"
MATERIALS_ERP_DB_PATH = MATERIALS_ERP_STATE_DIR / "materials_erp.db"
PRODUCT_LIBRARY_STATE_DIR = RUNTIME_DIR / "product_library"
PRODUCT_LIBRARY_DB_PATH = PRODUCT_LIBRARY_STATE_DIR / "product_library.db"
PRODUCT_LIBRARY_ASSET_DIR = PRODUCT_LIBRARY_STATE_DIR / "assets"
PRODUCT_LIBRARY_INBOX_DIR = PRODUCT_LIBRARY_STATE_DIR / "inbox"
PRODUCT_LIBRARY_CANDIDATE_INTAKE_DIR = PRODUCT_LIBRARY_STATE_DIR / "candidate_intake"
PRODUCT_MATCHER_STATE_DIR = RUNTIME_DIR / "product_matcher"
PRODUCT_MATCHER_DB_PATH = PRODUCT_MATCHER_STATE_DIR / "product_matcher.db"
PRODUCT_MATCHER_SELECTION_REPORT_DIR = PRODUCT_MATCHER_STATE_DIR / "selection_reports"
PRODUCT_IMPORT_CONVERSION_STATE_DIR = RUNTIME_DIR / "product_import_conversion"
DESIGN_BRAINSTORM_STATE_DIR = RUNTIME_DIR / "design_brainstorm"
DESIGN_BRAINSTORM_DB_PATH = DESIGN_BRAINSTORM_STATE_DIR / "design_brainstorm.db"
AI_SALES_DEVELOPMENT_STATE_DIR = RUNTIME_DIR / "ai_sales_development"
AI_SALES_DEVELOPMENT_DB_PATH = AI_SALES_DEVELOPMENT_STATE_DIR / "ai_sales_development.db"
MAILBOX_STATE_DIR = RUNTIME_DIR / "mailbox"
MAILBOX_DB_PATH = mailbox_db_path(RUNTIME_DIR)
PACKAGING_APPROVAL_STATE_DIR = RUNTIME_DIR / "packaging_approval"
PACKAGING_APPROVAL_DB_PATH = PACKAGING_APPROVAL_STATE_DIR / "packaging_approval.db"
PACKAGING_APPROVAL_FILE_DIR = PACKAGING_APPROVAL_STATE_DIR / "files"
PACKAGING_APPROVAL_ATTACHMENT_DIR = PACKAGING_APPROVAL_STATE_DIR / "attachments"
PACKAGING_APPROVAL_PREVIEW_DIR = PACKAGING_APPROVAL_STATE_DIR / "previews"
PACKAGING_APPROVAL_DINGTALK_LOG_PATH = PACKAGING_APPROVAL_STATE_DIR / "dingtalk_notifications.jsonl"
PACKAGING_APPROVAL_DINGTALK_TEST_LOG_PATH = PACKAGING_APPROVAL_STATE_DIR / "dingtalk_test_notifications.jsonl"
PACKAGING_APPROVAL_DINGTALK_TODO_LOG_PATH = PACKAGING_APPROVAL_STATE_DIR / "dingtalk_todos.jsonl"
PACKAGING_APPROVAL_DINGTALK_STATE_PATH = PACKAGING_APPROVAL_STATE_DIR / "dingtalk_bot_status.json"
PACKAGING_APPROVAL_DINGTALK_TEST_STATE_PATH = PACKAGING_APPROVAL_STATE_DIR / "dingtalk_test_bot_status.json"
PACKAGING_APPROVAL_DINGTALK_REMINDER_STATE_PATH = PACKAGING_APPROVAL_STATE_DIR / "dingtalk_reviewer_reminders.json"
DINGTALK_USAGE_DASHBOARD_STATE_DIR = RUNTIME_DIR / "dingtalk_usage_dashboard"
DINGTALK_USAGE_DASHBOARD_LOG_PATH = DINGTALK_USAGE_DASHBOARD_STATE_DIR / "notifications.jsonl"
PACKAGING_REFERENCE_DIR = PACKAGING_APPROVAL_STATE_DIR / "reference_tables"
PACKAGING_REFERENCE_UPLOAD_DIR = PACKAGING_REFERENCE_DIR / "uploads"
PACKAGING_REFERENCE_LATEST_PATH = PACKAGING_REFERENCE_DIR / "latest_reference.json"
CHANGXIANG_STATE_DIR = RUNTIME_DIR / "changxiang_mirror"
CHANGXIANG_AI_QUERY_CSRF_SESSION_KEY = "changxiang_ai_query_csrf"
CHANGXIANG_IMAGE_CACHE_DIR = CHANGXIANG_STATE_DIR / "images"
AGENT_BOOTSTRAP_PATH = RUNTIME_DIR / "agent_bootstrap.json"

# 畅想菜单兜底结构：接口结构不可用时，页面仍能给出核心模块入口和字段研究方向。
# 历史脚本、种子模板和正式工具 runtime 副本路径，连接 tool_library 与网页工具入口。
PURCHASE_INBOUND_SEED_DIR = BASE_DIR / "tool_library" / "data" / "purchase_inbound"
CHANGXIANG_SALES_IMPORT_SEED_DIR = BASE_DIR / "tool_library" / "data" / "changxiang_sales_import"
SALARY_RECONCILE_RELATIVE_PATH = "小工单/pythonProject/合并工序和绩效/合并工序和绩效.py"
SALARY_RECONCILE_SCRIPT_PATH = SHARED_SCRIPT_ROOT / Path(SALARY_RECONCILE_RELATIVE_PATH)
INSPECTION_UPDATE_RELATIVE_PATH = "质检/验货更新核对.py"
INSPECTION_UPDATE_SCRIPT_PATH = SHARED_SCRIPT_ROOT / Path(INSPECTION_UPDATE_RELATIVE_PATH)
CHECKLIST_SPEC_TEMPLATE_ROOT = BASE_DIR / "SPEC&Checklist"
SALARY_SHEET_MERGE_RELATIVE_PATH = "小工单/pythonProject/算工资/4.py"
SALARY_SHEET_MERGE_SCRIPT_PATH = SHARED_SCRIPT_ROOT / Path(SALARY_SHEET_MERGE_RELATIVE_PATH)
SALARY_RECONCILE_SESSION_KEY = "salary_reconcile_last_job_id"
HIDDEN_SCRIPT_TOOL_RELATIVE_PATHS = {
    "小工单/pythonProject/算工资/1.员工报表简化格式.py",
    "小工单/pythonProject/算工资/2.员工报表分组核算工资.py",
    "小工单/pythonProject/算工资/4.py",
}
STANDALONE_SYSTEM_TOOL_IDS: set[str] = set()
SYSTEM_ENTRY_TOOL_IDS = {"materials_erp"}
FEATURE_ACCESS_CONTROLS: dict[str, dict[str, str]] = {
    "materials_erp": {
        "label": "物料 ERP",
        "description": "所有已登录用户均可使用 ERP 查看、制单和打印；审核、反审核由 ERP 岗位权限控制，此入口开关不再限制 ERP 使用。",
    },
    "changxiang_mirror": {
        "label": "畅想历史资料读取",
        "description": "保留既有资料读取权限，供数据问答和包装审稿使用；镜像系统与同步已停用。",
    },
}
FEATURE_CATALOG_VISIBLE_WITHOUT_ACCESS: set[str] = set()
PURCHASE_SUPPLIER_MAP_PATH = PURCHASE_INBOUND_STATE_DIR / "供应商简称维护表.xlsx"
PURCHASE_SUPPLIER_MAP_SEED_PATH = PURCHASE_INBOUND_SEED_DIR / "供应商简称维护表.xlsx"
PURCHASE_SUPPLIER_ADDRESS_BOOK_PATH = PURCHASE_INBOUND_STATE_DIR / "供应商地址维护表.xlsx"
PURCHASE_INBOUND_TEMPLATE_PATH = PURCHASE_INBOUND_STATE_DIR / "进仓数据模板.xlsx"
PURCHASE_INBOUND_TEMPLATE_SEED_PATH = PURCHASE_INBOUND_SEED_DIR / "进仓数据模板.xlsx"
PURCHASE_DETAIL_TEMPLATE_PATH = PURCHASE_INBOUND_STATE_DIR / "装车明细模板.xlsx"
PURCHASE_DETAIL_TEMPLATE_SEED_PATH = PURCHASE_INBOUND_SEED_DIR / "装车明细模板.xlsx"
PURCHASE_DOC_TEMPLATE_PATH = PURCHASE_INBOUND_STATE_DIR / "进仓单模板.docx"
PURCHASE_DOC_TEMPLATE_SEED_PATH = PURCHASE_INBOUND_SEED_DIR / "进仓单模板.docx"
INSPECTION_SPOT_AUDITOR_REGISTRY_PATH = INSPECTION_SPOT_STATE_DIR / "验货员编号维护表.xlsx"
INSPECTION_SPOT_FACTORY_AUDITOR_PATH = INSPECTION_SPOT_STATE_DIR / "工厂验货员绑定.json"
INSPECTION_SPOT_TEMPLATE_PATH = INSPECTION_SPOT_STATE_DIR / "抽查报告模板.xlsx"
INSPECTION_SPOT_TEMPLATE_SEED_PATH = BASE_DIR / "tool_library" / "data" / "inspection_spot_report" / "抽查报告模板.xlsx"
INSPECTION_SPOT_RESULT_DIR = INSPECTION_SPOT_STATE_DIR / "results"
LABEL_SPLIT_PRODUCT_MAP_PATH = LABEL_SPLIT_DATA_DIR / "产品资料.xlsx"
_LABEL_SPLITTER_RUNTIME = LabelSplitterRuntimeDeps(
    data_dir=LABEL_SPLIT_DATA_DIR,
    product_map_path=LABEL_SPLIT_PRODUCT_MAP_PATH,
    state_dir=LABEL_SPLIT_STATE_DIR,
)
MARK_TOOLS_STATE_DIR = RUNTIME_DIR / "mark_tools"
MARK_TOOLS_SEED_DIR = BASE_DIR / "tool_library" / "data" / "mark_tools"
MARK_TOOLS_KMART_TEMPLATE_PATH = MARK_TOOLS_STATE_DIR / "KMART模板.xlsx"
MARK_TOOLS_KMART_TEMPLATE_SEED_PATH = MARK_TOOLS_SEED_DIR / "KMART模板.xlsx"
MARK_TOOLS_TARGET_TEMPLATE_PATH = MARK_TOOLS_STATE_DIR / "TARGET模板.xlsx"
MARK_TOOLS_TARGET_TEMPLATE_SEED_PATH = MARK_TOOLS_SEED_DIR / "TARGET模板.xlsx"
MARK_TOOLS_AU_TEMPLATE_PATH = MARK_TOOLS_STATE_DIR / "AU唛头范本.xlsx"
MARK_TOOLS_AU_TEMPLATE_SEED_PATH = MARK_TOOLS_SEED_DIR / "AU唛头范本.xlsx"
MARK_TOOLS_NZ_TEMPLATE_PATH = MARK_TOOLS_STATE_DIR / "NZ唛头范本.xlsx"
MARK_TOOLS_NZ_TEMPLATE_SEED_PATH = MARK_TOOLS_SEED_DIR / "NZ唛头范本.xlsx"
MARK_TOOLS_CHRISTMAS_AU_TEMPLATE_PATH = MARK_TOOLS_STATE_DIR / "圣诞AU唛头范本.xlsx"
MARK_TOOLS_CHRISTMAS_AU_TEMPLATE_SEED_PATH = MARK_TOOLS_SEED_DIR / "圣诞AU唛头范本.xlsx"
MARK_TOOLS_CHRISTMAS_NZ_TEMPLATE_PATH = MARK_TOOLS_STATE_DIR / "圣诞NZ唛头范本.xlsx"
MARK_TOOLS_CHRISTMAS_NZ_TEMPLATE_SEED_PATH = MARK_TOOLS_SEED_DIR / "圣诞NZ唛头范本.xlsx"
MARK_TOOLS_CHRISTMAS_TARGET_TEMPLATE_PATH = MARK_TOOLS_STATE_DIR / "圣诞Target唛头范本.xlsx"
MARK_TOOLS_CHRISTMAS_TARGET_TEMPLATE_SEED_PATH = MARK_TOOLS_SEED_DIR / "圣诞Target唛头范本.xlsx"
MARK_TOOLS_CHRISTMAS_MARKINGS_PATH = MARK_TOOLS_STATE_DIR / "圣诞唛头红色行对照.xlsx"
MARK_TOOLS_CHRISTMAS_MARKINGS_SEED_PATH = MARK_TOOLS_SEED_DIR / "圣诞唛头红色行对照.xlsx"
MARK_TOOLS_XMAS_AU_TEMPLATE_PATH = MARK_TOOLS_STATE_DIR / "圣诞唛头AU范本.xlsx"
MARK_TOOLS_XMAS_AU_TEMPLATE_SEED_PATH = MARK_TOOLS_SEED_DIR / "圣诞唛头AU范本.xlsx"
MARK_TOOLS_XMAS_NZ_TEMPLATE_PATH = MARK_TOOLS_STATE_DIR / "圣诞唛头NZ范本.xlsx"
MARK_TOOLS_XMAS_NZ_TEMPLATE_SEED_PATH = MARK_TOOLS_SEED_DIR / "圣诞唛头NZ范本.xlsx"
MARK_TOOLS_XMAS_TG_TEMPLATE_PATH = MARK_TOOLS_STATE_DIR / "圣诞唛头TG范本.xlsx"
MARK_TOOLS_XMAS_TG_TEMPLATE_SEED_PATH = MARK_TOOLS_SEED_DIR / "圣诞唛头TG范本.xlsx"
# 会话键、后台有效期和后台线程锁，用来隔离用户状态与周期任务状态。
ASSISTANT_HISTORY_LIMIT = 12
_SALARY_RECONCILE_MODULE = None
_SALARY_SHEET_MERGE_MODULE = None
_INSPECTION_UPDATE_MODULE = None
AUTH_SESSION_USER_ID_KEY = "auth_user_id"
AUTH_SESSION_LOGIN_AT_KEY = "auth_login_at"
STANDARD_USER_SESSION_MAX_AGE_SECONDS = 7 * 24 * 60 * 60
ADMIN_SESSION_MAX_AGE_SECONDS = 365 * 24 * 60 * 60
app.permanent_session_lifetime = timedelta(seconds=ADMIN_SESSION_MAX_AGE_SECONDS)
ASSISTANT_ANON_SESSION_KEY = "assistant_chat_id"
SALES_EMAIL_AGENT_ANON_SESSION_KEY = "sales_email_agent_chat_id"
# 浏览器匿名白名单：这些端点允许在未登录时访问，其他页面由 before_request 统一拦截。
AUTH_EXEMPT_ENDPOINTS = {
    "static",
    "health",
    "login",
    "logout",
    "setup_admin",
    "public_product_library_pdf",
    "orientgrow_page_view",
    "website_content.public",
    "website_content.public_image",
}
# 机器接口不使用浏览器 session，但必须在各自路由内执行 fail-closed 机器鉴权。
MACHINE_AUTH_ENDPOINTS = set(PRODUCT_MATCHER_ENDPOINTS)


# 管理员后台：确保依赖文件、目录或存储可用，对应 ensure_admin_route_token。
def _ensure_admin_route_token() -> str:
    seed = f"{SECRET_KEY}:{COMPANY_NAME}:{PORT}"
    return hashlib.sha256(seed.encode("utf-8")).hexdigest()[:16]


ADMIN_ROUTE_TOKEN = _ensure_admin_route_token()
ADMIN_CONSOLE_PATH = f"/portal-admin-{ADMIN_ROUTE_TOKEN}"


# 登录鉴权：确保依赖文件、目录或存储可用，对应 ensure_auth_store。
def _ensure_auth_store() -> Path:
    return ensure_store(AUTH_DB_PATH)


# 通用逻辑：确保依赖文件、目录或存储可用，对应 ensure_analytics_db。
def _ensure_analytics_db() -> Path:
    return ensure_analytics_store(ANALYTICS_DB_PATH)


# 网站浏览量：独立 SQLite 只记录匿名聚合所需字段，不写入原始 IP 或完整 User-Agent。
def _ensure_site_analytics_db() -> Path:
    return ensure_site_analytics_store(SITE_ANALYTICS_DB_PATH)


def _site_analytics_summary() -> dict[str, object]:
    return build_site_analytics_summary(
        SITE_ANALYTICS_DB_PATH,
        timezone_name=PORTAL_TIMEZONE_NAME,
    )


register_site_analytics_tracking(
    app,
    SiteAnalyticsTrackingDeps(
        db_path=SITE_ANALYTICS_DB_PATH,
        visitor_secret=SECRET_KEY,
        timezone_name=PORTAL_TIMEZONE_NAME,
    ),
)


# 通用逻辑：确保依赖文件、目录或存储可用，对应 ensure_preferences_db。
def _ensure_preferences_db() -> Path:
    return ensure_preferences_store(PREFERENCES_DB_PATH)


def _ensure_changxiang_ai_conversation_db() -> Path:
    return ensure_changxiang_ai_conversation_store(
        CHANGXIANG_AI_CONVERSATION_DB_PATH
    )


# 柬埔寨物料 ERP：确保依赖文件、目录或存储可用，对应 ensure_materials_erp_db。
def _ensure_materials_erp_db() -> Path:
    return ensure_materials_erp_store(MATERIALS_ERP_DB_PATH)


# 产品资料库：确保依赖文件、目录或存储可用，对应 ensure_product_library_db。
def _ensure_product_library_db() -> Path:
    PRODUCT_LIBRARY_ASSET_DIR.mkdir(parents=True, exist_ok=True)
    PRODUCT_LIBRARY_INBOX_DIR.mkdir(parents=True, exist_ok=True)
    PRODUCT_LIBRARY_CANDIDATE_INTAKE_DIR.mkdir(parents=True, exist_ok=True)
    db_path = ensure_product_library_store(PRODUCT_LIBRARY_DB_PATH)
    ensure_candidate_intake_store(db_path)
    return db_path


def _ensure_product_matcher_store() -> Path:
    PRODUCT_MATCHER_STATE_DIR.mkdir(parents=True, exist_ok=True)
    return ensure_matcher_store(PRODUCT_LIBRARY_DB_PATH, PRODUCT_MATCHER_DB_PATH)


_PRODUCT_MATCHER_AI_ERROR = ""
try:
    _PRODUCT_MATCHER_AI = (
        OpenAIProductMatcherAI(
            ProductMatcherAIConfig(
                api_key=PRODUCT_MATCHER_API_KEY,
                base_url=PRODUCT_MATCHER_BASE_URL,
                vision_model=PRODUCT_MATCHER_VISION_MODEL,
                embedding_model=PRODUCT_MATCHER_EMBEDDING_MODEL,
            )
        )
        if PRODUCT_MATCHER_API_KEY
        and PRODUCT_MATCHER_VISION_MODEL
        and PRODUCT_MATCHER_EMBEDDING_MODEL
        else None
    )
except ProductMatcherAIError as exc:
    _PRODUCT_MATCHER_AI = None
    _PRODUCT_MATCHER_AI_ERROR = str(exc)

_PRODUCT_MATCHER_SERVICE = ProductMatcherService(
    product_db_path=PRODUCT_LIBRARY_DB_PATH,
    matcher_db_path=PRODUCT_MATCHER_DB_PATH,
    product_asset_dir=PRODUCT_LIBRARY_ASSET_DIR,
    matcher_state_dir=PRODUCT_MATCHER_STATE_DIR,
    ai=_PRODUCT_MATCHER_AI,
    configuration_error=_PRODUCT_MATCHER_AI_ERROR,
    max_bytes=PRODUCT_MATCHER_MAX_BYTES,
    max_pages=PRODUCT_MATCHER_MAX_PAGES,
)
_PRODUCT_MATCHER_WORKER = ProductMatcherWorker(
    _PRODUCT_MATCHER_SERVICE,
    enabled=PRODUCT_MATCHER_WORKER_ENABLED,
)


# 设计头脑风暴：确保依赖文件、目录或存储可用，对应 ensure_design_brainstorm_db。
def _ensure_design_brainstorm_db() -> Path:
    DESIGN_BRAINSTORM_STATE_DIR.mkdir(parents=True, exist_ok=True)
    return ensure_design_brainstorm_store(DESIGN_BRAINSTORM_DB_PATH)


# AI 外贸开发：初始化独立业务库；真实搜索与发送能力不在启动阶段启用。
def _ensure_ai_sales_development_db() -> Path:
    AI_SALES_DEVELOPMENT_STATE_DIR.mkdir(parents=True, exist_ok=True)
    return ensure_ai_sales_development_store(AI_SALES_DEVELOPMENT_DB_PATH)


# 个人邮箱：只初始化独立 runtime 数据库；功能开关或密钥错误不会拖垮整站。
def _ensure_mailbox_db() -> Path:
    path = ensure_mailbox_store(MAILBOX_DB_PATH)
    mailbox_key = str(MAILBOX_CREDENTIAL_KEY or "").strip().encode("utf-8")
    forbidden_keys = (
        SECRET_KEY,
        os.environ.get("CHANGXIANG_SYNC_PUSH_HMAC_SECRET", ""),
        os.environ.get("CHANGXIANG_DOCUMENT_HMAC_KEY", ""),
    )
    key_is_independent = bool(mailbox_key) and all(
        not candidate
        or not secrets.compare_digest(
            mailbox_key,
            str(candidate).strip().encode("utf-8"),
        )
        for candidate in forbidden_keys
    )
    if MAILBOX_ENABLED and key_is_independent:
        try:
            store = MailboxStore(path, MailboxCredentialCipher.from_key(MAILBOX_CREDENTIAL_KEY))
            store.recover_incomplete_sends_as_unknown(error_code="send_interrupted")
        except MailboxCredentialKeyError:
            pass
    return path


# 包装审批：确保依赖文件、目录或存储可用，对应 ensure_packaging_approval_db。
def _ensure_packaging_approval_db() -> Path:
    PACKAGING_APPROVAL_FILE_DIR.mkdir(parents=True, exist_ok=True)
    PACKAGING_APPROVAL_ATTACHMENT_DIR.mkdir(parents=True, exist_ok=True)
    PACKAGING_APPROVAL_PREVIEW_DIR.mkdir(parents=True, exist_ok=True)
    return ensure_packaging_approval_store(PACKAGING_APPROVAL_DB_PATH)


def _require_packaging_email_event_outbox_capture() -> None:
    """Fail closed before a direct-write email event could lose its intent.

    Comment, reply, and project-deletion rows use main-DB triggers to create
    their durable hourly-email intents.  If the hourly channel is enabled but
    the operator has not armed that trigger gate, accepting the business write
    would recreate the old cross-database loss window.
    """

    if not PACKAGING_EMAIL_HOURLY_DIGESTS_ENABLED:
        return
    status = packaging_email_event_outbox_status(_ensure_packaging_approval_db())
    if not bool(status.get("delivery_enabled")):
        raise RuntimeError("包装设计稿邮件事件出站箱尚未启用，请稍后重试。")


# 登录鉴权：处理相关业务逻辑，对应 auth_has_users。
def _auth_has_users() -> bool:
    return count_users(AUTH_DB_PATH, initialize=False) > 0


# 登录鉴权：处理相关业务逻辑，对应 auth_setup_required。
def _auth_setup_required() -> bool:
    return not _auth_has_users()


# 登录鉴权：清空会话或缓存状态，对应 clear_auth_session。
def _clear_auth_session() -> None:
    # A browser may be reused by a different person after logout or expiry.
    # Clear tool job ids, drafts and CSRF state together with the identity so
    # no account can inherit another account's session-scoped object handle.
    session.clear()


# 管理员后台：判断当前状态或请求类型，对应 is_admin。
def _is_admin(user: dict[str, object] | None) -> bool:
    return bool(user) and str(user.get("role") or "") == ROLE_ADMIN






# 通用逻辑：处理相关业务逻辑，对应 feature_access_controls。
def _feature_access_controls() -> list[dict[str, str]]:
    return [
        {"key": key, **value}
        for key, value in FEATURE_ACCESS_CONTROLS.items()
    ]


# 通用逻辑：处理相关业务逻辑，对应 feature_access_permission_table。
def _feature_access_permission_table() -> dict[str, dict[int, dict[str, object]]]:
    try:
        return list_feature_access_permissions(
            _ensure_preferences_db(),
            tuple(FEATURE_ACCESS_CONTROLS.keys()),
        )
    except Exception:
        return {}


# 通用逻辑：处理相关业务逻辑，对应 feature_access_map。
def _feature_access_map() -> dict[int, dict[str, bool]]:
    permissions = _feature_access_permission_table()
    result: dict[int, dict[str, bool]] = {}
    for feature_key, user_items in permissions.items():
        for user_id, item in user_items.items():
            result.setdefault(int(user_id), {})[feature_key] = bool(item.get("can_access"))
    return result


# 通用逻辑：判断当前用户是否具备操作权限，对应 can_access_feature。
def _can_access_feature(feature_key: str, user: dict[str, object] | None = None) -> bool:
    key = str(feature_key or "").strip()
    if key not in FEATURE_ACCESS_CONTROLS:
        return True
    user = user if user is not None else getattr(g, "auth_user", None)
    if _is_admin(user):
        return True
    if not user or user.get("id") is None:
        return False
    try:
        user_id = int(user["id"])
    except Exception:
        return False
    if key == "materials_erp":
        return user_id > 0
    permissions = _feature_access_permission_table()
    return bool(permissions.get(key, {}).get(user_id, {}).get("can_access"))


# 通用逻辑：安全处理外部输入或异常摘要，对应 safe_next_url。
def _safe_next_url(value: str) -> str:
    target = (value or "").strip()
    if not target.startswith("/"):
        return ""
    if target.startswith("//"):
        return ""
    return target


# 通用逻辑：处理相关业务逻辑，对应 request_next_target。
def _request_next_target() -> str:
    query = request.query_string.decode("utf-8", errors="ignore").strip()
    if query:
        return f"{request.path}?{query}"
    return request.path


# 登录鉴权：处理相关业务逻辑，对应 auth_redirect_target。
def _auth_redirect_target() -> str:
    candidate = _safe_next_url(request.values.get("next", ""))
    if candidate:
        return candidate
    return url_for("index")


# 工具入口：处理相关业务逻辑，对应 require_logged_in_tool_access。
def _require_logged_in_tool_access(tool_name: str, target_url: str):
    if getattr(g, "auth_user", None):
        return None
    flash(f"{tool_name} 需要登录后使用。")
    return redirect(url_for("login", next=target_url))


# 通用逻辑：处理相关业务逻辑，对应 require_feature_access。
def _require_feature_access(feature_key: str, target_url: str):
    feature = FEATURE_ACCESS_CONTROLS.get(str(feature_key or "").strip(), {})
    feature_label = str(feature.get("label") or feature_key or "该功能")
    redirect_response = _require_logged_in_tool_access(feature_label, target_url)
    if redirect_response is not None:
        return redirect_response
    if _can_access_feature(feature_key):
        return None
    flash(f"你还没有{feature_label}使用权限，请联系管理员授权。")
    return redirect(url_for("index"))


# 通用逻辑：读取并整理运行所需数据，对应 load_request_user。
def _load_request_user() -> dict[str, object] | None:
    user_id = session.get(AUTH_SESSION_USER_ID_KEY)
    if not user_id:
        return None
    try:
        user = get_user_by_id(AUTH_DB_PATH, int(user_id), initialize=False)
    except Exception:
        user = None
    if not user or not user.get("is_active"):
        _clear_auth_session()
        return None
    normalized_role = str(user.get("role") or "").strip().lower()
    if normalized_role not in {ROLE_ADMIN, ROLE_USER}:
        _clear_auth_session()
        return None
    normalized_account_type = str(user.get("account_type") or "").strip().lower()
    if normalized_account_type not in ACCOUNT_TYPE_VALUES:
        _clear_auth_session()
        return None
    if normalized_account_type == ACCOUNT_TYPE_GUEST and normalized_role != ROLE_USER:
        _clear_auth_session()
        return None
    if is_user_expired(user):
        _clear_auth_session()
        return None
    if str(user.get("role") or "") == ROLE_USER:
        try:
            login_age_seconds = time.time() - float(session.get(AUTH_SESSION_LOGIN_AT_KEY) or 0)
        except Exception:
            login_age_seconds = STANDARD_USER_SESSION_MAX_AGE_SECONDS + 1
        if login_age_seconds > STANDARD_USER_SESSION_MAX_AGE_SECONDS:
            _clear_auth_session()
            return None
    return user


_GUEST_ENDPOINT_CATALOG_KEYS: dict[str, str] | None = None


def _guest_endpoint_catalog_keys() -> dict[str, str]:
    """Return the current route registry owned by guest-selectable tools."""

    global _GUEST_ENDPOINT_CATALOG_KEYS
    if _GUEST_ENDPOINT_CATALOG_KEYS is not None:
        return _GUEST_ENDPOINT_CATALOG_KEYS

    endpoint_keys: dict[str, str] = {}
    for tool in TOOL_CATALOG:
        catalog_key = _official_catalog_key(tool.get("id"))
        for field in ("entry_endpoint", "run_endpoint"):
            endpoint = str(tool.get(field) or "").strip()
            if endpoint:
                endpoint_keys[endpoint] = catalog_key

    for tool_id, endpoints in EXTRA_TOOL_ENDPOINTS.items():
        catalog_key = _official_catalog_key(tool_id)
        for endpoint in endpoints:
            existing_key = endpoint_keys.get(endpoint)
            if existing_key and existing_key != catalog_key:
                raise RuntimeError(
                    f"游客端点 {endpoint} 同时归属于 {existing_key} 和 {catalog_key}。"
                )
            endpoint_keys[endpoint] = catalog_key

    _GUEST_ENDPOINT_CATALOG_KEYS = endpoint_keys
    return endpoint_keys


def _guest_request_catalog_key() -> str:
    if request.endpoint == "account_generated_download":
        try:
            event = get_generated_file_event(_ensure_analytics_db(), int((request.view_args or {}).get("file_id", 0)))
            return feedback_download_catalog_key(event, getattr(g, "auth_user", None))
        except Exception:
            return ""
    return request_catalog_key(
        endpoint=request.endpoint,
        view_args=request.view_args,
        endpoint_catalog_keys=_guest_endpoint_catalog_keys(),
    )


def _guest_access_denied_response():
    message = "这个游客账号没有该功能的使用权限。"
    if request.is_json or request.path.startswith("/api/"):
        return jsonify({"ok": False, "error": message}), 403
    if request.method not in {"GET", "HEAD"}:
        return message, 403
    flash(message)
    return redirect(url_for("index"))


# 通用逻辑：处理相关业务逻辑，对应 display_name。
def _display_name(user: dict[str, object] | None) -> str:
    if not user:
        return ""
    return str(user.get("display_name") or user.get("username") or "").strip()


# 通用逻辑：处理相关业务逻辑，对应 current_actor。
def _current_actor() -> dict[str, object] | None:
    user = getattr(g, "auth_user", None)
    if not user:
        return None
    return {
        "id": user.get("id"),
        "username": user.get("username"),
        "display_name": user.get("display_name"),
        "department_id": user.get("department_id", ""),
        "job_title": user.get("job_title", ""),
        "dingtalk_mobile": user.get("dingtalk_mobile", ""),
        "dingtalk_userid": user.get("dingtalk_userid", ""),
        "dingtalk_unionid": user.get("dingtalk_unionid", ""),
        "dingtalk_mention_name": user.get("dingtalk_mention_name", ""),
    }


# 通用逻辑：处理相关业务逻辑，对应 current_user_id。
def _current_user_id() -> int | None:
    user = getattr(g, "auth_user", None)
    if not user or not user.get("id"):
        return None
    try:
        return int(user["id"])
    except Exception:
        return None


# 包装审批：处理相关业务逻辑，对应 packaging_approval_notification_user_key。
def _packaging_approval_notification_user_key() -> str:
    user_id = _current_user_id()
    if user_id is not None:
        return f"user:{user_id}"
    session_key = "packaging_approval_notification_reader"
    token = str(session.get(session_key) or "").strip()
    if not token:
        token = secrets.token_urlsafe(16)
        session[session_key] = token
    return f"session:{token}"


# 通用逻辑：处理相关业务逻辑，对应 session_state_token。
def _session_state_token(session_key: str) -> str:
    token = str(session.get(session_key, "") or "").strip()
    if token:
        return token
    token = secrets.token_hex(16)
    session[session_key] = token
    return token


# 已登录独立入口使用稳定、带用途隔离的 HMAC 令牌，避免两个首次 GET
# 同时基于同一份客户端会话生成不同随机值。退出或重新登录后 login_at
# 会改变，旧页面令牌仍会自然失效。
def _authenticated_session_csrf_token(session_key: str) -> str:
    user_id = str(session.get(AUTH_SESSION_USER_ID_KEY, "") or "").strip()
    login_at = str(session.get(AUTH_SESSION_LOGIN_AT_KEY, "") or "").strip()
    if not user_id or not login_at:
        return _session_state_token(session_key)
    message = f"portal-csrf-v1\0{session_key}\0{user_id}\0{login_at}".encode(
        "utf-8"
    )
    return hmac.new(
        str(SECRET_KEY).encode("utf-8"),
        message,
        hashlib.sha256,
    ).hexdigest()


# 通用逻辑：处理相关业务逻辑，对应 actor_archive_root。
def _actor_archive_root(base_dir: Path) -> Path:
    actor = _current_actor() or {}
    department_id = str(actor.get("department_id") or "unassigned") or "unassigned"
    username = str(actor.get("username") or "anonymous") or "anonymous"
    dated_dir = time.strftime("%Y%m%d")
    archive_root = base_dir / dated_dir / department_id / username
    archive_root.mkdir(parents=True, exist_ok=True)
    return archive_root


# 通用逻辑：处理相关业务逻辑，对应 state_path。
def _state_path(state_dir: Path, session_key: str, *, user_id: int | None = None) -> Path:
    state_dir.mkdir(parents=True, exist_ok=True)
    resolved_user_id = user_id if user_id is not None else _current_user_id()
    if resolved_user_id is not None:
        return state_dir / f"user_{int(resolved_user_id)}.json"
    return state_dir / f"anon_{_session_state_token(session_key)}.json"


# 通用逻辑：读取并整理运行所需数据，对应 load_json_state。
def _load_json_state(path: Path, defaults: dict[str, object]) -> dict[str, object]:
    if not path.exists():
        return dict(defaults)
    try:
        state = json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return dict(defaults)
    if not isinstance(state, dict):
        return dict(defaults)
    merged = dict(defaults)
    merged.update(state)
    return merged


# 通用逻辑：合并多来源状态或数据行，对应 merge_message_state。
def _merge_message_state(
    state_dir: Path,
    session_key: str,
    defaults: dict[str, object],
    *,
    user_id: int,
    carry_previous_response: bool = False,
) -> None:
    source_path = _state_path(state_dir, session_key, user_id=None)
    target_path = _state_path(state_dir, session_key, user_id=int(user_id))
    if source_path == target_path or not source_path.exists():
        return

    source_state = _load_json_state(source_path, defaults)
    target_state = _load_json_state(target_path, defaults)

    merged_messages = list(target_state.get("messages", [])) + list(source_state.get("messages", []))
    target_state["messages"] = merged_messages[-ASSISTANT_HISTORY_LIMIT:]

    if carry_previous_response and not str(target_state.get("previous_response_id") or "").strip():
        target_state["previous_response_id"] = str(source_state.get("previous_response_id") or "")

    target_path.write_text(json.dumps(target_state, ensure_ascii=False, indent=2), encoding="utf-8")
    try:
        source_path.unlink()
    except Exception:
        pass


# 通用逻辑：处理相关业务逻辑，对应 department_name_by_id。
def _department_name_by_id(value: object) -> str:
    return str(get_department(str(value or "")).get("name") or "待分类")


OFFICIAL_CATALOG_PREFIX = "official:"
SCRIPT_CATALOG_PREFIX = "script:"
OFFICIAL_TOOL_ALIASES = {
    "purchase_inbound_dispatch": "purchase_inbound",
    "mark_tools_standard": "mark_tools",
    "mark_tools_cambodia": "cambodia_mark_tools",
    "mark_tools_cambodia_christmas": "cambodia_christmas_mark_tools",
}


# 工具目录：处理相关业务逻辑，对应 official_catalog_key。
def _official_catalog_key(tool_id: object) -> str:
    return f"{OFFICIAL_CATALOG_PREFIX}{str(tool_id or '').strip()}"


# 工具目录：处理相关业务逻辑，对应 script_catalog_key。
def _script_catalog_key(script_id: object) -> str:
    return f"{SCRIPT_CATALOG_PREFIX}{str(script_id or '').strip()}"


# 工具目录：处理相关业务逻辑，对应 catalog_key_for_tool_run。
def _catalog_key_for_tool_run(tool_key: object, source_kind: object = "") -> str:
    key = str(tool_key or "").strip()
    if not key:
        return ""
    if key.startswith(OFFICIAL_CATALOG_PREFIX) or key.startswith(SCRIPT_CATALOG_PREFIX):
        return key

    normalized_kind = str(source_kind or "").strip()
    official_id = OFFICIAL_TOOL_ALIASES.get(key, key)
    if official_id in TOOL_MAP or normalized_kind in {"official", "official_tool"}:
        return _official_catalog_key(official_id)
    if normalized_kind == "script_tool" or key.startswith("script-"):
        return _script_catalog_key(key)
    return key


# 工具目录：处理相关业务逻辑，对应 legacy_tool_key_from_catalog_key。
def _legacy_tool_key_from_catalog_key(catalog_key: object) -> str:
    key = str(catalog_key or "").strip()
    if key.startswith(OFFICIAL_CATALOG_PREFIX):
        return key[len(OFFICIAL_CATALOG_PREFIX):]
    if key.startswith(SCRIPT_CATALOG_PREFIX):
        return key[len(SCRIPT_CATALOG_PREFIX):]
    return key


# 工具目录：处理相关业务逻辑，对应 catalog_preferences_for_user。
def _catalog_preferences_for_user(user: dict[str, object] | None) -> dict[str, dict[str, object]]:
    if not user or not user.get("id"):
        return {}
    try:
        return list_user_tool_preferences(_ensure_preferences_db(), int(user["id"]))
    except Exception:
        return {}


# 工具目录：处理相关业务逻辑，对应 catalog_overrides。
def _catalog_overrides() -> dict[str, dict[str, object]]:
    try:
        return list_tool_catalog_overrides(_ensure_preferences_db())
    except Exception:
        return {}


# 通用逻辑：安全处理外部输入或异常摘要，对应 safe_error_summary。
def _safe_error_summary(value: object, *, limit: int = 180) -> str:
    text = re.sub(r"\s+", " ", str(value or "")).strip()
    if not text:
        return ""
    text = re.sub(r"(?i)(api[_-]?key|token|secret|password|passwd)\s*[:=]\s*[^,;\s]+", r"\1=[敏感信息]", text)
    text = re.sub(r"/(?:Users|var|opt|tmp|etc|private|Volumes)/[^\s,;]+", "[路径]", text)
    text = re.sub(r"[A-Za-z]:\\[^\s,;]+", "[路径]", text)
    if len(text) > limit:
        return f"{text[:limit].rstrip()}..."
    return text


# 工具目录：处理相关业务逻辑，对应 events_with_catalog_keys。
def _events_with_catalog_keys(events: list[dict[str, object]]) -> list[dict[str, object]]:
    normalized = []
    for event in events:
        item = dict(event)
        item["catalog_key"] = _catalog_key_for_tool_run(item.get("tool_key"), item.get("source_kind"))
        item["output_names"] = _decode_json_text(item.get("output_names_json"), [])
        item["metadata"] = _decode_json_text(item.get("metadata_json"), {})
        item["error_summary"] = _safe_error_summary(item.get("error_message"))
        normalized.append(item)
    return normalized


# 工具目录：处理相关业务逻辑，对应 catalog_usage_stats。
def _catalog_usage_stats(events: list[dict[str, object]]) -> dict[str, dict[str, object]]:
    stats: dict[str, dict[str, object]] = {}
    seven_days_ago = time.time() - 7 * 24 * 60 * 60
    for event in events:
        catalog_key = str(event.get("catalog_key") or _catalog_key_for_tool_run(event.get("tool_key"), event.get("source_kind")))
        if not catalog_key:
            continue
        item = stats.setdefault(
            catalog_key,
            {
                "catalog_key": catalog_key,
                "tool_key": event.get("tool_key", ""),
                "tool_name": event.get("tool_name", ""),
                "source_kind": event.get("source_kind", ""),
                "total_runs": 0,
                "success_runs": 0,
                "failed_runs": 0,
                "last_used_at": None,
                "recent_failed_at": None,
                "last_user": "",
                "last_user_id": None,
                "last_7d_runs": 0,
            },
        )
        created_at = float(event.get("created_at") or 0)
        status = str(event.get("status") or "")
        item["total_runs"] = int(item["total_runs"]) + 1
        if status == "success":
            item["success_runs"] = int(item["success_runs"]) + 1
        else:
            item["failed_runs"] = int(item["failed_runs"]) + 1
            if item["recent_failed_at"] is None or created_at > float(item["recent_failed_at"] or 0):
                item["recent_failed_at"] = created_at
        if created_at >= seven_days_ago:
            item["last_7d_runs"] = int(item["last_7d_runs"]) + 1
        if item["last_used_at"] is None or created_at > float(item["last_used_at"] or 0):
            item["last_used_at"] = created_at
            item["last_user"] = str(event.get("display_name") or event.get("username") or "匿名")
            item["last_user_id"] = event.get("user_id")
            item["tool_name"] = event.get("tool_name", "")
            item["source_kind"] = event.get("source_kind", "")
    return stats


# 通用逻辑：处理相关业务逻辑，对应 all_usage_stats。
def _all_usage_stats() -> dict[str, dict[str, object]]:
    try:
        events = _events_with_catalog_keys(list_tool_run_events(_ensure_analytics_db(), limit=5000))
    except Exception:
        events = []
    return _catalog_usage_stats(events)


# 通用逻辑：处理相关业务逻辑，对应 department_usage_stats。
def _department_usage_stats(department_id: str) -> dict[str, dict[str, object]]:
    department_key = str(department_id or "").strip().lower()
    if not department_key:
        return {}
    try:
        events = _events_with_catalog_keys(
            list_tool_run_events(_ensure_analytics_db(), department_id=department_key, limit=5000)
        )
    except Exception:
        events = []
    return _catalog_usage_stats(events)


# 通用逻辑：处理相关业务逻辑，对应 user_recent_usage_lookup。
def _user_recent_usage_lookup(user: dict[str, object] | None) -> dict[str, dict[str, object]]:
    if not user or not user.get("id"):
        return {}
    try:
        events = _events_with_catalog_keys(
            list_tool_run_events(_ensure_analytics_db(), user_id=int(user["id"]), limit=300)
        )
    except Exception:
        return {}

    lookup: dict[str, dict[str, object]] = {}
    for event in events:
        catalog_key = str(event.get("catalog_key") or "")
        if not catalog_key:
            continue
        if catalog_key not in lookup:
            lookup[catalog_key] = {
                "catalog_key": catalog_key,
                "last_used_at": event.get("created_at"),
                "total_runs": 0,
            }
        lookup[catalog_key]["total_runs"] = int(lookup[catalog_key]["total_runs"]) + 1
    return lookup


# 工具入口：处理相关业务逻辑，对应 tool_display_name。
def _tool_display_name(tool_key: str, fallback: str = "") -> str:
    normalized_key = _legacy_tool_key_from_catalog_key(tool_key)
    tool = TOOL_MAP.get(normalized_key)
    if tool:
        return str(tool.get("name") or fallback or normalized_key)
    return fallback or normalized_key


# 通用逻辑：设置状态、权限或用户选择，对应 set_audit_context。
def _set_audit_context(*, tool_key: str, tool_name: str, source_kind: str) -> None:
    g.audit_context = {
        "tool_key": _catalog_key_for_tool_run(tool_key, source_kind),
        "tool_name": str(tool_name or ""),
        "source_kind": str(source_kind or ""),
        "route": request.path,
    }


# 通用逻辑：处理相关业务逻辑，对应 current_audit_context。
def _current_audit_context() -> dict[str, str]:
    context = getattr(g, "audit_context", None) or {}
    return {
        "tool_key": str(context.get("tool_key") or ""),
        "tool_name": str(context.get("tool_name") or ""),
        "source_kind": str(context.get("source_kind") or ""),
        "route": str(context.get("route") or request.path),
    }


# 通用逻辑：归档上传或生成文件，对应 archive_uploaded_copy。
def _archive_uploaded_copy(saved_path: Path, original_name: str) -> str:
    archive_root = _actor_archive_root(UPLOAD_ARCHIVE_DIR)
    safe_name = _safe_upload_name(original_name or saved_path.name)
    token = secrets.token_hex(6)
    archive_name = f"{token}_{safe_name}"
    archive_path = archive_root / archive_name
    shutil.copy2(saved_path, archive_path)
    return archive_path.relative_to(UPLOAD_ARCHIVE_DIR).as_posix()


# 通用逻辑：写入审计或运行日志，对应 log_saved_upload。
def _log_saved_upload(saved_path: Path, *, field_name: str, original_name: str) -> None:
    try:
        context = _current_audit_context()
        archive_relpath = _archive_uploaded_copy(saved_path, original_name)
        log_upload(
            _ensure_analytics_db(),
            actor=_current_actor(),
            route=context["route"],
            tool_key=context["tool_key"],
            tool_name=context["tool_name"],
            source_kind=context["source_kind"],
            field_name=field_name,
            original_name=original_name,
            stored_name=saved_path.name,
            archive_relpath=archive_relpath,
            size_bytes=saved_path.stat().st_size,
        )
    except Exception:
        pass


# 通用逻辑：归档上传或生成文件，对应 archive_generated_bytes。
def _archive_generated_bytes(file_bytes: bytes, download_name: str) -> tuple[Path, str]:
    archive_root = _actor_archive_root(GENERATED_FILE_ARCHIVE_DIR)
    safe_name = _safe_upload_name(download_name)
    token = secrets.token_hex(6)
    archive_path = archive_root / f"{token}_{safe_name}"
    archive_path.write_bytes(file_bytes)
    return archive_path, archive_path.relative_to(GENERATED_FILE_ARCHIVE_DIR).as_posix()


# 通用逻辑：归档上传或生成文件，对应 archive_generated_file。
def _archive_generated_file(file_path: Path, download_name: str) -> tuple[Path, str]:
    archive_root = _actor_archive_root(GENERATED_FILE_ARCHIVE_DIR)
    safe_name = _safe_upload_name(download_name or file_path.name)
    token = secrets.token_hex(6)
    archive_path = archive_root / f"{token}_{safe_name}"
    shutil.copy2(file_path, archive_path)
    return archive_path, archive_path.relative_to(GENERATED_FILE_ARCHIVE_DIR).as_posix()


# 通用逻辑：写入审计或运行日志，对应 log_generated_download。
def _log_generated_download(
    *,
    download_name: str,
    archive_relpath: str,
    size_bytes: int,
    mimetype: str,
    metadata: dict[str, object] | None = None,
) -> int | None:
    try:
        context = _current_audit_context()
        return log_generated_file(
            _ensure_analytics_db(),
            actor=_current_actor(),
            route=context["route"],
            tool_key=context["tool_key"],
            tool_name=context["tool_name"],
            source_kind=context["source_kind"],
            output_name=download_name,
            stored_name=Path(archive_relpath).name,
            archive_relpath=archive_relpath,
            size_bytes=size_bytes,
            mimetype=mimetype,
            metadata=metadata or {},
        )
    except Exception:
        pass


# 通用逻辑：发送文件、消息或通知，对应 send_archived_bytes。
def _send_archived_bytes(
    file_bytes: bytes,
    *,
    download_name: str,
    mimetype: str,
    metadata: dict[str, object] | None = None,
    notices: list[str] | None = None,
    extra_headers: dict[str, str] | None = None,
):
    file_id = None
    if notices:
        metadata = {**(metadata or {}), "inline_feedback": True}
    try:
        _archive_path, archive_relpath = _archive_generated_bytes(file_bytes, download_name)
        file_id = _log_generated_download(
            download_name=download_name,
            archive_relpath=archive_relpath,
            size_bytes=len(file_bytes),
            mimetype=mimetype,
            metadata=metadata,
        )
    except Exception:
        pass

    if notices:
        if not file_id:
            return feedback_response("结果保存失败", ["文件已生成，但无法保存下载结果，请重新生成或联系管理员。", *notices], status=500)
        return feedback_response("已生成，部分项目需处理", notices, status=200,
            download_url=url_for("account_generated_download", file_id=file_id), download_name=download_name)

    response = send_file(
        io.BytesIO(file_bytes),
        as_attachment=True,
        download_name=download_name,
        mimetype=mimetype,
    )
    for header, value in (extra_headers or {}).items():
        response.headers[str(header)] = str(value)
    return response


# 通用逻辑：发送文件、消息或通知，对应 send_archived_file。
def _send_archived_file(
    file_path: Path,
    *,
    download_name: str,
    mimetype: str,
    metadata: dict[str, object] | None = None,
    extra_headers: dict[str, str] | None = None,
):
    try:
        _archive_path, archive_relpath = _archive_generated_file(file_path, download_name)
        _log_generated_download(
            download_name=download_name,
            archive_relpath=archive_relpath,
            size_bytes=file_path.stat().st_size,
            mimetype=mimetype,
            metadata=metadata,
        )
    except Exception:
        pass

    response = send_file(
        file_path,
        as_attachment=True,
        download_name=download_name,
        mimetype=mimetype,
    )
    for header, value in (extra_headers or {}).items():
        response.headers[str(header)] = str(value)
    return response


# 通用逻辑：处理相关业务逻辑，对应 archived_file_path。
def _archived_file_path(base_dir: Path, archive_relpath: str) -> Path | None:
    relpath = str(archive_relpath or "").strip()
    if not relpath:
        return None
    archive_path = (base_dir / relpath).resolve()
    try:
        archive_path.relative_to(base_dir.resolve())
    except Exception:
        return None
    return archive_path


# 通用逻辑：处理相关业务逻辑，对应 count_uploaded_items。
def _count_uploaded_items(field_values: dict[str, object]) -> int:
    total = 0
    for value in field_values.values():
        if isinstance(value, Path):
            total += 1 if value.exists() else 0
        elif isinstance(value, list):
            total += sum(1 for item in value if isinstance(item, Path) and item.exists())
    return total


# 工具入口：处理相关业务逻辑，对应 tool_run_metadata。
def _tool_run_metadata(field_values: dict[str, object]) -> dict[str, object]:
    uploaded_names: list[str] = []
    for value in field_values.values():
        if isinstance(value, Path):
            uploaded_names.append(value.name)
        elif isinstance(value, list):
            uploaded_names.extend(item.name for item in value if isinstance(item, Path))
    return {"uploaded_names": uploaded_names}


# 工具入口：记录审计、运行或通知事件，对应 record_tool_run_event。
def _record_tool_run_event(
    *,
    tool_key: str,
    tool_name: str,
    source_kind: str,
    status: str,
    duration_ms: int,
    upload_count: int,
    output_names: list[str],
    error_message: str = "",
    metadata: dict[str, object] | None = None,
) -> None:
    from portal_tools.run_events import RELEASE_ID, classify_error
    import sys
    error_code, error_category = classify_error(sys.exception()) if status != "success" else ("", "")
    try:
        catalog_key = _catalog_key_for_tool_run(tool_key, source_kind)
        log_tool_run(
            _ensure_analytics_db(),
            actor=_current_actor(),
            route=request.path,
            tool_key=catalog_key,
            tool_name=tool_name,
            source_kind=source_kind,
            status=status,
            duration_ms=duration_ms,
            upload_count=upload_count,
            output_names=output_names,
            error_message=error_message,
            metadata=metadata or {},
            error_code=error_code,
            error_category=error_category,
            release_id=RELEASE_ID,
            is_acceptance=request.headers.get("X-Portal-Acceptance") == "1" and _is_admin(getattr(g, "auth_user", None)),
        )
    except Exception:
        pass


# 通用逻辑：解码表单或 JSON 文本，对应 decode_json_text。
def _decode_json_text(value: object, default):
    text = str(value or "").strip()
    if not text:
        return default
    try:
        return json.loads(text)
    except Exception:
        return default


# 存储状态：格式化页面展示值，对应 format_storage_bytes。
def _format_storage_bytes(value: object) -> str:
    try:
        size = float(value or 0)
    except Exception:
        size = 0.0
    units = ["B", "KB", "MB", "GB", "TB"]
    unit_index = 0
    while size >= 1024 and unit_index < len(units) - 1:
        size /= 1024
        unit_index += 1
    if unit_index == 0:
        return f"{int(size)} {units[unit_index]}"
    return f"{size:.1f} {units[unit_index]}"


# 通用逻辑：安全处理外部输入或异常摘要，对应 safe_directory_size。
def _safe_directory_size(path: Path) -> int:
    root = Path(path)
    if not root.exists():
        return 0
    total = 0
    stack = [root]
    while stack:
        current = stack.pop()
        try:
            with os.scandir(current) as entries:
                for entry in entries:
                    try:
                        if entry.is_dir(follow_symlinks=False):
                            stack.append(Path(entry.path))
                        elif entry.is_file(follow_symlinks=False):
                            total += int(entry.stat(follow_symlinks=False).st_size)
                    except OSError:
                        continue
        except OSError:
            continue
    return total


_STORAGE_MONITOR_LOCK = threading.Lock()
_STORAGE_MONITOR: StorageMonitor | None = None
_STORAGE_MONITOR_PATHS: StoragePaths | None = None


def _storage_named_children(root: Path, prefixes: tuple[str, ...]) -> tuple[Path, ...]:
    matches: list[Path] = []
    try:
        with os.scandir(root) as entries:
            for entry in entries:
                if not entry.name.startswith(prefixes):
                    continue
                try:
                    if entry.is_symlink():
                        continue
                except OSError:
                    continue
                matches.append(Path(entry.path))
    except OSError:
        return ()
    return tuple(sorted(matches, key=lambda path: path.name))


def _storage_monitor_paths() -> StoragePaths:
    var_backup_root = Path("/var/backups")
    application_parent = storage_deployment_parent(BASE_DIR)
    backup_candidates = {
        var_backup_root / "local-tools-portal",
        application_parent / "local-tools-portal-backups",
        *_storage_named_children(var_backup_root, ("local-tools-portal",)),
        *_storage_named_children(
            application_parent,
            ("local-tools-portal-backup-", "local-tools-portal.backup-", "local-tools-portal_backup-"),
        ),
    }
    temporary_candidates = {
        # Only inspect privileged deployment siblings. Auto-discovering shared
        # /tmp prefixes lets another local user create an arbitrarily large
        # tree that a synchronous admin request would then traverse.
        *_storage_named_children(
            application_parent,
            ("local-tools-portal-staging-", "local-tools-portal.release-", "local-tools-portal-release-"),
        ),
    }
    return StoragePaths(
        runtime_dir=RUNTIME_DIR,
        filesystem_path=RUNTIME_DIR,
        product_library_dir=PRODUCT_LIBRARY_STATE_DIR,
        product_assets_dir=PRODUCT_LIBRARY_ASSET_DIR,
        product_inbox_dir=PRODUCT_LIBRARY_INBOX_DIR,
        changxiang_image_cache_dir=CHANGXIANG_IMAGE_CACHE_DIR,
        upload_archive_dir=UPLOAD_ARCHIVE_DIR,
        generated_archive_dir=GENERATED_FILE_ARCHIVE_DIR,
        backup_dirs=tuple(sorted(backup_candidates, key=str)),
        release_temp_dirs=tuple(sorted(temporary_candidates, key=str)),
        code_dirs=(BASE_DIR, BASE_DIR.parent) if BASE_DIR.parent.name.endswith('.releases') else (BASE_DIR,),
        log_dirs=(Path("/var/log/journal"), Path("/var/log/nginx")),
        runtime_categories=(
            (
                'system_archives',
                '历史版本与运维备份',
                (RUNTIME_DIR / 'system-archives', RUNTIME_DIR / 'ops-backups'),
                '从系统盘迁入的已校验历史版本、备份和部署归档。',
            ),
            (
                'runtime_scratch',
                '文件处理与部署临时数据',
                (RUNTIME_DIR / 'tmp', RUNTIME_DIR / 'cache', RUNTIME_DIR / 'deploy-tmp', RUNTIME_DIR / 'nginx'),
                '上传缓冲、文件转换缓存及发布预检临时目录，统一位于数据盘。',
            ),
            (
                "auth_archives",
                "账号、上传与结果归档",
                (AUTH_STATE_DIR,),
                "账号数据库、通用上传原件和生成结果归档。",
            ),
            (
                "packaging_approval",
                "包装审批",
                (PACKAGING_APPROVAL_STATE_DIR,),
                "包装项目、版本文件、预览和审批记录。",
            ),
            (
                "business_mirror",
                "业务镜像数据",
                (CHANGXIANG_STATE_DIR,),
                "业务主数据、详情缓存和图片缓存。",
            ),
            (
                "product_library",
                "产品资料库",
                (PRODUCT_LIBRARY_STATE_DIR,),
                "产品主数据、原始资料和产品附件。",
            ),
            (
                "quality_jobs",
                "质量与翻译任务",
                (
                    TRANSLATION_JOB_STATE_DIR,
                    CHECKLIST_SPEC_JOB_STATE_DIR,
                    CHECKLIST_SPEC_LEARNING_STATE_DIR,
                    INSPECTION_SPOT_STATE_DIR,
                ),
                "质量、翻译、Checklist 与抽查报告任务。",
            ),
            (
                "materials_erp",
                "物料 ERP",
                (MATERIALS_ERP_STATE_DIR,),
                "物料、BOM、收发货与业务记录。",
            ),
            (
                "personal_mailbox",
                "个人邮箱",
                (MAILBOX_STATE_DIR,),
                "按工作台账号隔离的加密邮箱授权、邮件头缓存和人工确认回复草稿。",
            ),
            (
                "other_tool_jobs",
                "其他工具任务",
                (
                    PURCHASE_INBOUND_STATE_DIR,
                    LABEL_SPLIT_STATE_DIR,
                    LABEL_SPLIT_DATA_DIR,
                    MARK_TOOLS_STATE_DIR,
                    SALARY_RECONCILE_STATE_DIR,
                    DESIGN_BRAINSTORM_STATE_DIR,
                    ASSISTANT_STATE_DIR,
                    SALES_EMAIL_AGENT_STATE_DIR,
                ),
                "采购进仓、标签、唛头、工资、Brainstorm 与助手会话。",
            ),
        ),
    )


# 存储状态：使用只读、硬链接去重和短时缓存的管理员存储监控服务。
def _storage_status_context(*, force: bool = False) -> dict[str, object]:
    global _STORAGE_MONITOR, _STORAGE_MONITOR_PATHS
    paths = _storage_monitor_paths()
    with _STORAGE_MONITOR_LOCK:
        if _STORAGE_MONITOR is None or _STORAGE_MONITOR_PATHS != paths:
            _STORAGE_MONITOR = StorageMonitor(paths, cache_seconds=300)
            _STORAGE_MONITOR_PATHS = paths
        monitor = _STORAGE_MONITOR
    return monitor.background_snapshot(force=force)


# 请求钩子：在每个请求进入路由前执行登录、后台和功能权限校验。
@app.before_request
def _apply_auth_guard():
    g.auth_user = _load_request_user()

    endpoint = request.endpoint or ""
    if (
        endpoint in AUTH_EXEMPT_ENDPOINTS
        or endpoint in MACHINE_AUTH_ENDPOINTS
        or request.path.startswith("/static/")
        or request.path == "/favicon.ico"
    ):
        return None

    if _auth_setup_required():
        return redirect(url_for("setup_admin", next=_request_next_target()))

    if g.auth_user is None:
        if request.method == "POST":
            flash("请先登录后再继续。")
        return redirect(url_for("login", next=_request_next_target()))

    if endpoint.startswith("admin_") and not _is_admin(g.auth_user):
        flash("只有管理员可以访问管理员后台。")
        return redirect(url_for("index"))

    if is_guest_account(g.auth_user):
        if endpoint in GUEST_PORTAL_ENDPOINTS:
            return None
        catalog_key = _guest_request_catalog_key()
        if catalog_key == "official:materials_erp":
            return None
        if not catalog_key or not can_access_catalog_key(g.auth_user, catalog_key):
            return _guest_access_denied_response()

    return None


# 模板上下文：把当前用户、后台路径、权限和站点配置注入 Jinja 模板。
@app.context_processor
def _inject_auth_context():
    auth_user = getattr(g, "auth_user", None)
    auth_user_job_title = ""
    if auth_user:
        auth_user_job_title = str(auth_user.get("job_title") or "").strip()
        if not auth_user_job_title:
            if _is_admin(auth_user):
                auth_user_job_title = "管理员"
            elif is_guest_account(auth_user):
                auth_user_job_title = "游客账号"
            else:
                auth_user_job_title = "暂无岗位说明"

    def auth_can_access_tool(tool_id: object) -> bool:
        return can_access_catalog_key(auth_user, _official_catalog_key(tool_id))

    return {
        "auth_user": auth_user,
        "auth_user_name": _display_name(auth_user),
        "auth_user_job_title": auth_user_job_title,
        "auth_is_admin": _is_admin(auth_user),
        "auth_is_guest": is_guest_account(auth_user),
        "auth_allowed_tool_keys": allowed_catalog_keys(auth_user),
        "auth_can_access_tool": auth_can_access_tool,
        "auth_department_name": _department_name_by_id(auth_user.get("department_id", "") if auth_user else ""),
        "company_name": COMPANY_NAME,
        "portal_title": PORTAL_TITLE,
    }


# 图标路由：浏览器请求 favicon 时返回站点图标或空响应。
@app.get("/favicon.ico")
def favicon():
    return send_file(
        BASE_DIR / "static" / "favicon.ico",
        mimetype="image/vnd.microsoft.icon",
        max_age=60 * 60 * 24 * 30,
    )


# 站点通用：处理相关业务逻辑，对应 portal_now。
def _portal_now() -> datetime:
    return datetime.now(PORTAL_TIMEZONE)


# 站点通用：处理相关业务逻辑，对应 portal_datetime。
def _portal_datetime(value: datetime | None = None) -> datetime:
    if value is None:
        return _portal_now()
    if value.tzinfo is None:
        return value.replace(tzinfo=PORTAL_TIMEZONE)
    return value.astimezone(PORTAL_TIMEZONE)


# 站点通用：处理相关业务逻辑，对应 portal_datetime_from_timestamp。
def _portal_datetime_from_timestamp(value: object) -> datetime:
    return datetime.fromtimestamp(float(value), tz=PORTAL_TIMEZONE)


# 站点通用：处理相关业务逻辑，对应 portal_today_label。
def _portal_today_label() -> str:
    return _portal_now().strftime("%Y-%m-%d")


# 模板过滤器：把 datetime_human 对应的值转换为页面可读格式。
@app.template_filter("datetime_human")
def _datetime_human(value: object) -> str:
    if value in {None, ""}:
        return "—"
    try:
        timestamp = float(value)
    except Exception:
        return str(value)
    return _portal_datetime_from_timestamp(timestamp).strftime("%Y-%m-%d %H:%M")


# 模板过滤器：把 datetime_month_day_time 对应的值转换为页面可读格式。
@app.template_filter("datetime_month_day_time")
def _datetime_month_day_time(value: object) -> str:
    if value in {None, ""}:
        return "—"
    try:
        timestamp = float(value)
    except Exception:
        return str(value)
    return _portal_datetime_from_timestamp(timestamp).strftime("%m-%d %H:%M")


# 模板过滤器：把 file_size 对应的值转换为页面可读格式。
@app.template_filter("file_size")
def _file_size(value: object) -> str:
    if value in {None, ""}:
        return "—"
    try:
        size = int(float(value))
    except Exception:
        return str(value)
    if size < 0:
        return str(value)
    if size < 1024:
        return f"{size} B"

    amount = float(size)
    for unit in ("KB", "MB", "GB", "TB"):
        amount /= 1024
        if amount < 1024 or unit == "TB":
            text = f"{amount:.1f}"
            if text.endswith(".0"):
                text = text[:-2]
            return f"{text} {unit}"
    return f"{size} B"


# 模板过滤器：把 department_name 对应的值转换为页面可读格式。
@app.template_filter("department_name")
def _department_name_filter(value: object) -> str:
    return _department_name_by_id(value)


# 模板过滤器：把 blank_if_zero 对应的值转换为页面可读格式。
@app.template_filter("blank_if_zero")
def _blank_if_zero(value: object) -> str:
    text = str(value or "").strip()
    if not text:
        return ""
    try:
        number = float(text)
    except Exception:
        return text
    if abs(number) < 1e-9:
        return ""
    if number.is_integer():
        return str(int(number))
    return text


# 运行目录：确保依赖文件、目录或存储可用，对应 ensure_seeded_runtime_file。
def _ensure_seeded_runtime_file(runtime_path: Path, seed_path: Path) -> Path | None:
    runtime_path.parent.mkdir(parents=True, exist_ok=True)
    if runtime_path.exists():
        return runtime_path
    if seed_path.exists():
        shutil.copy2(seed_path, runtime_path)
        return runtime_path
    return None


_PURCHASE_INBOUND_RUNTIME = PurchaseInboundRuntimeDeps(
    state_dir=PURCHASE_INBOUND_STATE_DIR,
    supplier_map_path=PURCHASE_SUPPLIER_MAP_PATH,
    supplier_map_seed_path=PURCHASE_SUPPLIER_MAP_SEED_PATH,
    supplier_address_book_path=PURCHASE_SUPPLIER_ADDRESS_BOOK_PATH,
    inbound_template_path=PURCHASE_INBOUND_TEMPLATE_PATH,
    inbound_template_seed_path=PURCHASE_INBOUND_TEMPLATE_SEED_PATH,
    detail_template_path=PURCHASE_DETAIL_TEMPLATE_PATH,
    detail_template_seed_path=PURCHASE_DETAIL_TEMPLATE_SEED_PATH,
    doc_template_path=PURCHASE_DOC_TEMPLATE_PATH,
    doc_template_seed_path=PURCHASE_DOC_TEMPLATE_SEED_PATH,
    ensure_seeded_runtime_file=_ensure_seeded_runtime_file,
)



_INSPECTION_SPOT_RUNTIME = InspectionSpotRuntimeDeps(
    state_dir=INSPECTION_SPOT_STATE_DIR,
    auditor_registry_path=INSPECTION_SPOT_AUDITOR_REGISTRY_PATH,
    factory_auditor_path=INSPECTION_SPOT_FACTORY_AUDITOR_PATH,
    template_path=INSPECTION_SPOT_TEMPLATE_PATH,
    template_seed_path=INSPECTION_SPOT_TEMPLATE_SEED_PATH,
    result_dir=INSPECTION_SPOT_RESULT_DIR,
    ensure_seeded_runtime_file=_ensure_seeded_runtime_file,
    archive_generated_bytes=_archive_generated_bytes,
    log_generated_download=_log_generated_download,
    current_user_id=_current_user_id,
    portal_now=_portal_now,
)


# 唛头生成：确保依赖文件、目录或存储可用，对应 ensure_mark_tools_template_paths。
def _ensure_mark_tools_template_paths() -> dict[str, Path | None]:
    return {
        "kmart": _ensure_seeded_runtime_file(
            MARK_TOOLS_KMART_TEMPLATE_PATH,
            MARK_TOOLS_KMART_TEMPLATE_SEED_PATH,
        ),
        "target": _ensure_seeded_runtime_file(
            MARK_TOOLS_TARGET_TEMPLATE_PATH,
            MARK_TOOLS_TARGET_TEMPLATE_SEED_PATH,
        ),
        "au": _ensure_seeded_runtime_file(
            MARK_TOOLS_AU_TEMPLATE_PATH,
            MARK_TOOLS_AU_TEMPLATE_SEED_PATH,
        ),
        "nz": _ensure_seeded_runtime_file(
            MARK_TOOLS_NZ_TEMPLATE_PATH,
            MARK_TOOLS_NZ_TEMPLATE_SEED_PATH,
        ),
        "christmas_au": _ensure_seeded_runtime_file(
            MARK_TOOLS_CHRISTMAS_AU_TEMPLATE_PATH,
            MARK_TOOLS_CHRISTMAS_AU_TEMPLATE_SEED_PATH,
        ),
        "christmas_nz": _ensure_seeded_runtime_file(
            MARK_TOOLS_CHRISTMAS_NZ_TEMPLATE_PATH,
            MARK_TOOLS_CHRISTMAS_NZ_TEMPLATE_SEED_PATH,
        ),
        "christmas_target": _ensure_seeded_runtime_file(
            MARK_TOOLS_CHRISTMAS_TARGET_TEMPLATE_PATH,
            MARK_TOOLS_CHRISTMAS_TARGET_TEMPLATE_SEED_PATH,
        ),
        "christmas_markings": _ensure_seeded_runtime_file(
            MARK_TOOLS_CHRISTMAS_MARKINGS_PATH,
            MARK_TOOLS_CHRISTMAS_MARKINGS_SEED_PATH,
        ),
        "xmas_au": _ensure_seeded_runtime_file(
            MARK_TOOLS_XMAS_AU_TEMPLATE_PATH,
            MARK_TOOLS_XMAS_AU_TEMPLATE_SEED_PATH,
        ),
        "xmas_nz": _ensure_seeded_runtime_file(
            MARK_TOOLS_XMAS_NZ_TEMPLATE_PATH,
            MARK_TOOLS_XMAS_NZ_TEMPLATE_SEED_PATH,
        ),
        "xmas_tg": _ensure_seeded_runtime_file(
            MARK_TOOLS_XMAS_TG_TEMPLATE_PATH,
            MARK_TOOLS_XMAS_TG_TEMPLATE_SEED_PATH,
        ),
    }


# 供应商简称：处理相关业务逻辑，对应 purchase_supplier_map_view_model。
def _purchase_supplier_map_view_model() -> dict[str, object]:
    return build_purchase_supplier_map_view_model(PurchaseInboundViewModelDeps(runtime=_PURCHASE_INBOUND_RUNTIME))


def _purchase_supplier_address_view_model() -> dict[str, object]:
    return build_purchase_supplier_address_view_model(PurchaseInboundViewModelDeps(runtime=_PURCHASE_INBOUND_RUNTIME))


# Ecosurety 组件：处理相关业务逻辑，对应 ecosurety_components_view_model。
def _ecosurety_components_view_model(
    rows: list[dict[str, str]] | None = None,
    *,
    warnings: list[str] | None = None,
    source_name: str = "",
) -> dict[str, object]:
    view_model = build_ecosurety_components_view_model(
        rows,
        warnings=warnings,
        source_name=source_name,
    )
    view_model.update(
        {
            "import_route": url_for("import_ecosurety_components"),
            "template_route": url_for("download_ecosurety_components_template"),
        }
    )
    return view_model


# Ecosurety 组件：处理相关业务逻辑，对应 ecosurety_components_page_context。
def _ecosurety_components_page_context(
    rows: list[dict[str, str]] | None = None,
    *,
    warnings: list[str] | None = None,
    source_name: str = "",
) -> dict[str, object]:
    script_directory = _script_directory()
    tool = TOOL_MAP["ecosurety_components"]
    context = _base_template_context(script_directory)
    catalog_tool = _catalog_entry_by_key(script_directory, _official_catalog_key("ecosurety_components")) or {}
    context["tool"] = {
        **tool,
        **catalog_tool,
        "route": _tool_route(tool),
        "run_route": url_for(str(tool["run_endpoint"])),
        "source_kind": "official",
    }
    context["tool_usage"] = _tool_usage_guide(tool)
    context["ecosurety_components"] = _ecosurety_components_view_model(
        rows,
        warnings=warnings,
        source_name=source_name,
    )
    return context


# 进仓数据：处理相关业务逻辑，对应 purchase_inbound_view_model。
def _purchase_inbound_view_model() -> dict[str, object]:
    return build_purchase_inbound_view_model(PurchaseInboundViewModelDeps(runtime=_PURCHASE_INBOUND_RUNTIME))


_CHANGXIANG_SALES_IMPORT_RUNTIME = ChangxiangSalesImportRuntimeDeps(
    state_dir=CHANGXIANG_SALES_IMPORT_STATE_DIR,
    seed_dir=CHANGXIANG_SALES_IMPORT_SEED_DIR,
)


def _changxiang_sales_import_view_model() -> dict[str, object]:
    return build_changxiang_sales_import_view_model(
        ChangxiangSalesImportViewModelDeps(runtime=_CHANGXIANG_SALES_IMPORT_RUNTIME)
    )


def _changxiang_customer_map_view_model() -> dict[str, object]:
    return build_changxiang_customer_map_view_model(
        ChangxiangSalesImportViewModelDeps(runtime=_CHANGXIANG_SALES_IMPORT_RUNTIME)
    )


def _changxiang_target_map_view_model() -> dict[str, object]:
    return build_changxiang_target_map_view_model(
        ChangxiangSalesImportViewModelDeps(runtime=_CHANGXIANG_SALES_IMPORT_RUNTIME)
    )


# 抽查报告：处理相关业务逻辑，对应 inspection_spot_auditors_view_model。
def _inspection_spot_auditors_view_model() -> dict[str, object]:
    return build_inspection_spot_auditors_view_model(InspectionSpotViewModelDeps(runtime=_INSPECTION_SPOT_RUNTIME))


# 抽查报告：处理相关业务逻辑，对应 inspection_spot_report_view_model。
def _inspection_spot_report_view_model() -> dict[str, object]:
    return build_inspection_spot_report_view_model(InspectionSpotViewModelDeps(runtime=_INSPECTION_SPOT_RUNTIME))


# 标贴拆分：处理相关业务逻辑，对应 label_splitter_view_model。
def _label_splitter_view_model() -> dict[str, object]:
    return build_label_splitter_view_model(LabelSplitterViewModelDeps(runtime=_LABEL_SPLITTER_RUNTIME))


# 包装参考表：读取并整理运行所需数据，对应 load_packaging_reference_payload。
def _load_packaging_reference_payload() -> dict[str, object] | None:
    db_payload = build_packaging_reference_payload(_ensure_packaging_approval_db())
    if db_payload:
        return db_payload
    return _load_legacy_packaging_reference_payload()


# 包装参考表：读取并整理运行所需数据，对应 load_legacy_packaging_reference_payload。
def _load_legacy_packaging_reference_payload() -> dict[str, object] | None:
    if not PACKAGING_REFERENCE_LATEST_PATH.exists():
        return None
    try:
        payload = json.loads(PACKAGING_REFERENCE_LATEST_PATH.read_text(encoding="utf-8"))
    except Exception:
        return None
    return payload if isinstance(payload, dict) else None


# 包装参考表：处理相关业务逻辑，对应 write_packaging_reference_payload。
def _write_packaging_reference_payload(payload: dict[str, object]) -> None:
    PACKAGING_REFERENCE_LATEST_PATH.parent.mkdir(parents=True, exist_ok=True)
    PACKAGING_REFERENCE_LATEST_PATH.write_text(
        json.dumps(payload, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )


# 包装参考表：处理相关业务逻辑，对应 migrate_legacy_packaging_reference_payload_if_needed。
def _migrate_legacy_packaging_reference_payload_if_needed() -> None:
    if build_packaging_reference_payload(_ensure_packaging_approval_db()):
        return
    payload = _load_legacy_packaging_reference_payload()
    if not payload or not payload.get("rows"):
        return
    payload = dict(payload)
    payload["source_filename"] = str(payload.get("source_filename") or PACKAGING_REFERENCE_LATEST_PATH.name)
    uploaded_by_user_id = payload.get("uploaded_by_user_id")
    try:
        uploaded_by_user_id = int(uploaded_by_user_id) if uploaded_by_user_id is not None else None
    except (TypeError, ValueError):
        uploaded_by_user_id = None
    try:
        uploaded_at = float(payload.get("uploaded_at") or 0)
    except (TypeError, ValueError):
        uploaded_at = 0
    if uploaded_at <= 0:
        uploaded_at = float(PACKAGING_REFERENCE_LATEST_PATH.stat().st_mtime or time.time())
    save_packaging_reference_upload_record(
        _ensure_packaging_approval_db(),
        payload=payload,
        stored_relpath=str(payload.get("stored_relpath") or ""),
        uploaded_by_user_id=uploaded_by_user_id,
        uploaded_by_name=str(payload.get("uploaded_by_name") or "历史基准表"),
        uploaded_at=uploaded_at,
    )


# 包装参考表：处理相关业务逻辑，对应 packaging_reference_upload_path。
def _packaging_reference_upload_path(original_name: str) -> Path:
    safe_name = _safe_upload_name(Path(str(original_name or "packaging_reference.xlsx")).name)
    token = secrets.token_hex(5)
    dated_dir = PACKAGING_REFERENCE_UPLOAD_DIR / time.strftime("%Y%m%d")
    return dated_dir / f"{time.strftime('%H%M%S')}_{token}_{safe_name}"


# 包装参考表：保存用户提交或运行结果，对应 save_packaging_reference_upload。
def _save_packaging_reference_upload(upload) -> dict[str, object]:
    filename = str(getattr(upload, "filename", "") or "").strip()
    if not filename:
        raise PackagingReferenceError("请先选择包装信息 Excel 基准表。")
    suffix = Path(filename).suffix.lower()
    if suffix not in {".xlsx", ".xlsm"}:
        raise PackagingReferenceError("包装信息基准表请上传 .xlsx / .xlsm 文件。")

    _migrate_legacy_packaging_reference_payload_if_needed()
    target_path = _packaging_reference_upload_path(filename)
    target_path.parent.mkdir(parents=True, exist_ok=True)
    upload.save(target_path)
    _log_saved_upload(target_path, field_name="包装信息基准表", original_name=filename)

    payload = parse_packaging_reference_workbook(target_path, source_filename=filename)
    payload.update(
        {
            "stored_relpath": target_path.relative_to(PACKAGING_REFERENCE_DIR).as_posix(),
            "uploaded_at": time.time(),
            "uploaded_by_user_id": _current_user_id(),
            "uploaded_by_name": _display_name(getattr(g, "auth_user", None)),
        }
    )
    upload_record = save_packaging_reference_upload_record(
        _ensure_packaging_approval_db(),
        payload=payload,
        stored_relpath=str(payload.get("stored_relpath") or ""),
        uploaded_by_user_id=_current_user_id(),
        uploaded_by_name=_display_name(getattr(g, "auth_user", None)),
        uploaded_at=float(payload.get("uploaded_at") or time.time()),
    )
    merged_payload = _load_packaging_reference_payload() or {}
    merged_payload["uploaded_row_count"] = int(payload.get("row_count") or 0)
    merged_payload["saved_upload_id"] = int(upload_record.get("id") or 0)
    return merged_payload


# 包装参考表：处理相关业务逻辑，对应 packaging_reference_review_context。
def _packaging_reference_review_context(
    project: dict[str, object] | None,
    version: dict[str, object] | None,
    extraction: dict[str, object] | None,
) -> dict[str, object]:
    return match_packaging_reference_rows(
        _load_packaging_reference_payload(),
        project=project,
        version=version,
        extraction=extraction,
    )


# 包装参考表：处理相关业务逻辑，对应 packaging_reference_export_columns。
def _packaging_reference_export_columns(payload: dict[str, object]) -> list[dict[str, str]]:
    columns: list[dict[str, str]] = []
    seen_keys: set[str] = set()
    for raw_column in list(payload.get("columns") or []):
        if not isinstance(raw_column, dict):
            continue
        key = str(raw_column.get("key") or "").strip()
        if not key or key in seen_keys:
            continue
        label = str(raw_column.get("label") or key).strip() or key
        columns.append({"key": key, "label": label})
        seen_keys.add(key)

    if not columns:
        for key, label in DISPLAY_LABELS.items():
            columns.append({"key": key, "label": label})
            seen_keys.add(key)

    return columns


# 包装参考表：处理相关业务逻辑，对应 packaging_reference_export_value。
def _packaging_reference_export_value(row: dict[str, object], key: str) -> object:
    value = row.get(key, "")
    if key == "reference_uploaded_at":
        try:
            timestamp = float(value or 0)
        except (TypeError, ValueError):
            timestamp = 0
        if timestamp > 0:
            return _portal_datetime_from_timestamp(timestamp).strftime("%Y-%m-%d %H:%M:%S")
        return ""
    if isinstance(value, (dict, list, tuple, set)):
        return json.dumps(value, ensure_ascii=False)
    return value if value is not None else ""


# 包装参考表：处理相关业务逻辑，对应 packaging_reference_merged_workbook_bytes。
def _packaging_reference_merged_workbook_bytes(payload: dict[str, object]) -> bytes:
    rows = [dict(row) for row in list(payload.get("rows") or []) if isinstance(row, dict)]
    if not rows:
        raise PackagingReferenceError("还没有可下载的包装信息基准表合并版本。")

    columns = _packaging_reference_export_columns(payload)
    workbook = Workbook()
    sheet = workbook.active
    sheet.title = "包装基准表合并版本"
    sheet.append([column["label"] for column in columns])
    for row in rows:
        sheet.append([_packaging_reference_export_value(row, column["key"]) for column in columns])

    sheet.freeze_panes = "A2"
    sheet.auto_filter.ref = sheet.dimensions
    for column_cells in sheet.columns:
        max_length = 8
        for cell in column_cells[:200]:
            text = "" if cell.value is None else str(cell.value)
            max_length = max(max_length, min(42, len(text) + 2))
        sheet.column_dimensions[column_cells[0].column_letter].width = max_length

    buffer = io.BytesIO()
    workbook.save(buffer)
    return buffer.getvalue()


# 包装参考表：处理相关业务逻辑，对应 packaging_reference_can_upload_table。
def _packaging_reference_can_upload_table(user: dict[str, object] | None = None) -> bool:
    user = user if user is not None else getattr(g, "auth_user", None)
    return bool(user)


# 包装参考表：处理相关业务逻辑，对应 packaging_reference_view_model。
def _packaging_reference_view_model() -> dict[str, object]:
    payload = _load_packaging_reference_payload()
    uploaded_at = float((payload or {}).get("uploaded_at") or 0)
    return {
        "available": bool(payload and payload.get("rows")),
        "source_filename": str((payload or {}).get("source_filename") or ""),
        "sheet_name": str((payload or {}).get("sheet_name") or ""),
        "format_label": str((payload or {}).get("format_label") or ""),
        "row_count": int((payload or {}).get("row_count") or 0),
        "effective_row_count": int((payload or {}).get("effective_row_count") or (payload or {}).get("row_count") or 0),
        "latest_upload_row_count": int((payload or {}).get("latest_upload_row_count") or (payload or {}).get("uploaded_row_count") or 0),
        "upload_count": int((payload or {}).get("upload_count") or (payload or {}).get("stored_upload_count") or (1 if payload else 0)),
        "uploaded_at": uploaded_at,
        "uploaded_by_name": str((payload or {}).get("uploaded_by_name") or ""),
        "can_upload": _packaging_reference_can_upload_table(),
        "upload_route": url_for("upload_packaging_reference_table_route"),
        "download_route": url_for("download_packaging_reference_table_route"),
        "approval_route": url_for("packaging_approval_home"),
    }


# 产品资料库和包装审批的文件类型、角色、状态、预览和公开字段配置。
PACKAGING_APPROVAL_REVIEW_ROLES = [
    {"key": "qa", "label": "质检", "department_id": "quality"},
    {"key": "sales", "label": "营销", "department_id": "sales"},
    {"key": "merchandiser", "label": "采购", "department_id": "purchase"},
    {"key": "data", "label": "数据", "department_id": "data"},
]
PACKAGING_APPROVAL_COMMENT_ROLES = [
    {"key": "design", "label": "设计", "department_id": "design"},
    *PACKAGING_APPROVAL_REVIEW_ROLES,
]
PACKAGING_APPROVAL_ROLES = PACKAGING_APPROVAL_REVIEW_ROLES
PACKAGING_APPROVAL_REVIEW_ROLE_KEYS = {str(item["key"]) for item in PACKAGING_APPROVAL_REVIEW_ROLES}
PACKAGING_APPROVAL_COMMENT_ROLE_KEYS = {str(item["key"]) for item in PACKAGING_APPROVAL_COMMENT_ROLES}
PACKAGING_APPROVAL_REVIEW_ROLE_ORDER = {str(item["key"]): index for index, item in enumerate(PACKAGING_APPROVAL_REVIEW_ROLES)}
PACKAGING_APPROVAL_ROLE_LABELS = {str(item["key"]): str(item["label"]) for item in PACKAGING_APPROVAL_COMMENT_ROLES}
PACKAGING_APPROVAL_REVIEW_WINDOW_SECONDS = 3 * 24 * 60 * 60
PACKAGING_APPROVAL_REVIEW_WARNING_SECONDS = 24 * 60 * 60
PACKAGING_APPROVAL_REVIEW_REMINDER_INTERVAL_SECONDS = 24 * 60 * 60
PACKAGING_APPROVAL_REVIEW_REMINDER_CHECK_SECONDS = 5 * 60
PACKAGING_APPROVAL_STATUS_LABELS = {
    "reviewing": "内部审核中",
    "needs_revision": "需修改",
    "approved_internal": "内部已定稿",
    "sent_to_customer": "内部已完成",
    "archived": "已存档",
    "deleted": "已删除",
}
PACKAGING_APPROVAL_DECISION_LABELS = {
    "approved": "已确认",
    "changes_requested": "需修改",
}
PACKAGING_APPROVAL_ALLOWED_EXTENSIONS = {
    ".pdf",
    ".ai",
}
PACKAGING_APPROVAL_PREVIEW_EXTENSIONS = {".pdf", ".ai"}
PACKAGING_APPROVAL_AI_MIMETYPE = "application/vnd.adobe.illustrator"
PACKAGING_APPROVAL_PREVIEW_DEFAULT_DPI = 220
PACKAGING_APPROVAL_PREVIEW_MIN_DPI = 120
PACKAGING_APPROVAL_PREVIEW_MAX_DPI = 800
PACKAGING_APPROVAL_PREVIEW_DPI_TIERS = PREVIEW_DPI_TIERS
PACKAGING_APPROVAL_PREVIEW_MAX_AXIS_PIXELS = PREVIEW_MAX_AXIS_PIXELS
PACKAGING_APPROVAL_PREVIEW_CACHE_SCHEMA = PREVIEW_CACHE_SCHEMA
PACKAGING_APPROVAL_THUMBNAIL_VARIANT_DEFAULT = "card"
PACKAGING_APPROVAL_THUMBNAIL_VARIANTS = {
    "card": 1100,
    "compact": 360,
}
PACKAGING_APPROVAL_COMPACT_THUMBNAIL_BATCH_MAX_PAGES = 24
PACKAGING_APPROVAL_COMPACT_THUMBNAIL_BATCH_FAILURE_TTL_SECONDS = 60
PACKAGING_APPROVAL_PNG_SIGNATURE = b"\x89PNG\r\n\x1a\n"
PACKAGING_APPROVAL_PNG_IEND = b"\x00\x00\x00\x00IEND\xaeB`\x82"
PACKAGING_APPROVAL_PREVIEW_RENDER_LOCKS_GUARD = threading.Lock()
PACKAGING_APPROVAL_PREVIEW_RENDER_LOCKS: dict[str, threading.Lock] = {}
PACKAGING_APPROVAL_COMPACT_BATCH_FAILURES_GUARD = threading.Lock()
PACKAGING_APPROVAL_COMPACT_BATCH_FAILURES: dict[str, float] = {}


# 通用逻辑：处理相关业务逻辑，对应 external_url_for。
def _external_url_for(endpoint: str, **values: object) -> str:
    path = url_for(endpoint, **values)
    candidates = [_normalize_external_url(PUBLIC_BASE_URL)]
    candidates.extend(_normalize_external_url(url) for url in PUBLIC_ACCESS_URLS)
    base_url = next((url for url in candidates if url), "")
    if not base_url:
        base_url = request.url_root.rstrip("/")
    return f"{base_url}{path}"


# 产品资料库：构造 runtime 文件和 store 依赖。
def _product_library_runtime_deps() -> ProductLibraryRuntimeDeps:
    return ProductLibraryRuntimeDeps(
        asset_dir=PRODUCT_LIBRARY_ASSET_DIR,
        ensure_db=_ensure_product_library_db,
        add_asset=add_product_library_asset,
        current_user_id=_current_user_id,
        log_saved_upload=_log_saved_upload,
    )


# 产品资料库：构造公开 PDF 生成依赖。
def _product_library_pdf_deps() -> ProductLibraryPdfDeps:
    return ProductLibraryPdfDeps(
        company_name=COMPANY_NAME,
        asset_path=_product_library_asset_path,
    )


# 产品资料库：构造导入解析依赖。
def _product_library_import_deps() -> ProductLibraryImportDeps:
    return ProductLibraryImportDeps(
        ensure_db=_ensure_product_library_db,
        upsert_product=upsert_product_library_product,
        current_user_id=_current_user_id,
        store_asset_file=_product_library_store_asset_file,
        resolve_category=resolve_product_library_category,
    )


_PRODUCT_LIBRARY_PERMISSION_DEPS = ProductLibraryPermissionDeps(
    ensure_db=_ensure_product_library_db,
    list_editor_permissions=list_product_library_editor_permissions,
    is_admin=_is_admin,
    current_user=lambda: getattr(g, "auth_user", None),
)


def _product_library_public_pdf_url(product: dict[str, object]) -> str:
    return product_library_public_pdf_url(product, _external_url_for)


def _product_library_public_pdf_bytes(product: dict[str, object], assets: list[dict[str, object]]) -> bytes:
    return product_library_public_pdf_bytes(product, assets, _product_library_pdf_deps())


def _product_library_store_asset_file(
    *,
    product_id: int,
    asset_type: str,
    original_name: str,
    source_path: Path | None = None,
    file_bytes: bytes | None = None,
) -> dict[str, object]:
    return product_library_store_asset_file(
        product_id=product_id,
        asset_type=asset_type,
        original_name=original_name,
        source_path=source_path,
        file_bytes=file_bytes,
        deps=_product_library_runtime_deps(),
    )


def _product_library_save_upload_as_asset(product_id: int, upload, asset_type: str, label: str) -> dict[str, object] | None:
    return product_library_save_upload_as_asset(
        product_id,
        upload,
        asset_type,
        label,
        _product_library_runtime_deps(),
    )


def _product_library_asset_path(asset: dict[str, object]) -> Path | None:
    return product_library_asset_path(asset, PRODUCT_LIBRARY_ASSET_DIR)


def _product_library_assets_by_product() -> dict[int, list[dict[str, object]]]:
    return product_library_assets_by_product(_ensure_product_library_db, list_product_library_assets)


def _product_library_can_edit(user: dict[str, object] | None = None) -> bool:
    resolved_user = user if user is not None else getattr(g, "auth_user", None)
    if is_guest_account(resolved_user):
        return False
    return product_library_can_edit(_PRODUCT_LIBRARY_PERMISSION_DEPS, user=user)


def _product_library_csrf_token() -> str:
    return _authenticated_session_csrf_token("product_library_csrf_v1")


def _product_library_csrf_valid(token: str) -> bool:
    supplied = str(token or "")
    expected = _product_library_csrf_token()
    return bool(supplied) and hmac.compare_digest(supplied, expected)


def _candidate_pool_csrf_token() -> str:
    return _authenticated_session_csrf_token("candidate_pool_csrf_v1")


def _candidate_pool_csrf_valid(token: str) -> bool:
    supplied = str(token or "")
    expected = _candidate_pool_csrf_token()
    return bool(supplied) and hmac.compare_digest(supplied, expected)


def _require_product_library_editor():
    if _product_library_can_edit():
        return None
    flash("你还没有产品资料库维护权限，请联系管理员授权。")
    return redirect(url_for("product_library_home"))


def _product_library_editor_map() -> dict[int, bool]:
    return product_library_editor_map(_PRODUCT_LIBRARY_PERMISSION_DEPS)


def _product_library_view_model() -> dict[str, object]:
    return build_product_library_view_model(
        ProductLibraryViewModelDeps(
            ensure_db=_ensure_product_library_db,
            list_products=list_product_library_products,
            assets_by_product=_product_library_assets_by_product,
            product_stats=product_library_stats,
            can_edit=_product_library_can_edit,
            list_import_batches=list_product_library_import_batches,
            public_pdf_url=_product_library_public_pdf_url,
            max_upload_mb=MAX_CONTENT_LENGTH_MB,
            list_categories=list_product_library_categories,
            list_category_suggestions=list_product_category_suggestions,
        )
    )


def _queue_product_library_reindex(force: bool) -> int:
    _ensure_product_matcher_store()
    queued = queue_product_reindex(PRODUCT_LIBRARY_DB_PATH, force=force)
    _PRODUCT_MATCHER_WORKER.wake()
    return queued


def _product_library_import_from_workbook(workbook_path: Path, zip_path: Path | None, inbox_dir: Path) -> tuple[dict[str, object], str]:
    return import_product_library_from_workbook(workbook_path, zip_path, inbox_dir, _product_library_import_deps())


def _create_product_from_candidate(
    *,
    db_path: Path,
    candidate_id: str,
    candidate: dict[str, object],
    product_fields: dict[str, object],
    user_id: int | None,
) -> dict[str, object]:
    del candidate
    operation_payload = {
        "candidate_id": str(candidate_id),
        "product_fields": dict(product_fields),
        "user_id": user_id,
    }
    operation_token = "candidate-ui-v1-" + hashlib.sha256(
        json.dumps(
            operation_payload,
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
        ).encode("utf-8")
    ).hexdigest()
    result = promote_candidate_to_product(
        Path(db_path),
        candidate_asset_root=PRODUCT_LIBRARY_ASSET_DIR,
        product_asset_root=PRODUCT_LIBRARY_ASSET_DIR,
        candidate_id=candidate_id,
        operation_token=operation_token,
        keycode=product_fields.get("keycode"),
        name=product_fields.get("name_zh"),
        name_en=product_fields.get("name_en"),
        barcode=product_fields.get("barcode"),
        material=product_fields.get("material"),
        price=product_fields.get("price"),
        category=product_fields.get("category_id"),
        stage=product_fields.get("lifecycle_status"),
        user_id=user_id,
    )
    _PRODUCT_MATCHER_WORKER.wake()
    product = dict(result.get("product") or {})
    response = dict(result)
    response["product"] = product
    response["keycode"] = str(product.get("keycode") or "")
    return response


# 包装审批：处理相关业务逻辑，对应 packaging_approval_role_label。
def _packaging_approval_role_label(role_key: object) -> str:
    return PACKAGING_APPROVAL_ROLE_LABELS.get(str(role_key or "").strip(), str(role_key or "").strip() or "未指定")


# 包装审批：处理相关业务逻辑，对应 packaging_approval_status_label。
def _packaging_approval_status_label(status: object) -> str:
    return PACKAGING_APPROVAL_STATUS_LABELS.get(str(status or "").strip(), "确认中")


# 包装审批：处理相关业务逻辑，对应 packaging_approval_status_class。
def _packaging_approval_status_class(status: object) -> str:
    key = str(status or "").strip()
    return {
        "reviewing": "reviewing",
        "needs_revision": "revision",
        "approved_internal": "approved",
        "sent_to_customer": "sent",
        "archived": "archived",
        "deleted": "deleted",
    }.get(key, "reviewing")


# 包装审批：处理相关业务逻辑，对应 packaging_approval_default_comment_role。
def _packaging_approval_default_comment_role(user: dict[str, object] | None = None) -> str:
    user = user if user is not None else getattr(g, "auth_user", None)
    department_id = str((user or {}).get("department_id") or "").strip().lower()
    if department_id == "quality":
        return "qa"
    if department_id == "purchase":
        return "merchandiser"
    if department_id == "sales":
        return "sales"
    if department_id == "design":
        return "design"
    return ""


# 包装审批：处理相关业务逻辑，对应 packaging_approval_allowed_review_role_keys。
def _packaging_approval_allowed_review_role_keys(user: dict[str, object] | None = None) -> set[str]:
    user = user if user is not None else getattr(g, "auth_user", None)
    if _is_admin(user):
        return set(PACKAGING_APPROVAL_REVIEW_ROLE_KEYS)
    role_key = _packaging_approval_default_comment_role(user)
    return {role_key} if role_key in PACKAGING_APPROVAL_REVIEW_ROLE_KEYS else set()


# 包装审批：处理相关业务逻辑，对应 packaging_approval_allowed_comment_role_keys。
def _packaging_approval_allowed_comment_role_keys(user: dict[str, object] | None = None) -> set[str]:
    user = user if user is not None else getattr(g, "auth_user", None)
    if _is_admin(user):
        return set(PACKAGING_APPROVAL_COMMENT_ROLE_KEYS)
    role_key = _packaging_approval_default_comment_role(user)
    return {role_key} if role_key in PACKAGING_APPROVAL_COMMENT_ROLE_KEYS else set()


# 包装审批：处理相关业务逻辑，对应 packaging_approval_is_design_user。
def _packaging_approval_is_design_user(user: dict[str, object] | None = None) -> bool:
    user = user if user is not None else getattr(g, "auth_user", None)
    return str((user or {}).get("department_id") or "").strip().lower() == "design"


# 包装审批：处理相关业务逻辑，对应 packaging_approval_is_participant_editor_user。
def _packaging_approval_is_participant_editor_user(user: dict[str, object] | None = None) -> bool:
    user = user if user is not None else getattr(g, "auth_user", None)
    department_id = str((user or {}).get("department_id") or "").strip().lower()
    return department_id in {"design", "sales"}


# 包装审批：处理相关业务逻辑，对应 packaging_approval_can_create_project。
def _packaging_approval_can_create_project(user: dict[str, object] | None = None) -> bool:
    return _packaging_approval_is_design_user(user)


# 包装审批：处理相关业务逻辑，对应 packaging_approval_can_upload_version。
def _packaging_approval_can_upload_version(
    project: dict[str, object] | None = None,
    user: dict[str, object] | None = None,
) -> bool:
    if project and (project.get("archived_at") or project.get("deleted_at")):
        return False
    return _packaging_approval_is_design_user(user)


# 包装审批：处理相关业务逻辑，对应 packaging_approval_can_edit_participants。
def _packaging_approval_can_edit_participants(
    project: dict[str, object] | None = None,
    user: dict[str, object] | None = None,
) -> bool:
    user = user if user is not None else getattr(g, "auth_user", None)
    return _is_admin(user) or _packaging_approval_is_participant_editor_user(user)


# 包装审批：处理相关业务逻辑，对应 packaging_approval_scope_is_configured。
def _packaging_approval_scope_is_configured(setting: dict[str, object] | None) -> bool:
    if not setting:
        return False
    try:
        return int(setting.get("scope_configured", 1)) == 1
    except Exception:
        return True


# 包装审批：处理相关业务逻辑，对应 packaging_approval_default_role_sort_order。
def _packaging_approval_default_role_sort_order(role_key: str) -> int:
    return (PACKAGING_APPROVAL_REVIEW_ROLE_ORDER.get(str(role_key or ""), 99) + 1) * 10


# 包装审批：处理相关业务逻辑，对应 packaging_approval_role_sort_order。
def _packaging_approval_role_sort_order(
    role_key: str,
    role_settings: dict[str, dict[str, object]] | None = None,
) -> int:
    setting = (role_settings or {}).get(str(role_key or ""))
    try:
        sort_order = int((setting or {}).get("sort_order") or 0)
    except Exception:
        sort_order = 0
    return sort_order if sort_order > 0 else _packaging_approval_default_role_sort_order(str(role_key or ""))


# 包装审批：处理相关业务逻辑，对应 packaging_approval_ordered_review_role_specs。
def _packaging_approval_ordered_review_role_specs(
    role_settings: dict[str, dict[str, object]] | None = None,
) -> list[dict[str, object]]:
    settings = role_settings if role_settings is not None else list_packaging_approval_reviewer_role_settings(_ensure_packaging_approval_db())
    return sorted(
        PACKAGING_APPROVAL_REVIEW_ROLES,
        key=lambda role: (
            _packaging_approval_role_sort_order(str(role.get("key") or ""), settings),
            PACKAGING_APPROVAL_REVIEW_ROLE_ORDER.get(str(role.get("key") or ""), 99),
        ),
    )


# 包装审批：处理相关业务逻辑，对应 packaging_approval_roles_for_keys。
def _packaging_approval_roles_for_keys(
    roles: list[dict[str, object]],
    allowed_keys: set[str],
) -> list[dict[str, object]]:
    return [role for role in roles if str(role.get("key") or "") in allowed_keys]


# 包装审批：处理相关业务逻辑，对应 packaging_approval_can_manage_project。
def _packaging_approval_can_manage_project(
    project: dict[str, object] | None = None,
    user: dict[str, object] | None = None,
) -> bool:
    user = user if user is not None else getattr(g, "auth_user", None)
    if _is_admin(user):
        return True
    if not user:
        return False
    if str(user.get("department_id") or "").strip().lower() == "design":
        return True
    if project and user.get("id") is not None and project.get("created_by_user_id") is not None:
        try:
            return int(user["id"]) == int(project["created_by_user_id"])
        except Exception:
            return False
    return False


# 包装审批：处理相关业务逻辑，对应 packaging_approval_can_delete_comment。
def _packaging_approval_can_delete_comment(
    comment: dict[str, object] | None,
    project: dict[str, object] | None = None,
    user: dict[str, object] | None = None,
) -> bool:
    user = user if user is not None else getattr(g, "auth_user", None)
    if not comment:
        return False
    if _packaging_approval_can_manage_project(project, user):
        return True
    user_id = _current_user_id()
    if user_id is None or comment.get("created_by_user_id") is None:
        return False
    try:
        return int(comment["created_by_user_id"]) == int(user_id)
    except Exception:
        return False


# 包装审批：处理相关业务逻辑，对应 packaging_approval_default_review_role。
def _packaging_approval_default_review_role(user: dict[str, object] | None = None) -> str:
    allowed_keys = _packaging_approval_allowed_review_role_keys(user)
    for role in _packaging_approval_ordered_review_role_specs():
        role_key = str(role["key"])
        if role_key in allowed_keys:
            return role_key
    return ""


# 包装审批：处理相关业务逻辑，对应 packaging_approval_default_role。
def _packaging_approval_default_role(user: dict[str, object] | None = None) -> str:
    return _packaging_approval_default_review_role(user)


# 包装审批：处理相关业务逻辑，对应 packaging_approval_role_view。
def _packaging_approval_role_view(role: dict[str, object], *, reviewer_field: bool = False) -> dict[str, object]:
    key = str(role.get("key") or "").strip()
    item = {
        **role,
        "key": key,
        "label": str(role.get("label") or key),
        "department_id": str(role.get("department_id") or "").strip().lower(),
        "department_name": _department_name_by_id(role.get("department_id", "")),
    }
    if reviewer_field:
        item["reviewer_field"] = f"reviewer_{key}"
    return item


# 包装审批：处理相关业务逻辑，对应 packaging_approval_review_roles。
def _packaging_approval_review_roles(
    role_settings: dict[str, dict[str, object]] | None = None,
) -> list[dict[str, object]]:
    settings = role_settings if role_settings is not None else list_packaging_approval_reviewer_role_settings(_ensure_packaging_approval_db())
    roles = []
    for role in _packaging_approval_ordered_review_role_specs(settings):
        role_view = _packaging_approval_role_view(role, reviewer_field=True)
        role_view["sort_order"] = _packaging_approval_role_sort_order(str(role_view.get("key") or ""), settings)
        roles.append(role_view)
    return roles


# 包装审批：处理相关业务逻辑，对应 packaging_approval_comment_roles。
def _packaging_approval_comment_roles() -> list[dict[str, object]]:
    design_roles = [
        _packaging_approval_role_view(role)
        for role in PACKAGING_APPROVAL_COMMENT_ROLES
        if str(role.get("key") or "") == "design"
    ]
    review_roles = [
        {key: value for key, value in role.items() if key != "reviewer_field"}
        for role in _packaging_approval_review_roles()
    ]
    return design_roles + review_roles


# 包装审批：处理相关业务逻辑，对应 packaging_approval_active_users。
def _packaging_approval_active_users() -> list[dict[str, object]]:
    users = []
    for user in list_users(_ensure_auth_store()):
        if not user.get("is_active"):
            continue
        department_id = str(user.get("department_id") or "").strip().lower()
        display_name = _display_name(user)
        username = str(user.get("username") or "")
        users.append(
            {
                "id": int(user["id"]),
                "username": username,
                "display_name": display_name,
                "label": display_name or username,
                "department_id": department_id,
                "department_name": _department_name_by_id(department_id),
                "job_title": str(user.get("job_title") or ""),
                "dingtalk_mobile": str(user.get("dingtalk_mobile") or ""),
                "dingtalk_userid": str(user.get("dingtalk_userid") or ""),
                "dingtalk_unionid": str(user.get("dingtalk_unionid") or ""),
                "dingtalk_mention_name": str(user.get("dingtalk_mention_name") or ""),
            }
        )
    return users


# 包装审批：处理相关业务逻辑，对应 packaging_approval_user_options_by_role。
def _packaging_approval_user_options_by_role() -> dict[str, list[dict[str, object]]]:
    users = _packaging_approval_active_users()
    active_user_order = {int(user["id"]): index for index, user in enumerate(users) if user.get("id") is not None}
    role_settings = list_packaging_approval_reviewer_role_settings(_ensure_packaging_approval_db())
    role_members = list_packaging_approval_reviewer_role_members(_ensure_packaging_approval_db())
    role_member_orders = list_packaging_approval_reviewer_role_member_orders(_ensure_packaging_approval_db())
    grouped: dict[str, list[dict[str, object]]] = {}
    for role in _packaging_approval_ordered_review_role_specs(role_settings):
        department_id = str(role.get("department_id") or "")
        role_key = str(role["key"])
        department_users = [
            user for user in users if str(user.get("department_id") or "").strip().lower() == department_id
        ]
        member_sort_orders = role_member_orders.get(role_key, {})
        department_users.sort(
            key=lambda user: (
                member_sort_orders.get(int(user.get("id") or 0)) or 100000 + active_user_order.get(int(user.get("id") or 0), 0),
                str(user.get("label") or "").lower(),
            )
        )
        if _packaging_approval_scope_is_configured(role_settings.get(role_key)):
            allowed_user_ids = {int(user_id) for user_id in role_members.get(role_key, [])}
            department_users = [
                user for user in department_users if int(user.get("id") or 0) in allowed_user_ids
            ]
        grouped[role_key] = department_users
    grouped["all"] = users
    return grouped


# 包装审批：处理相关业务逻辑，对应 packaging_approval_form_values。
def _packaging_approval_form_values(field_name: str) -> list[str]:
    values: list[str] = []
    for name in (field_name, f"{field_name}[]"):
        values.extend(str(value or "") for value in request.form.getlist(name))
    result: list[str] = []
    for value in values:
        result.extend(part.strip() for part in value.split(",") if part.strip())
    return result


# 包装审批：处理相关业务逻辑，对应 packaging_approval_participants_from_request。
def _packaging_approval_participants_from_request() -> list[dict[str, object]]:
    users_by_role: dict[str, dict[int, dict[str, object]]] = {}
    for role_key, users in _packaging_approval_user_options_by_role().items():
        if role_key == "all":
            continue
        users_by_role[role_key] = {
            int(user["id"]): user
            for user in users
            if user.get("id") is not None
        }
    participants: list[dict[str, object]] = []
    seen: set[tuple[str, int]] = set()
    for role in PACKAGING_APPROVAL_REVIEW_ROLES:
        role_key = str(role["key"])
        for raw_user_id in _packaging_approval_form_values(f"reviewer_{role_key}"):
            try:
                user_id = int(str(raw_user_id).strip())
            except Exception:
                continue
            user = users_by_role.get(role_key, {}).get(user_id)
            if user is None:
                continue
            marker = (role_key, user_id)
            if marker in seen:
                continue
            seen.add(marker)
            participants.append(
                {
                    "role_key": role_key,
                    "user_id": user_id,
                    "username": str(user.get("username") or ""),
                    "display_name": _display_name(user),
                }
            )
    return participants


# 包装审批：处理相关业务逻辑，对应 packaging_approval_review_role_labels_for_keys。
def _packaging_approval_review_role_labels_for_keys(role_keys: set[str]) -> list[str]:
    return [
        str(role.get("label") or role.get("key") or "")
        for role in PACKAGING_APPROVAL_REVIEW_ROLES
        if str(role.get("key") or "") in role_keys
    ]


# 包装审批：处理相关业务逻辑，对应 packaging_approval_review_scope_label。
def _packaging_approval_review_scope_label(role_keys: set[str]) -> str:
    labels = [label for label in _packaging_approval_review_role_labels_for_keys(role_keys) if label]
    return "、".join(labels) if labels else "指定审核人"


# 包装审批：处理相关业务逻辑，对应 packaging_approval_participant_role_keys。
def _packaging_approval_participant_role_keys(participants: list[dict[str, object]]) -> set[str]:
    return {
        str(participant.get("role_key") or "").strip()
        for participant in participants
        if str(participant.get("role_key") or "").strip() in PACKAGING_APPROVAL_REVIEW_ROLE_KEYS
    }


# 包装审批：处理相关业务逻辑，对应 packaging_approval_participant_view。
def _packaging_approval_participant_view(participant: dict[str, object]) -> dict[str, object]:
    role_key = str(participant.get("role_key") or "").strip()
    display_name = str(participant.get("display_name") or "").strip()
    username = str(participant.get("username") or "").strip()
    label = display_name or username or "未命名用户"
    return {
        **participant,
        "role_key": role_key,
        "role_label": _packaging_approval_role_label(role_key),
        "username": username,
        "display_name": display_name,
        "label": label,
        "avatar": label[:1],
    }


# 包装审批：处理相关业务逻辑，对应 packaging_approval_participants_by_role。
def _packaging_approval_participants_by_role(
    participants: list[dict[str, object]],
) -> dict[str, list[dict[str, object]]]:
    grouped: dict[str, list[dict[str, object]]] = {str(role["key"]): [] for role in PACKAGING_APPROVAL_REVIEW_ROLES}
    for participant in participants:
        role_key = str(participant.get("role_key") or "").strip()
        grouped.setdefault(role_key, []).append(participant)
    return grouped


# 包装审批：处理相关业务逻辑，对应 packaging_approval_project_participants_by_role。
def _packaging_approval_project_participants_by_role(project_id: int) -> dict[str, list[dict[str, object]]]:
    return _packaging_approval_participants_by_role(
        [
            _packaging_approval_participant_view(participant)
            for participant in list_packaging_approval_participants(
                _ensure_packaging_approval_db(),
                project_id=int(project_id),
            )
        ]
    )


# 包装审批：处理相关业务逻辑，对应 packaging_approval_assigned_review_role_keys。
def _packaging_approval_assigned_review_role_keys(
    participants_by_role: dict[str, list[dict[str, object]]],
) -> set[str]:
    return {
        role_key
        for role_key, assigned in participants_by_role.items()
        if role_key in PACKAGING_APPROVAL_REVIEW_ROLE_KEYS and assigned
    }


# 包装审批：处理相关业务逻辑，对应 packaging_approval_project_participant_role_keys。
def _packaging_approval_project_participant_role_keys(project_id: int) -> set[str]:
    participants = list_packaging_approval_participants(_ensure_packaging_approval_db(), project_id=project_id)
    return _packaging_approval_participant_role_keys(participants)


# 包装审批：处理相关业务逻辑，对应 packaging_approval_review_role_keys_for_user。
def _packaging_approval_review_role_keys_for_user(
    participants_by_role: dict[str, list[dict[str, object]]],
    user: dict[str, object] | None = None,
) -> set[str]:
    user = user if user is not None else getattr(g, "auth_user", None)
    assigned_role_keys = _packaging_approval_assigned_review_role_keys(participants_by_role)
    if _is_admin(user):
        return assigned_role_keys or set(PACKAGING_APPROVAL_REVIEW_ROLE_KEYS)
    allowed_role_keys = _packaging_approval_allowed_review_role_keys(user)
    if not assigned_role_keys:
        return set()
    user_id = None
    try:
        if user and user.get("id") is not None:
            user_id = int(user["id"])
    except Exception:
        user_id = None
    if user_id is None:
        return set()
    user_role_keys: set[str] = set()
    for role_key in allowed_role_keys:
        for participant in participants_by_role.get(role_key, []):
            try:
                if int(participant.get("user_id") or 0) == user_id:
                    user_role_keys.add(role_key)
                    break
            except Exception:
                continue
    return user_role_keys


# 包装审批：处理相关业务逻辑，对应 packaging_approval_comment_role_keys_for_user。
def _packaging_approval_comment_role_keys_for_user(
    participants_by_role: dict[str, list[dict[str, object]]],
    project: dict[str, object] | None = None,
    user: dict[str, object] | None = None,
) -> set[str]:
    user = user if user is not None else getattr(g, "auth_user", None)
    if _packaging_approval_can_manage_project(project, user):
        return {"design"}
    return _packaging_approval_review_role_keys_for_user(participants_by_role, user)


# 包装审批：处理相关业务逻辑，对应 packaging_approval_can_interact_with_project。
def _packaging_approval_can_interact_with_project(
    project: dict[str, object] | None,
    participants_by_role: dict[str, list[dict[str, object]]] | None = None,
    user: dict[str, object] | None = None,
) -> bool:
    if not project:
        return False
    user = user if user is not None else getattr(g, "auth_user", None)
    if _packaging_approval_can_manage_project(project, user):
        return True
    if participants_by_role is None:
        participants_by_role = _packaging_approval_project_participants_by_role(int(project["id"]))
    return bool(_packaging_approval_review_role_keys_for_user(participants_by_role, user))


# 钉钉通知：包装确认机器人配置已迁移到 portal_tools.packaging_approval.notifications。

# 钉钉用量看板：处理相关业务逻辑，对应 dingtalk_usage_bot_config。
def _dingtalk_usage_bot_config() -> DingTalkBotConfig:
    return DingTalkBotConfig(
        webhook=DINGTALK_USAGE_BOT_WEBHOOK,
        secret=DINGTALK_USAGE_BOT_SECRET,
        enabled=bool(DINGTALK_USAGE_BOT_ENABLED),
        timeout_seconds=int(DINGTALK_USAGE_BOT_TIMEOUT_SECONDS or 5),
        at_all=bool(DINGTALK_USAGE_BOT_AT_ALL),
    )


# 钉钉用量看板：处理相关业务逻辑，对应 dingtalk_usage_dashboard_log。
def _dingtalk_usage_dashboard_log(payload: dict[str, object]) -> None:
    try:
        DINGTALK_USAGE_DASHBOARD_LOG_PATH.parent.mkdir(parents=True, exist_ok=True)
        with DINGTALK_USAGE_DASHBOARD_LOG_PATH.open("a", encoding="utf-8") as handle:
            handle.write(json.dumps(payload, ensure_ascii=False, default=str) + "\n")
    except Exception:
        return


# 通用逻辑：处理相关业务逻辑，对应 usage_dashboard_snapshot。
def _usage_dashboard_snapshot() -> dict[str, object]:
    script_directory = _script_directory()
    catalog_tools = _catalog_entries(script_directory, user=getattr(g, "auth_user", None), include_hidden=True)
    return build_usage_dashboard(
        _ensure_analytics_db(),
        catalog_tools=catalog_tools,
        departments=DEPARTMENTS,
    )


# 包装审批：钉钉通知、待办和提醒逻辑已迁移到 portal_tools.packaging_approval.notifications。

# 包装审批动态、AI 审核、页面批注工具的前端展示标签。
PACKAGING_APPROVAL_EVENT_LABELS = {
    "project_created": "新建确认流程",
    "participants_updated": "调整接收人",
    "version_uploaded": "上传新版本",
    "reviewer_daily_reminder": "待办催办",
    "ai_review_completed": "AI预审完成",
    "ai_review_failed": "AI预审失败",
    "decision_updated": "确认状态更新",
    "decision_withdrawn": "撤回确认",
    "comment_added": "新增评论",
    "reply_added": "新增回复",
    "comment_resolved": "解决评论",
    "comment_reopened": "重新打开评论",
    "comment_starred": "收藏评论",
    "comment_unstarred": "取消收藏评论",
    "comment_deleted": "删除评论",
    "completed": "内部完成",
    "archived": "存档校样",
    "deleted": "删除校样",
    "restored": "恢复校样",
}

PACKAGING_AI_REVIEW_RISK_LABELS = {
    "ok": "未发现明显问题",
    "low": "低风险",
    "medium": "中风险",
    "high": "高风险",
}

PACKAGING_AI_REVIEW_STATUS_LABELS = {
    "success": "已完成",
    "failed": "失败",
}

PACKAGING_AI_REVIEW_SEVERITY_LABELS = {
    "high": "高风险",
    "medium": "中风险",
    "low": "低风险",
}

PACKAGING_AI_REVIEW_CATEGORY_LABELS = {
    "reference_mismatch": "表格不一致",
    "spelling": "拼写/错别字",
    "number_format": "编号/数字格式",
    "consistency": "前后一致性",
    "missing_info": "信息缺失",
    "bilingual": "中英文对照",
    "ocr_suspect": "OCR 疑似识别",
    "other": "其他",
}

PACKAGING_AI_REVIEW_CHECK_STATUS_LABELS = {
    "pass": "已确认正确",
    "warning": "需复核",
    "fail": "不一致",
    "not_checked": "未能确认",
}

PACKAGING_APPROVAL_MARKER_TOOL_LABELS = {
    "pin": "红笔",
    "highlight": "突出显示笔",
    "draw": "绘图笔",
    "text": "突出显示笔",
    "box": "红笔",
    "note": "一般评论",
}

PACKAGING_APPROVAL_MARKER_TOOL_GLYPHS = {
    "pin": "",
    "highlight": "Aa",
    "draw": "",
    "text": "Aa",
    "box": "",
    "note": "",
}


# 包装审批：判断当前状态或请求类型，对应 is_packaging_approval_fetch_request。
def _is_packaging_approval_fetch_request() -> bool:
    accept = str(request.headers.get("Accept") or "")
    return str(request.headers.get("X-Requested-With") or "") == "fetch" or "application/json" in accept


# 包装审批：处理相关业务逻辑，对应 packaging_approval_event_status。
def _packaging_approval_event_status(event_type: object, metadata: dict[str, object] | None = None) -> str:
    key = str(event_type or "").strip()
    metadata = metadata or {}
    if key in {"completed", "archived", "deleted", "restored", "comment_resolved", "comment_deleted", "ai_review_completed"}:
        return "done"
    if key == "decision_updated" and str(metadata.get("decision") or "") == "approved":
        return "done"
    return "todo"


# 包装审批：处理相关业务逻辑，对应 packaging_approval_record_event。
def _packaging_approval_record_event(
    event_type: str,
    *,
    project_id: int | None = None,
    version_id: int | None = None,
    comment_id: int | None = None,
    message: str = "",
    metadata: dict[str, object] | None = None,
) -> dict[str, object]:
    return add_packaging_approval_event(
        _ensure_packaging_approval_db(),
        event_type=event_type,
        project_id=project_id,
        version_id=version_id,
        comment_id=comment_id,
        actor_user_id=_current_user_id(),
        actor_name=_display_name(getattr(g, "auth_user", None)) or "系统",
        message=message,
        metadata=metadata or {},
    )


# 包装审批：处理相关业务逻辑，对应 packaging_approval_event_view。
def _packaging_approval_event_view(
    event: dict[str, object],
    *,
    projects_by_id: dict[int, dict[str, object]] | None = None,
    allow_project_lookup: bool = True,
) -> dict[str, object]:
    metadata: dict[str, object] = {}
    raw_metadata = str(event.get("metadata_json") or "{}")
    try:
        parsed = json.loads(raw_metadata)
        if isinstance(parsed, dict):
            metadata = parsed
    except Exception:
        metadata = {}
    project_id = event.get("project_id")
    project = None
    if project_id not in {None, ""}:
        try:
            project_int = int(project_id)
            project = (projects_by_id or {}).get(project_int)
            if project is None and allow_project_lookup:
                project = get_packaging_approval_project(_ensure_packaging_approval_db(), project_int)
        except Exception:
            project = None
    event_type = str(event.get("event_type") or "")
    title = PACKAGING_APPROVAL_EVENT_LABELS.get(event_type, "流程更新")
    message = str(event.get("message") or "").strip()
    if not message and project:
        message = str(project.get("title") or f"包装设计稿 #{project.get('id')}")
    status = _packaging_approval_event_status(event_type, metadata)
    detail_route = ""
    if project:
        detail_route = url_for("packaging_approval_project_detail", project_id=project["id"])
    return {
        **event,
        "title": title,
        "message": message,
        "metadata": metadata,
        "status": status,
        "project_title": str((project or {}).get("title") or ""),
        "project_keycode": str((project or {}).get("keycode") or ""),
        "project_archived": bool((project or {}).get("archived_at")),
        "project_deleted": bool((project or {}).get("deleted_at")),
        "detail_route": detail_route,
    }


# 包装审批：处理相关业务逻辑，对应 packaging_approval_event_views。
def _packaging_approval_event_views(
    *,
    project_id: int | None = None,
    limit: int = 80,
    include_inactive: bool = False,
    include_read_state: bool = False,
    exclude_read: bool = False,
) -> list[dict[str, object]]:
    db_path = _ensure_packaging_approval_db()
    event_limit = int(limit) * 3 if exclude_read else int(limit)
    events = list_packaging_approval_events(db_path, project_id=project_id, limit=event_limit)
    event_ids: list[int] = []
    for event in events:
        try:
            event_ids.append(int(event.get("id") or 0))
        except Exception:
            continue
    read_ids: set[int] = set()
    if (include_read_state or exclude_read) and event_ids:
        read_ids = list_packaging_approval_event_read_ids(
            db_path,
            user_key=_packaging_approval_notification_user_key(),
            event_ids=event_ids,
        )
    projects_by_id = {
        int(project["id"]): project
        for project in list_packaging_approval_projects(db_path, status="", limit=1000)
    }
    if include_inactive:
        for project in list_packaging_approval_projects(db_path, status="archived", limit=1000):
            projects_by_id[int(project["id"])] = project
        for project in list_packaging_approval_projects(db_path, status="deleted", limit=1000):
            projects_by_id[int(project["id"])] = project

    views: list[dict[str, object]] = []
    for event in events:
        event_project_id: int | None = None
        raw_project_id = event.get("project_id")
        if raw_project_id not in {None, ""}:
            try:
                event_project_id = int(raw_project_id)
            except Exception:
                event_project_id = None

        if event_project_id is not None and event_project_id not in projects_by_id:
            project = get_packaging_approval_project(db_path, event_project_id)
            if project is None:
                if not include_inactive:
                    continue
            elif include_inactive or not (project.get("archived_at") or project.get("deleted_at")):
                projects_by_id[event_project_id] = project
            else:
                continue

        view = _packaging_approval_event_view(
            event,
            projects_by_id=projects_by_id,
            allow_project_lookup=include_inactive or project_id is not None,
        )
        try:
            view["is_read"] = int(event.get("id") or 0) in read_ids
        except Exception:
            view["is_read"] = False
        if exclude_read and view.get("is_read"):
            continue
        if not include_inactive and (view.get("project_archived") or view.get("project_deleted")):
            continue
        views.append(view)
        if len(views) >= int(limit):
            break
    return views


# 包装审批：处理相关业务逻辑，对应 packaging_approval_version_path。
def _packaging_approval_version_path(version: dict[str, object]) -> Path | None:
    return resolve_version_source_path(
        PACKAGING_APPROVAL_FILE_DIR,
        version.get("stored_relpath"),
    )


# 包装审批：处理相关业务逻辑，对应 packaging_approval_has_pdf_payload。
def _packaging_approval_has_pdf_payload(file_path: Path) -> bool:
    try:
        with Path(file_path).open("rb") as handle:
            return b"%PDF-" in handle.read(4096)
    except Exception:
        return False


# 包装审批：处理相关业务逻辑，对应 packaging_approval_upload_head。
def _packaging_approval_upload_head(upload, *, limit: int = 4096) -> bytes:
    stream = getattr(upload, "stream", None)
    if stream is None:
        return b""
    position = None
    try:
        position = stream.tell()
    except Exception:
        position = None
    try:
        return stream.read(limit) or b""
    finally:
        try:
            stream.seek(position or 0)
        except Exception:
            pass


# 包装审批：处理相关业务逻辑，对应 packaging_approval_upload_has_pdf_payload。
def _packaging_approval_upload_has_pdf_payload(upload) -> bool:
    return b"%PDF-" in _packaging_approval_upload_head(upload)


# 包装审批：处理相关业务逻辑，对应 packaging_approval_can_preview_version。
def _packaging_approval_can_preview_version(version: dict[str, object]) -> bool:
    original_name = str(version.get("original_name") or "")
    suffix = Path(original_name).suffix.lower()
    if suffix not in PACKAGING_APPROVAL_PREVIEW_EXTENSIONS:
        return False
    file_path = _packaging_approval_version_path(version)
    return bool(file_path and file_path.exists() and _packaging_approval_has_pdf_payload(file_path))


# 包装审批：处理相关业务逻辑，对应 packaging_approval_version_file_label。
def _packaging_approval_version_file_label(version: dict[str, object] | None) -> str:
    suffix = Path(str((version or {}).get("original_name") or "")).suffix.lower()
    if suffix == ".ai":
        return "AI"
    if suffix == ".pdf":
        return "PDF"
    return "文件"


# 包装审批：一次读取总页数和指定页尺寸；失败结果不缓存，后续请求可自动重试。
def _packaging_approval_pdf_metadata(
    version: dict[str, object],
    *,
    page_number: int = 1,
    file_path: Path | None = None,
    source_fingerprint: tuple[int, int, int, int, int] | None = None,
) -> PdfPageMetadata | None:
    file_path = file_path or _packaging_approval_version_path(version)
    if file_path is None or not file_path.exists():
        return None
    if not _packaging_approval_has_pdf_payload(file_path):
        return None
    source_fingerprint = source_fingerprint or _packaging_approval_preview_source_fingerprint(file_path)
    if source_fingerprint is None:
        return None
    return read_pdf_page_metadata(
        file_path,
        requested_page=max(int(page_number or 1), 1),
        expected_fingerprint=source_fingerprint,
        timeout=12,
    )


# 包装审批：保留页数读取兼容入口，内部复用统一元数据结果。
def _packaging_approval_pdf_page_count(version: dict[str, object]) -> int:
    metadata = _packaging_approval_pdf_metadata(version, page_number=1)
    return metadata.page_count if metadata is not None else 1


# 包装审批：处理相关业务逻辑，对应 packaging_approval_preview_dpi。
def _packaging_approval_preview_dpi(value: object = None) -> int:
    try:
        dpi = int(str(value or "").strip())
    except Exception:
        dpi = PACKAGING_APPROVAL_PREVIEW_DEFAULT_DPI
    dpi = max(PACKAGING_APPROVAL_PREVIEW_MIN_DPI, min(PACKAGING_APPROVAL_PREVIEW_MAX_DPI, dpi))
    return min(PACKAGING_APPROVAL_PREVIEW_DPI_TIERS, key=lambda item: abs(item - dpi))


# 包装审批：处理相关业务逻辑，对应 packaging_approval_page_size_points。
def _packaging_approval_page_size_points(file_path: Path, *, page_number: int) -> tuple[float, float] | None:
    source_fingerprint = _packaging_approval_preview_source_fingerprint(file_path)
    if source_fingerprint is None:
        return None
    metadata = read_pdf_page_metadata(
        file_path,
        requested_page=max(int(page_number or 1), 1),
        expected_fingerprint=source_fingerprint,
        timeout=10,
    )
    return metadata.page_size_points if metadata is not None else None


# 包装审批：处理相关业务逻辑，对应 packaging_approval_effective_preview_dpi。
def _packaging_approval_effective_preview_dpi(
    file_path: Path,
    *,
    page_number: int,
    requested_dpi: int,
    page_size_points: tuple[float, float] | None = None,
) -> int:
    page_size = page_size_points or _packaging_approval_page_size_points(file_path, page_number=page_number)
    if not page_size:
        return requested_dpi
    max_points = max(page_size)
    if max_points <= 0:
        return requested_dpi
    max_safe_dpi = int((PACKAGING_APPROVAL_PREVIEW_MAX_AXIS_PIXELS * 72) / max_points)
    candidates = [
        tier
        for tier in PACKAGING_APPROVAL_PREVIEW_DPI_TIERS
        if tier <= requested_dpi and tier <= max_safe_dpi
    ]
    return max(candidates) if candidates else max(min(requested_dpi, max_safe_dpi), 1)


# 包装审批：读取不可伪造为“同一版本”的源文件代际，用于缓存失效和渲染前后复核。
def _packaging_approval_preview_source_fingerprint(file_path: Path) -> tuple[int, int, int, int, int] | None:
    return pdf_source_fingerprint(file_path)


# 包装审批：使用只依赖请求参数和源文件指纹的缓存键，热命中无需先运行 pdfinfo。
def _packaging_approval_preview_cache_path(
    version: dict[str, object],
    file_path: Path,
    *,
    page_number: int,
    cache_kind: str,
    cache_setting: int,
    source_fingerprint: tuple[int, int, int, int, int] | None = None,
) -> Path | None:
    source_fingerprint = source_fingerprint or _packaging_approval_preview_source_fingerprint(file_path)
    if source_fingerprint is None:
        return None
    return build_preview_cache_path(
        PACKAGING_APPROVAL_PREVIEW_DIR,
        version,
        page_number=page_number,
        cache_kind=cache_kind,
        cache_setting=cache_setting,
        source_fingerprint=source_fingerprint,
        schema=PACKAGING_APPROVAL_PREVIEW_CACHE_SCHEMA,
        dpi_tiers=PACKAGING_APPROVAL_PREVIEW_DPI_TIERS,
        max_axis_pixels=PACKAGING_APPROVAL_PREVIEW_MAX_AXIS_PIXELS,
    )


# 包装审批：缓存命中只接受目录内的独立完整 PNG，拒绝链接、管道和截断文件。
def _packaging_approval_cached_png_is_safe(target_path: Path | None) -> bool:
    if target_path is None:
        return False
    try:
        resolved_root = PACKAGING_APPROVAL_PREVIEW_DIR.resolve()
        if target_path.parent.resolve() != resolved_root:
            return False
    except Exception:
        return False
    flags = (
        os.O_RDONLY
        | getattr(os, "O_CLOEXEC", 0)
        | getattr(os, "O_NONBLOCK", 0)
        | getattr(os, "O_NOFOLLOW", 0)
    )
    descriptor: int | None = None
    try:
        descriptor = os.open(target_path, flags)
        cached_stat = os.fstat(descriptor)
        if not stat_module.S_ISREG(cached_stat.st_mode):
            return False
        if cached_stat.st_nlink != 1 or cached_stat.st_size < 20:
            return False
        if os.read(descriptor, 8) != PACKAGING_APPROVAL_PNG_SIGNATURE:
            return False
        os.lseek(descriptor, -len(PACKAGING_APPROVAL_PNG_IEND), os.SEEK_END)
        return os.read(descriptor, len(PACKAGING_APPROVAL_PNG_IEND)) == PACKAGING_APPROVAL_PNG_IEND
    except OSError:
        return False
    finally:
        if descriptor is not None:
            os.close(descriptor)


# 包装审批：同一缓存键在单进程内用线程锁、跨 worker 用 flock 串行生成。
@contextmanager
def _packaging_approval_preview_render_lock(target_path: Path):
    lock_key = str(target_path)
    with PACKAGING_APPROVAL_PREVIEW_RENDER_LOCKS_GUARD:
        thread_lock = PACKAGING_APPROVAL_PREVIEW_RENDER_LOCKS.setdefault(lock_key, threading.Lock())
    thread_lock.acquire()
    descriptor: int | None = None
    locked = False
    acquired = False
    try:
        target_path.parent.mkdir(parents=True, exist_ok=True)
        lock_digest = hashlib.sha256(target_path.name.encode("utf-8")).hexdigest()[:32]
        lock_path = target_path.parent / f".render-{lock_digest}.lock"
        open_flags = (
            os.O_RDWR
            | getattr(os, "O_CLOEXEC", 0)
            | getattr(os, "O_NONBLOCK", 0)
            | getattr(os, "O_NOFOLLOW", 0)
        )
        try:
            descriptor = os.open(lock_path, open_flags | os.O_CREAT | os.O_EXCL, 0o600)
        except FileExistsError:
            descriptor = os.open(lock_path, open_flags)
        opened_stat = os.fstat(descriptor)
        current_stat = os.stat(lock_path, follow_symlinks=False)
        if (
            not stat_module.S_ISREG(opened_stat.st_mode)
            or not stat_module.S_ISREG(current_stat.st_mode)
            or opened_stat.st_nlink != 1
            or current_stat.st_nlink != 1
            or (opened_stat.st_dev, opened_stat.st_ino) != (current_stat.st_dev, current_stat.st_ino)
        ):
            raise OSError("unsafe packaging preview render lock")
        fcntl.flock(descriptor, fcntl.LOCK_EX)
        locked = True
        current_stat = os.stat(lock_path, follow_symlinks=False)
        if (
            not stat_module.S_ISREG(current_stat.st_mode)
            or current_stat.st_nlink != 1
            or (opened_stat.st_dev, opened_stat.st_ino) != (current_stat.st_dev, current_stat.st_ino)
        ):
            raise OSError("replaced packaging preview render lock")
        acquired = True
    except OSError:
        acquired = False
    try:
        with ExitStack() as maintenance_stack:
            maintenance_acquired = False
            if acquired:
                try:
                    maintenance_acquired = maintenance_stack.enter_context(
                        preview_cache_maintenance_lock(
                            PACKAGING_APPROVAL_PREVIEW_DIR,
                            exclusive=False,
                        )
                    )
                except OSError:
                    maintenance_acquired = False
            yield bool(acquired and maintenance_acquired)
    finally:
        if descriptor is not None:
            try:
                if locked:
                    fcntl.flock(descriptor, fcntl.LOCK_UN)
            finally:
                os.close(descriptor)
        thread_lock.release()


# 包装审批：批量锁只绑定源文件代际和 compact 档位，不绑定请求页，确保不同页共享同一批次。
def _packaging_approval_compact_thumbnail_batch_lock_target(
    version: dict[str, object],
    *,
    max_axis: int,
    source_fingerprint: tuple[int, int, int, int, int],
) -> Path | None:
    try:
        version_id = int(version.get("id") or 0)
    except (TypeError, ValueError):
        return None
    if version_id <= 0:
        return None
    fingerprint_text = ":".join(str(item) for item in source_fingerprint)
    digest_seed = (
        f"{PACKAGING_APPROVAL_PREVIEW_CACHE_SCHEMA}:compact-batch:{version_id}:"
        f"{int(max_axis)}:{version.get('stored_relpath') or ''}:{fingerprint_text}"
    )
    digest = hashlib.sha256(digest_seed.encode("utf-8")).hexdigest()[:24]
    resolved_root = PACKAGING_APPROVAL_PREVIEW_DIR.resolve()
    target_path = resolved_root / f".compact-batch-{version_id}-{int(max_axis)}-{digest}"
    return target_path if target_path.parent == resolved_root else None


# 包装审批：失败标记按源代际短暂抑制重复批量失败，避免并发请求形成进程风暴。
def _packaging_approval_compact_batch_failure_marker_key(marker_path: Path) -> str:
    try:
        return str(marker_path.resolve(strict=False))
    except Exception:
        return str(marker_path)


def _packaging_approval_compact_batch_failure_marker_is_fresh(marker_path: Path) -> bool:
    marker_key = _packaging_approval_compact_batch_failure_marker_key(marker_path)
    monotonic_now = time.monotonic()
    with PACKAGING_APPROVAL_COMPACT_BATCH_FAILURES_GUARD:
        memory_expiry = PACKAGING_APPROVAL_COMPACT_BATCH_FAILURES.get(marker_key, 0.0)
        if memory_expiry >= monotonic_now:
            return True
        PACKAGING_APPROVAL_COMPACT_BATCH_FAILURES.pop(marker_key, None)
    flags = (
        os.O_RDONLY
        | getattr(os, "O_CLOEXEC", 0)
        | getattr(os, "O_NONBLOCK", 0)
        | getattr(os, "O_NOFOLLOW", 0)
    )
    descriptor: int | None = None
    fresh = False
    remaining_seconds = 0.0
    try:
        descriptor = os.open(marker_path, flags)
        opened_stat = os.fstat(descriptor)
        current_stat = os.stat(marker_path, follow_symlinks=False)
        age_seconds = time.time() - float(opened_stat.st_mtime)
        fresh = (
            stat_module.S_ISREG(opened_stat.st_mode)
            and stat_module.S_ISREG(current_stat.st_mode)
            and opened_stat.st_nlink == 1
            and current_stat.st_nlink == 1
            and opened_stat.st_size <= 128
            and (opened_stat.st_dev, opened_stat.st_ino) == (current_stat.st_dev, current_stat.st_ino)
            and 0 <= age_seconds <= PACKAGING_APPROVAL_COMPACT_THUMBNAIL_BATCH_FAILURE_TTL_SECONDS
        )
        if fresh:
            remaining_seconds = max(
                PACKAGING_APPROVAL_COMPACT_THUMBNAIL_BATCH_FAILURE_TTL_SECONDS - age_seconds,
                0.0,
            )
    except OSError:
        fresh = False
    finally:
        if descriptor is not None:
            os.close(descriptor)
    if fresh:
        with PACKAGING_APPROVAL_COMPACT_BATCH_FAILURES_GUARD:
            PACKAGING_APPROVAL_COMPACT_BATCH_FAILURES[marker_key] = time.monotonic() + remaining_seconds
    return fresh


def _packaging_approval_mark_compact_batch_failure(marker_path: Path) -> bool:
    with PACKAGING_APPROVAL_COMPACT_BATCH_FAILURES_GUARD:
        PACKAGING_APPROVAL_COMPACT_BATCH_FAILURES[
            _packaging_approval_compact_batch_failure_marker_key(marker_path)
        ] = (
            time.monotonic() + PACKAGING_APPROVAL_COMPACT_THUMBNAIL_BATCH_FAILURE_TTL_SECONDS
        )
    temporary_path: Path | None = None
    descriptor: int | None = None
    marker_written = False
    try:
        marker_path.parent.mkdir(parents=True, exist_ok=True)
        descriptor, temporary_name = tempfile.mkstemp(
            prefix=f".{marker_path.name}.",
            suffix=".tmp",
            dir=marker_path.parent,
        )
        temporary_path = Path(temporary_name)
        os.write(descriptor, b"compact thumbnail batch failed\n")
        os.close(descriptor)
        descriptor = None
        os.replace(temporary_path, marker_path)
        temporary_path = None
        marker_written = True
    except Exception:
        pass
    finally:
        if descriptor is not None:
            os.close(descriptor)
        if temporary_path is not None:
            try:
                temporary_path.unlink(missing_ok=True)
            except Exception:
                pass
    return marker_written


def _packaging_approval_clear_compact_batch_failure(marker_path: Path) -> None:
    with PACKAGING_APPROVAL_COMPACT_BATCH_FAILURES_GUARD:
        PACKAGING_APPROVAL_COMPACT_BATCH_FAILURES.pop(
            _packaging_approval_compact_batch_failure_marker_key(marker_path),
            None,
        )
    try:
        marker_path.unlink(missing_ok=True)
    except Exception:
        pass


# 包装审批：缩略图落盘前统一收敛尺寸并验证完整 PNG。
def _packaging_approval_prepare_thumbnail_png(temporary_png: Path, *, max_axis: int) -> bool:
    try:
        from PIL import Image, ImageOps

        with Image.open(temporary_png) as image:
            image = ImageOps.exif_transpose(image)
            if max(image.size) > max_axis:
                image.thumbnail((max_axis, max_axis), Image.Resampling.LANCZOS)
            if image.mode not in {"RGB", "RGBA"}:
                image = image.convert("RGB")
            image.save(temporary_png, "PNG", optimize=True)
        if not _packaging_approval_cached_png_is_safe(temporary_png):
            return False
        with Image.open(temporary_png) as image:
            image.verify()
        with Image.open(temporary_png) as image:
            return max(image.size) <= max_axis
    except Exception:
        return False


# 包装审批：先在同目录临时文件完成渲染和校验，再原子替换最终缓存文件。
def _packaging_approval_render_preview_png_atomic(
    *,
    file_path: Path,
    target_path: Path,
    page_number: int,
    dpi: int,
    timeout: int,
    source_fingerprint: tuple[int, int, int, int, int],
    max_axis: int | None = None,
    render_max_axis: int | None = None,
) -> bool:
    with _packaging_approval_preview_render_lock(target_path) as acquired:
        if not acquired:
            return False
        if _packaging_approval_cached_png_is_safe(target_path):
            return True
        if _packaging_approval_preview_source_fingerprint(file_path) != source_fingerprint:
            return False

        temporary_prefix: Path | None = None
        temporary_png: Path | None = None
        try:
            descriptor, temporary_name = tempfile.mkstemp(
                prefix=f".{target_path.stem}.",
                suffix=".render",
                dir=target_path.parent,
            )
            os.close(descriptor)
            temporary_prefix = Path(temporary_name)
            temporary_png = Path(f"{temporary_name}.png")
            temporary_prefix.unlink()
            render_command = [
                "pdftoppm",
                "-f",
                str(page_number),
                "-l",
                str(page_number),
                "-singlefile",
                "-png",
                "-r",
                str(dpi),
            ]
            if render_max_axis is not None:
                render_command.extend(["-scale-to", str(max(int(render_max_axis), 1))])
            render_command.extend([str(file_path), str(temporary_prefix)])
            subprocess.run(
                render_command,
                check=True,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                timeout=timeout,
            )
            if max_axis is not None:
                if not _packaging_approval_prepare_thumbnail_png(temporary_png, max_axis=max_axis):
                    return False
            else:
                if not _packaging_approval_cached_png_is_safe(temporary_png):
                    return False
                from PIL import Image

                with Image.open(temporary_png) as image:
                    image.verify()
            if _packaging_approval_preview_source_fingerprint(file_path) != source_fingerprint:
                return False
            os.replace(temporary_png, target_path)
            return _packaging_approval_cached_png_is_safe(target_path)
        except Exception:
            return False
        finally:
            try:
                if temporary_prefix is not None:
                    temporary_prefix.unlink(missing_ok=True)
                if temporary_png is not None:
                    temporary_png.unlink(missing_ok=True)
            except Exception:
                pass


# 包装审批：一次 Poppler 进程生成受限页段；全量临时页校验通过后才逐页原子发布。
def _packaging_approval_render_compact_thumbnail_batch_atomic(
    *,
    version: dict[str, object],
    file_path: Path,
    last_page: int,
    max_axis: int,
    source_fingerprint: tuple[int, int, int, int, int],
    timeout: int = 90,
) -> bool:
    compact_axis = PACKAGING_APPROVAL_THUMBNAIL_VARIANTS["compact"]
    if (
        last_page < 2
        or last_page > PACKAGING_APPROVAL_COMPACT_THUMBNAIL_BATCH_MAX_PAGES
        or max_axis != compact_axis
    ):
        return False
    if _packaging_approval_preview_source_fingerprint(file_path) != source_fingerprint:
        return False
    target_paths = {
        page_number: _packaging_approval_preview_cache_path(
            version,
            file_path,
            page_number=page_number,
            cache_kind="thumbnail",
            cache_setting=max_axis,
            source_fingerprint=source_fingerprint,
        )
        for page_number in range(1, last_page + 1)
    }
    if any(target_path is None for target_path in target_paths.values()):
        return False

    PACKAGING_APPROVAL_PREVIEW_DIR.mkdir(parents=True, exist_ok=True)
    temporary_prefix: Path | None = None
    temporary_pngs: dict[int, Path] = {}
    try:
        descriptor, temporary_name = tempfile.mkstemp(
            prefix=".compact-thumbnail-batch.",
            suffix=".render",
            dir=PACKAGING_APPROVAL_PREVIEW_DIR,
        )
        os.close(descriptor)
        temporary_prefix = Path(temporary_name)
        temporary_prefix.unlink()
        subprocess.run(
            [
                "pdftoppm",
                "-f",
                "1",
                "-l",
                str(last_page),
                "-forcenum",
                "-sep",
                "-",
                "-png",
                "-r",
                "96",
                "-scale-to",
                str(max_axis),
                str(file_path),
                str(temporary_prefix),
            ],
            check=True,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            timeout=timeout,
        )
        output_pattern = re.compile(rf"^{re.escape(temporary_prefix.name)}-(\d+)\.png$")
        for candidate in temporary_prefix.parent.glob(f"{temporary_prefix.name}-*.png"):
            match = output_pattern.fullmatch(candidate.name)
            if match is None:
                return False
            page_number = int(match.group(1))
            if page_number in temporary_pngs:
                return False
            temporary_pngs[page_number] = candidate
        if set(temporary_pngs) != set(range(1, last_page + 1)):
            return False
        for temporary_png in temporary_pngs.values():
            if not _packaging_approval_prepare_thumbnail_png(temporary_png, max_axis=max_axis):
                return False
        if _packaging_approval_preview_source_fingerprint(file_path) != source_fingerprint:
            return False

        for page_number in range(1, last_page + 1):
            target_path = target_paths[page_number]
            if target_path is None:
                return False
            temporary_png = temporary_pngs[page_number]
            if _packaging_approval_cached_png_is_safe(target_path):
                temporary_png.unlink(missing_ok=True)
            else:
                os.replace(temporary_png, target_path)
            if not _packaging_approval_cached_png_is_safe(target_path):
                return False
        return _packaging_approval_preview_source_fingerprint(file_path) == source_fingerprint
    except Exception:
        return False
    finally:
        if temporary_prefix is not None:
            try:
                temporary_prefix.unlink(missing_ok=True)
            except Exception:
                pass
            try:
                for candidate in temporary_prefix.parent.glob(f"{temporary_prefix.name}-*.png"):
                    candidate.unlink(missing_ok=True)
            except Exception:
                pass


# 包装审批：处理相关业务逻辑，对应 packaging_approval_preview_image_path。
def _packaging_approval_preview_image_path(version: dict[str, object], *, page_number: int = 1, dpi: int | None = None) -> Path | None:
    if not _packaging_approval_can_preview_version(version):
        return None
    file_path = _packaging_approval_version_path(version)
    if file_path is None or not file_path.exists():
        return None
    source_fingerprint = _packaging_approval_preview_source_fingerprint(file_path)
    if source_fingerprint is None:
        return None
    page_number = max(int(page_number or 1), 1)
    requested_dpi = _packaging_approval_preview_dpi(dpi)
    target_path = _packaging_approval_preview_cache_path(
        version,
        file_path,
        page_number=page_number,
        cache_kind="page",
        cache_setting=requested_dpi,
        source_fingerprint=source_fingerprint,
    )
    if _packaging_approval_cached_png_is_safe(target_path):
        return target_path

    metadata = _packaging_approval_pdf_metadata(
        version,
        page_number=page_number,
        file_path=file_path,
        source_fingerprint=source_fingerprint,
    )
    if metadata is None:
        return None
    page_number = metadata.page_number
    target_path = _packaging_approval_preview_cache_path(
        version,
        file_path,
        page_number=page_number,
        cache_kind="page",
        cache_setting=requested_dpi,
        source_fingerprint=source_fingerprint,
    )
    if _packaging_approval_cached_png_is_safe(target_path):
        return target_path
    if shutil.which("pdftoppm") is None:
        return None

    dpi = _packaging_approval_effective_preview_dpi(
        file_path,
        page_number=page_number,
        requested_dpi=requested_dpi,
        page_size_points=metadata.page_size_points,
    )
    if target_path is None:
        return None

    PACKAGING_APPROVAL_PREVIEW_DIR.mkdir(parents=True, exist_ok=True)
    if not _packaging_approval_render_preview_png_atomic(
        file_path=file_path,
        target_path=target_path,
        page_number=page_number,
        dpi=dpi,
        timeout=max(25, min(120, 20 + dpi // 6)),
        source_fingerprint=source_fingerprint,
        render_max_axis=(
            PACKAGING_APPROVAL_PREVIEW_MAX_AXIS_PIXELS
            if max(metadata.page_size_points) * dpi / 72 > PACKAGING_APPROVAL_PREVIEW_MAX_AXIS_PIXELS
            else None
        ),
    ):
        return None
    return target_path


# 包装审批：缩略图只接受固定服务端档位，避免任意尺寸放大渲染和缓存基数。
def _packaging_approval_thumbnail_variant(value: object = None) -> str | None:
    if value is None:
        return PACKAGING_APPROVAL_THUMBNAIL_VARIANT_DEFAULT
    variant = str(value).strip().lower()
    return variant if variant in PACKAGING_APPROVAL_THUMBNAIL_VARIANTS else None


# 包装审批：单页缩略图保留原档位与页码收敛规则，由 compact 代际锁或 card 路径调用。
def _packaging_approval_single_thumbnail_image_path(
    version: dict[str, object],
    *,
    file_path: Path,
    page_number: int,
    max_axis: int,
    source_fingerprint: tuple[int, int, int, int, int],
) -> Path | None:
    target_path = _packaging_approval_preview_cache_path(
        version,
        file_path,
        page_number=page_number,
        cache_kind="thumbnail",
        cache_setting=max_axis,
        source_fingerprint=source_fingerprint,
    )
    if _packaging_approval_cached_png_is_safe(target_path):
        return (
            target_path
            if _packaging_approval_preview_source_fingerprint(file_path) == source_fingerprint
            else None
        )

    metadata = _packaging_approval_pdf_metadata(
        version,
        page_number=page_number,
        file_path=file_path,
        source_fingerprint=source_fingerprint,
    )
    if metadata is None:
        return None
    page_number = metadata.page_number
    target_path = _packaging_approval_preview_cache_path(
        version,
        file_path,
        page_number=page_number,
        cache_kind="thumbnail",
        cache_setting=max_axis,
        source_fingerprint=source_fingerprint,
    )
    if _packaging_approval_cached_png_is_safe(target_path):
        return (
            target_path
            if _packaging_approval_preview_source_fingerprint(file_path) == source_fingerprint
            else None
        )
    if target_path is None or shutil.which("pdftoppm") is None:
        return None

    max_points = max(metadata.page_size_points)
    dpi = int((max_axis * 72) / max(max_points, 1))
    dpi = max(24, min(96, dpi))
    PACKAGING_APPROVAL_PREVIEW_DIR.mkdir(parents=True, exist_ok=True)
    if not _packaging_approval_render_preview_png_atomic(
        file_path=file_path,
        target_path=target_path,
        page_number=page_number,
        dpi=dpi,
        timeout=45,
        source_fingerprint=source_fingerprint,
        max_axis=max_axis,
        render_max_axis=max_axis if max(metadata.page_size_points) * dpi / 72 > max_axis else None,
    ):
        return None
    if _packaging_approval_preview_source_fingerprint(file_path) != source_fingerprint:
        return None
    return target_path if _packaging_approval_cached_png_is_safe(target_path) else None


# 包装审批：处理相关业务逻辑，对应 packaging_approval_thumbnail_image_path。
def _packaging_approval_thumbnail_image_path(
    version: dict[str, object],
    *,
    page_number: int = 1,
    variant: str = PACKAGING_APPROVAL_THUMBNAIL_VARIANT_DEFAULT,
    batch_pages: bool = False,
) -> Path | None:
    variant = _packaging_approval_thumbnail_variant(variant)
    if variant is None:
        return None
    if not _packaging_approval_can_preview_version(version):
        return None
    file_path = _packaging_approval_version_path(version)
    if file_path is None or not file_path.exists():
        return None
    source_fingerprint = _packaging_approval_preview_source_fingerprint(file_path)
    if source_fingerprint is None:
        return None
    page_number = max(int(page_number or 1), 1)
    max_axis = PACKAGING_APPROVAL_THUMBNAIL_VARIANTS[variant]
    target_path = _packaging_approval_preview_cache_path(
        version,
        file_path,
        page_number=page_number,
        cache_kind="thumbnail",
        cache_setting=max_axis,
        source_fingerprint=source_fingerprint,
    )
    if _packaging_approval_cached_png_is_safe(target_path):
        return (
            target_path
            if _packaging_approval_preview_source_fingerprint(file_path) == source_fingerprint
            else None
        )

    if variant == "compact":
        if shutil.which("pdftoppm") is None:
            return None
        batch_lock_target = _packaging_approval_compact_thumbnail_batch_lock_target(
            version,
            max_axis=max_axis,
            source_fingerprint=source_fingerprint,
        )
        if batch_lock_target is not None:
            failure_marker_path = batch_lock_target.with_name(f"{batch_lock_target.name}.failed")
            with _packaging_approval_preview_render_lock(batch_lock_target) as acquired:
                if acquired:
                    if _packaging_approval_preview_source_fingerprint(file_path) != source_fingerprint:
                        return None
                    if _packaging_approval_cached_png_is_safe(target_path):
                        return target_path
                    if (
                        bool(batch_pages)
                        and page_number <= PACKAGING_APPROVAL_COMPACT_THUMBNAIL_BATCH_MAX_PAGES
                    ):
                        metadata = _packaging_approval_pdf_metadata(
                            version,
                            page_number=1,
                            file_path=file_path,
                            source_fingerprint=source_fingerprint,
                        )
                        if metadata is None:
                            return None
                        page_count = max(int(metadata.page_count or 1), 1)
                        page_number = min(page_number, page_count)
                        target_path = _packaging_approval_preview_cache_path(
                            version,
                            file_path,
                            page_number=page_number,
                            cache_kind="thumbnail",
                            cache_setting=max_axis,
                            source_fingerprint=source_fingerprint,
                        )
                        if target_path is None:
                            return None
                        if _packaging_approval_cached_png_is_safe(target_path):
                            return target_path

                        last_page = min(
                            page_count,
                            PACKAGING_APPROVAL_COMPACT_THUMBNAIL_BATCH_MAX_PAGES,
                        )
                        if last_page >= 2:
                            batch_failure_is_fresh = _packaging_approval_compact_batch_failure_marker_is_fresh(
                                failure_marker_path
                            )
                            if not batch_failure_is_fresh:
                                batch_rendered = _packaging_approval_render_compact_thumbnail_batch_atomic(
                                    version=version,
                                    file_path=file_path,
                                    last_page=last_page,
                                    max_axis=max_axis,
                                    source_fingerprint=source_fingerprint,
                                )
                                if batch_rendered:
                                    _packaging_approval_clear_compact_batch_failure(failure_marker_path)
                                else:
                                    _packaging_approval_mark_compact_batch_failure(failure_marker_path)
                            if _packaging_approval_preview_source_fingerprint(file_path) != source_fingerprint:
                                return None
                            if _packaging_approval_cached_png_is_safe(target_path):
                                return target_path

                        if not _packaging_approval_render_preview_png_atomic(
                            file_path=file_path,
                            target_path=target_path,
                            page_number=page_number,
                            dpi=96,
                            timeout=45,
                            source_fingerprint=source_fingerprint,
                            max_axis=max_axis,
                            render_max_axis=max_axis,
                        ):
                            return None
                        if _packaging_approval_preview_source_fingerprint(file_path) != source_fingerprint:
                            return None
                        return target_path if _packaging_approval_cached_png_is_safe(target_path) else None

                    return _packaging_approval_single_thumbnail_image_path(
                        version,
                        file_path=file_path,
                        page_number=page_number,
                        max_axis=max_axis,
                        source_fingerprint=source_fingerprint,
                    )

    return _packaging_approval_single_thumbnail_image_path(
        version,
        file_path=file_path,
        page_number=page_number,
        max_axis=max_axis,
        source_fingerprint=source_fingerprint,
    )


# 包装审批：处理相关业务逻辑，对应 packaging_approval_attachment_relpath。
def _packaging_approval_attachment_relpath(comment_id: int, original_name: str) -> str:
    safe_name = _safe_upload_name(Path(str(original_name or "attachment")).name)
    token = secrets.token_hex(6)
    return f"{int(comment_id)}/{token}_{safe_name}"


# 包装审批：处理相关业务逻辑，对应 packaging_approval_attachment_path。
def _packaging_approval_attachment_path(attachment: dict[str, object]) -> Path | None:
    relpath = str(attachment.get("stored_relpath") or "").strip()
    if not relpath:
        return None
    file_path = (PACKAGING_APPROVAL_ATTACHMENT_DIR / relpath).resolve()
    try:
        file_path.relative_to(PACKAGING_APPROVAL_ATTACHMENT_DIR.resolve())
    except Exception:
        return None
    return file_path


# 包装审批：处理相关业务逻辑，对应 packaging_approval_store_comment_attachments。
def _packaging_approval_store_comment_attachments(comment_id: int, uploads: list[object]) -> list[dict[str, object]]:
    saved: list[dict[str, object]] = []
    for upload in uploads:
        filename = str(getattr(upload, "filename", "") or "").strip()
        if not filename:
            continue
        original_name = _safe_upload_name(Path(filename).name)
        relpath = _packaging_approval_attachment_relpath(comment_id, original_name)
        target_path = PACKAGING_APPROVAL_ATTACHMENT_DIR / relpath
        target_path.parent.mkdir(parents=True, exist_ok=True)
        upload.save(target_path)
        _log_saved_upload(target_path, field_name="包装评论附件", original_name=filename)
        saved.append(
            add_packaging_approval_comment_attachment(
                _ensure_packaging_approval_db(),
                comment_id=comment_id,
                original_name=original_name,
                stored_relpath=relpath,
                mimetype=mimetypes.guess_type(str(target_path))[0] or "application/octet-stream",
                size_bytes=target_path.stat().st_size,
                uploaded_by_user_id=_current_user_id(),
            )
        )
    return saved


# 包装审批：处理相关业务逻辑，对应 packaging_approval_file_relpath。
def _packaging_approval_file_relpath(project_id: int, original_name: str) -> str:
    safe_name = _safe_upload_name(Path(str(original_name or "design.pdf")).name)
    token = secrets.token_hex(6)
    return f"{int(project_id)}/{token}_{safe_name}"


# 包装审批：处理相关业务逻辑，对应 packaging_approval_design_upload_info。
def _packaging_approval_design_upload_info(upload) -> dict[str, str]:
    filename = str(getattr(upload, "filename", "") or "").strip()
    if not filename:
        raise ValueError("请先上传包装设计稿文件。")
    original_name = _safe_upload_name(Path(filename).name)
    suffix = Path(original_name).suffix.lower()
    if suffix not in PACKAGING_APPROVAL_ALLOWED_EXTENSIONS:
        raise ValueError("包装设计稿版本只支持 PDF 或 AI 文件。")
    if not _packaging_approval_upload_has_pdf_payload(upload):
        if suffix == ".ai":
            raise ValueError("AI 文件需要在 Illustrator 保存时勾选 PDF Compatible File，并保持文字不转曲；否则网页无法预览和 AI 读取文字。")
        raise ValueError("这个 PDF 文件内容无法识别，请重新导出后再上传。")
    mimetype = PACKAGING_APPROVAL_AI_MIMETYPE if suffix == ".ai" else "application/pdf"
    return {
        "filename": filename,
        "original_name": original_name,
        "suffix": suffix,
        "mimetype": mimetype,
    }


# 包装审批：处理相关业务逻辑，对应 packaging_approval_pdf_upload_info。
def _packaging_approval_pdf_upload_info(upload) -> tuple[str, str]:
    info = _packaging_approval_design_upload_info(upload)
    return str(info["filename"]), str(info["original_name"])


# 包装审批：处理相关业务逻辑，对应 packaging_approval_store_design_upload。
def _packaging_approval_store_design_upload(project_id: int, upload, *, field_name: str = "包装设计稿文件") -> dict[str, object]:
    info = _packaging_approval_design_upload_info(upload)
    filename = str(info["filename"])
    original_name = str(info["original_name"])
    relpath = _packaging_approval_file_relpath(project_id, original_name)
    target_path = PACKAGING_APPROVAL_FILE_DIR / relpath
    target_path.parent.mkdir(parents=True, exist_ok=True)
    try:
        upload.save(target_path)
        if not _packaging_approval_has_pdf_payload(target_path):
            raise ValueError("上传后的文件内容无法识别，请重新导出 PDF 或 PDF 兼容 AI 后再上传。")
        size_bytes = target_path.stat().st_size
        _log_saved_upload(target_path, field_name=field_name, original_name=filename)
    except Exception:
        try:
            target_path.unlink(missing_ok=True)
        except Exception:
            pass
        raise
    return {
        "original_name": original_name,
        "stored_relpath": relpath,
        "mimetype": str(info["mimetype"]),
        "size_bytes": size_bytes,
    }


def _packaging_approval_remove_design_upload(project_id: int, file_info: dict[str, object]) -> None:
    """Delete a workflow upload only within its own bounded project folder."""
    relpath = Path(str(file_info.get("stored_relpath") or ""))
    if (
        not relpath.parts
        or relpath.is_absolute()
        or ".." in relpath.parts
        or relpath.parts[0] != str(int(project_id))
    ):
        raise RuntimeError("包装设计稿孤儿文件路径无效，已拒绝清理。")
    root = PACKAGING_APPROVAL_FILE_DIR.resolve()
    target_path = (root / relpath).resolve()
    try:
        target_path.relative_to(root)
    except ValueError as exc:
        raise RuntimeError("包装设计稿孤儿文件路径越界，已拒绝清理。") from exc
    target_path.unlink(missing_ok=True)


# 包装审批：处理相关业务逻辑，对应 packaging_approval_store_pdf_upload。
def _packaging_approval_store_pdf_upload(project_id: int, upload, *, field_name: str = "包装设计稿文件") -> dict[str, object]:
    return _packaging_approval_store_design_upload(project_id, upload, field_name=field_name)


# 包装审批：处理相关业务逻辑，对应 packaging_approval_marker_tool。
def _packaging_approval_marker_tool(value: object) -> str:
    tool = str(value or "pin").strip().lower()
    return tool if tool in PACKAGING_APPROVAL_MARKER_TOOL_LABELS else "pin"


# 包装审批：处理相关业务逻辑，对应 packaging_approval_marker_from_request。
def _packaging_approval_marker_from_request() -> tuple[float | None, float | None, float | None, float | None, int, str]:
    raw_x = str(request.form.get("marker_x") or "").strip()
    raw_y = str(request.form.get("marker_y") or "").strip()
    raw_x2 = str(request.form.get("marker_x2") or "").strip()
    raw_y2 = str(request.form.get("marker_y2") or "").strip()
    raw_page = str(request.form.get("marker_page") or request.form.get("page") or "1").strip()
    marker_tool = _packaging_approval_marker_tool(request.form.get("marker_tool"))
    try:
        marker_page = max(int(raw_page or "1"), 1)
    except Exception:
        marker_page = 1
    if not raw_x and not raw_y and not raw_x2 and not raw_y2:
        return None, None, None, None, marker_page, marker_tool
    if not raw_x or not raw_y:
        raise ValueError("请重新在稿件上点选标记位置。")
    if bool(raw_x2) != bool(raw_y2):
        raise ValueError("请重新拖选完整的标记区域。")
    try:
        marker_x = float(raw_x)
        marker_y = float(raw_y)
        marker_x2 = float(raw_x2) if raw_x2 else None
        marker_y2 = float(raw_y2) if raw_y2 else None
    except Exception as exc:
        raise ValueError("标记位置格式无效。") from exc
    if not (0 <= marker_x <= 100 and 0 <= marker_y <= 100):
        raise ValueError("标记位置超出稿件范围。")
    if marker_x2 is not None and marker_y2 is not None:
        if not (0 <= marker_x2 <= 100 and 0 <= marker_y2 <= 100):
            raise ValueError("标记区域超出稿件范围。")
        if abs(marker_x2 - marker_x) < 0.1 or abs(marker_y2 - marker_y) < 0.1:
            marker_x2 = None
            marker_y2 = None
    return (
        round(marker_x, 3),
        round(marker_y, 3),
        round(marker_x2, 3) if marker_x2 is not None else None,
        round(marker_y2, 3) if marker_y2 is not None else None,
        marker_page,
        marker_tool,
    )


# 包装审批：处理相关业务逻辑，对应 packaging_approval_next_version_label。
def _packaging_approval_next_version_label(project_id: int) -> str:
    versions = list_packaging_approval_versions(_ensure_packaging_approval_db(), project_id=project_id)
    return f"V{len(versions) + 1}"


# 包装审批：版本/时限/审核人视图已迁移到 portal_tools.packaging_approval.view_model。

# 包装审批：处理相关业务逻辑，对应 packaging_approval_refresh_status。
def _packaging_approval_refresh_status(project_id: int) -> dict[str, object] | None:
    project = get_packaging_approval_project(_ensure_packaging_approval_db(), project_id)
    if project is None:
        return None
    if project.get("archived_at") or project.get("deleted_at"):
        return project
    if str(project.get("status") or "") == "sent_to_customer":
        return project
    summary = _packaging_approval_decision_summary(project)
    next_status = "reviewing"
    if summary["has_revision"]:
        next_status = "needs_revision"
    elif summary["all_approved"]:
        next_status = "approved_internal"
    if str(project.get("status") or "") != next_status:
        project = update_packaging_approval_status(
            _ensure_packaging_approval_db(),
            project_id=project_id,
            status=next_status,
        )
    return project


def _packaging_product_can_read() -> bool:
    user = getattr(g, "auth_user", None)
    return bool(user and can_access_catalog_key(user, _official_catalog_key("changxiang_mirror"))
                and _can_access_feature("changxiang_mirror", user))


# 包装审批：项目卡片视图已迁移到 portal_tools.packaging_approval.view_model。

# 通用逻辑：处理相关业务逻辑，对应 packaging_ai_review_reference_view。
def _packaging_ai_review_reference_view(payload: object) -> dict[str, object]:
    reference = payload if isinstance(payload, dict) else {}
    rows: list[dict[str, object]] = []
    for item in list(reference.get("matched_rows") or [])[:12]:
        if not isinstance(item, dict):
            continue
        row = item.get("row") if isinstance(item.get("row"), dict) else {}
        rows.append(
            {
                "score": int(item.get("score") or 0),
                "reasons": [str(reason) for reason in list(item.get("reasons") or [])[:3]],
                "row_number": row.get("row_number") or "",
                "kmart_keycode": row.get("kmart_keycode") or "",
                "target_keycode": row.get("target_keycode") or "",
                "product_description": row.get("product_description") or "",
                "country": row.get("country") or "",
                "apn_label": row.get("apn_label") or "",
                "aus_price": row.get("aus_price") or "",
                "nz_price": row.get("nz_price") or "",
                "packaging_method": row.get("packaging_method") or "",
            }
        )
    status = str(reference.get("status") or "").strip() or "unknown"
    status_label = str(reference.get("status_label") or "").strip()
    if not status_label:
        status_label = {
            "matched": "已匹配基准行",
            "no_match": "未匹配到基准行",
            "not_uploaded": "未上传基准表",
        }.get(status, "基准表状态未知")
    return {
        "status": status,
        "status_label": status_label,
        "source_filename": str(reference.get("source_filename") or ""),
        "row_count": int(reference.get("row_count") or 0),
        "matched_count": len(list(reference.get("matched_rows") or [])),
        "matched_rows": rows,
        "match_summary": str(reference.get("match_summary") or ""),
    }


# 通用逻辑：处理相关业务逻辑，对应 packaging_ai_review_user_error。
def _packaging_ai_review_user_error(value: object) -> str:
    text = str(value or "").strip()
    if not text:
        return ""
    lowered = text.lower()
    if "tesseract" in lowered and ("timed out" in lowered or "timeout" in lowered or "command" in lowered):
        return "OCR 超时：这页稿件可能面积太大，或文字已经转曲成图形。请上传文字未转曲、PDF Compatible 的 AI / PDF 后重新预审。"
    if "pdftoppm" in lowered and ("timed out" in lowered or "timeout" in lowered or "command" in lowered):
        return "预览转图超时：稿件页面可能过大。请上传未转曲、带文字层的 PDF / AI 文件，或先拆分成更小页面。"
    return text


PACKAGING_AI_ANCHOR_CACHE: dict[tuple[int, int, int], list[dict[str, object]]] = {}


# 通用逻辑：处理相关业务逻辑，对应 packaging_ai_anchor_text。
def _packaging_ai_anchor_text(value: object) -> str:
    return re.sub(r"[^0-9a-zA-Z\u4e00-\u9fff]+", "", str(value or "").lower())


# 通用逻辑：处理相关业务逻辑，对应 packaging_ai_anchor_word_stats。
def _packaging_ai_anchor_word_stats(
    page: dict[str, object],
    matched_words: list[dict[str, object]],
) -> dict[str, float] | None:
    if not matched_words:
        return None
    page_width = max(float(page.get("width") or 1), 1)
    page_height = max(float(page.get("height") or 1), 1)
    x0 = min(float(word.get("x0") or 0) for word in matched_words)
    x1 = max(float(word.get("x1") or 0) for word in matched_words)
    top = min(float(word.get("top") or 0) for word in matched_words)
    bottom = max(float(word.get("bottom") or 0) for word in matched_words)
    width = max(0.0, x1 - x0)
    height = max(0.0, bottom - top)
    upright_count = sum(1 for word in matched_words if bool(word.get("upright", True)))
    return {
        "x0": x0,
        "x1": x1,
        "top": top,
        "bottom": bottom,
        "width": width,
        "height": height,
        "width_pct": (width / page_width) * 100,
        "height_pct": (height / page_height) * 100,
        "area": max(1.0, width) * max(1.0, height),
        "upright_ratio": upright_count / max(len(matched_words), 1),
    }


# 通用逻辑：处理相关业务逻辑，对应 packaging_ai_anchor_words_fit。
def _packaging_ai_anchor_words_fit(
    page: dict[str, object],
    matched_words: list[dict[str, object]],
) -> bool:
    stats = _packaging_ai_anchor_word_stats(page, matched_words)
    if not stats:
        return False
    width_pct = float(stats["width_pct"])
    height_pct = float(stats["height_pct"])
    if width_pct <= 0 or height_pct <= 0:
        return False
    if width_pct > 58 or height_pct > 24:
        return False
    if width_pct > 38 and height_pct < 4:
        return False
    if width_pct > 28 and height_pct > 16:
        return False
    return True


# 通用逻辑：处理相关业务逻辑，对应 packaging_ai_anchor_from_words。
def _packaging_ai_anchor_from_words(
    page: dict[str, object],
    matched_words: list[dict[str, object]],
    *,
    pad_x_pct: float = 0.8,
    pad_y_pct: float = 1.0,
) -> dict[str, object] | None:
    stats = _packaging_ai_anchor_word_stats(page, matched_words)
    if not stats:
        return None
    page_width = max(float(page.get("width") or 1), 1)
    page_height = max(float(page.get("height") or 1), 1)
    x0 = float(stats["x0"])
    x1 = float(stats["x1"])
    top = float(stats["top"])
    bottom = float(stats["bottom"])
    content_pad_x = ((x1 - x0) / page_width) * 100 * 0.08
    content_pad_y = ((bottom - top) / page_height) * 100 * 0.35
    pad_x = max(pad_x_pct, content_pad_x)
    pad_y = max(pad_y_pct, content_pad_y)
    left = max(0, (x0 / page_width) * 100 - pad_x)
    right = min(100, (x1 / page_width) * 100 + pad_x)
    y_top = max(0, (top / page_height) * 100 - pad_y)
    y_bottom = min(100, (bottom / page_height) * 100 + pad_y)
    return {
        "page": int(page.get("page") or 1),
        "x": round(left, 3),
        "y": round(y_top, 3),
        "x2": round(max(right, left + 1), 3),
        "y2": round(max(y_bottom, y_top + 1), 3),
    }


# 通用逻辑：处理相关业务逻辑，对应 packaging_ai_issue_anchor_candidates。
def _packaging_ai_issue_anchor_candidates(issue: dict[str, object]) -> list[str]:
    candidates: list[str] = []
    for value in (issue.get("evidence"), issue.get("title"), issue.get("suggestion")):
        text = str(value or "").strip()
        if not text:
            continue
        for pattern in (r"'([^']{3,160})'", r'"([^"]{3,160})"', r"‘([^’]{3,160})’", r"“([^”]{3,160})”"):
            candidates.extend(match.strip() for match in re.findall(pattern, text) if match.strip())
        candidates.append(text)
        text_upper = text.upper()
        for keyword in ("WARNING", "CAUTION", "CARE INSTRUCTIONS", "SPOT CLEAN", "KEEP AWAY", "APN"):
            if keyword in text_upper:
                candidates.append(keyword)
    seen: set[str] = set()
    result: list[str] = []
    for candidate in candidates:
        tokens = re.findall(r"[A-Za-z0-9]+|[\u4e00-\u9fff]", candidate)
        if len(tokens) >= 6:
            for window in (8, 6, 4):
                if len(tokens) < window:
                    continue
                step = max(1, window // 2)
                for start in range(0, min(len(tokens) - window + 1, 16), step):
                    snippet = " ".join(tokens[start:start + window])
                    normalized_snippet = _packaging_ai_anchor_text(snippet)
                    if len(normalized_snippet) >= 6 and normalized_snippet not in seen:
                        seen.add(normalized_snippet)
                        result.append(snippet)
        normalized = _packaging_ai_anchor_text(candidate)
        if len(normalized) < 3 or normalized in seen:
            continue
        seen.add(normalized)
        result.append(candidate)
    return result


# 通用逻辑：处理相关业务逻辑，对应 packaging_ai_candidate_token_anchor。
def _packaging_ai_candidate_token_anchor(page: dict[str, object], candidate: str) -> dict[str, object] | None:
    words = [word for word in list(page.get("words") or []) if isinstance(word, dict)]
    tokens = [
        _packaging_ai_anchor_text(token)
        for token in re.findall(r"[A-Za-z0-9]+|[\u4e00-\u9fff]", str(candidate or ""))
    ]
    tokens = [token for token in tokens if token]
    if len(tokens) < 2:
        return None
    normalized_words = [str(word.get("normalized") or "") for word in words]
    matches: list[tuple[float, float, float, float, list[dict[str, object]]]] = []
    for start in range(0, len(normalized_words) - len(tokens) + 1):
        if normalized_words[start:start + len(tokens)] != tokens:
            continue
        matched_words = words[start:start + len(tokens)]
        if not _packaging_ai_anchor_words_fit(page, matched_words):
            continue
        stats = _packaging_ai_anchor_word_stats(page, matched_words)
        if not stats:
            continue
        matches.append(
            (
                0 if float(stats["upright_ratio"]) >= 0.65 else 1,
                float(stats["area"]),
                float(stats["height"]),
                float(stats["top"]),
                matched_words,
            )
        )
    if not matches:
        return None
    matches.sort(key=lambda item: (item[0], item[1], item[2], item[3]))
    return _packaging_ai_anchor_from_words(page, matches[0][4])


# 通用逻辑：处理相关业务逻辑，对应 packaging_ai_price_anchor。
def _packaging_ai_price_anchor(page: dict[str, object], issue_text: str) -> dict[str, object] | None:
    if not re.search(r"\$|价格|price|AUS|NZ", issue_text, flags=re.IGNORECASE):
        return None
    price_numbers = [
        match.replace(",", "")
        for match in re.findall(r"\$\s*([0-9]+(?:[.,][0-9]+)?)", issue_text)
    ]
    if not price_numbers:
        price_numbers = [
            match.replace(",", "")
            for match in re.findall(r"\b([0-9]{1,3}(?:[.,][0-9]+)?)\b", issue_text)
        ][:4]
    price_numbers = [re.sub(r"\D+", "", value) for value in price_numbers if re.sub(r"\D+", "", value)]
    if not price_numbers:
        return None
    words = [word for word in list(page.get("words") or []) if isinstance(word, dict)]
    price_words: list[dict[str, object]] = []
    for word in words:
        text = str(word.get("text") or "")
        normalized_digits = re.sub(r"\D+", "", text)
        if not normalized_digits or normalized_digits not in price_numbers:
            continue
        if "$" in text or text.strip() in {f"${value}" for value in price_numbers}:
            price_words.append(word)
    if not price_words:
        return None
    row_groups: list[list[dict[str, object]]] = []
    for word in sorted(price_words, key=lambda item: (float(item.get("top") or 0), float(item.get("x0") or 0))):
        top = float(word.get("top") or 0)
        for group in row_groups:
            group_top = sum(float(item.get("top") or 0) for item in group) / max(len(group), 1)
            if abs(group_top - top) <= 42:
                group.append(word)
                break
        else:
            row_groups.append([word])
    if not row_groups:
        return None
    expected = set(price_numbers)
    best_group = max(
        row_groups,
        key=lambda group: (
            len({re.sub(r"\D+", "", str(word.get("text") or "")) for word in group} & expected),
            len(group),
            -min(float(word.get("top") or 0) for word in group),
        ),
    )
    return _packaging_ai_anchor_from_words(page, best_group, pad_x_pct=1.4, pad_y_pct=1.2)


# 通用逻辑：处理相关业务逻辑，对应 packaging_ai_digits_anchor。
def _packaging_ai_digits_anchor(page: dict[str, object], digit_sequence: str) -> dict[str, object] | None:
    digits = re.sub(r"\D+", "", digit_sequence)
    if len(digits) < 8:
        return None
    words = [word for word in list(page.get("words") or []) if isinstance(word, dict)]
    combined = ""
    spans: list[tuple[int, int, int]] = []
    for index, word in enumerate(words):
        normalized_digits = re.sub(r"\D+", "", str(word.get("text") or ""))
        if not normalized_digits:
            continue
        start = len(combined)
        combined += normalized_digits
        spans.append((start, len(combined), index))
    if not combined:
        return None
    for candidate in (digits, digits[::-1]):
        match_start = combined.find(candidate)
        if match_start < 0 and len(candidate) > 11:
            match_start = combined.find(candidate[:11])
            match_length = 11
        else:
            match_length = len(candidate)
        if match_start < 0:
            continue
        match_end = match_start + match_length
        matched_indexes = [index for start, end, index in spans if end > match_start and start < match_end]
        if matched_indexes:
            return _packaging_ai_anchor_from_words(page, [words[index] for index in matched_indexes], pad_x_pct=1.2, pad_y_pct=1.2)
    return None


# 通用逻辑：处理相关业务逻辑，对应 packaging_ai_barcode_cluster_anchor。
def _packaging_ai_barcode_cluster_anchor(page: dict[str, object]) -> dict[str, object] | None:
    words = [word for word in list(page.get("words") or []) if isinstance(word, dict)]
    kt_words = [
        word
        for word in words
        if str(word.get("text") or "").strip().upper().rstrip(":") in {"K", "T"}
    ]
    if not kt_words:
        return None
    clusters: list[list[dict[str, object]]] = []
    for word in sorted(kt_words, key=lambda item: (float(item.get("top") or 0), float(item.get("x0") or 0))):
        x0 = float(word.get("x0") or 0)
        top = float(word.get("top") or 0)
        cluster = [
            other
            for other in words
            if abs(float(other.get("top") or 0) - top) <= 46
            and abs(float(other.get("x0") or 0) - x0) <= 180
        ]
        has_k = any(str(item.get("text") or "").strip().upper().rstrip(":") == "K" for item in cluster)
        has_t = any(str(item.get("text") or "").strip().upper().rstrip(":") == "T" for item in cluster)
        if has_k and has_t:
            clusters.append(cluster)
    if not clusters:
        return None
    page_width = max(float(page.get("width") or 1), 1)
    page_height = max(float(page.get("height") or 1), 1)
    cluster = max(
        clusters,
        key=lambda group: (
            min(float(word.get("top") or 0) for word in group),
            min(float(word.get("x0") or 0) for word in group),
        ),
    )
    x0 = min(float(word.get("x0") or 0) for word in cluster)
    x1 = max(float(word.get("x1") or 0) for word in cluster)
    top = min(float(word.get("top") or 0) for word in cluster)
    bottom = max(float(word.get("bottom") or 0) for word in cluster)
    left = max(0, ((x0 - 120) / page_width) * 100)
    right = min(100, ((x1 + 330) / page_width) * 100)
    y_top = max(0, ((top - 80) / page_height) * 100)
    y_bottom = min(100, ((bottom + 260) / page_height) * 100)
    return {
        "page": int(page.get("page") or 1),
        "x": round(left, 3),
        "y": round(y_top, 3),
        "x2": round(max(right, left + 4), 3),
        "y2": round(max(y_bottom, y_top + 4), 3),
    }


# 通用逻辑：处理相关业务逻辑，对应 packaging_ai_special_issue_anchor。
def _packaging_ai_special_issue_anchor(
    page: dict[str, object],
    issue_text: str,
) -> dict[str, object] | None:
    issue_text_upper = issue_text.upper()
    if any(keyword in issue_text_upper for keyword in ("APN", "BARCODE", "条码")):
        for digits in re.findall(r"\d[-0-9\s/\\]{7,}\d", issue_text):
            if not re.search(r"\d{8,}", digits):
                continue
            anchor = _packaging_ai_digits_anchor(page, digits)
            if anchor:
                return anchor
        anchor = _packaging_ai_barcode_cluster_anchor(page)
        if anchor:
            return anchor
    if re.search(r"\$|价格|PRICE|AUS|NZ", issue_text, flags=re.IGNORECASE):
        anchor = _packaging_ai_price_anchor(page, issue_text)
        if anchor:
            return anchor
    return None


# 通用逻辑：处理相关业务逻辑，对应 packaging_ai_words_for_version。
def _packaging_ai_words_for_version(version: dict[str, object] | None) -> list[dict[str, object]]:
    if not version:
        return []
    file_path = _packaging_approval_version_path(version)
    if file_path is None or not file_path.exists() or not _packaging_approval_has_pdf_payload(file_path):
        return []
    version_id = int(version.get("id") or 0)
    stat = file_path.stat()
    cache_key = (version_id, int(stat.st_mtime_ns), int(stat.st_size))
    cached = PACKAGING_AI_ANCHOR_CACHE.get(cache_key)
    if cached is not None:
        return cached
    try:
        import pdfplumber
    except Exception:
        return []
    pages: list[dict[str, object]] = []
    try:
        with pdfplumber.open(str(file_path)) as pdf:
            for page_index, page in enumerate(pdf.pages, start=1):
                page_words: list[dict[str, object]] = []
                try:
                    raw_words = page.extract_words(x_tolerance=1.5, y_tolerance=3) or []
                except Exception:
                    raw_words = []
                for word in raw_words:
                    text = str(word.get("text") or "").strip()
                    normalized = _packaging_ai_anchor_text(text)
                    if not normalized:
                        continue
                    page_words.append(
                        {
                            "text": text,
                            "normalized": normalized,
                            "x0": float(word.get("x0") or 0),
                            "x1": float(word.get("x1") or 0),
                            "top": float(word.get("top") or 0),
                            "bottom": float(word.get("bottom") or 0),
                            "upright": bool(word.get("upright", True)),
                            "direction": str(word.get("direction") or ""),
                        }
                    )
                pages.append(
                    {
                        "page": page_index,
                        "width": float(page.width or 1),
                        "height": float(page.height or 1),
                        "words": page_words,
                    }
                )
    except Exception:
        pages = []
    PACKAGING_AI_ANCHOR_CACHE.clear()
    PACKAGING_AI_ANCHOR_CACHE[cache_key] = pages
    return pages


# 通用逻辑：处理相关业务逻辑，对应 packaging_ai_find_anchor_in_page。
def _packaging_ai_find_anchor_in_page(page: dict[str, object], candidate: str) -> dict[str, object] | None:
    words = [word for word in list(page.get("words") or []) if isinstance(word, dict)]
    if not words:
        return None
    token_anchor = _packaging_ai_candidate_token_anchor(page, candidate)
    if token_anchor:
        return token_anchor
    normalized_candidate = _packaging_ai_anchor_text(candidate)
    if len(normalized_candidate) < 3:
        return None
    combined = ""
    spans: list[tuple[int, int, int]] = []
    for index, word in enumerate(words):
        normalized = str(word.get("normalized") or "")
        if not normalized:
            continue
        start = len(combined)
        combined += normalized
        spans.append((start, len(combined), index))
    if not combined:
        return None
    match_start = combined.find(normalized_candidate)
    match_length = len(normalized_candidate)
    if match_start < 0 and len(normalized_candidate) > 24:
        match_length = min(len(normalized_candidate), 48)
        match_start = combined.find(normalized_candidate[:match_length])
    if match_start < 0:
        return None
    match_end = match_start + match_length
    matched_indexes = [index for start, end, index in spans if end > match_start and start < match_end]
    if not matched_indexes:
        return None
    matched_words = [words[index] for index in matched_indexes]
    if not _packaging_ai_anchor_words_fit(page, matched_words):
        return None
    return _packaging_ai_anchor_from_words(page, matched_words, pad_x_pct=0.8, pad_y_pct=0.8)


# 通用逻辑：处理相关业务逻辑，对应 packaging_ai_issue_anchor。
def _packaging_ai_issue_anchor(
    issue: dict[str, object],
    *,
    version: dict[str, object] | None,
) -> dict[str, object]:
    pages = _packaging_ai_words_for_version(version)
    if not pages:
        return {}
    try:
        issue_page = int(issue.get("page") or 0)
    except Exception:
        issue_page = 0
    search_pages = [page for page in pages if int(page.get("page") or 0) == issue_page] if issue_page else []
    search_pages.extend(page for page in pages if page not in search_pages)
    issue_text = " ".join(str(issue.get(key) or "") for key in ("title", "evidence", "suggestion"))
    for page in search_pages:
        anchor = _packaging_ai_special_issue_anchor(page, issue_text)
        if anchor:
            return anchor
    for candidate in _packaging_ai_issue_anchor_candidates(issue):
        for page in search_pages:
            anchor = _packaging_ai_find_anchor_in_page(page, candidate)
            if anchor:
                return anchor
    issue_text_upper = issue_text.upper()
    if "WARNING" in issue_text_upper or "CAUTION" in issue_text_upper or "警告" in issue_text:
        for page in search_pages:
            anchor = _packaging_ai_find_anchor_in_page(page, "CARE INSTRUCTIONS")
            if anchor:
                anchor = dict(anchor)
                anchor["y2"] = max(0, float(anchor.get("y") or 0) - 1.5)
                anchor["y"] = max(0, float(anchor.get("y") or 0) - 8)
                return anchor
    if issue_page:
        return {"page": issue_page}
    return {}


# 通用逻辑：处理相关业务逻辑，对应 packaging_ai_issue_key。
def _packaging_ai_issue_key(index: int, issue: dict[str, object]) -> str:
    key_payload = {
        "index": index,
        "severity": str(issue.get("severity") or ""),
        "category": str(issue.get("category") or ""),
        "page": str(issue.get("page") or ""),
        "title": str(issue.get("title") or ""),
        "evidence": str(issue.get("evidence") or ""),
        "suggestion": str(issue.get("suggestion") or ""),
    }
    digest = hashlib.sha1(json.dumps(key_payload, ensure_ascii=False, sort_keys=True).encode("utf-8")).hexdigest()[:12]
    return f"issue-{index + 1}-{digest}"


# 通用逻辑：处理相关业务逻辑，对应 packaging_ai_visible_risk_level。
def _packaging_ai_visible_risk_level(issue_views: list[dict[str, object]], fallback: str) -> str:
    if not issue_views:
        return "ok"
    severity_order = {"high": 3, "medium": 2, "low": 1}
    highest = max((severity_order.get(str(issue.get("severity") or "low"), 1) for issue in issue_views), default=1)
    for severity, rank in severity_order.items():
        if rank == highest:
            return severity
    return fallback if fallback in PACKAGING_AI_REVIEW_RISK_LABELS else "medium"


# 包装审批：处理相关业务逻辑，对应 packaging_approval_ai_review_view。
def _packaging_approval_ai_review_view(
    review: dict[str, object] | None,
    *,
    version: dict[str, object] | None = None,
) -> dict[str, object] | None:
    if not review:
        return None
    if version is None:
        try:
            version_id = int(review.get("version_id") or 0)
            version = get_packaging_approval_version(_ensure_packaging_approval_db(), version_id) if version_id else None
        except Exception:
            version = None
    result_payload: dict[str, object] = {}
    parsed_payload: dict[str, object] = {}
    raw_result = str(review.get("result_json") or "{}")
    try:
        parsed = json.loads(raw_result)
        if isinstance(parsed, dict):
            parsed_payload = parsed
            result_payload = normalize_ai_review_payload(parsed)
    except Exception:
        result_payload = normalize_ai_review_payload({})
    if (parsed_payload.get("product_context") or {}).get("status") == "linked" and not _packaging_product_can_read():
        message = "本次预审包含畅想产品资料，需要畅想镜像读取权限才能查看。"
        parsed_payload = {"product_context": {"status": "denied", "message": message}}
        result_payload = normalize_ai_review_payload({"summary": message, "risk_level": "medium", "limitations": [message]})
        review = {**review, "result_json": "{}", "raw_response": "", "summary": message, "issue_count": 0, "risk_level": "medium"}
    issues = list(result_payload.get("issues") or [])
    checks = list(result_payload.get("checks") or [])
    limitations = [_packaging_ai_review_user_error(item) for item in list(result_payload.get("limitations") or [])]
    limitations = [item for item in limitations if item]
    review_id = int(review.get("id") or 0)
    ignored_issue_keys: set[str] = set()
    if review_id:
        try:
            ignored_issue_keys = {
                str(item.get("issue_key") or "")
                for item in list_packaging_approval_ai_review_ignores(_ensure_packaging_approval_db(), review_id=review_id)
                if str(item.get("issue_key") or "")
            }
        except Exception:
            ignored_issue_keys = set()
    check_views: list[dict[str, object]] = []
    for check in checks:
        if not isinstance(check, dict):
            continue
        status_value = str(check.get("status") or "not_checked").strip().lower()
        if status_value not in PACKAGING_AI_REVIEW_CHECK_STATUS_LABELS:
            status_value = "not_checked"
        check_views.append(
            {
                **check,
                "status": status_value,
                "status_label": PACKAGING_AI_REVIEW_CHECK_STATUS_LABELS.get(status_value, "未能确认"),
            }
        )
    correct_checks = [check for check in check_views if str(check.get("status") or "") == "pass"]
    issue_views: list[dict[str, object]] = []
    total_issue_count = 0
    ignored_issue_count = 0
    for index, issue in enumerate(issues):
        if not isinstance(issue, dict):
            continue
        total_issue_count += 1
        severity = str(issue.get("severity") or "low").strip().lower()
        if severity not in PACKAGING_AI_REVIEW_SEVERITY_LABELS:
            severity = "low"
        category = str(issue.get("category") or "other").strip().lower()
        issue_key = _packaging_ai_issue_key(index, issue)
        if issue_key in ignored_issue_keys:
            ignored_issue_count += 1
            continue
        issue_views.append(
            {
                **issue,
                "issue_key": issue_key,
                "severity": severity,
                "severity_label": PACKAGING_AI_REVIEW_SEVERITY_LABELS.get(severity, "低风险"),
                "category": category,
                "category_label": PACKAGING_AI_REVIEW_CATEGORY_LABELS.get(category, "其他"),
                "anchor": _packaging_ai_issue_anchor(issue, version=version),
            }
        )
    risk_level = str(review.get("risk_level") or result_payload.get("risk_level") or "ok").strip().lower()
    if risk_level not in PACKAGING_AI_REVIEW_RISK_LABELS:
        risk_level = "medium" if issue_views else "ok"
    risk_level = _packaging_ai_visible_risk_level(issue_views, risk_level)
    status = str(review.get("status") or "").strip().lower() or "success"
    error_message = _packaging_ai_review_user_error(review.get("error_message"))
    return {
        **review,
        "error_message": error_message,
        "status": status,
        "status_label": PACKAGING_AI_REVIEW_STATUS_LABELS.get(status, status or "未知"),
        "risk_level": risk_level,
        "risk_label": PACKAGING_AI_REVIEW_RISK_LABELS.get(risk_level, "需复核"),
        "summary": str(review.get("summary") or result_payload.get("summary") or "").strip(),
        "issues": issue_views,
        "checks": check_views,
        "correct_checks": correct_checks,
        "correct_count": len(correct_checks),
        "limitations": limitations,
        "reference": _packaging_ai_review_reference_view(parsed_payload.get("reference")),
        "product_context": parsed_payload.get("product_context") or {},
        "issue_count": len(issue_views),
        "total_issue_count": total_issue_count or int(review.get("issue_count") or 0),
        "ignored_issue_count": ignored_issue_count,
        "ignore_route": url_for(
            "ignore_packaging_approval_ai_review_issue_route",
            project_id=int(review.get("project_id") or 0),
            review_id=review_id,
        ) if review_id and review.get("project_id") else "",
        "is_success": status == "success",
        "is_failed": status == "failed",
    }


# 包装审批：处理相关业务逻辑，对应 packaging_approval_check_view。
def _packaging_approval_check_view(
    project_view: dict[str, object],
    selected_version: dict[str, object] | None,
    comments: list[dict[str, object]],
    ai_review: dict[str, object] | None = None,
) -> dict[str, object]:
    summary = project_view.get("summary") or {}
    roles = list(summary.get("roles") or [])
    participants_by_role = project_view.get("participants_by_role") or {}
    assigned_role_keys = _packaging_approval_assigned_review_role_keys(participants_by_role)
    review_scope_label = str(project_view.get("review_scope_label") or _packaging_approval_review_scope_label(assigned_role_keys))
    pending_roles = [str(role.get("label") or role.get("key") or "") for role in roles if role.get("is_pending")]
    revision_roles = [str(role.get("label") or role.get("key") or "") for role in roles if role.get("needs_revision")]
    top_level_comments = [comment for comment in comments if not comment.get("parent_comment_id")]
    unresolved_comments = [comment for comment in top_level_comments if not comment.get("is_resolved")]
    starred_comments = [comment for comment in top_level_comments if comment.get("is_starred")]
    page_count = max(int((selected_version or {}).get("page_count") or 0), 0)
    version_label = str((selected_version or {}).get("version_label") or "无版本")
    file_label = _packaging_approval_version_file_label(selected_version)
    ai_issue_count = int((ai_review or {}).get("issue_count") or 0)

    items: list[dict[str, str]] = []

    if selected_version and page_count > 0:
        items.append(
            {
                "level": "ok",
                "icon": "file-check-2",
                "title": f"{file_label} 版本可预览",
                "message": f"{version_label} · {page_count} 页，当前页面预览已生成。",
            }
        )
    else:
        items.append(
            {
                "level": "todo",
                "icon": "file-warning",
                "title": "还没有可检查的设计稿",
                "message": "先由设计上传 PDF，或保存了 PDF 兼容内容且文字未转曲的 AI 文件。",
            }
        )

    if not assigned_role_keys:
        items.append(
            {
                "level": "todo",
                "icon": "user-plus",
                "title": "还没有指定内部接收人",
                "message": "至少选择一个需要参与审核的部门人员。",
            }
        )
    else:
        items.append(
            {
                "level": "ok",
                "icon": "users-round",
                "title": "内部接收人已指定",
                "message": "已指定：" + review_scope_label,
            }
        )

    if revision_roles:
        items.append(
            {
                "level": "warn",
                "icon": "pencil",
                "title": "有部门要求修改",
                "message": "需要修改：" + "、".join(revision_roles),
            }
        )
    elif pending_roles:
        items.append(
            {
                "level": "todo",
                "icon": "circle",
                "title": "还有部门未确认",
                "message": "待确认：" + "、".join(pending_roles),
            }
        )
    elif summary.get("all_approved"):
        items.append(
            {
                "level": "ok",
                "icon": "badge-check",
                "title": "内部确认已完成",
                "message": f"{review_scope_label}已确认通过，可标记内部完成。",
            }
        )
    else:
        items.append(
            {
                "level": "todo",
                "icon": "circle",
                "title": "等待内部确认",
                "message": f"当前版本还没有完成{review_scope_label}确认。",
            }
        )

    if unresolved_comments:
        items.append(
            {
                "level": "todo",
                "icon": "message-circle-warning",
                "title": "还有未解决评论",
                "message": f"{len(unresolved_comments)} 条顶层评论未 Resolve，先处理后再定稿更稳。",
            }
        )
    else:
        items.append(
            {
                "level": "ok",
                "icon": "message-circle-check",
                "title": "评论已闭环",
                "message": "当前没有未解决的顶层评论。",
            }
        )

    if not selected_version:
        items.append(
            {
                "level": "todo",
                "icon": "bot",
                "title": "AI 预审等待设计稿",
                "message": "上传版本后才能运行 AI 文字预审。",
            }
        )
    elif not ai_review:
        items.append(
            {
                "level": "todo",
                "icon": "bot",
                "title": "AI 预审未运行",
                "message": "可用 AI 检查中英文拼写、编号、单位和 OCR 疑似错误。",
            }
        )
    elif ai_review.get("is_failed"):
        items.append(
            {
                "level": "warn",
                "icon": "bot-off",
                "title": "AI 预审失败",
                "message": str(ai_review.get("error_message") or "查看下方 AI 预审结果中的失败原因。"),
            }
        )
    elif ai_issue_count:
        items.append(
            {
                "level": "warn",
                "icon": "bot-message-square",
                "title": f"AI 发现 {ai_issue_count} 个文字问题",
                "message": str(ai_review.get("summary") or "请查看下方预审明细，人工复核后再定稿。"),
            }
        )
    else:
        items.append(
            {
                "level": "ok",
                "icon": "bot-message-square",
                "title": "AI 预审未发现明显文字问题",
                "message": str(ai_review.get("summary") or "AI 文字预审没有发现需要立即处理的问题。"),
            }
        )

    issue_count = sum(1 for item in items if item["level"] in {"todo", "warn"})
    return {
        "level": "ok" if issue_count == 0 else ("warn" if any(item["level"] == "warn" for item in items) else "todo"),
        "summary_label": "检查通过" if issue_count == 0 else f"{issue_count} 项需要处理",
        "summary_text": "这个稿件已经具备内部完成条件。" if issue_count == 0 else "按下面的检查项处理后，再进入内部完成会更稳。",
        "items": items,
        "stats": [
            {"label": "页数", "value": str(page_count or "—")},
            {"label": "评论", "value": str(len(top_level_comments))},
            {"label": "未解决", "value": str(len(unresolved_comments))},
            {"label": "收藏", "value": str(len(starred_comments))},
            {"label": "AI问题", "value": str(ai_issue_count) if ai_review else "—"},
        ],
    }


# 包装审批：处理相关业务逻辑，对应 packaging_approval_detail_view。
def _packaging_approval_detail_view(project_id: int) -> dict[str, object] | None:
    project = get_packaging_approval_project(_ensure_packaging_approval_db(), project_id)
    if project is None:
        return None
    project_view = _packaging_approval_project_view(project)
    raw_versions = list_packaging_approval_versions(_ensure_packaging_approval_db(), project_id=project_id)
    try:
        requested_version_id = int(str(request.args.get("version_id") or "").strip())
    except Exception:
        requested_version_id = 0
    current_version_id = int(project_view["current_version_id"]) if project_view.get("current_version_id") else None
    versions, selected_version_id = _packaging_approval_version_views(
        raw_versions,
        current_version_id=current_version_id,
        requested_version_id=requested_version_id,
    )
    version_lookup = {int(version["id"]): version for version in versions}
    selected_version = version_lookup.get(int(selected_version_id or 0)) if selected_version_id else None
    try:
        requested_page = int(str(request.args.get("page") or "1").strip())
    except Exception:
        requested_page = 1
    selected_page_count = max(int((selected_version or {}).get("page_count") or 1), 1)
    selected_page_number = min(max(requested_page, 1), selected_page_count)
    bookmarked_pages: set[int] = set()
    if selected_version_id:
        bookmarked_pages = {
            int(item.get("page_number") or 0)
            for item in list_packaging_approval_page_bookmarks(
                _ensure_packaging_approval_db(),
                project_id=project_id,
                version_id=int(selected_version_id),
                user_id=_current_user_id(),
            )
        }
    selected_page_image_route = ""
    if selected_version and selected_version.get("page_image_route"):
        selected_page_image_route = url_for(
            "preview_packaging_approval_version_image",
            version_id=selected_version["id"],
            page=selected_page_number,
            dpi=PACKAGING_APPROVAL_PREVIEW_DEFAULT_DPI,
        )
    selected_page_routes = [
        {
            "page": page_number,
            "image_route": url_for("preview_packaging_approval_version_image", version_id=selected_version["id"], page=page_number)
            if selected_version and selected_version.get("page_image_route")
            else "",
            "thumbnail_route": url_for(
                "preview_packaging_approval_version_thumbnail",
                version_id=selected_version["id"],
                page=page_number,
                variant="compact",
                batch=1,
            )
            if selected_version and selected_version.get("thumbnail_route")
            else "",
            "view_route": url_for(
                "packaging_approval_project_detail",
                project_id=project_id,
                version_id=selected_version["id"],
                page=page_number,
            )
            if selected_version
            else "",
            "is_bookmarked": page_number in bookmarked_pages,
        }
        for page_number in range(1, selected_page_count + 1)
    ]
    comments = list_packaging_approval_comments(_ensure_packaging_approval_db(), project_id=project_id)
    attachments_by_comment: dict[int, list[dict[str, object]]] = {}
    for attachment in list_packaging_approval_comment_attachments(_ensure_packaging_approval_db(), project_id=project_id):
        comment_id = int(attachment.get("comment_id") or 0)
        attachments_by_comment.setdefault(comment_id, []).append(
            {
                **attachment,
                "size_label": _format_storage_bytes(attachment.get("size_bytes")),
                "download_route": url_for("download_packaging_approval_comment_attachment", attachment_id=attachment["id"]),
            }
        )
    comment_views: list[dict[str, object]] = []
    version_labels = {int(version["id"]): str(version.get("version_label") or f"V{version['id']}") for version in versions}
    marker_numbers_by_comment_id: dict[int, int] = {}
    marker_counters_by_version: dict[int, int] = {}
    for comment in sorted(
        comments,
        key=lambda item: (float(item.get("created_at") or 0), int(item.get("id") or 0)),
    ):
        if comment.get("parent_comment_id") not in {None, ""}:
            continue
        if comment.get("marker_x") is None or comment.get("marker_y") is None:
            continue
        comment_id = int(comment.get("id") or 0)
        version_key = int(comment.get("version_id") or 0)
        marker_counters_by_version[version_key] = marker_counters_by_version.get(version_key, 0) + 1
        marker_numbers_by_comment_id[comment_id] = marker_counters_by_version[version_key]
    for comment in comments:
        role_key = str(comment.get("role_key") or "")
        version_id = comment.get("version_id")
        comment_id = int(comment.get("id") or 0)
        marker_x = comment.get("marker_x")
        marker_y = comment.get("marker_y")
        marker_x2 = comment.get("marker_x2")
        marker_y2 = comment.get("marker_y2")
        marker_page = max(int(comment.get("marker_page") or 1), 1)
        marker_tool = _packaging_approval_marker_tool(comment.get("marker_tool"))
        has_marker = marker_x is not None and marker_y is not None
        has_marker_area = has_marker and marker_x2 is not None and marker_y2 is not None
        marker_left = marker_top = marker_width = marker_height = None
        if has_marker_area:
            marker_left = min(float(marker_x), float(marker_x2))
            marker_top = min(float(marker_y), float(marker_y2))
            marker_width = max(0.4, abs(float(marker_x2) - float(marker_x)))
            marker_height = max(0.4, abs(float(marker_y2) - float(marker_y)))
        marker_number = marker_numbers_by_comment_id.get(comment_id)
        marker_visible = bool(
            has_marker
            and selected_version_id
            and version_id
            and int(version_id) == int(selected_version_id)
            and marker_page == selected_page_number
        )
        comment_views.append(
            {
                **comment,
                "role_label": _packaging_approval_role_label(role_key) if role_key else "留言",
                "version_label": version_labels.get(int(version_id), "") if version_id else "",
                "marker_x": float(marker_x) if marker_x is not None else None,
                "marker_y": float(marker_y) if marker_y is not None else None,
                "marker_x2": float(marker_x2) if marker_x2 is not None else None,
                "marker_y2": float(marker_y2) if marker_y2 is not None else None,
                "marker_page": marker_page,
                "marker_tool": marker_tool,
                "marker_tool_label": PACKAGING_APPROVAL_MARKER_TOOL_LABELS.get(marker_tool, "红笔"),
                "marker_tool_glyph": PACKAGING_APPROVAL_MARKER_TOOL_GLYPHS.get(marker_tool, ""),
                "has_marker": has_marker,
                "has_marker_area": has_marker_area,
                "marker_left": marker_left,
                "marker_top": marker_top,
                "marker_width": marker_width,
                "marker_height": marker_height,
                "marker_visible": marker_visible,
                "marker_number": marker_number,
                "marker_label": f"{PACKAGING_APPROVAL_MARKER_TOOL_LABELS.get(marker_tool, '红笔')} #{marker_number}" if marker_number else PACKAGING_APPROVAL_MARKER_TOOL_LABELS.get(marker_tool, "红笔"),
                "is_resolved": bool(comment.get("resolved_at")),
                "is_starred": bool(comment.get("starred_at")),
                "attachments": attachments_by_comment.get(comment_id, []),
                "resolve_route": url_for("resolve_packaging_approval_comment_route", comment_id=comment["id"]),
                "star_route": url_for("star_packaging_approval_comment_route", comment_id=comment["id"]),
                "reply_route": url_for("reply_packaging_approval_comment_route", project_id=project_id, comment_id=comment["id"]),
                "delete_route": url_for("delete_packaging_approval_comment_route", comment_id=comment["id"]),
                "can_delete": _packaging_approval_can_delete_comment(comment, project_view),
            }
        )
    comments_by_parent: dict[int | None, list[dict[str, object]]] = {}
    for comment in comment_views:
        parent_id = comment.get("parent_comment_id")
        parent_key = int(parent_id) if parent_id not in {None, ""} else None
        comments_by_parent.setdefault(parent_key, []).append(comment)
    for comment in comment_views:
        comment["replies"] = list(reversed(comments_by_parent.get(int(comment["id"]), [])))
    top_comments = comments_by_parent.get(None, [])
    events = _packaging_approval_event_views(project_id=project_id, limit=120, include_inactive=True)
    ai_reviews = [
        _packaging_approval_ai_review_view(review, version=selected_version)
        for review in list_packaging_approval_ai_reviews(
            _ensure_packaging_approval_db(),
            project_id=project_id,
            version_id=selected_version_id,
            limit=6,
        )
    ] if selected_version_id else []
    ai_reviews = [review for review in ai_reviews if review is not None]
    latest_ai_review = ai_reviews[0] if ai_reviews else None
    ai_review_auto_start = bool(
        selected_version_id
        and project_view.get("can_interact")
        and str(request.args.get("ai_review") or "").strip().lower() in {"1", "auto", "start"}
        and latest_ai_review is None
    )
    return {
        **project_view,
        "versions": versions,
        "selected_version": selected_version,
        "selected_version_id": selected_version_id,
        "selected_page_number": selected_page_number,
        "selected_page_count": selected_page_count,
        "selected_page_image_route": selected_page_image_route,
        "selected_page_routes": selected_page_routes,
        "previous_page_route": url_for("packaging_approval_project_detail", project_id=project_id, version_id=selected_version_id, page=max(selected_page_number - 1, 1)) if selected_version_id else "",
        "next_page_route": url_for("packaging_approval_project_detail", project_id=project_id, version_id=selected_version_id, page=min(selected_page_number + 1, selected_page_count)) if selected_version_id else "",
        "bookmark_route": url_for("toggle_packaging_approval_page_bookmark_route", project_id=project_id),
        "selected_page_bookmarked": selected_page_number in bookmarked_pages,
        "bookmarked_pages": sorted(bookmarked_pages),
        "is_viewing_current_version": bool(selected_version_id and selected_version_id == project_view.get("current_version_id")),
        "comments": comment_views,
        "top_comments": top_comments,
        "events": events,
        "ai_review_route": url_for("run_packaging_approval_ai_review_route", project_id=project_id),
        "ai_reviews": ai_reviews,
        "latest_ai_review": latest_ai_review,
        "ai_review_auto_start": ai_review_auto_start,
        "checks": _packaging_approval_check_view(project_view, selected_version, comment_views, latest_ai_review),
        "product_association": {
            key: value for key, value in (get_product_association(_ensure_packaging_approval_db(), project_id) or {}).items()
            if key not in {"snapshot_json", "product"}
        } or None,
        "product_link_route": url_for("packaging_product_search", project_id=project_id),
        "can_link_product": _packaging_product_can_read() and _packaging_approval_can_manage_project(project) and not project.get("archived_at") and not project.get("deleted_at"),
        "next_version_label": _packaging_approval_next_version_label(project_id),
    }


# 包装审批：执行工具处理流程，对应 run_packaging_approval_ai_review_for_version。
def _run_packaging_approval_ai_review_for_version(
    project: dict[str, object],
    version: dict[str, object],
    *,
    flash_result: bool = False,
) -> dict[str, object]:
    project_id = int(project["id"])
    version_id = int(version["id"])
    file_path = _packaging_approval_version_path(version)
    provider_ready, ready_reason = _assistant_ready_status()
    extraction: dict[str, object] = {}
    reference_context: dict[str, object] = {}
    product_context: dict[str, object] = {}
    result_payload: dict[str, object] = {}
    raw_response = ""
    status = "success"
    error_message = ""
    started_at = time.time()

    try:
        if file_path is None or not file_path.exists():
            raise PackagingAiReviewError("当前版本设计稿文件不存在，无法 AI 预审。")
        if not _packaging_approval_can_preview_version(version):
            raise PackagingAiReviewError("当前版本不是可预览的 PDF / PDF 兼容 AI，无法读取文字做 AI 预审。")
        if not provider_ready:
            raise PackagingAiReviewError(ready_reason)
        extraction = extract_pdf_text_for_ai_review(file_path)
        if int(extraction.get("extracted_char_count") or 0) < 8:
            warnings = list(extraction.get("warnings") or [])
            warning_text = "；".join(str(item) for item in warnings[:3] if str(item).strip())
            suffix = f"；{warning_text}" if warning_text else ""
            raise PackagingAiReviewError(f"没有从设计稿文字层或中英文 OCR 中提取到可审阅文字{suffix}")
        product_context = review_product_context(
            PackagingProductReader(CHANGXIANG_STATE_DIR),
            get_product_association(_ensure_packaging_approval_db(), project_id),
            can_read=_packaging_product_can_read(),
        )
        reference_context = _packaging_reference_review_context(project, version, extraction)
        extraction = augment_extraction_with_reference_barcode_hints(extraction, reference_context)
        messages = build_packaging_ai_review_messages(
            project=project,
            version=version,
            extraction=extraction,
            reference_context=reference_context,
            product_context=product_context,
        )
        result_payload, raw_response = run_packaging_ai_review(
            api_key=_assistant_api_key(),
            base_url=_assistant_base_url(),
            model=_assistant_model(),
            messages=messages,
        )
        result_payload["reference"] = reference_context
        result_payload["product_context"] = product_context
        if product_context.get("status") != "linked":
            result_payload.setdefault("limitations", []).append(str(product_context.get("message") or "无法核实畅想产品资料。"))
    except Exception as exc:
        status = "failed"
        error_message = str(exc)[:1000] or "AI 预审失败。"
        result_payload = normalize_ai_review_payload(
            {
                "summary": "AI 预审失败，需要人工检查。",
                "risk_level": "medium",
                "issues": [],
                "checks": [],
                "limitations": [error_message],
            }
        )
        if reference_context:
            result_payload["reference"] = reference_context
        result_payload["product_context"] = product_context

    review = add_packaging_approval_ai_review(
        _ensure_packaging_approval_db(),
        project_id=project_id,
        version_id=version_id,
        status=status,
        provider=_assistant_provider_name(),
        model=_assistant_model(),
        extraction_method=str(extraction.get("extraction_method") or ""),
        language_codes="+".join(str(item) for item in list(extraction.get("ocr_languages") or [])),
        page_count=int(extraction.get("page_count") or 0),
        extracted_char_count=int(extraction.get("extracted_char_count") or 0),
        issue_count=len(result_payload.get("issues") or []),
        risk_level=str(result_payload.get("risk_level") or ""),
        summary=str(result_payload.get("summary") or ""),
        result={
            **result_payload,
            "extraction": {
                "method": extraction.get("extraction_method") or "",
                "page_count": extraction.get("page_count") or 0,
                "pages_read": extraction.get("pages_read") or 0,
                "extracted_char_count": extraction.get("extracted_char_count") or 0,
                "ocr_attempted": bool(extraction.get("ocr_attempted")),
                "ocr_available": bool(extraction.get("ocr_available")),
                "ocr_languages": list(extraction.get("ocr_languages") or []),
                "ocr_missing_languages": list(extraction.get("ocr_missing_languages") or []),
                "supplemental_ocr_attempted": bool(extraction.get("supplemental_ocr_attempted")),
                "supplemental_ocr_pages": list(extraction.get("supplemental_ocr_pages") or []),
                "supplemental_digit_candidates": list(extraction.get("supplemental_digit_candidates") or []),
                "reference_barcode_hints": list(extraction.get("reference_barcode_hints") or []),
                "reverse_orientation_hint_count": extraction.get("reverse_orientation_hint_count") or 0,
                "warnings": list(extraction.get("warnings") or []),
            },
            "reference": reference_context,
        },
        raw_response=raw_response,
        error_message=error_message,
        created_by_user_id=_current_user_id(),
        created_by_name=_display_name(getattr(g, "auth_user", None)) or "系统",
    )

    event_type = "ai_review_completed" if status == "success" else "ai_review_failed"
    _packaging_approval_record_event(
        event_type,
        project_id=project_id,
        version_id=version_id,
        message=("AI预审完成：已使用畅想产品资料，结果按读取权限显示。"
                 if status == "success" and product_context.get("status") == "linked"
                 else f"AI预审{'完成' if status == 'success' else '失败'}：{review.get('summary') or error_message}"),
        metadata={
            "review_id": review.get("id"),
            "status": status,
            "issue_count": review.get("issue_count", 0),
            "risk_level": review.get("risk_level", ""),
            "duration_ms": int((time.time() - started_at) * 1000),
        },
    )
    try:
        log_ai_event(
            _ensure_analytics_store(),
            actor=getattr(g, "auth_user", None),
            channel="packaging_ai_review",
            model=_assistant_model(),
            provider_ready=provider_ready,
            prompt_text=f"Packaging AI review project={project_id} version={version_id} chars={extraction.get('extracted_char_count', 0)}",
            answer_text=raw_response[:6000] if raw_response else error_message,
            metadata={
                "project_id": project_id,
                "version_id": version_id,
                "review_id": review.get("id"),
                "status": status,
                "issue_count": review.get("issue_count", 0),
            },
        )
    except Exception:
        pass

    if flash_result:
        if status == "success":
            flash(f"AI 预审完成：发现 {review.get('issue_count', 0)} 个文字问题。")
        else:
            flash(f"AI 预审失败：{error_message}")
    return review


# 包装审批：项目去重身份视图已迁移到 portal_tools.packaging_approval.view_model。

# 包装审批：处理相关业务逻辑，对应 packaging_approval_find_active_project_by_upload_identity。
def _packaging_approval_find_active_project_by_upload_identity(
    *,
    title: object,
    keycode: object,
    customer: object,
) -> dict[str, object] | None:
    target_identity = _packaging_approval_project_identity(
        {
            "title": title,
            "keycode": keycode,
            "customer": customer,
        }
    )
    if not target_identity[0]:
        return None
    for project in list_packaging_approval_projects(
        _ensure_packaging_approval_db(),
        query=str(title or "").strip(),
        limit=100,
    ):
        if _packaging_approval_project_identity(project) == target_identity:
            return project
    return None


# 包装审批：待办和页面总视图已迁移到 portal_tools.packaging_approval.view_model。




# 唛头生成：处理相关业务逻辑，对应 mark_tools_view_model。
def _mark_tools_view_model(tool_id: object = "") -> dict[str, object]:
    from processors import MARK_FILENAME_FIELD_OPTIONS
    from processors.bts_mark import bts_templates_ready

    template_paths = _ensure_mark_tools_template_paths()
    standard_ready = template_paths["kmart"] is not None and template_paths["target"] is not None
    cambodia_ready = template_paths["au"] is not None and template_paths["nz"] is not None
    christmas_ready = all(
        template_paths[key] is not None
        for key in ("christmas_au", "christmas_nz", "christmas_target", "christmas_markings")
    )
    xmas_ready = all(template_paths[key] is not None for key in ("xmas_au", "xmas_nz", "xmas_tg"))
    auth_user = getattr(g, "auth_user", None)
    return {
        "standard_route": url_for("run_mark_tools_standard"),
        "cambodia_route": url_for("run_mark_tools_cambodia"),
        "cambodia_christmas_route": url_for("run_mark_tools_cambodia_christmas"),
        "xmas_route": url_for("run_christmas_mark"),
        "bts_route": url_for("run_bts_mark"),
        "bts_ready": bts_templates_ready(),
        "can_use_bts": can_access_catalog_key(auth_user, _official_catalog_key("bts_mark")),
        "focus_bts": str(tool_id or "") == "bts_mark",
        "standard_ready": standard_ready,
        "cambodia_ready": cambodia_ready,
        "christmas_ready": christmas_ready,
        "xmas_ready": xmas_ready,
        "can_use_standard": can_access_catalog_key(auth_user, _official_catalog_key("mark_tools")),
        "can_use_cambodia": can_access_catalog_key(auth_user, _official_catalog_key("cambodia_mark_tools")),
        "can_use_christmas": can_access_catalog_key(auth_user, _official_catalog_key("cambodia_christmas_mark_tools")),
        "can_use_xmas": can_access_catalog_key(auth_user, _official_catalog_key("christmas_mark")),
        "filename_options": MARK_FILENAME_FIELD_OPTIONS,
        "focus_cambodia": str(tool_id or "") == "cambodia_mark_tools",
        "focus_christmas": str(tool_id or "") == "cambodia_christmas_mark_tools",
        "focus_xmas": str(tool_id or "") == "christmas_mark",
    }


def _mark_filename_fields_from_request() -> tuple[str, ...] | None:
    from processors import MARK_FILENAME_FIELD_KEYS

    selected_fields = request.form.getlist("filename_fields")
    if not selected_fields:
        return None

    default_order = {field: index for index, field in enumerate(MARK_FILENAME_FIELD_KEYS)}
    seen: set[str] = set()
    ranked_fields: list[tuple[int, int, str]] = []
    for field in selected_fields:
        if field not in default_order or field in seen:
            continue
        seen.add(field)
        try:
            order_value = int(request.form.get(f"filename_order_{field}", "") or default_order[field] + 1)
        except ValueError:
            order_value = default_order[field] + 1
        ranked_fields.append((order_value, default_order[field], field))

    if not ranked_fields:
        return None
    ranked_fields.sort()
    return tuple(field for _order_value, _default_index, field in ranked_fields)


# 通用逻辑：处理相关业务逻辑，对应 inspection_update_view_model。
def _inspection_update_view_model(result: dict[str, object] | None = None) -> dict[str, object]:
    return {
        "run_route": url_for("run_inspection_update_check"),
        "result": result,
        "has_result": result is not None,
    }


# 柬埔寨物料 ERP：把 app.py 侧运行时依赖注入到独立操作日志 service。
_MATERIALS_ERP_OPERATION_DEPS = MaterialsErpOperationDeps(
    ensure_db=_ensure_materials_erp_db,
    current_actor=_current_actor,
    request_path=lambda: request.path,
    log_operation=log_materials_erp_operation,
)


def _record_materials_erp_operation(**kwargs: object) -> None:
    record_materials_erp_operation(_MATERIALS_ERP_OPERATION_DEPS, **kwargs)


# 柬埔寨物料 ERP：把 app.py 侧依赖注入到独立 view-model 模块。
def _materials_erp_view_model() -> dict[str, object]:
    return build_materials_erp_view_model(
        MaterialsErpViewModelDeps(
            ensure_db=_ensure_materials_erp_db,
            list_materials=list_materials_erp_materials,
            list_suppliers=list_materials_erp_suppliers,
            list_units=list_materials_erp_units,
            list_boms=list_materials_erp_boms,
            list_purchase_receipts=list_materials_erp_purchase_receipts,
            list_sales_orders=list_materials_erp_sales_orders,
            list_outbound_batches=list_materials_erp_outbound_batches,
            list_operation_logs=list_materials_erp_operation_logs,
            dashboard_metrics=materials_erp_dashboard_metrics,
            is_admin=_is_admin,
            current_user=lambda: getattr(g, "auth_user", None),
            today_label=_portal_today_label,
        )
    )


# 工资核算：判断当前状态或请求类型，对应 is_salary_reconcile_script。
def _is_salary_reconcile_script(script: dict[str, object]) -> bool:
    return str(script.get("relative_path") or "") == SALARY_RECONCILE_RELATIVE_PATH


# 工具目录：处理相关业务逻辑，对应 script_tool_hidden_from_catalog。
def _script_tool_hidden_from_catalog(script: dict[str, object]) -> bool:
    return str(script.get("relative_path") or "") in HIDDEN_SCRIPT_TOOL_RELATIVE_PATHS


# 工资核算：读取并整理运行所需数据，对应 load_salary_reconcile_module。
def _load_salary_reconcile_module():
    global _SALARY_RECONCILE_MODULE
    if _SALARY_RECONCILE_MODULE is not None:
        return _SALARY_RECONCILE_MODULE

    spec = importlib.util.spec_from_file_location(
        "salary_reconcile_portal_module",
        SALARY_RECONCILE_SCRIPT_PATH,
    )
    if spec is None or spec.loader is None:
        raise RuntimeError("工资核算第一步脚本加载失败。")

    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    _SALARY_RECONCILE_MODULE = module
    return module


# 通用逻辑：读取并整理运行所需数据，对应 load_salary_sheet_merge_module。
def _load_salary_sheet_merge_module():
    global _SALARY_SHEET_MERGE_MODULE
    if _SALARY_SHEET_MERGE_MODULE is not None:
        return _SALARY_SHEET_MERGE_MODULE

    spec = importlib.util.spec_from_file_location(
        "salary_sheet_merge_portal_module",
        SALARY_SHEET_MERGE_SCRIPT_PATH,
    )
    if spec is None or spec.loader is None:
        raise RuntimeError("工资双栏合并脚本加载失败。")

    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    _SALARY_SHEET_MERGE_MODULE = module
    return module


# 通用逻辑：读取并整理运行所需数据，对应 load_inspection_update_module。
def _load_inspection_update_module():
    global _INSPECTION_UPDATE_MODULE
    if _INSPECTION_UPDATE_MODULE is not None:
        return _INSPECTION_UPDATE_MODULE

    spec = importlib.util.spec_from_file_location(
        "inspection_update_portal_module",
        INSPECTION_UPDATE_SCRIPT_PATH,
    )
    if spec is None or spec.loader is None:
        raise RuntimeError("验货更新核对脚本加载失败。")

    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    _INSPECTION_UPDATE_MODULE = module
    return module


# 通用逻辑：处理相关业务逻辑，对应 sanitize_folder_name。
def _sanitize_folder_name(name: str) -> str:
    cleaned = re.sub(r"[^\w\u4e00-\u9fff\-]+", "", name, flags=re.UNICODE)
    return cleaned or "结果"


# 通用逻辑：安全处理外部输入或异常摘要，对应 safe_upload_name。
def _safe_upload_name(name: str) -> str:
    cleaned = re.sub(r"[\\/]+", "_", name).strip()
    return cleaned or "file"


_QUALITY_TRANSLATION_JOB_DEPS = QualityTranslationJobDeps(
    state_dir=TRANSLATION_JOB_STATE_DIR,
)
_QUALITY_CHECKLIST_SPEC_JOB_DEPS = QualityChecklistSpecJobDeps(
    state_dir=CHECKLIST_SPEC_JOB_STATE_DIR,
    learning_upload_dir=CHECKLIST_SPEC_LEARNING_UPLOAD_DIR,
    safe_upload_name=_safe_upload_name,
    log_saved_upload=_log_saved_upload,
)


# 英文 PDF 翻译：把页面 view-model 委托给质量 service。
def _translation_agent_view_model() -> dict[str, object]:
    return build_quality_translation_agent_view_model(
        QualityTranslationViewModelDeps(
            assistant_ready_status=_assistant_ready_status,
            assistant_provider_name=_assistant_provider_name,
            assistant_model=_assistant_model,
            start_route=url_for("start_quality_translation_job"),
        )
    )


# Checklist / Specification：把页面 view-model 委托给质量 service。
def _checklist_spec_agent_view_model() -> dict[str, object]:
    return build_quality_checklist_spec_agent_view_model(
        QualityChecklistSpecViewModelDeps(
            assistant_ready_status=_assistant_ready_status,
            assistant_provider_name=_assistant_provider_name,
            assistant_model=_assistant_model,
            start_route=url_for("start_quality_checklist_spec_job"),
            learning_upload_route=url_for("upload_quality_checklist_spec_learning_templates"),
            template_root=CHECKLIST_SPEC_TEMPLATE_ROOT,
            template_knowledge_path=CHECKLIST_SPEC_TEMPLATE_KNOWLEDGE_PATH,
            learning_upload_dir=CHECKLIST_SPEC_LEARNING_UPLOAD_DIR,
        )
    )


# 通用逻辑：保存用户提交或运行结果，对应 save_uploaded_workbook。
def _save_uploaded_workbook(upload, target_dir: Path, label: str) -> Path:
    filename = str(getattr(upload, "filename", "") or "").strip()
    if not filename:
        raise ValueError(f"请先选择{label}。")

    suffix = Path(filename).suffix.lower()
    if suffix not in {".xlsx", ".xls", ".xlsm", ".xltx"}:
        raise ValueError(f"{label} 需要是 Excel 文件。")

    target_dir.mkdir(parents=True, exist_ok=True)
    target_path = target_dir / _safe_upload_name(filename)
    upload.save(target_path)
    _log_saved_upload(target_path, field_name=label, original_name=filename)
    return target_path


# 通用逻辑：保存用户提交或运行结果，对应 save_uploaded_pdf。
def _save_uploaded_pdf(upload, target_dir: Path, label: str) -> Path:
    filename = str(getattr(upload, "filename", "") or "").strip()
    if not filename:
        raise ValueError(f"请先选择{label}。")

    suffix = Path(filename).suffix.lower()
    if suffix != ".pdf":
        raise ValueError(f"{label} 需要是 PDF 文件。")

    target_dir.mkdir(parents=True, exist_ok=True)
    target_path = target_dir / _safe_upload_name(filename)
    upload.save(target_path)
    _log_saved_upload(target_path, field_name=label, original_name=filename)
    return target_path


# 通用逻辑：保存用户提交或运行结果，对应 save_uploaded_file。
def _save_uploaded_file(
    upload,
    target_dir: Path,
    label: str,
    *,
    allowed_suffixes: set[str] | None = None,
) -> Path:
    filename = str(getattr(upload, "filename", "") or "").strip()
    if not filename:
        raise ValueError(f"请先选择{label}。")

    suffix = Path(filename).suffix.lower()
    if allowed_suffixes is not None and suffix not in allowed_suffixes:
        allowed_text = " / ".join(sorted(allowed_suffixes))
        raise ValueError(f"{label} 需要是 {allowed_text} 文件。")

    target_dir.mkdir(parents=True, exist_ok=True)
    safe_name = _safe_upload_name(filename)
    target_path = target_dir / safe_name
    counter = 2
    while target_path.exists():
        target_path = target_dir / f"{Path(safe_name).stem}-{counter}{Path(safe_name).suffix}"
        counter += 1
    upload.save(target_path)
    _log_saved_upload(target_path, field_name=label, original_name=filename)
    return target_path


# 通用逻辑：保存用户提交或运行结果，对应 save_uploaded_image。
def _save_uploaded_image(upload, target_dir: Path, label: str) -> Path:
    filename = str(getattr(upload, "filename", "") or "").strip()
    if not filename:
        raise ValueError(f"请先选择{label}。")

    suffix = Path(filename).suffix.lower()
    if suffix not in {".png", ".jpg", ".jpeg", ".webp", ".gif", ".bmp", ".heic", ".heif"}:
        raise ValueError(f"{filename} 不是支持的图片格式，请上传 PNG、JPG、WEBP 或手机截图。")

    target_dir.mkdir(parents=True, exist_ok=True)
    safe_name = _safe_upload_name(filename)
    target_path = target_dir / safe_name
    counter = 2
    while target_path.exists():
        target_path = target_dir / f"{Path(safe_name).stem}-{counter}{Path(safe_name).suffix}"
        counter += 1
    upload.save(target_path)
    _log_saved_upload(target_path, field_name=label, original_name=filename)
    return target_path


# 通用逻辑：下载生成文件或模板，对应 download_generated_workbooks。
def _download_generated_workbooks(
    generated_files: list[Path],
    issues: list[str],
    archive_stem: str,
) -> object:
    if not generated_files:
        return feedback_response("生成失败", issues or ["没有生成可用的结果文件，请检查上传内容。"])
    if len(generated_files) == 1:
        file_path = generated_files[0]
        return _send_archived_bytes(
            file_path.read_bytes(),
            notices=issues,
            download_name=file_path.name,
            mimetype="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        )

    archive_buffer = io.BytesIO()
    with zipfile.ZipFile(archive_buffer, "w", compression=zipfile.ZIP_DEFLATED) as archive:
        for file_path in generated_files:
            archive.write(file_path, arcname=file_path.name)
    archive_buffer.seek(0)

    return _send_archived_bytes(
        archive_buffer.getvalue(),
        notices=issues,
        download_name=f"{_sanitize_folder_name(archive_stem)}.zip",
        mimetype="application/zip",
    )


# 通用逻辑：构建页面、消息或处理器所需数据，对应 build_workbook_issue_note。
def _build_workbook_issue_note(
    *,
    tool_name: str,
    generated_files: list[Path],
    issues: list[str],
) -> str:
    lines = [
        f"工具: {tool_name}",
        "状态: 部分成功",
        "",
        "先看这里:",
        "这次已经生成了一部分文件，但有些数据行没有成功生成。",
        "下面每条问题里的“第 X 行”就是上传 Excel 里需要检查的行号。",
        "",
        "已经生成的文件:",
    ]
    if generated_files:
        lines.extend(f"- {path.name}" for path in generated_files)
    else:
        lines.append("- 无")

    lines.extend(["", "没有成功生成的内容:"])
    lines.extend(f"- {issue}" for issue in issues)

    suggestions = [
        "打开上传的 Excel，按上面的行号逐行检查。",
        "重点看销售合同、客户合同、客户简称、产品编号、品名、数量、装量、箱数、净重、毛重、长宽高这些列是否为空或格式异常。",
        "如果某一行暂时不需要生成，可以先删除那一行或补齐后再重新上传。",
    ]
    lines.extend(["", "优先检查:"])
    lines.extend(f"- {item}" for item in suggestions)
    lines.append("")
    return "\n".join(lines)


# 通用逻辑：判断当前状态或请求类型，对应 is_private_ipv4。
def _is_private_ipv4(ip: str) -> bool:
    return bool(
        re.match(r"^10\.\d+\.\d+\.\d+$", ip)
        or re.match(r"^192\.168\.\d+\.\d+$", ip)
        or re.match(r"^172\.(1[6-9]|2\d|3[0-1])\.\d+\.\d+$", ip)
    )


# 通用逻辑：处理相关业务逻辑，对应 candidate_private_ips。
def _candidate_private_ips() -> list[str]:
    candidates: list[str] = []

    try:
        output = subprocess.check_output(["ifconfig"], text=True)
        for line in output.splitlines():
            match = re.search(r"\sinet\s+(\d+\.\d+\.\d+\.\d+)\b", line)
            if not match:
                continue
            ip = match.group(1)
            if _is_private_ipv4(ip) and ip not in candidates:
                candidates.append(ip)
    except Exception:
        pass

    try:
        _, _, host_ips = socket.gethostbyname_ex(socket.gethostname())
        for ip in host_ips:
            if _is_private_ipv4(ip) and ip not in candidates:
                candidates.append(ip)
    except Exception:
        pass

    return candidates


# 通用逻辑：处理相关业务逻辑，对应 lan_urls。
def _lan_urls() -> list[str]:
    hostname = socket.gethostname()
    urls = [f"http://127.0.0.1:{PORT}"]

    for ip in _candidate_private_ips():
        urls.append(f"http://{ip}:{PORT}")

    if hostname:
        local_name = hostname if hostname.endswith(".local") else f"{hostname}.local"
        urls.append(f"http://{local_name}:{PORT}")

    return urls


# 通用逻辑：规范化输入值或字段格式，对应 normalize_external_url。
def _normalize_external_url(value: str) -> str:
    text = value.strip().rstrip("/")
    if not text:
        return ""
    if re.match(r"^https?://", text, flags=re.IGNORECASE):
        return text
    return f"https://{text}"


# 通用逻辑：处理相关业务逻辑，对应 access_urls。
def _access_urls() -> list[str]:
    urls: list[str] = []
    configured_urls = [_normalize_external_url(PUBLIC_BASE_URL)]
    configured_urls.extend(_normalize_external_url(url) for url in PUBLIC_ACCESS_URLS)
    configured_urls = [url for url in configured_urls if url]
    source_urls = configured_urls if configured_urls else _lan_urls()

    for url in source_urls:
        if url and url not in urls:
            urls.append(url)
    return urls


# 通用逻辑：处理相关业务逻辑，对应 bonjour_name。
def _bonjour_name() -> str:
    hostname = socket.gethostname()
    return hostname if hostname.endswith(".local") else f"{hostname}.local"


# 脚本工具：处理相关业务逻辑，对应 script_directory。
def _script_directory() -> dict[str, object]:
    return load_script_directory(SHARED_SCRIPT_ROOT, INTEGRATED_RELATIVE_PATHS)


# 通用逻辑：处理相关业务逻辑，对应 visible_departments。
def _visible_departments() -> list[dict[str, str]]:
    return list(DEPARTMENTS)


# 工具入口：处理相关业务逻辑，对应 standalone_system_tools。
def _standalone_system_tools(home_tools: list[dict[str, object]]) -> list[dict[str, object]]:
    return [
        tool
        for tool in home_tools
        if str(tool.get("id") or "") in SYSTEM_ENTRY_TOOL_IDS
    ]


# 通用逻辑：处理相关业务逻辑，对应 base_template_context。
def _base_template_context(script_directory: dict[str, object] | None = None) -> dict[str, object]:
    script_directory = script_directory or _script_directory()
    auth_user = getattr(g, "auth_user", None)
    home_tools = _catalog_entries(script_directory, user=auth_user)
    shared_script_directory = _shared_script_directory(script_directory)
    department_sections = _department_sections(script_directory, home_tools)
    quick_groups = _home_quick_groups(auth_user, home_tools)
    visible_official_tools = [
        tool
        for tool in TOOL_CATALOG
        if can_access_catalog_key(auth_user, _official_catalog_key(tool.get("id")))
    ]
    if is_guest_account(auth_user):
        shared_script_directory = {
            "groups": [],
            "summary": {"total": 0, "ready": 0, "host": 0, "support": 0},
            "toolized_total": len(home_tools),
        }
    return {
        "company_name": COMPANY_NAME,
        "portal_title": PORTAL_TITLE,
        "homepage_brand_image": HOMEPAGE_BRAND_IMAGE.strip(),
        "homepage_brand_alt": HOMEPAGE_BRAND_ALT.strip() or "公司品牌图",
        "access_urls": _access_urls(),
        "bonjour_name": _bonjour_name(),
        "tools": visible_official_tools,
        "departments": department_sections,
        "department_sections": department_sections,
        "department_nav_items": _department_nav_items(department_sections),
        "home_tools": home_tools,
        "system_tools": _standalone_system_tools(home_tools),
        "tool_nav_items": home_tools,
        "pinned_tools": quick_groups["pinned"],
        "favorite_tools": quick_groups["pinned"],
        "recent_tools": quick_groups["recent"],
        "recommended_tools": quick_groups["recommended"],
        "recommended_tools_copy": quick_groups["recommended_copy"],
        "featured_tools": quick_groups["recommended"],
        "home_recommendation": _home_personal_recommendation(auth_user, department_sections, home_tools),
        "script_groups": shared_script_directory["groups"],
        "script_summary": shared_script_directory["summary"],
        "toolized_script_total": shared_script_directory["toolized_total"],
    }


# AI 问答助手：处理相关业务逻辑，对应 non_assistant_tools。
def _non_assistant_tools() -> list[dict[str, object]]:
    return [tool for tool in TOOL_CATALOG if tool["id"] != "assistant"]


# 工具入口：处理相关业务逻辑，对应 tool。
def _tool_route(tool: dict[str, object]) -> str:
    entry_endpoint = str(tool.get("entry_endpoint") or "").strip()
    if entry_endpoint:
        return url_for(entry_endpoint)
    return url_for("tool_page", tool_id=str(tool["id"]))


# 工具入口：处理相关业务逻辑，对应 official_tool_entries。
def _official_tool_entries() -> list[dict[str, object]]:
    entries: list[dict[str, object]] = []
    for index, tool in enumerate(_non_assistant_tools(), start=1):
        item = dict(tool)
        item["catalog_key"] = _official_catalog_key(tool["id"])
        item["source_kind"] = "official"
        item["source_kind_label"] = "正式工具"
        item["route"] = _tool_route(tool)
        item["original_order"] = index
        item["source_detail"] = " / ".join(str(path) for path in tool.get("source_paths", []))
        entries.append(item)
    return entries


# 脚本工具：处理相关业务逻辑，对应 script_is_web_tool。
def _script_is_web_tool(script: dict[str, object]) -> bool:
    if script.get("tool_id"):
        return False
    if script.get("status_key") != "ready":
        return False
    adapter = script.get("adapter", {})
    kind = str(adapter.get("kind") or "")
    return bool(adapter.get("runnable")) and kind not in {"support_only", "existing_tool"}


# 脚本工具：处理相关业务逻辑，对应 script_tool_tags。
def _script_tool_tags(script: dict[str, object]) -> list[str]:
    tags = [str(script.get("department_name") or "待分类")]
    if script.get("subsection_name"):
        tags.append(str(script["subsection_name"]))
    fields = list(script.get("adapter", {}).get("fields", []))
    if any(str(field.get("kind") or "") in {"file", "files", "directory"} for field in fields):
        tags.append("上传运行")
    tags.append(str(script.get("adapter", {}).get("mode_label") or "网页运行"))
    return tags


# 脚本工具：处理相关业务逻辑，对应 script_tool_entry。
def _script_tool_entry(script: dict[str, object], order: int) -> dict[str, object]:
    return {
        "id": f"script-tool-{script['id']}",
        "script_id": script["id"],
        "catalog_key": _script_catalog_key(script["id"]),
        "name": script["name"],
        "status": "已上线",
        "summary": str(script["adapter"].get("summary") or script.get("note") or ""),
        "department_id": script["department_id"],
        "department_name": script["department_name"],
        "subsection_id": script.get("subsection_id", ""),
        "subsection_name": script.get("subsection_name", ""),
        "output_tags": _script_tool_tags(script),
        "order": f"{order:02d}",
        "route": url_for("script_tool_page", script_id=str(script["id"])),
        "source_kind": "script",
        "source_kind_label": "脚本工具",
        "source_detail": str(script.get("relative_path") or script.get("filename") or ""),
        "original_order": order,
    }


# 工具目录：处理相关业务逻辑，对应 catalog_search_text。
def _catalog_search_text(item: dict[str, object]) -> str:
    parts = [
        item.get("catalog_key", ""),
        item.get("name", ""),
        item.get("summary", ""),
        item.get("department_name", ""),
        item.get("subsection_name", ""),
        item.get("source_detail", ""),
        item.get("source_kind_label", ""),
    ]
    parts.extend(str(tag) for tag in item.get("output_tags", []))
    return " ".join(str(part or "") for part in parts).lower()


# 工具目录：应用用户提交的更改，对应 apply_catalog_override。
def _apply_catalog_override(item: dict[str, object], override: dict[str, object] | None) -> dict[str, object]:
    override = override or {}
    display_name = str(override.get("display_name") or "").strip()
    summary = str(override.get("summary") or "").strip()
    department_id = str(override.get("department_id") or item.get("department_id") or "").strip().lower()
    subsection_id = str(override.get("subsection_id") or item.get("subsection_id") or "").strip().lower()

    if display_name:
        item["name"] = display_name
    if summary:
        item["summary"] = summary

    department = get_department(department_id)
    subsection = get_subsection(department_id, subsection_id)
    item["department_id"] = department["id"]
    item["department_name"] = department["name"]
    item["subsection_id"] = subsection["id"]
    item["subsection_name"] = subsection["name"]
    item["is_hidden"] = bool(override.get("is_hidden"))
    item["is_featured"] = bool(override.get("is_featured"))
    item["sort_order"] = override.get("sort_order")
    item["override"] = override
    item["override_display_name"] = display_name
    item["override_summary"] = summary
    return item


# 工具目录：处理相关业务逻辑，对应 catalog_sort_key。
def _catalog_sort_key(item: dict[str, object]):
    sort_order = item.get("sort_order")
    has_manual_sort = sort_order is not None and str(sort_order).strip() != ""
    pinned_order = item.get("pinned_order")
    has_pinned_order = pinned_order is not None and str(pinned_order).strip() != ""
    recent_at = float(item.get("user_last_used_at") or item.get("last_used_at") or 0)
    is_pinned = bool(item.get("is_pinned") or item.get("is_favorite"))
    return (
        0 if is_pinned else 1,
        0 if has_pinned_order else 1,
        int(pinned_order) if has_pinned_order else 999999,
        0 if has_manual_sort else 1,
        int(sort_order) if has_manual_sort else 999999,
        0 if item.get("is_featured") else 1,
        -recent_at,
        int(item.get("original_order") or 999999),
        str(item.get("name") or ""),
    )


# 工具目录：处理相关业务逻辑，对应 catalog_entries。
def _catalog_entries(
    script_directory: dict[str, object],
    *,
    user: dict[str, object] | None = None,
    include_hidden: bool = False,
) -> list[dict[str, object]]:
    official_entries = _official_tool_entries()
    script_entries = sorted(
        [
            script
            for script in script_directory["entries"]
            if _script_is_web_tool(script) and not _script_tool_hidden_from_catalog(script)
        ],
        key=lambda item: (str(item.get("department_name") or ""), str(item.get("name") or "").lower()),
    )

    tool_entries = list(official_entries)
    next_order = len(tool_entries) + 1
    for script in script_entries:
        tool_entries.append(_script_tool_entry(script, next_order))
        next_order += 1

    preferences = _catalog_preferences_for_user(user)
    overrides = _catalog_overrides()
    usage_stats = _all_usage_stats()
    user_usage = _user_recent_usage_lookup(user)

    catalog_tools: list[dict[str, object]] = []
    for raw_item in tool_entries:
        item = dict(raw_item)
        catalog_key = str(item.get("catalog_key") or "")
        if not can_access_catalog_key(user, catalog_key):
            continue
        preference = preferences.get(catalog_key, {})
        usage = usage_stats.get(catalog_key, {})
        personal_usage = user_usage.get(catalog_key, {})
        item.update(
            {
                "is_pinned": bool(preference.get("is_pinned") or preference.get("is_favorite")),
                "is_favorite": bool(preference.get("is_pinned") or preference.get("is_favorite")),
                "pinned_order": preference.get("pinned_order"),
                "last_used_at": usage.get("last_used_at"),
                "total_runs": int(usage.get("total_runs") or 0),
                "success_runs": int(usage.get("success_runs") or 0),
                "failed_runs": int(usage.get("failed_runs") or 0),
                "recent_failed_at": usage.get("recent_failed_at"),
                "last_7d_runs": int(usage.get("last_7d_runs") or 0),
                "recent_user": str(usage.get("last_user") or ""),
                "user_last_used_at": personal_usage.get("last_used_at"),
                "user_total_runs": int(personal_usage.get("total_runs") or 0),
            }
        )
        _apply_catalog_override(item, overrides.get(catalog_key))
        if str(item.get("id") or "") in STANDALONE_SYSTEM_TOOL_IDS:
            item["department_id"] = "system"
            item["department_name"] = "业务系统"
            item["subsection_id"] = ""
            item["subsection_name"] = ""
        item["search_text"] = _catalog_search_text(item)
        feature_key = str(item.get("id") or "")
        if feature_key in FEATURE_ACCESS_CONTROLS:
            item["requires_feature_access"] = True
            item["feature_access_label"] = FEATURE_ACCESS_CONTROLS[feature_key]["label"]
            item["has_feature_access"] = _can_access_feature(feature_key, user)
            if (
                not include_hidden
                and not item["has_feature_access"]
                and feature_key not in FEATURE_CATALOG_VISIBLE_WITHOUT_ACCESS
            ):
                continue
        if item.get("is_hidden") and not include_hidden:
            continue
        catalog_tools.append(item)

    catalog_tools.sort(key=_catalog_sort_key)
    for index, item in enumerate(catalog_tools, start=1):
        item["order"] = f"{index:02d}"
    return catalog_tools


# 工具入口：处理相关业务逻辑，对应 home_tool_entries。
def _home_tool_entries(script_directory: dict[str, object]) -> list[dict[str, object]]:
    return _catalog_entries(script_directory, user=getattr(g, "auth_user", None))


# 工具目录：处理相关业务逻辑，对应 catalog_entry_by_key。
def _catalog_entry_by_key(
    script_directory: dict[str, object],
    catalog_key: str,
    *,
    include_hidden: bool = True,
) -> dict[str, object] | None:
    for item in _catalog_entries(
        script_directory,
        user=getattr(g, "auth_user", None),
        include_hidden=include_hidden,
    ):
        if str(item.get("catalog_key") or "") == catalog_key:
            return item
    return None


# 脚本工具：处理相关业务逻辑，对应 shared_script_directory。
def _shared_script_directory(script_directory: dict[str, object]) -> dict[str, object]:
    entries = [
        script
        for script in script_directory["entries"]
        if (
            not script.get("tool_id")
            and not _script_is_web_tool(script)
            and not _script_tool_hidden_from_catalog(script)
        )
    ]

    groups = []
    for group in script_directory["groups"]:
        scripts = [
            script
            for script in group["scripts"]
            if (
                not script.get("tool_id")
                and not _script_is_web_tool(script)
                and not _script_tool_hidden_from_catalog(script)
            )
        ]
        if not scripts:
            continue
        groups.append(
            {
                "name": group["name"],
                "count": len(scripts),
                "online_count": sum(1 for script in scripts if script["status_key"] == "ready"),
                "scripts": scripts,
            }
        )

    return {
        "groups": groups,
        "summary": {
            "total": len(entries),
            "ready": sum(1 for script in entries if script["status_key"] == "ready"),
            "host": sum(1 for script in entries if script["status_key"] == "host"),
            "support": sum(1 for script in entries if script["status_key"] == "support"),
        },
        "toolized_total": len(script_directory["entries"]) - len(entries),
    }


# 通用逻辑：处理相关业务逻辑，对应 department_sections。
def _department_sections(
    script_directory: dict[str, object],
    tools: list[dict[str, object]] | None = None,
) -> list[dict[str, object]]:
    sections: list[dict[str, object]] = []
    tools = tools if tools is not None else _home_tool_entries(script_directory)
    auth_user = getattr(g, "auth_user", None)

    for department in _visible_departments():
        department_tools = [
            tool
            for tool in tools
            if tool.get("department_id") == department["id"]
            and str(tool.get("id") or "") not in STANDALONE_SYSTEM_TOOL_IDS
        ]
        department_scripts = []
        if not is_guest_account(auth_user):
            department_scripts = [
                script
                for script in script_directory["entries"]
                if script.get("department_id") == department["id"]
                and not script.get("tool_id")
                and not _script_is_web_tool(script)
                and not _script_tool_hidden_from_catalog(script)
            ]
        root_tools = [tool for tool in department_tools if not tool.get("subsection_id")]
        root_scripts = [script for script in department_scripts if not script.get("subsection_id")]
        configured_subsections = get_department_subsections(str(department["id"]))
        subsection_blocks = []

        if configured_subsections:
            for subsection in configured_subsections:
                subsection_tools = [
                    tool for tool in department_tools if tool.get("subsection_id") == subsection["id"]
                ]
                subsection_scripts = [
                    script for script in department_scripts if script.get("subsection_id") == subsection["id"]
                ]
                subsection_blocks.append(
                    {
                        "id": subsection["id"],
                        "name": subsection["name"],
                        "summary": subsection["summary"],
                        "tools": subsection_tools,
                        "scripts": subsection_scripts,
                        "count": len(subsection_tools) + len(subsection_scripts),
                    }
                )

        section = (
            {
                "id": department["id"],
                "name": department["name"],
                "summary": department["summary"],
                "route": f"/departments/{department['id']}",
                "tools": root_tools if configured_subsections else department_tools,
                "scripts": root_scripts if configured_subsections else department_scripts,
                "subsections": subsection_blocks,
                "count": len(department_tools) + len(department_scripts),
            }
        )
        if not is_guest_account(auth_user) or int(section["count"]) > 0:
            sections.append(section)

    return sections


# 通用逻辑：处理相关业务逻辑，对应 department_nav_items。
def _department_nav_items(department_sections: list[dict[str, object]]) -> list[dict[str, object]]:
    return [
        {
            "id": str(section["id"]),
            "name": str(section["name"]),
            "summary": str(section["summary"]),
            "count": int(section["count"]),
            "route": str(section["route"]),
        }
        for section in department_sections
    ]


# 通用逻辑：处理相关业务逻辑，对应 department_page_view_model。
def _department_page_view_model(
    script_directory: dict[str, object],
    department_id: str,
) -> dict[str, object] | None:
    sections = _department_sections(script_directory)
    current = next((section for section in sections if section["id"] == department_id), None)
    if current is None:
        return None

    section_tools = list(current["tools"])
    section_subsections = []
    for subsection in current["subsections"]:
        section_subsections.append(
            {
                **subsection,
                "tools": list(subsection["tools"]),
            }
        )

    return {
        **current,
        "tools": section_tools,
        "subsections": section_subsections,
        "total_tool_count": len(section_tools) + sum(len(item["tools"]) for item in section_subsections),
    }


# 工具入口：处理相关业务逻辑，对应 home_recommendation_card_from_tool。
def _home_recommendation_card_from_tool(tool: dict[str, object]) -> dict[str, object]:
    return {
        "kind": "tool",
        "name": str(tool.get("name") or ""),
        "summary": str(tool.get("summary") or ""),
        "route": str(tool.get("route") or ""),
        "status": str(tool.get("status") or "已上线"),
        "department_name": str(tool.get("department_name") or ""),
        "output_tags": [str(tag) for tag in list(tool.get("output_tags") or [])[:3]],
        "icon": "wrench",
    }


# 通用逻辑：处理相关业务逻辑，对应 home_recommendation_card_from_usage。
def _home_recommendation_card_from_usage(
    tool: dict[str, object],
    usage: dict[str, object],
) -> dict[str, object]:
    card = _home_recommendation_card_from_tool(tool)
    total_runs = int(usage.get("total_runs") or 0)
    card["kind"] = "frequent"
    card["status"] = f"用过 {total_runs} 次"
    card["output_tags"] = ["常用工具"] + list(card["output_tags"])[:2]
    return card


# 通用逻辑：处理相关业务逻辑，对应 home_common_recommendation_cards。
def _home_common_recommendation_cards(user: dict[str, object]) -> list[dict[str, object]]:
    cards = []
    if can_access_catalog_key(user, _official_catalog_key("assistant")):
        cards.append({
            "kind": "common",
            "name": "AI 自由聊天",
            "summary": "直接提问、写作、翻译、改文案或头脑风暴，像普通聊天助手一样继续聊。",
            "route": url_for("index", _anchor="section-ai"),
            "status": "自由聊天",
            "department_name": "通用",
            "output_tags": ["AI", "聊天", "写作"],
            "icon": "bot",
        })
    if not is_guest_account(user):
        cards.append({
            "kind": "common",
            "name": "我的记录",
            "summary": "查看自己上传过的文件、生成过的结果，以及保留下来的 AI 对话记录。",
            "route": url_for("account_history"),
            "status": "个人中心",
            "department_name": "通用",
            "output_tags": ["历史文件", "个人记录"],
            "icon": "clock-3",
        })
    if _is_admin(user):
        cards.append(
            {
                "kind": "common",
                "name": "管理员后台",
                "summary": "维护账号、部门、权限和历史文件记录，适合管理员日常管理。",
                "route": url_for("admin_users"),
                "status": "管理员",
                "department_name": "通用",
                "output_tags": ["账号管理", "权限"],
                "icon": "settings",
            }
        )
    return cards


# 工具入口：处理相关业务逻辑，对应 home_usage_tool_key。
def _home_usage_tool_key(value: object) -> str:
    return _catalog_key_for_tool_run(value)


# 工具入口：处理相关业务逻辑，对应 home_tool_usage_lookup。
def _home_tool_usage_lookup(home_tools: list[dict[str, object]]) -> dict[str, dict[str, object]]:
    lookup: dict[str, dict[str, object]] = {}
    for tool in home_tools:
        catalog_key = str(tool.get("catalog_key") or "")
        if catalog_key:
            lookup.setdefault(catalog_key, tool)
        tool_id = str(tool.get("id") or "")
        if tool_id:
            lookup.setdefault(tool_id, tool)
            lookup.setdefault(_catalog_key_for_tool_run(tool_id), tool)
        script_id = str(tool.get("script_id") or "")
        if script_id:
            lookup.setdefault(script_id, tool)
            lookup.setdefault(_script_catalog_key(script_id), tool)
        route = str(tool.get("route") or "")
        if route:
            lookup.setdefault(route, tool)
    return lookup


# 工具入口：处理相关业务逻辑，对应 home_user_tool_usage。
def _home_user_tool_usage(user: dict[str, object]) -> list[dict[str, object]]:
    user_id = user.get("id")
    if user_id is None:
        return []
    try:
        rows = user_tool_usage_summary(_ensure_analytics_db(), user_id=int(user_id), limit=80)
    except Exception:
        return []
    for row in rows:
        row["catalog_key"] = _catalog_key_for_tool_run(row.get("tool_key"), row.get("source_kind"))
    return rows


# 工具入口：处理相关业务逻辑，对应 recommended_tools_for_user。
def _recommended_tools_for_user(
    user: dict[str, object] | None,
    home_tools: list[dict[str, object]],
    *,
    limit: int = 6,
) -> list[dict[str, object]]:
    department_id = str((user or {}).get("department_id") or "").strip().lower()
    personal_tools = [tool for tool in home_tools if int(tool.get("user_total_runs") or 0) > 0]
    personal_tools.sort(
        key=lambda item: (
            -int(item.get("user_total_runs") or 0),
            -float(item.get("user_last_used_at") or 0),
            0 if item.get("is_pinned") or item.get("is_favorite") else 1,
            int(item.get("original_order") or 999999),
        )
    )

    department_usage = _department_usage_stats(department_id)
    department_tools = [tool for tool in home_tools if tool.get("department_id") == department_id] if department_id else []
    department_tools.sort(
        key=lambda item: (
            0 if item.get("is_featured") else 1,
            -int((department_usage.get(str(item.get("catalog_key") or "")) or {}).get("total_runs") or 0),
            -float((department_usage.get(str(item.get("catalog_key") or "")) or {}).get("last_used_at") or 0),
            -int(item.get("total_runs") or 0),
            int(item.get("original_order") or 999999),
        )
    )

    preferred = list(personal_tools)
    preferred.extend(department_tools)
    preferred.extend([tool for tool in home_tools if tool.get("is_featured")])
    preferred.extend(sorted(home_tools, key=lambda item: (-int(item.get("total_runs") or 0), int(item.get("original_order") or 999999))))

    selected = []
    seen: set[str] = set()
    for tool in preferred:
        catalog_key = str(tool.get("catalog_key") or "")
        if not catalog_key or catalog_key in seen:
            continue
        selected.append(tool)
        seen.add(catalog_key)
        if len(selected) >= limit:
            break
    return selected


# 通用逻辑：处理相关业务逻辑，对应 home_recommendation_copy。
def _home_recommendation_copy(user: dict[str, object] | None, recommended_tools: list[dict[str, object]]) -> str:
    personal_count = sum(1 for tool in recommended_tools if int(tool.get("user_total_runs") or 0) > 0)
    if personal_count >= len(recommended_tools) and personal_count > 0:
        return "按你当前账号常用工具排序，回到上一次流程更快。"
    if personal_count > 0:
        return "先显示你用过的工具；不足 6 个时，用同部门常用工具补齐。"
    department_name = _department_name_by_id((user or {}).get("department_id", "")) if user else ""
    if department_name and department_name != "待分类":
        return f"你还没有使用记录，先按{department_name}常用入口推荐。"
    return "你还没有使用记录，先按全站常用入口推荐。"


# 通用逻辑：处理相关业务逻辑，对应 home_quick_groups。
def _home_quick_groups(
    user: dict[str, object] | None,
    home_tools: list[dict[str, object]],
) -> dict[str, object]:
    pinned = [tool for tool in home_tools if tool.get("is_pinned") or tool.get("is_favorite")]
    pinned.sort(
        key=lambda item: (
            int(item.get("pinned_order")) if item.get("pinned_order") is not None else 999999,
            -float(item.get("user_last_used_at") or item.get("last_used_at") or 0),
            str(item.get("name") or ""),
        )
    )
    recent = [tool for tool in home_tools if tool.get("user_last_used_at")]
    recent.sort(key=lambda item: -float(item.get("user_last_used_at") or 0))
    recommended = _recommended_tools_for_user(user, home_tools, limit=6)

    return {
        "pinned": pinned[:12],
        "favorites": pinned[:12],
        "recent": recent[:12],
        "recommended": recommended,
        "recommended_copy": _home_recommendation_copy(user, recommended),
    }


# 工具入口：处理相关业务逻辑，对应 home_department_fallback_tools。
def _home_department_fallback_tools(
    department_id: str,
    user: dict[str, object] | None,
    department_sections: list[dict[str, object]],
    home_tools: list[dict[str, object]],
    used_routes: set[str],
    limit: int,
) -> list[dict[str, object]]:
    if limit <= 0:
        return []

    candidates: list[dict[str, object]] = []
    if department_id:
        department = next((section for section in department_sections if section["id"] == department_id), None)
        if department is not None:
            candidates.extend(list(department.get("tools") or []))

    cards = []
    for tool in list(candidates) + list(home_tools):
        route = str(tool.get("route") or "")
        if not route or route in used_routes:
            continue
        cards.append(_home_recommendation_card_from_tool(tool))
        used_routes.add(route)
        if len(cards) >= limit:
            break
    return cards


# 通用逻辑：处理相关业务逻辑，对应 home_personal_recommendation。
def _home_personal_recommendation(
    user: dict[str, object] | None,
    department_sections: list[dict[str, object]],
    home_tools: list[dict[str, object]],
) -> dict[str, object] | None:
    if not user:
        return None

    department_id = str(user.get("department_id") or "").strip().lower()
    department = next((section for section in department_sections if section["id"] == department_id), None)
    usage_rows = _home_user_tool_usage(user)
    if department is None and not usage_rows:
        return None

    tool_lookup = _home_tool_usage_lookup(home_tools)
    common_cards = _home_common_recommendation_cards(user)
    personal_limit = max(0, 6 - len(common_cards))
    used_routes: set[str] = set()
    personal_cards: list[dict[str, object]] = []

    for usage in usage_rows:
        tool = tool_lookup.get(_home_usage_tool_key(usage.get("tool_key")))
        if tool is None:
            tool = tool_lookup.get(str(usage.get("route") or ""))
        if tool is None:
            continue
        route = str(tool.get("route") or "")
        if not route or route in used_routes:
            continue
        personal_cards.append(_home_recommendation_card_from_usage(tool, usage))
        used_routes.add(route)
        if len(personal_cards) >= personal_limit:
            break

    fallback_cards = _home_department_fallback_tools(
        department_id,
        user,
        department_sections,
        home_tools,
        used_routes,
        personal_limit - len(personal_cards),
    )
    cards = personal_cards + fallback_cards + common_cards

    if not cards:
        return None

    department_name = str(department["name"]) if department is not None else "你"
    department_summary = str(department["summary"]) if department is not None else "优先展示你最近使用次数较多的工具。"
    title = "按你的使用频率推荐" if personal_cards else f"为{department_name}推荐"
    summary = (
        "优先展示你当前账号运行次数最多的工具，也保留 AI 推荐和我的记录这类通用入口。"
        if personal_cards
        else department_summary
    )

    return {
        "department_id": department["id"] if department is not None else "",
        "department_name": department_name,
        "eyebrow": "YOUR FREQUENT TOOLS" if personal_cards else "FOR YOUR DEPARTMENT",
        "title": title,
        "summary": summary,
        "route": department["route"] if department is not None else url_for("index", _anchor="section-tools"),
        "primary_action_label": f"进入{department_name}目录" if department is not None else "查看全部工具",
        "entry_count": int(department.get("count") or 0) if department is not None else len(home_tools),
        "entry_count_label": "个常用工具" if personal_cards else "个部门入口",
        "frequency_count": len(personal_cards),
        "tool_count": len(department.get("tools") or []) if department is not None else len(home_tools),
        "cards": cards,
        "has_department_tools": bool(fallback_cards),
        "has_usage_tools": bool(personal_cards),
    }


# AI 问答助手：处理相关业务逻辑，对应 assistant_api_key。
def _assistant_api_key() -> str:
    return (os.environ.get("OPENAI_API_KEY") or OPENAI_API_KEY or "").strip()


# AI 问答助手：处理相关业务逻辑，对应 assistant_base_url。
def _assistant_base_url() -> str:
    return (os.environ.get("OPENAI_BASE_URL") or OPENAI_BASE_URL or "").strip()


# AI 问答助手：处理相关业务逻辑，对应 assistant_model。
def _assistant_model() -> str:
    return (os.environ.get("OPENAI_MODEL") or OPENAI_MODEL or "").strip()


# AI 问答助手：处理相关业务逻辑，对应 assistant_provider_name。
def _assistant_provider_name() -> str:
    base_url = _assistant_base_url().lower()
    model = _assistant_model().lower()
    if "deepseek" in base_url or model.startswith("deepseek"):
        return "DeepSeek"
    return "OpenAI"


# AI 问答助手：处理相关业务逻辑，对应 assistant_state_path。
def _assistant_state_path() -> Path:
    return _state_path(ASSISTANT_STATE_DIR, ASSISTANT_ANON_SESSION_KEY)


# AI 问答助手：处理相关业务逻辑，对应 assistant_empty_state。
def _assistant_empty_state() -> dict[str, object]:
    return {
        "messages": [],
        "previous_response_id": "",
    }


# AI 问答助手：读取并整理运行所需数据，对应 load_assistant_state。
def _load_assistant_state() -> dict[str, object]:
    state = _load_json_state(_assistant_state_path(), _assistant_empty_state())
    state.setdefault("messages", [])
    state.setdefault("previous_response_id", "")
    return state


# AI 问答助手：保存用户提交或运行结果，对应 save_assistant_state。
def _save_assistant_state(state: dict[str, object]) -> None:
    path = _assistant_state_path()
    save_chat_state(path, state)


# AI 问答助手：重置会话或任务状态，对应 reset_assistant_state。
def _reset_assistant_state() -> None:
    path = _assistant_state_path()
    if path.exists():
        path.unlink()


# AI 问答助手：处理相关业务逻辑，对应 assistant_ready_status。
def _assistant_ready_status() -> tuple[bool, str]:
    api_key = _assistant_api_key()
    if not api_key:
        return False, "还没有配置 AI API Key。你可以在 portal_settings.py 里填 OPENAI_API_KEY，或在启动前设置环境变量 OPENAI_API_KEY。"

    try:
        import openai  # noqa: F401
    except Exception:
        return False, "当前虚拟环境还没装 openai 依赖。"

    return True, ""


def _build_translation_pdf_bytes(*args, **kwargs):
    from processors import build_translation_pdf_bytes

    return build_translation_pdf_bytes(*args, **kwargs)


def _build_checklist_spec_package(*args, **kwargs):
    from processors import build_checklist_spec_package

    return build_checklist_spec_package(*args, **kwargs)


def _build_template_knowledge(*args, **kwargs):
    from processors import build_template_knowledge

    return build_template_knowledge(*args, **kwargs)


def _translation_output_name(*args, **kwargs):
    from processors import translation_output_name

    return translation_output_name(*args, **kwargs)


_QUALITY_TRANSLATION_WORKER_DEPS = QualityTranslationWorkerDeps(
    job_deps=_QUALITY_TRANSLATION_JOB_DEPS,
    assistant_api_key=_assistant_api_key,
    assistant_base_url=_assistant_base_url,
    assistant_model=_assistant_model,
    build_translation_pdf_bytes=_build_translation_pdf_bytes,
)
_QUALITY_CHECKLIST_SPEC_WORKER_DEPS = QualityChecklistSpecWorkerDeps(
    job_deps=_QUALITY_CHECKLIST_SPEC_JOB_DEPS,
    tool_map=TOOL_MAP,
    template_root=CHECKLIST_SPEC_TEMPLATE_ROOT,
    learning_upload_dir=CHECKLIST_SPEC_LEARNING_UPLOAD_DIR,
    assistant_api_key=_assistant_api_key,
    assistant_base_url=_assistant_base_url,
    assistant_model=_assistant_model,
    build_checklist_spec_package=_build_checklist_spec_package,
    record_tool_run_event=_record_tool_run_event,
    ensure_analytics_db=_ensure_analytics_db,
    log_ai_event=log_ai_event,
)
_QUALITY_JOB_WORKER_RUNTIME = QualityJobWorkerRuntime(
    translation=_QUALITY_TRANSLATION_WORKER_DEPS,
    checklist=_QUALITY_CHECKLIST_SPEC_WORKER_DEPS,
)


# 通用逻辑：规范化输入值或字段格式，对应 normalize_search_text。
def _normalize_search_text(text: str) -> str:
    return re.sub(r"[^0-9a-zA-Z\u4e00-\u9fff]+", "", (text or "").lower())


# 通用逻辑：处理相关业务逻辑，对应 search_ngrams。
def _search_ngrams(text: str, n: int = 2) -> set[str]:
    normalized = _normalize_search_text(text)
    if len(normalized) < n:
        return {normalized} if normalized else set()
    return {normalized[index : index + n] for index in range(len(normalized) - n + 1)}


# AI 问答助手：处理相关业务逻辑，对应 assistant_catalog_items。
def _assistant_catalog_items(script_directory: dict[str, object]) -> list[dict[str, object]]:
    items: list[dict[str, object]] = []
    scripts_by_id = {str(script["id"]): script for script in script_directory["entries"]}

    for tool in _home_tool_entries(script_directory):
        script = scripts_by_id.get(str(tool.get("script_id") or ""))
        usage = _script_usage_guide(script, None) if script is not None else tool.get("usage", {})
        if script is not None:
            format_notes = [
                f"{field.get('label') or field.get('name') or '文件'}允许上传的格式：{field['accept']}。"
                for field in script["adapter"].get("fields", [])
                if field.get("kind") in {"file", "files"}
                and isinstance(field.get("accept"), str) and field["accept"].strip()
            ]
            if format_notes:
                usage = {**usage, "notes": format_notes + list(usage.get("notes", []))}
        status = str(tool["status"])
        status_key = str(tool.get("status_key") or "ready")
        if tool.get("requires_feature_access") and tool.get("has_feature_access") is False:
            label = str(tool.get("feature_access_label") or tool["name"])
            status = f"当前账号尚未开通{label}权限"
            status_key = "locked"
            usage = {
                "inputs": [],
                "steps": [f"先联系管理员开通{label}权限，再按页面说明使用。"],
                "outputs": [],
                "notes": ["当前账号仅可看到入口，尚不能使用此功能。"],
            }
        search_text = " ".join(
            [
                str(tool["name"]),
                str(tool["summary"]),
                str(tool.get("department_name", "")),
                " ".join(str(tag) for tag in tool.get("output_tags", [])),
            ]
        )
        items.append(
            {
                "entry_type": "tool",
                "usage": usage,
                "name": str(tool["name"]),
                "status": status,
                "summary": str(tool["summary"]),
                "department_name": str(tool.get("department_name", "")),
                "route": str(tool["route"]),
                "status_key": status_key,
                "search_text": search_text,
                "normalized_name": _normalize_search_text(str(tool["name"])),
                "ngrams": _search_ngrams(search_text),
            }
        )

    if is_guest_account(getattr(g, "auth_user", None)):
        return items

    for script in script_directory["entries"]:
        if _script_tool_hidden_from_catalog(script):
            continue
        if _script_is_web_tool(script):
            continue
        if script.get("status_key") == "support":
            continue
        if script.get("tool_id"):
            continue
        search_text = " ".join(
            [
                str(script["name"]),
                str(script["filename"]),
                str(script["folder"]),
                str(script["note"]),
                str(script["adapter"].get("summary", "")),
                str(script["status"]),
                str(script.get("department_name", "")),
            ]
        )
        items.append(
            {
                "entry_type": "script",
                "usage": _script_usage_guide(script, None),
                "name": str(script["filename"]),
                "status": str(script["status"]),
                "summary": str(script["adapter"].get("summary", "")),
                "department_name": str(script.get("department_name", "")),
                "route": f"/scripts/{script['id']}",
                "status_key": str(script["status_key"]),
                "folder": str(script["folder"]),
                "search_text": search_text,
                "normalized_name": _normalize_search_text(str(script["filename"])),
                "ngrams": _search_ngrams(search_text),
            }
        )

    return items


# AI 问答助手：处理相关业务逻辑，对应 assistant_match_score。
def _assistant_match_score(query: str, item: dict[str, object]) -> int:
    normalized_query = _normalize_search_text(query)
    if not normalized_query:
        return 0

    score = 0
    haystack = _normalize_search_text(str(item["search_text"]))
    item_name = str(item["normalized_name"])
    query_ngrams = _search_ngrams(query)
    item_ngrams = set(item.get("ngrams", set()))

    if normalized_query in haystack:
        score += 12
    if item_name and item_name in normalized_query:
        score += 10
    if normalized_query and normalized_query in item_name:
        score += 8

    score += min(len(query_ngrams & item_ngrams), 8)

    if item["entry_type"] == "tool":
        score += 5
    elif item.get("status_key") == "ready":
        score += 3
    elif item.get("status_key") == "host":
        score += 1

    return score


# AI 问答助手：处理相关业务逻辑，对应 assistant_relevant_entries。
def _assistant_relevant_entries(query: str, script_directory: dict[str, object], limit: int = 6) -> list[dict[str, object]]:
    ranked = []
    for item in _assistant_catalog_items(script_directory):
        score = _assistant_match_score(query, item)
        if score <= 0:
            continue
        ranked.append((score, item))

    ranked.sort(
        key=lambda pair: (
            -pair[0],
            0 if pair[1]["entry_type"] == "tool" else 1,
            str(pair[1]["name"]).lower(),
        )
    )

    if ranked:
        return [item for _, item in ranked[:limit]]
    return []


# AI 问答助手：处理相关业务逻辑，对应 assistant_message_suggestions。
def _assistant_message_suggestions(query: str, answer: str, script_directory: dict[str, object], limit: int = 3) -> list[dict[str, str]]:
    combined = "\n".join(part for part in [query.strip(), answer.strip()] if part.strip())
    entries = _assistant_relevant_entries(combined, script_directory, limit=limit + 3)
    suggestions: list[dict[str, str]] = []
    used_routes: set[str] = set()

    for item in entries:
        route = str(item.get("route") or "").strip()
        if not route or route in used_routes:
            continue
        used_routes.add(route)

        entry_type = str(item.get("entry_type") or "")
        if entry_type == "tool":
            label = f"打开工具：{item['name']}"
            meta = f"网页工具 · {item.get('department_name', '待分类')}"
        else:
            status = str(item.get("status") or "脚本入口")
            label = f"打开脚本：{item['name']}"
            meta = f"{status} · {item.get('department_name', '待分类')}"

        suggestions.append(
            {
                "label": label,
                "href": route,
                "meta": meta,
            }
        )
        if len(suggestions) >= limit:
            break

    return suggestions


# AI 问答助手：处理相关业务逻辑，对应 assistant_context_block。
def _assistant_context_block(query: str, script_directory: dict[str, object]) -> str:
    matches = _assistant_relevant_entries(query, script_directory)
    lines = [
        "你现在服务于一个本地内网工具站。",
        "回答时必须优先从当前网站已有工具和脚本里推荐，不要凭空发明不存在的入口。",
        "如果当前网站里已经有现成网页工具，优先推荐网页工具；其次才推荐脚本入口。",
        "",
        "当前正式网页工具：",
    ]

    for tool in _home_tool_entries(script_directory):
        tool_type = "网页工具"
        lines.append(
            f"- [{tool_type}] {tool['name']}：{tool['summary']}（页面 {tool['route']}，部门 {tool.get('department_name', '待分类')}）"
        )

    lines.extend(["", "和本次问题最相关的现有入口："])
    if matches:
        for item in matches:
            if item["entry_type"] == "tool":
                lines.append(
                    f"- [网页工具] {item['name']}：{item['summary']}（页面 {item['route']}，部门 {item.get('department_name', '待分类')}）"
                )
            else:
                folder = str(item.get("folder", ""))
                lines.append(
                    f"- [脚本入口/{item['status']}] {item['name']}：{item['summary']}（目录 {folder}，页面 {item['route']}，部门 {item.get('department_name', '待分类')}）"
                )
    else:
        lines.append("- 这次没有检索到特别明确的匹配项。请在回答里明确说明把握有限，并用一句话告诉用户该补充什么。")

    lines.extend(
        [
            "",
            "回答要求：",
            "1. 先直接说最推荐用的网站入口名称。",
            "2. 明确它是“网页工具”还是“脚本入口”。",
            "3. 简短解释为什么适合。",
            "4. 如果网站里没有完全匹配的入口，要明确说最接近的是哪个，并补一句还缺什么。",
        ]
    )
    return "\n".join(lines)


# AI 问答助手：处理相关业务逻辑，对应 assistant_local_reply。
def _assistant_local_reply(query: str, script_directory: dict[str, object]) -> str:
    return "自由聊天模式需要先接上 AI 模型。请配置 AI API Key 并确保当前虚拟环境已安装 openai 依赖后再提问。"


# AI 问答助手：处理相关业务逻辑，对应 clean_assistant_text。
def _clean_assistant_text(text: str) -> str:
    cleaned = re.sub(r"<think>.*?</think>", "", text, flags=re.DOTALL | re.IGNORECASE)
    cleaned = re.sub(r"<thinking>.*?</thinking>", "", cleaned, flags=re.DOTALL | re.IGNORECASE)
    cleaned = cleaned.strip()
    return cleaned or text.strip()


# AI 问答助手：处理相关业务逻辑，对应 assistant_extract_text。
def _assistant_extract_text(response) -> str:
    text = str(getattr(response, "output_text", "") or "").strip()
    if text:
        return _clean_assistant_text(text)

    parts: list[str] = []
    for item in getattr(response, "output", []) or []:
        for content in getattr(item, "content", []) or []:
            if getattr(content, "type", "") == "output_text":
                value = str(getattr(content, "text", "") or "").strip()
                if value:
                    parts.append(value)
    return _clean_assistant_text("\n\n".join(parts).strip())


# AI 问答助手：处理相关业务逻辑，对应 assistant_extract_chat_text。
def _assistant_extract_chat_text(response) -> str:
    choices = getattr(response, "choices", None) or []
    if not choices:
        return ""

    message = getattr(choices[0], "message", None)
    content = getattr(message, "content", "") if message is not None else ""
    if isinstance(content, str):
        return _clean_assistant_text(content.strip())

    parts: list[str] = []
    for item in content or []:
        if isinstance(item, dict):
            if item.get("type") == "text" and item.get("text"):
                parts.append(str(item["text"]).strip())
            continue
        text = getattr(item, "text", "") or ""
        if text:
            parts.append(str(text).strip())
    return _clean_assistant_text("\n\n".join(part for part in parts if part).strip())


# AI 问答助手：处理相关业务逻辑，对应 assistant_model_reply。
def _assistant_model_reply(query: str, script_directory: dict[str, object], history_messages: list[dict[str, object]]) -> tuple[str, str]:
    service = ChatService(api_key=_assistant_api_key(), base_url=_assistant_base_url(), model=_assistant_model())
    for event in service.stream(query, history=history_messages, now=_portal_now(),
                                catalog=_assistant_catalog_items(script_directory)):
        if event["event"] == "complete":
            return str(event["answer"]), ""
    raise ValueError("这次没有收到完整回答。")


def _assistant_chat_deps() -> ChatDeps:
    def record(*, question, result):
        log_ai_event(
            _ensure_analytics_db(), actor=_current_actor(), channel="assistant",
            model=str(result["model"]), provider_ready=True,
            prompt_text=question, answer_text=str(result["answer"]), response_id="",
            metadata={"mode": result["mode"], "first_token_ms": result["first_token_ms"],
                      "total_duration_ms": result["total_duration_ms"],
                      "business_data_access": False, "web_search": False},
        )
    return ChatDeps(
        state_path=_assistant_state_path, load_state=_load_assistant_state,
        csrf_token=lambda: _authenticated_session_csrf_token("assistant_chat_csrf"),
        service=lambda: ChatService(api_key=_assistant_api_key(), base_url=_assistant_base_url(), model=_assistant_model()),
        catalog=lambda: _assistant_catalog_items(_script_directory()), now=_portal_now,
        redirect_url=lambda: url_for("tool_page", tool_id="assistant"), record=record,
    )


# AI 问答助手：首页快捷问题候选池；每次渲染抽取一组，避免入口看起来总是固定内容。
ASSISTANT_STARTER_PROMPT_POOL = [
    "介绍一下工具站，我应该从哪里开始？",
    "海关单汇总在哪里，应该怎么用？",
    "FOB 和 CIF 有什么区别？",
    "帮我把这段话改得更自然一点。",
    "把这段客户回复翻译成自然英文。",
    "根据这些信息整理一个待办清单。",
    "我有一批 PDF / Excel，不确定该用哪个工具，帮我判断入口。",
    "帮我写一段包装审批退回原因，语气专业一点。",
    "把这段会议记录压缩成三条结论。",
    "帮我检查这句话有没有歧义。",
    "帮我拟一段采购催交期的礼貌回复。",
    "把这段产品资料整理成表格字段。",
    "陪我想几个能提高工具站效率的小功能。",
    "帮我把通知写得更清楚，普通员工一看就懂。",
    "这件事我不知道怎么拆步骤，帮我列一个处理流程。",
    "帮我润色一段发给供应商的中文消息。",
    "把下面内容整理成老板能快速看的摘要。",
]


# AI 问答助手：处理相关业务逻辑，对应 assistant_view_model。
def _assistant_view_model(script_directory: dict[str, object]) -> dict[str, object]:
    ready, reason = _assistant_ready_status()
    state = _load_assistant_state()
    starter_prompt_count = min(3, len(ASSISTANT_STARTER_PROMPT_POOL))
    return {
        "ready": ready,
        "reason": reason,
        "mode_label": "工具站向导 · 通用知识" if ready else "待配置聊天模型",
        "csrf_token": _authenticated_session_csrf_token("assistant_chat_csrf"),
        "messages": state.get("messages", []),
        "draft": str(state.get("draft") or ""),
        "model": _assistant_model(),
        "provider_name": _assistant_provider_name(),
        "starter_prompts": random.sample(ASSISTANT_STARTER_PROMPT_POOL, starter_prompt_count),
        "script_total": script_directory["summary"]["total"],
    }


def _assistant_visible_tool_lookup(script_directory: dict[str, object]) -> dict[str, dict[str, object]]:
    return {
        str(tool.get("id") or ""): tool
        for tool in _home_tool_entries(script_directory)
        if str(tool.get("id") or "").strip()
    }


def _assistant_file_guide_confidence_label(confidence: str) -> str:
    return {
        "high": "高匹配",
        "medium": "较匹配",
        "low": "低匹配",
    }.get(confidence, "可参考")


def _assistant_file_guide_suggestions(
    guides: list[FileGuideResult],
    visible_tools: dict[str, dict[str, object]],
    *,
    limit: int = 3,
) -> list[dict[str, str]]:
    suggestions: list[dict[str, str]] = []
    for guide in guides:
        tool = visible_tools.get(guide.tool_id)
        if not tool:
            continue
        route = str(tool.get("route") or "").strip()
        if not route:
            continue
        suggestions.append(
            {
                "label": f"打开工具：{tool.get('name')}",
                "href": route,
                "meta": f"{_assistant_file_guide_confidence_label(guide.confidence)} · {tool.get('department_name') or '工具入口'}",
            }
        )
        if len(suggestions) >= limit:
            break
    return suggestions


def _assistant_file_guide_answer(
    filename: str,
    guides: list[FileGuideResult],
    visible_tools: dict[str, dict[str, object]],
) -> str:
    visible_guides = [guide for guide in guides if guide.tool_id in visible_tools]
    if not visible_guides:
        return (
            f"我看了「{filename}」，暂时还不能稳定判断它该进哪个工具。\n"
            "你可以补一句这份文件是什么用途，或者把文件名改得更具体一点，例如“海关单”“国内发票”“采购计划”“唛头数据表”。"
        )

    top = visible_guides[0]
    top_tool = visible_tools[top.tool_id]
    reasons = "；".join(top.reasons) or "文件特征和这个工具最接近"
    lines = [
        f"我判断「{filename}」最适合用「{top_tool.get('name')}」。",
        f"判断依据：{reasons}。",
        "你可以直接点下面的入口打开对应功能。",
    ]

    alternatives = []
    for guide in visible_guides[1:3]:
        tool = visible_tools.get(guide.tool_id)
        if not tool:
            continue
        alternatives.append(f"{tool.get('name')}（{_assistant_file_guide_confidence_label(guide.confidence)}）")
    if alternatives:
        lines.append(f"备选入口：{'、'.join(alternatives)}。")

    return "\n".join(lines)


# 外贸邮件 Agent：处理相关业务逻辑，对应 sales_email_agent_state_path。
def _sales_email_agent_state_path() -> Path:
    return _state_path(SALES_EMAIL_AGENT_STATE_DIR, SALES_EMAIL_AGENT_ANON_SESSION_KEY)


# 外贸邮件 Agent：处理相关业务逻辑，对应 sales_email_agent_empty_state。
def _sales_email_agent_empty_state() -> dict[str, object]:
    return {
        "messages": [],
    }


# 外贸邮件 Agent：读取并整理运行所需数据，对应 load_sales_email_agent_state。
def _load_sales_email_agent_state() -> dict[str, object]:
    state = _load_json_state(_sales_email_agent_state_path(), _sales_email_agent_empty_state())
    state.setdefault("messages", [])
    return state


# 外贸邮件 Agent：保存用户提交或运行结果，对应 save_sales_email_agent_state。
def _save_sales_email_agent_state(state: dict[str, object]) -> None:
    path = _sales_email_agent_state_path()
    path.write_text(json.dumps(state, ensure_ascii=False, indent=2), encoding="utf-8")


# 外贸邮件 Agent：重置会话或任务状态，对应 reset_sales_email_agent_state。
def _reset_sales_email_agent_state() -> None:
    path = _sales_email_agent_state_path()
    if path.exists():
        path.unlink()


# 外贸邮件 Agent：处理相关业务逻辑，对应 sales_email_agent_user_message。
def _sales_email_agent_user_message(
    customer_email: str,
    reply_requirements: str,
    preferred_language: str,
    tone: str,
) -> str:
    parts = [
        "客户原邮件：",
        customer_email.strip(),
    ]

    if reply_requirements.strip():
        parts.extend(["", "补充要求：", reply_requirements.strip()])
    if preferred_language.strip():
        parts.extend(["", f"希望输出语言：{preferred_language.strip()}"])
    if tone.strip():
        parts.extend(["", f"希望语气：{tone.strip()}"])

    parts.extend(["", "请直接给我一版可以发给客户的回复邮件。"])
    return "\n".join(parts)


# 外贸邮件 Agent：处理相关业务逻辑，对应 sales_email_agent_model_reply。
def _sales_email_agent_model_reply(message: str, history_messages: list[dict[str, object]]) -> tuple[str, str]:
    from openai import OpenAI

    client = OpenAI(
        api_key=_assistant_api_key(),
        base_url=_assistant_base_url() or None,
    )
    messages: list[dict[str, str]] = [{"role": "system", "content": SALES_EMAIL_AGENT_SYSTEM_PROMPT}]

    for item in history_messages[-ASSISTANT_HISTORY_LIMIT:]:
        role = str(item.get("role") or "").strip().lower()
        if role not in {"user", "assistant"}:
            continue
        content = str(item.get("content") or "").strip()
        if not content:
            continue
        messages.append({"role": role, "content": content})

    messages.append({"role": "user", "content": message})

    response = client.chat.completions.create(
        model=_assistant_model(),
        messages=messages,
    )
    answer = _assistant_extract_chat_text(response) or "这次没有拿到可显示的邮件草稿。"
    return answer, ""


# 外贸邮件 Agent：处理相关业务逻辑，对应 sales_email_agent_local_reply。
def _sales_email_agent_local_reply(
    customer_email: str,
    reply_requirements: str,
    preferred_language: str,
    tone: str,
) -> str:
    language = preferred_language.strip() or "英文"
    tone_text = tone.strip() or "专业、礼貌、清晰"
    hints = []
    if reply_requirements.strip():
        hints.append(f"补充要求：{reply_requirements.strip()}")
    hints_text = "\n".join(f"- {item}" for item in hints) if hints else "- 暂无补充要求"

    return "\n".join(
        [
            "营销邮件 Agent 现在还没连上 AI 模型，所以暂时不能自动起草完整回复。",
            "",
            "你可以先按下面这个结构自己临时写：",
            "",
            f"建议语言：{language}",
            f"建议语气：{tone_text}",
            "",
            "邮件主题：",
            "Re: [这里写客户邮件主题]",
            "",
            "邮件正文：",
            "Dear [Customer Name],",
            "",
            "Thank you for your email.",
            "We have noted your request and are checking it internally.",
            "We will get back to you with a clear update as soon as possible.",
            "",
            "Best regards,",
            "[Your Name]",
            "",
            "这次的补充要求：",
            hints_text,
        ]
    )


# 个人邮箱：从现有邮件 Agent 输出中提取可编辑的主题和正文。
def _mailbox_parse_generated_reply(answer: str, source_subject: str) -> tuple[str, str]:
    text = str(answer or "").strip()
    fallback_subject = str(source_subject or "").strip() or "邮件回复"
    if not fallback_subject.lower().startswith("re:"):
        fallback_subject = f"Re: {fallback_subject}"
    subject = fallback_subject
    body = text
    lines = text.splitlines()
    body_start: int | None = None
    for index, raw_line in enumerate(lines):
        line = raw_line.strip().strip("*#` ")
        label, separator, remainder = line.partition("：")
        if not separator:
            label, separator, remainder = line.partition(":")
        normalized_label = label.strip().lower().replace(" ", "")
        if normalized_label in {"邮件主题", "subject"}:
            candidate = remainder.strip().strip("*` ")
            if not candidate:
                candidate = next((item.strip() for item in lines[index + 1 :] if item.strip()), "")
            if candidate:
                subject = candidate
        if normalized_label in {"邮件正文", "正文", "body"}:
            first_line = remainder.strip()
            tail = lines[index + 1 :]
            body = "\n".join(([first_line] if first_line else []) + tail).strip()
            body_start = index
            break
    if body_start is None and lines:
        subject_line_indexes = []
        for index, raw_line in enumerate(lines[:8]):
            normalized = raw_line.strip().strip("*#` ").lower().replace(" ", "")
            if normalized.startswith("邮件主题：") or normalized.startswith("subject:"):
                subject_line_indexes.append(index)
        if subject_line_indexes:
            body = "\n".join(
                line for index, line in enumerate(lines) if index not in subject_line_indexes
            ).strip()
    subject = subject.replace("\r", " ").replace("\n", " ").strip()[:500] or fallback_subject
    return subject, body or text


# 个人邮箱：只有用户明确选择单封邮件后才调用，并避免把正文写入 analytics。
def _mailbox_generate_reply(
    message: MailboxMessageDetail,
    reply_requirements: str,
    preferred_language: str,
    tone: str,
) -> GeneratedMailboxReply:
    prompt = _sales_email_agent_user_message(
        customer_email=message.text,
        reply_requirements=reply_requirements,
        preferred_language=preferred_language,
        tone=tone,
    )
    service = MailboxAIService()
    answer = service.generate_text(prompt, SALES_EMAIL_AGENT_SYSTEM_PROMPT)
    provider = "OpenAI"
    model = service.config.model
    subject, body_text = _mailbox_parse_generated_reply(answer, message.subject)
    try:
        log_ai_event(
            _ensure_analytics_db(),
            actor=_current_actor(),
            channel="personal_mailbox_reply",
            model=model,
            provider_ready=True,
            prompt_text="个人邮箱：用户明确选择单封邮件生成回复草稿",
            answer_text="回复草稿已生成，等待人工确认",
            response_id="",
            metadata={
                "source_size_bytes": int(message.size_bytes),
                "preferred_language": preferred_language[:40],
                "tone": tone[:120],
            },
        )
    except Exception:
        pass
    return GeneratedMailboxReply(
        subject=subject,
        body_text=body_text,
        provider=provider,
        model=model,
    )


def _mailbox_ai_service_name() -> str:
    return MailboxAIService().service_name


# 外贸邮件 Agent：处理相关业务逻辑，对应 sales_email_agent_view_model。
def _sales_email_agent_view_model() -> dict[str, object]:
    ready, reason = _assistant_ready_status()
    state = _load_sales_email_agent_state()
    return {
        "ready": ready,
        "reason": reason,
        "mode_label": f"{_assistant_provider_name()} 邮件草拟" if ready else "邮件草稿模板模式",
        "messages": state.get("messages", []),
        "model": _assistant_model(),
        "provider_name": _assistant_provider_name(),
        "starter_prompts": [
            "客户催交期，我想礼貌回复正在跟进并会尽快确认。",
            "客户觉得价格高，帮我写一封稳住客户的英文回复。",
            "客户要求改包装和数量，帮我回邮件确认细节并推进下单。",
        ],
    }


# 工具入口：处理相关业务逻辑，对应 tool_usage_guide。
def _tool_usage_guide(tool: dict[str, object]) -> dict[str, object]:
    usage = tool.get("usage")
    if isinstance(usage, dict):
        return usage

    return {
        "scene": str(tool.get("summary", "")),
        "inputs": ["按页面要求上传文件或填写参数。"],
        "steps": ["填写页面表单。", f"点击“{tool.get('button_label', '开始')}”。"],
        "outputs": ["页面会返回处理结果文件，或给出明确提示。"],
        "notes": [],
    }


# 脚本工具：处理相关业务逻辑，对应 script_field_requirement。
def _script_field_requirement(field: dict[str, object]) -> str:
    label = str(field.get("label") or field.get("name") or "输入项")
    suffix = "，必填" if field.get("required") else "，可选"
    kind = str(field.get("kind") or "")

    if kind == "file":
        return f"{label}：上传 1 个文件{suffix}。"
    if kind == "files":
        return f"{label}：可一次上传多个文件{suffix}。"
    if kind == "directory":
        return f"{label}：上传 1 个完整文件夹{suffix}。"
    if kind == "checkbox_group":
        return f"{label}：勾选需要的选项{suffix}。"
    if kind == "text_multiline":
        return f"{label}：填写多行文本内容{suffix}。"
    return f"{label}：填写文本参数{suffix}。"


# 脚本工具：处理相关业务逻辑，对应 script_output_description。
def _script_output_description(script: dict[str, object]) -> list[str]:
    adapter = script["adapter"]
    kind = str(adapter.get("kind") or "")
    mode_label = str(adapter.get("mode_label") or "")

    if kind == "existing_tool":
        return [f"这个脚本已经对应到网页工具，可直接跳转到「{script.get('tool_name', '')}」使用。"]
    if kind == "support_only":
        return ["这个文件是支持模块，不单独生成可下载结果。"]
    if kind == "raw_host":
        return [
            f"当前以「{mode_label}」方式执行。",
            "运行后会返回生成文件；如果没有产物，页面会直接显示具体原因。",
        ]
    return [
        f"当前以「{mode_label}」方式执行。",
        "运行成功后会直接返回生成结果；如果有多个文件，会自动打包成 zip 下载。",
    ]


# 脚本工具：处理相关业务逻辑，对应 script_usage_guide。
def _script_usage_guide(script: dict[str, object], linked_tool: dict[str, object] | None) -> dict[str, object]:
    if linked_tool is not None:
        return {
            "scene": f"这个脚本已经挂接到网页工具「{linked_tool['name']}」，更适合直接走网页入口。",
            "inputs": ["优先使用对应网页工具页里的上传入口。"],
            "steps": [f"点击进入「{linked_tool['name']}」。", "按工具页提示上传文件并运行。"],
            "outputs": [f"输出结果以「{linked_tool['name']}」页面实际说明为准。"],
            "notes": ["如果你只是想使用功能，不建议在这里直接研究脚本本身。"],
        }

    if script["status_key"] == "support":
        return {
            "scene": "这是一个支持文件或依赖模块，通常给其他脚本调用。",
            "inputs": ["不建议直接上传文件运行。"],
            "steps": ["作为依赖文件保留即可。"],
            "outputs": ["一般不会单独产出可下载文件。"],
            "notes": ["如果要真正使用功能，建议回到调用它的主脚本或网页工具入口。"],
        }

    fields = list(script["adapter"].get("fields", []))
    inputs = [_script_field_requirement(field) for field in fields] or ["这个入口当前没有额外表单文件要求。"]

    steps = []
    if script["adapter"].get("runnable"):
        steps.append("先按页面要求准备输入文件或参数。")
        steps.append(f"填写后点击“{script['adapter'].get('action_label', '开始运行')}”。")
        steps.append("等待浏览器下载结果文件；如未完成，直接查看页面上的原因。")
    else:
        steps.append("这个入口当前不支持直接运行。")

    notes = []
    if script["status_key"] == "host":
        notes.append("这是主机执行型脚本，更适合脚本任务或桌面型流程。")
    if script["adapter"].get("kind") == "dialog_auto":
        notes.append("这个网页入口是根据脚本原本的文件选择逻辑自动适配出来的。")
    if script["adapter"].get("summary"):
        notes.append(str(script["adapter"]["summary"]))

    return {
        "scene": str(script.get("note", "")),
        "inputs": inputs,
        "steps": steps,
        "outputs": _script_output_description(script),
        "notes": notes,
    }


# 通用逻辑：保存用户提交或运行结果，对应 save_uploaded_pdfs。
def _save_uploaded_pdfs(files, target_dir: Path) -> tuple[int, str]:
    count = 0
    folder_hint = ""
    used_names: set[str] = set()

    for storage in files:
        if not storage or not storage.filename:
            continue

        raw_name = storage.filename.replace("\\", "/")
        candidate_name = Path(raw_name).name
        suffix = Path(candidate_name).suffix.lower()
        if suffix not in ALLOWED_EXTENSIONS:
            continue

        safe_name = secure_filename(candidate_name) or candidate_name
        if not safe_name.lower().endswith(".pdf"):
            safe_name += ".pdf"

        stem = Path(safe_name).stem
        ext = Path(safe_name).suffix
        final_name = safe_name
        index = 2
        while final_name in used_names:
            final_name = f"{stem}_{index}{ext}"
            index += 1

        used_names.add(final_name)
        saved_path = target_dir / final_name
        storage.save(saved_path)
        _log_saved_upload(saved_path, field_name="files", original_name=candidate_name)
        count += 1

        if not folder_hint:
            parts = [p for p in Path(raw_name).parts[:-1] if p not in (".", "")]
            if parts:
                folder_hint = parts[0]

    return count, folder_hint


# 通用逻辑：保存用户提交或运行结果，对应 save_uploaded_field。
def _save_uploaded_field(field: dict[str, object], storages, target_dir: Path):
    kind = str(field["kind"])
    field_name = str(field.get("name") or "")
    target_dir.mkdir(parents=True, exist_ok=True)

    if kind == "file":
        for storage in storages:
            if not storage or not storage.filename:
                continue
            original_name = Path(storage.filename.replace("\\", "/")).name
            filename = _safe_upload_name(original_name)
            saved_path = target_dir / filename
            storage.save(saved_path)
            _log_saved_upload(saved_path, field_name=field_name, original_name=original_name)
            return saved_path
        return None

    if kind == "files":
        used_names: set[str] = set()
        saved_paths: list[Path] = []
        for storage in storages:
            if not storage or not storage.filename:
                continue
            original_name = Path(storage.filename.replace("\\", "/")).name
            filename = _safe_upload_name(original_name)
            stem = Path(filename).stem
            suffix = Path(filename).suffix
            final_name = filename
            index = 2
            while final_name in used_names:
                final_name = f"{stem}_{index}{suffix}"
                index += 1
            used_names.add(final_name)
            saved_path = target_dir / final_name
            storage.save(saved_path)
            _log_saved_upload(saved_path, field_name=field_name, original_name=original_name)
            saved_paths.append(saved_path)
        return saved_paths

    if kind == "directory":
        saved_paths: list[Path] = []
        root_name = ""
        for storage in storages:
            if not storage or not storage.filename:
                continue
            raw_name = storage.filename.replace("\\", "/")
            parts = [part for part in Path(raw_name).parts if part not in ("", ".")]
            if not parts:
                continue
            if len(parts) > 1:
                root_name = root_name or parts[0]
                relative_path = Path(*parts)
            else:
                relative_path = Path(_safe_upload_name(parts[0]))
            destination = target_dir / relative_path
            destination.parent.mkdir(parents=True, exist_ok=True)
            storage.save(destination)
            _log_saved_upload(destination, field_name=field_name, original_name=raw_name)
            saved_paths.append(destination)

        if not saved_paths:
            return None
        return target_dir / root_name if root_name else target_dir

    return None


# 通用逻辑：解析匹配关系或完成状态处理，对应 resolve_runner_item。
def _resolve_runner_item(item: dict[str, object], values: dict[str, object], outputs_dir: Path) -> dict[str, object]:
    source = str(item["source"])
    value_type = str(item.get("type", "literal"))

    # 通用逻辑：规范化输入值或字段格式，对应 normalize。
    def normalize(value):
        if isinstance(value, Path):
            return str(value)
        if isinstance(value, list):
            return [normalize(entry) for entry in value]
        return value

    if source == "literal":
        return {"type": value_type, "value": normalize(item.get("value"))}

    if source == "field":
        return {"type": value_type, "value": normalize(values.get(str(item["field"])))}

    if source == "output_file":
        filename = str(item.get("filename") or "result.xlsx")
        output_path = outputs_dir / filename
        output_path.parent.mkdir(parents=True, exist_ok=True)
        return {"type": value_type, "value": str(output_path)}

    if source == "output_directory":
        directory_name = str(item.get("dirname") or "outputs")
        output_dir = outputs_dir / directory_name
        output_dir.mkdir(parents=True, exist_ok=True)
        return {"type": value_type, "value": str(output_dir)}

    return {"type": value_type, "value": ""}


# 脚本工具：构建页面、消息或处理器所需数据，对应 build_script_execution_config。
def _build_script_execution_config(script: dict[str, object], field_values: dict[str, object], run_root: Path) -> dict[str, object]:
    adapter = script["adapter"]
    runner = adapter["runner"]
    script_path = Path(str(script["absolute_path"])).resolve()
    outputs_dir = run_root / "outputs"
    outputs_dir.mkdir(parents=True, exist_ok=True)

    config: dict[str, object] = {
        "mode": runner["mode"],
        "script_path": str(script_path),
        "run_root": str(run_root),
        "cwd": str(script_path.parent),
        "timeout_seconds": 300,
    }

    if runner["mode"] == "dialog_auto":
        dialog_answers: dict[str, list[object]] = {
            "askopenfilename": [],
            "askopenfilenames": [],
            "askdirectory": [],
            "asksaveasfilename": [],
        }
        for step in runner["sequence"]:
            dialog = str(step["dialog"])
            source = str(step["source"])
            if source == "field":
                value = field_values.get(str(step["field"]))
                if isinstance(value, Path):
                    dialog_answers[dialog].append(str(value))
                elif isinstance(value, list):
                    dialog_answers[dialog].append([str(item) for item in value])
                else:
                    dialog_answers[dialog].append("" if value is None else str(value))
            elif source == "output_directory":
                output_dir = outputs_dir / "dialog_output"
                output_dir.mkdir(parents=True, exist_ok=True)
                dialog_answers[dialog].append(str(output_dir))
            elif source == "output_file":
                filename = str(step.get("filename") or "result.xlsx")
                output_path = outputs_dir / filename
                output_path.parent.mkdir(parents=True, exist_ok=True)
                dialog_answers[dialog].append(str(output_path))
        config["dialog_answers"] = dialog_answers
        return config

    if runner["mode"] == "callable":
        config["callable_name"] = runner["callable_name"]
        config["args"] = [_resolve_runner_item(item, field_values, outputs_dir) for item in runner.get("args", [])]
        config["kwargs"] = {
            key: _resolve_runner_item(value, field_values, outputs_dir)
            for key, value in runner.get("kwargs", {}).items()
        }
        return config

    if runner["mode"] == "cli":
        cli_args: list[object] = []
        for item in runner.get("args", []):
            if isinstance(item, str):
                cli_args.append(item)
                continue

            source = str(item["source"])
            if source == "conditional_flag":
                field_name = str(item["field"])
                field_value = field_values.get(field_name)
                if field_value:
                    cli_args.append(str(item["flag"]))
                    resolved = _resolve_runner_item(
                        {"source": "field", "field": field_name, "type": item.get("type", "path_str")},
                        field_values,
                        outputs_dir,
                    )
                    cli_args.append(resolved["value"])
                continue

            resolved = _resolve_runner_item(item, field_values, outputs_dir)
            value = resolved["value"]
            if isinstance(value, list):
                cli_args.extend(value)
            else:
                cli_args.append(value)

        config["cli_args"] = cli_args
        return config

    config["stdin_text"] = str(field_values.get("stdin_text", "") or "")
    config["timeout_seconds"] = 60
    return config


# 通用逻辑：处理相关业务逻辑，对应 manifest_error_message。
def _manifest_error_message(manifest: dict[str, object]) -> str:
    for key in ("exception", "stderr", "stdout"):
        text = str(manifest.get(key, "") or "").strip()
        if text:
            return text.splitlines()[0][:280]
    return "脚本执行失败。"


_TRACEBACK_FRAME_RE = re.compile(r'File "([^"]+)", line (\d+), in ([^\n]+)')
_CHINESE_ERROR_HINT_RE = re.compile(r"(缺少|找不到|不存在|无法|不能|错误|失败|没有|未|必须|请选择|为空|格式|覆盖)")
_PYTHON_ERROR_LINE_RE = re.compile(r"^[A-Za-z_][\w.]*(?:Error|Exception|Warning):\s*.+")


# 通用逻辑：处理相关业务逻辑，对应 clean_error_headline。
def _clean_error_headline(line: str) -> str:
    text = line.strip()
    text = re.sub(r"^[A-Za-z_][\w.]*(?:Error|Exception|Warning):\s*", "", text)
    text = re.sub(r"\s+", " ", text)
    return text[:280] or "脚本执行失败。"


# 通用逻辑：判断当前状态或请求类型，对应 is_runner_noise。
def _is_runner_noise(line: str) -> bool:
    text = line.strip()
    if not text:
        return True
    if text.startswith(("Traceback ", "File ", "During handling ", "The above exception ")):
        return True
    if text.startswith(("raise ", "return ", "with ", "elif ", "else:", "if ", "for ", "while ")):
        return True
    if text in {"main()", "^"}:
        return True
    if "脚本退出码不为 0" in text:
        return True
    return False


# 通用逻辑：处理相关业务逻辑，对应 meaningful_error_lines。
def _meaningful_error_lines(text: str) -> list[str]:
    lines: list[str] = []
    for raw_line in text.splitlines():
        line = raw_line.strip()
        if _is_runner_noise(line):
            continue
        if _PYTHON_ERROR_LINE_RE.search(line) or _CHINESE_ERROR_HINT_RE.search(line):
            lines.append(line)
    return lines


# 通用逻辑：处理相关业务逻辑，对应 friendly_error_headline。
def _friendly_error_headline(manifest: dict[str, object]) -> str:
    messages = [str(item.get("message") or "").strip() for item in manifest.get("messages", [])
                if item.get("kind") == "error" and str(item.get("message") or "").strip()]
    if messages:
        return "\n".join(dict.fromkeys(messages))
    for key in ("stderr", "exception", "stdout"):
        text = str(manifest.get(key, "") or "")
        for line in reversed(_meaningful_error_lines(text)):
            return _clean_error_headline(line)
    return _manifest_error_message(manifest)


# 脚本工具：处理相关业务逻辑，对应 friendly_script_location。
def _friendly_script_location(script: dict[str, object], manifest: dict[str, object]) -> str:
    relative_path = str(script.get("relative_path") or script.get("filename") or "").replace("\\", "/")
    combined_text = "\n".join(
        str(manifest.get(key, "") or "") for key in ("stderr", "exception", "stdout")
    )
    frames = _TRACEBACK_FRAME_RE.findall(combined_text)
    script_frames: list[tuple[str, str, str]] = []
    for path_text, line_no, function_name in frames:
        normalized = path_text.replace("\\", "/")
        if relative_path and normalized.endswith(relative_path):
            script_frames.append((relative_path, line_no, function_name.strip()))
            continue
        marker = "/tool_library/scripts/"
        if marker in normalized:
            script_frames.append((normalized.split(marker, 1)[1], line_no, function_name.strip()))

    if not script_frames:
        return "脚本在读取上传文件或生成结果时中断，日志里没有给出更具体的文件行号。"

    path_text, line_no, function_name = script_frames[-1]
    step_text = f"，内部步骤：{function_name}" if function_name and function_name != "<module>" else ""
    return f"{path_text} 第 {line_no} 行附近{step_text}。"


# 脚本工具：处理相关业务逻辑，对应 script_upload_labels。
def _script_upload_labels(script: dict[str, object]) -> list[str]:
    adapter = script.get("adapter")
    if not isinstance(adapter, dict):
        return []
    fields = adapter.get("fields")
    if not isinstance(fields, list):
        return []
    labels: list[str] = []
    for field in fields:
        if not isinstance(field, dict):
            continue
        if field.get("kind") not in {"file", "files"}:
            continue
        label = str(field.get("label") or field.get("name") or "").strip()
        if label:
            labels.append(label)
    return labels


# 通用逻辑：处理相关业务逻辑，对应 friendly_error_suggestions。
def _friendly_error_suggestions(
    script: dict[str, object],
    manifest: dict[str, object],
    headline: str,
) -> list[str]:
    combined = "\n".join(
        str(manifest.get(key, "") or "") for key in ("stderr", "exception", "stdout")
    )
    haystack = f"{headline}\n{combined}"
    suggestions: list[str] = []
    relative_path = str(script.get("relative_path") or "")

    if "采购/生成雅森Kmart表.py" in relative_path:
        suggestions.append("先检查上传的 Kmart 总数据表和 Target 总数据表；这个工具主要依赖表头、供应商、数量、重量、箱规这些列。")

    missing_column_match = re.search(r"缺少必要列[:：]\s*([^\n。]+)", haystack)
    if missing_column_match:
        suggestions.append(f"上传表里缺少这些表头：{missing_column_match.group(1).strip()}。请打开 Excel 检查表头是否被改名、删除或放错行。")

    if "总数据表里没有找到 NPO 对应列" in haystack:
        suggestions.append("检查总数据表里 NPO 那一列是否还在，尤其是 Shipment Mode 和 PO No 中间的列不要被删除或整列为空。")

    if "总数据表里没有找到雅森供应商的数据" in haystack:
        suggestions.append("检查供应商列里是否有“雅森”；如果写成别名、多空格或在别的工作表里，工具会当成没有找到。")

    if "缺少数字" in haystack or "could not convert string to float" in haystack or "invalid literal" in haystack:
        suggestions.append("检查数量、毛重、净重、箱长、箱宽、箱高等应该填数字的列，里面不要有空白、文字、单位或特殊符号。")

    if "固定模板不存在" in haystack or "No such file" in haystack or "FileNotFoundError" in haystack:
        suggestions.append("如果提示模板或文件不存在，通常不是填写问题，而是网站服务器上的模板或路径配置需要管理员检查。")

    if "Permission denied" in haystack or "权限" in haystack:
        suggestions.append("如果提示权限问题，先确认要生成的文件没有被 Excel 打开；仍失败则请管理员检查服务器目录权限。")

    if "BadZipFile" in haystack or "File is not a zip file" in haystack:
        suggestions.append("上传的文件可能不是正常 Excel 工作簿，或文件已损坏。请重新从系统导出一份原始 Excel 后再试。")

    if not suggestions:
        upload_labels = _script_upload_labels(script)
        if upload_labels:
            suggestions.append(f"重新确认上传的是工具要求的文件：{'、'.join(upload_labels)}。")
        suggestions.append("打开上传文件检查表头、必填列和空白行，优先看最近修改过的那份文件。")
        suggestions.append("如果仍无法处理，请将页面上的失败原因和上传文件提供给维护人员。")

    deduped: list[str] = []
    for item in suggestions:
        if item not in deduped:
            deduped.append(item)
    return deduped[:5]


# 通用逻辑：处理相关业务逻辑，对应 friendly_failure_sections。
def _friendly_failure_sections(script: dict[str, object], manifest: dict[str, object]) -> list[str]:
    headline = _friendly_error_headline(manifest)
    upload_labels = _script_upload_labels(script)
    sections = [
        "先看这里:",
        "这次没有生成结果文件，脚本在处理上传文件时中断了。",
        f"错误重点: {headline}",
        f"出错位置: {_friendly_script_location(script, manifest)}",
    ]
    if upload_labels:
        sections.append(f"本工具要求的上传文件: {'、'.join(upload_labels)}")

    suggestions = _friendly_error_suggestions(script, manifest, headline)
    sections.extend(["", "优先检查:"])
    sections.extend(f"- {item}" for item in suggestions)
    sections.extend(
        [
            "",
            "技术详情:",
            "下面是给管理员或维护人员看的原始记录；普通使用者一般只需要看上面的“先看这里”。",
        ]
    )
    return sections


# 通用逻辑：构建页面、消息或处理器所需数据，对应 build_log_text。
def _build_log_text(script: dict[str, object], manifest: dict[str, object]) -> str:
    parts = [
        f"脚本: {script['relative_path']}",
        f"状态: {'成功' if manifest.get('ok') else '失败'}",
        "",
    ]
    if not manifest.get("ok"):
        parts.extend(_friendly_failure_sections(script, manifest))
        parts.append("")

    parts.append("消息框记录:")
    messages = manifest.get("messages", []) or []
    if messages:
        for item in messages:
            parts.append(f"- [{item.get('kind', 'info')}] {item.get('title', '')}: {item.get('message', '')}")
    else:
        parts.append("- 无")

    parts.extend(
        [
            "",
            "标准输出:",
            str(manifest.get("stdout", "") or "").strip() or "(空)",
            "",
            "标准错误:",
            str(manifest.get("stderr", "") or "").strip() or "(空)",
        ]
    )

    if manifest.get("exception"):
        parts.extend(["", "异常信息:", str(manifest["exception"])])

    return "\n".join(parts)


# 脚本工具：处理相关业务逻辑，对应 script_download_options。
def _script_download_options(script: dict[str, object]) -> dict[str, object]:
    adapter = script.get("adapter")
    if not isinstance(adapter, dict):
        return {}
    download_options = adapter.get("download")
    if not isinstance(download_options, dict):
        return {}
    return download_options


# 通用逻辑：处理相关业务逻辑，对应 selected_download_names。
def _selected_download_names(download_options: dict[str, object], field_values: dict[str, object]) -> set[str] | None:
    selection_field = str(download_options.get("selection_field") or "").strip()
    if not selection_field:
        return None

    allowed_names = {
        str(name).strip()
        for name in download_options.get("allowed_filenames", [])
        if str(name).strip()
    }
    selected_value = field_values.get(selection_field)
    if isinstance(selected_value, list):
        selected_names = {str(name).strip() for name in selected_value if str(name).strip()}
    else:
        selected_names = {str(selected_value).strip()} if str(selected_value or "").strip() else set()

    if allowed_names:
        selected_names &= allowed_names

    if not selected_names and download_options.get("require_selection"):
        raise ValueError("请至少选择一份需要导出的文件。")

    return selected_names


# 通用逻辑：处理相关业务逻辑，对应 dedupe_archive_member_name。
def _dedupe_archive_member_name(name: str, used_names: set[str]) -> str:
    candidate = name
    path = Path(name)
    parent = path.parent
    stem = path.stem or "file"
    suffix = path.suffix
    index = 2
    while candidate in used_names:
        next_name = f"{stem}_{index}{suffix}"
        candidate_path = parent / next_name if str(parent) != "." else Path(next_name)
        candidate = candidate_path.as_posix()
        index += 1
    used_names.add(candidate)
    return candidate


# 通用逻辑：构建页面、消息或处理器所需数据，对应 build_download_response。
def _build_download_response(
    script: dict[str, object],
    run_root: Path,
    manifest: dict[str, object],
    field_values: dict[str, object] | None = None,
):
    changed_files = [run_root / relative for relative in manifest.get("new_files", [])]
    changed_files = [path for path in changed_files if path.exists()]
    if not manifest.get("ok"):
        headline = _friendly_error_headline(manifest)
        return feedback_response("运行失败", [headline, *_friendly_error_suggestions(script, manifest, headline)])

    download_options = _script_download_options(script)
    flatten_archive = bool(download_options.get("flatten_archive"))
    selected_download_names = _selected_download_names(download_options, field_values or {})
    if selected_download_names is not None:
        changed_files = [path for path in changed_files if path.name in selected_download_names]

    if len(changed_files) == 1:
        file_path = changed_files[0]
        return _send_archived_bytes(
            file_path.read_bytes(),
            download_name=file_path.name,
            mimetype="application/octet-stream",
        )

    if len(changed_files) > 1:
        zip_buffer = io.BytesIO()
        used_names: set[str] = set()
        with zipfile.ZipFile(zip_buffer, "w", compression=zipfile.ZIP_DEFLATED) as archive:
            for file_path in changed_files:
                member_name = file_path.name if flatten_archive else file_path.relative_to(run_root).as_posix()
                archive.writestr(_dedupe_archive_member_name(member_name, used_names), file_path.read_bytes())
        zip_buffer.seek(0)
        return _send_archived_bytes(
            zip_buffer.getvalue(),
            download_name=f"{Path(str(script['filename'])).stem}_运行结果.zip",
            mimetype="application/zip",
        )

    messages = [str(item.get("message") or "").strip() for item in manifest.get("messages", [])
                if str(item.get("message") or "").strip()]
    return feedback_response("未生成结果文件", messages or ["本次处理没有产生可下载的文件，请检查上传内容和所选输出项。"])


# 脚本工具：执行工具处理流程，对应 run_script_entry。
def _run_script_entry(script: dict[str, object], field_values: dict[str, object], run_root: Path):
    internal_dir = run_root / ".internal"
    internal_dir.mkdir(parents=True, exist_ok=True)

    config = _build_script_execution_config(script, field_values, run_root)
    config_path = internal_dir / "config.json"
    manifest_path = internal_dir / "manifest.json"
    config_path.write_text(json.dumps(config, ensure_ascii=False, indent=2), encoding="utf-8")
    started_at = time.time()

    completed = subprocess.run(
        [str(RUNNER_PYTHON), str(BASE_DIR / "script_runner.py"), str(config_path), str(manifest_path)],
        text=True,
        capture_output=True,
        timeout=360,
        check=False,
    )

    manifest: dict[str, object] = {
        "ok": False,
        "stdout": completed.stdout,
        "stderr": completed.stderr,
        "messages": [],
        "new_files": [],
        "exception": "",
    }
    if manifest_path.exists():
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        if completed.stdout and not manifest.get("stdout"):
            manifest["stdout"] = completed.stdout
        if completed.stderr and not manifest.get("stderr"):
            manifest["stderr"] = completed.stderr
    elif completed.stderr:
        manifest["exception"] = completed.stderr

    if not manifest_path.exists() and not manifest.get("ok") and not manifest.get("new_files"):
        _record_tool_run_event(
            tool_key=str(script["id"]),
            tool_name=str(script["name"]),
            source_kind="script_tool",
            status="failed",
            duration_ms=int((time.time() - started_at) * 1000),
            upload_count=_count_uploaded_items(field_values),
            output_names=[],
            error_message=_friendly_error_headline(manifest),
            metadata=_tool_run_metadata(field_values),
        )
        raise RuntimeError(_friendly_error_headline(manifest))

    if manifest.get("ok"):
        selected = _selected_download_names(_script_download_options(script), field_values)
        available = [run_root / relative for relative in manifest.get("new_files", [])]
        available = [path for path in available if path.is_file() and (selected is None or path.name in selected)]
        dialog_failed = any(item.get("kind") == "error" for item in manifest.get("messages", []))
        if dialog_failed or not available:
            manifest["ok"] = False
            if not dialog_failed:
                manifest["exception"] = "本次处理没有产生可下载的文件，请检查上传内容和所选输出项。"
    output_names = [Path(relative).name for relative in manifest.get("new_files", [])] if manifest.get("ok") else []
    _record_tool_run_event(
        tool_key=str(script["id"]),
        tool_name=str(script["name"]),
        source_kind="script_tool",
        status="success" if manifest.get("ok") else "failed",
        duration_ms=int((time.time() - started_at) * 1000),
        upload_count=_count_uploaded_items(field_values),
        output_names=output_names,
        error_message="" if manifest.get("ok") else _friendly_error_headline(manifest),
        metadata=_tool_run_metadata(field_values),
    )
    return _build_download_response(script, run_root, manifest, field_values)


# 脚本工具：处理相关业务逻辑，对应 collect_script_field_values。
def _collect_script_field_values(adapter: dict[str, object], run_root: Path):
    field_values: dict[str, object] = {}
    inputs_root = run_root / "inputs"
    inputs_root.mkdir(parents=True, exist_ok=True)

    for field in adapter.get("fields", []):
        field_name = str(field["name"])
        kind = str(field["kind"])
        if kind in {"file", "files", "directory"}:
            value = _save_uploaded_field(field, request.files.getlist(field_name), inputs_root / field_name)
            if field.get("required") and not value:
                raise ValueError(f"请先提供：{field['label']}")
            field_values[field_name] = value
        elif kind == "checkbox_group":
            selected_values = [
                str(value).strip()
                for value in request.form.getlist(field_name)
                if str(value).strip()
            ]
            allowed_values: set[str] = set()
            for option in field.get("options", []):
                if isinstance(option, dict):
                    option_value = str(option.get("value") or "").strip()
                else:
                    option_value = str(option).strip()
                if option_value:
                    allowed_values.add(option_value)
            if allowed_values:
                selected_values = [value for value in selected_values if value in allowed_values]
            if field.get("required") and not selected_values:
                raise ValueError(f"请至少选择：{field['label']}")
            field_values[field_name] = selected_values
        else:
            submitted = request.form.get(field_name)
            if submitted is None or submitted == "":
                submitted = field.get("default", "")
            field_values[field_name] = submitted

    return field_values


# 路由：处理 GET/POST /setup-admin，连接请求与管理员后台处理逻辑。
@app.route("/setup-admin", methods=["GET", "POST"])
def setup_admin():
    if _auth_has_users():
        if _is_admin(getattr(g, "auth_user", None)):
            return redirect(url_for("admin_users"))
        return redirect(url_for("login"))

    if request.method == "POST":
        username = request.form.get("username", "")
        display_name = request.form.get("display_name", "")
        department_id = request.form.get("department_id", "")
        job_title = request.form.get("job_title", "")
        password = request.form.get("password", "")
        password_confirm = request.form.get("password_confirm", "")

        try:
            validate_username(username)
            validate_password(password)
            if password != password_confirm:
                raise ValueError("两次输入的密码不一致。")
            user = create_user(
                _ensure_auth_store(),
                username=username,
                password=password,
                role=ROLE_ADMIN,
                display_name=display_name,
                department_id=department_id,
                job_title=job_title,
            )
        except Exception as exc:
            flash(f"管理员初始化失败：{exc}")
        else:
            session[AUTH_SESSION_USER_ID_KEY] = int(user["id"])
            session[AUTH_SESSION_LOGIN_AT_KEY] = time.time()
            session.permanent = True
            record_login(_ensure_auth_store(), int(user["id"]))
            flash("管理员账号创建成功。")
            return redirect(url_for("admin_users"))

    return render_template("setup_admin.html", departments=DEPARTMENTS)


# 路由：处理 GET/POST /login，连接请求与通用逻辑处理逻辑。
@app.route("/login", methods=["GET", "POST"])
def login():
    if _auth_setup_required():
        return redirect(url_for("setup_admin"))

    if getattr(g, "auth_user", None):
        return redirect(_auth_redirect_target())

    if request.method == "POST":
        username = request.form.get("username", "")
        password = request.form.get("password", "")
        user = verify_user_password(_ensure_auth_store(), username, password)
        if user is None:
            flash("用户名或密码不正确。")
        elif not user.get("is_active"):
            flash("这个账号已被停用，请联系管理员。")
        elif (
            str(user.get("account_type") or "").strip().lower() not in ACCOUNT_TYPE_VALUES
            or str(user.get("role") or "").strip().lower() not in {ROLE_ADMIN, ROLE_USER}
            or (
                is_guest_account(user)
                and str(user.get("role") or "").strip().lower() != ROLE_USER
            )
        ):
            flash("这个账号的访问配置无效，请联系管理员。")
        elif is_user_expired(user):
            flash("这个游客账号已过期，请联系管理员。")
        else:
            session[AUTH_SESSION_USER_ID_KEY] = int(user["id"])
            session[AUTH_SESSION_LOGIN_AT_KEY] = time.time()
            session.permanent = True
            record_login(_ensure_auth_store(), int(user["id"]))
            flash("登录成功。")
            return redirect(_auth_redirect_target())

    return render_template("login.html", next=_safe_next_url(request.values.get("next", "")))


# 路由：处理 GET/POST /logout，连接请求与通用逻辑处理逻辑。
@app.route("/logout", methods=["GET", "POST"])
def logout():
    _clear_auth_session()
    flash("已退出登录。")
    return redirect(url_for("login"))


# 路由：处理 GET/POST /account/password，连接请求与个人工作台处理逻辑。
@app.route("/account/password", methods=["GET", "POST"])
def account_password():
    user = getattr(g, "auth_user", None)
    if not user:
        return redirect(url_for("login"))

    if request.method == "POST":
        current_password = request.form.get("current_password", "")
        new_password = request.form.get("new_password", "")
        password_confirm = request.form.get("password_confirm", "")

        try:
            if not check_password_hash(str(user["password_hash"]), current_password):
                raise ValueError("当前密码不正确。")
            validate_password(new_password)
            if new_password != password_confirm:
                raise ValueError("两次输入的新密码不一致。")
            if current_password == new_password:
                raise ValueError("新密码不能和当前密码相同。")
            update_user_password(_ensure_auth_store(), int(user["id"]), new_password)
            flash("密码修改成功。")
            return redirect(url_for("account_password"))
        except Exception as exc:
            flash(f"密码修改失败：{exc}")

    return render_template("account_password.html")


# 通用逻辑：处理相关业务逻辑，对应 event_belongs_to_user。
def _event_belongs_to_user(event: dict[str, object] | None, user: dict[str, object] | None) -> bool:
    if not event or not user or not user.get("id"):
        return False
    try:
        return int(event.get("user_id") or 0) == int(user["id"])
    except Exception:
        return False


# 通用逻辑：下载生成文件或模板，对应 download_archived_user_file。
def _download_archived_user_file(base_dir: Path, archive_relpath: str, *, download_name: str):
    archive_path = _archived_file_path(base_dir, archive_relpath)
    if archive_path is None:
        flash("文件路径无效。")
        return None
    if not archive_path.exists():
        flash("归档文件已经不存在。")
        return None
    return send_file(
        archive_path,
        as_attachment=True,
        download_name=download_name,
        mimetype="application/octet-stream",
    )


# 路由：处理 GET /account/history，连接请求与个人工作台处理逻辑。
@app.get("/account/history")
def account_history():
    user = getattr(g, "auth_user", None)
    if not user:
        return redirect(url_for("login", next=url_for("account_history")))

    analytics_db = _ensure_analytics_db()
    user_id = int(user["id"])
    generated_files = list_generated_file_events(analytics_db, user_id=user_id, limit=200)
    uploads = list_upload_events(analytics_db, user_id=user_id, limit=200)
    ai_events = list_ai_events(analytics_db, user_id=user_id, limit=200)

    for item in generated_files:
        item["metadata"] = _decode_json_text(item.get("metadata_json"), {})

    return render_template(
        "account_history.html",
        generated_files=generated_files,
        uploads=uploads,
        ai_events=ai_events,
    )


# 路由：处理 GET /account/workbench，连接请求与个人工作台处理逻辑。
@app.get("/account/workbench")
def account_workbench():
    user = getattr(g, "auth_user", None)
    if not user:
        return redirect(url_for("login", next=url_for("account_workbench")))

    script_directory = _script_directory()
    context = _base_template_context(script_directory)
    analytics_db = _ensure_analytics_db()
    user_id = int(user["id"])
    generated_files = list_generated_file_events(analytics_db, user_id=user_id, limit=10)
    uploads = list_upload_events(analytics_db, user_id=user_id, limit=10)
    ai_events = list_ai_events(analytics_db, user_id=user_id, limit=10)
    recent_tools = list(context.get("recent_tools") or [])[:12]
    fallback_tools = []
    if not recent_tools:
        fallback_tools = _recommended_tools_for_user(user, list(context.get("home_tools") or []), limit=12)

    for item in generated_files:
        item["metadata"] = _decode_json_text(item.get("metadata_json"), {})

    workbench_mailbox = build_workbench_mailbox_summary(_MAILBOX_ROUTE_DEPS, user_id)
    context.update(
        {
            "workbench_pinned_tools": list(context.get("pinned_tools") or context.get("favorite_tools") or [])[:12],
            "workbench_favorite_tools": list(context.get("pinned_tools") or context.get("favorite_tools") or [])[:12],
            "workbench_recent_tools": recent_tools,
            "workbench_generated_files": generated_files,
            "workbench_uploads": uploads,
            "workbench_ai_events": ai_events,
            "workbench_fallback_tools": fallback_tools,
            "workbench_mailbox": workbench_mailbox,
        }
    )
    response = app.make_response(render_template("account_workbench.html", **context))
    response.headers["Cache-Control"] = "no-store, private"
    response.headers["Pragma"] = "no-cache"
    response.headers["Referrer-Policy"] = "no-referrer"
    return response


# 个人工作台：处理相关业务逻辑，对应 account_tool_pin_response。
def _account_tool_pin_response():
    user = getattr(g, "auth_user", None)
    if not user or not user.get("id"):
        return jsonify({"ok": False, "error": "请先登录后再置顶工具。"}), 401

    payload = request.get_json(silent=True) if request.is_json else {}
    catalog_key = str((payload or {}).get("catalog_key") or request.form.get("catalog_key") or "").strip()
    next_pin_raw = (payload or {}).get("is_pinned")
    if next_pin_raw is None:
        next_pin_raw = (payload or {}).get("is_favorite")
    if next_pin_raw is None:
        next_pin_raw = request.form.get("is_pinned", request.form.get("is_favorite", "1"))
    is_pinned = str(next_pin_raw).strip().lower() in {"1", "true", "yes", "on"}
    return_to = _safe_next_url(str(request.form.get("return_to") or ""))

    try:
        preference = set_tool_pinned(
            _ensure_preferences_db(),
            user_id=int(user["id"]),
            catalog_key=catalog_key,
            is_pinned=is_pinned,
        )
    except Exception as exc:
        if request.headers.get("X-Requested-With") == "fetch" or request.is_json:
            return jsonify({"ok": False, "error": str(exc)}), 400
        flash(f"置顶操作失败：{exc}")
        return redirect(return_to or url_for("index"))

    if request.headers.get("X-Requested-With") == "fetch" or request.is_json:
        return jsonify(
            {
                "ok": True,
                "catalog_key": catalog_key,
                "is_pinned": bool(preference.get("is_pinned") or preference.get("is_favorite")),
                "is_favorite": bool(preference.get("is_favorite")),
                "pinned_order": preference.get("pinned_order"),
            }
        )

    flash("已置顶工具。" if is_pinned else "已取消置顶。")
    return redirect(return_to or url_for("index"))


# 路由：处理 POST /account/tool-preferences/pin，连接请求与个人工作台处理逻辑。
@app.post("/account/tool-preferences/pin")
def account_tool_pin():
    return _account_tool_pin_response()


# 路由：处理 POST /account/tool-preferences/favorite，连接请求与个人工作台处理逻辑。
@app.post("/account/tool-preferences/favorite")
def account_tool_favorite():
    return _account_tool_pin_response()


# 路由：处理 GET /account/uploads/<int:upload_id>/download，连接请求与个人工作台处理逻辑。
@app.get("/account/uploads/<int:upload_id>/download")
def account_upload_download(upload_id: int):
    user = getattr(g, "auth_user", None)
    event = get_upload_event(_ensure_analytics_db(), upload_id)
    if not _event_belongs_to_user(event, user):
        flash("你暂时不能下载这份文件。")
        return redirect(url_for("account_history"))

    response = _download_archived_user_file(
        UPLOAD_ARCHIVE_DIR,
        str(event.get("archive_relpath") or ""),
        download_name=str(event.get("original_name") or "上传文件"),
    )
    if response is None:
        return redirect(url_for("account_history"))
    return response


# 路由：处理 GET /account/generated-files/<int:file_id>/download，连接请求与个人工作台处理逻辑。
@app.get("/account/generated-files/<int:file_id>/download")
def account_generated_download(file_id: int):
    user = getattr(g, "auth_user", None)
    event = get_generated_file_event(_ensure_analytics_db(), file_id)
    if not _event_belongs_to_user(event, user):
        flash("你暂时不能下载这份结果文件。")
        return redirect(url_for("account_history"))

    response = _download_archived_user_file(
        GENERATED_FILE_ARCHIVE_DIR,
        str(event.get("archive_relpath") or ""),
        download_name=str(event.get("output_name") or "结果文件"),
    )
    if response is None:
        return redirect(url_for("account_history"))
    return response


# 管理员后台：构造账号、维护和工具治理写入页 route module 依赖。
def _admin_management_route_deps() -> AdminManagementRouteDeps:
    return AdminManagementRouteDeps(
        admin_console_path=ADMIN_CONSOLE_PATH,
        ensure_auth_store=_ensure_auth_store,
        ensure_preferences_db=_ensure_preferences_db,
        ensure_product_library_db=_ensure_product_library_db,
        ensure_analytics_db=_ensure_analytics_db,
        ensure_packaging_approval_db=_ensure_packaging_approval_db,
        is_admin=_is_admin,
        current_user_id=_current_user_id,
        display_name=_display_name,
        safe_next_url=_safe_next_url,
        safe_error_summary=_safe_error_summary,
        events_with_catalog_keys=_events_with_catalog_keys,
        script_directory=_script_directory,
        catalog_entries=_catalog_entries,
        base_template_context=_base_template_context,
        catalog_usage_stats=_catalog_usage_stats,
        department_name_by_id=_department_name_by_id,
        list_users=list_users,
        list_tool_run_events=list_tool_run_events,
        count_upload_events=count_upload_events,
        count_generated_file_events=count_generated_file_events,
        count_ai_events=count_ai_events,
        storage_status_context=_storage_status_context,
        safe_directory_size=_safe_directory_size,
        format_storage_bytes=_format_storage_bytes,
        list_packaging_approval_projects=list_packaging_approval_projects,
        dingtalk_bot_config=_dingtalk_bot_config,
        dingtalk_bot_runtime_state=_dingtalk_bot_runtime_state,
        dingtalk_bot_log_path=_dingtalk_bot_log_path,
        dingtalk_bot_state_path=_dingtalk_bot_state_path,
        packaging_approval_dingtalk_log=_packaging_approval_dingtalk_log,
        external_url_for=_external_url_for,
        send_markdown_message=send_markdown_message,
        product_library_editor_map=_product_library_editor_map,
        feature_access_controls=_feature_access_controls,
        feature_access_map=_feature_access_map,
        feature_access_control_map=FEATURE_ACCESS_CONTROLS,
        departments=DEPARTMENTS,
        tool_catalog=TOOL_CATALOG,
        port=PORT,
        runtime_dir=RUNTIME_DIR,
        analytics_db_path=ANALYTICS_DB_PATH,
        packaging_approval_state_dir=PACKAGING_APPROVAL_STATE_DIR,
        upload_archive_dir=UPLOAD_ARCHIVE_DIR,
        generated_file_archive_dir=GENERATED_FILE_ARCHIVE_DIR,
        product_library_state_dir=PRODUCT_LIBRARY_STATE_DIR,
        packaging_approval_dingtalk_log_path=PACKAGING_APPROVAL_DINGTALK_LOG_PATH,
    )


# 管理员后台：包装确认后台仍复用这些展示 helper。
def _admin_ops_short_time(value: object) -> str:
    return admin_ops_short_time(value)


def _admin_ops_line_count(path: Path) -> int:
    return admin_ops_line_count(path)


def _admin_dingtalk_bot_view(channel: str) -> dict[str, object]:
    return admin_dingtalk_bot_view(channel, _admin_management_route_deps())


# 包装审批：处理相关业务逻辑，对应 admin_packaging_approval_member_context。
def _admin_packaging_approval_member_context() -> dict[str, object]:
    db_path = _ensure_packaging_approval_db()
    role_settings = list_packaging_approval_reviewer_role_settings(db_path)
    role_members = {
        role_key: {int(user_id) for user_id in user_ids}
        for role_key, user_ids in list_packaging_approval_reviewer_role_members(db_path).items()
    }
    role_member_orders = list_packaging_approval_reviewer_role_member_orders(db_path)
    active_users = _packaging_approval_active_users()
    active_user_order = {int(user["id"]): index for index, user in enumerate(active_users) if user.get("id") is not None}
    role_views: list[dict[str, object]] = []
    configured_count = 0
    selected_total = 0
    department_total = 0

    for role in _packaging_approval_review_roles(role_settings):
        role_key = str(role.get("key") or "")
        department_id = str(role.get("department_id") or "").strip().lower()
        department_users = [
            user
            for user in active_users
            if str(user.get("department_id") or "").strip().lower() == department_id
        ]
        role_setting = role_settings.get(role_key, {})
        member_sort_orders = role_member_orders.get(role_key, {})
        department_users.sort(
            key=lambda user: (
                member_sort_orders.get(int(user.get("id") or 0)) or 100000 + active_user_order.get(int(user.get("id") or 0), 0),
                str(user.get("label") or "").lower(),
            )
        )
        is_configured = _packaging_approval_scope_is_configured(role_setting)
        configured_count += 1 if is_configured else 0
        saved_user_ids = role_members.get(role_key, set())
        effective_user_ids = saved_user_ids if is_configured else {int(user["id"]) for user in department_users}
        member_views = []
        for default_index, user in enumerate(department_users, start=1):
            user_id = int(user["id"])
            enabled = user_id in effective_user_ids
            sort_order = int(member_sort_orders.get(user_id) or (default_index * 10))
            dingtalk_mobile = _packaging_approval_dingtalk_mobile(user.get("dingtalk_mobile"))
            dingtalk_userid = str(user.get("dingtalk_userid") or "").strip()
            dingtalk_unionid = str(user.get("dingtalk_unionid") or "").strip()
            dingtalk_mention_name = str(user.get("dingtalk_mention_name") or "").strip().lstrip("@")
            dingtalk_target_parts = []
            if dingtalk_mobile:
                dingtalk_target_parts.append("手机号")
            if dingtalk_userid:
                dingtalk_target_parts.append("userId")
            has_precise_dingtalk_target = bool(dingtalk_mobile or dingtalk_userid)
            has_mention_override = bool(dingtalk_mention_name)
            if has_mention_override:
                dingtalk_target_label = dingtalk_mention_name
                dingtalk_status_label = f"例外 @ · {dingtalk_mention_name}"
                dingtalk_status_mode = "alias"
            elif has_precise_dingtalk_target:
                dingtalk_target_label = " / ".join(dingtalk_target_parts)
                dingtalk_status_label = f"精准 @ · {dingtalk_target_label}"
                dingtalk_status_mode = "precise"
            else:
                dingtalk_target_label = "显示名称"
                dingtalk_status_label = "默认姓名 @"
                dingtalk_status_mode = "default"
            member_views.append(
                {
                    **user,
                    "enabled": enabled,
                    "sort_order": sort_order,
                    "dingtalk_mobile": dingtalk_mobile,
                    "dingtalk_userid": dingtalk_userid,
                    "dingtalk_unionid": dingtalk_unionid,
                    "dingtalk_mention_name": dingtalk_mention_name,
                    "dingtalk_target_ready": has_precise_dingtalk_target or has_mention_override,
                    "dingtalk_todo_ready": bool(dingtalk_unionid),
                    "dingtalk_target_label": dingtalk_target_label,
                    "dingtalk_status_label": dingtalk_status_label,
                    "dingtalk_status_mode": dingtalk_status_mode,
                    "search_text": " ".join(
                        [
                            str(user.get("label") or ""),
                            str(user.get("username") or ""),
                            str(user.get("department_name") or ""),
                            str(user.get("job_title") or ""),
                            dingtalk_mobile,
                            dingtalk_userid,
                            dingtalk_unionid,
                            dingtalk_mention_name,
                            "待办已配" if dingtalk_unionid else "待办未配",
                            dingtalk_status_label,
                        ]
                    ),
                }
            )
        member_views.sort(
            key=lambda user: (
                int(user.get("sort_order") or 0),
                str(user.get("label") or user.get("username") or "").lower(),
            )
        )
        selected_count = sum(1 for user in member_views if user["enabled"])
        selected_total += selected_count
        department_total += len(department_users)
        role_views.append(
            {
                **role,
                "anchor": f"role-{role_key}",
                "is_configured": is_configured,
                "setting": role_setting,
                "sort_order": _packaging_approval_role_sort_order(role_key, role_settings),
                "users": member_views,
                "department_user_count": len(department_users),
                "selected_count": selected_count,
            }
        )

    return {
        "roles": role_views,
        "configured_count": configured_count,
        "unconfigured_count": max(len(role_views) - configured_count, 0),
        "selected_total": selected_total,
        "department_total": department_total,
        "open_tool_route": url_for("packaging_approval_home"),
    }


PACKAGING_APPROVAL_MANUAL_NOTIFY_OPTIONS = [
    {
        "key": "project_created",
        "label": "新建确认流程",
        "event_key": "project_created",
        "target": "participants",
        "description": "通知当前项目接收人查看新设计稿。",
    },
    {
        "key": "version_uploaded",
        "label": "上传新版本",
        "event_key": "version_uploaded",
        "target": "participants",
        "description": "通知当前项目接收人查看最新版本。",
    },
    {
        "key": "participants_updated",
        "label": "调整接收人",
        "event_key": "participants_updated",
        "target": "participants",
        "description": "通知项目接收人确认新的审核安排。",
    },
    {
        "key": "reviewer_daily_reminder",
        "label": "待办催办",
        "event_key": "reviewer_daily_reminder",
        "target": "pending",
        "description": "只 @ 当前还没有评论或确认的人。",
    },
    {
        "key": "comment_added",
        "label": "新增评论",
        "event_key": "comment_added",
        "target": "participants",
        "description": "通知接收人查看新增评论。",
    },
    {
        "key": "decision_approved",
        "label": "确认状态：已确认",
        "event_key": "decision_updated",
        "target": "participants_creator",
        "extra_fields": [("确认结果", "已确认")],
        "description": "模拟通过类确认状态通知。",
    },
    {
        "key": "decision_changes_requested",
        "label": "确认状态：需修改",
        "event_key": "decision_updated",
        "target": "participants_creator",
        "extra_fields": [("确认结果", "需修改")],
        "description": "模拟需修改类确认状态通知。",
    },
    {
        "key": "decision_withdrawn",
        "label": "撤回确认",
        "event_key": "decision_withdrawn",
        "target": "participants_creator",
        "description": "通知接收人查看撤回后的状态。",
    },
    {
        "key": "status_reviewing",
        "label": "项目状态：内部审核中",
        "event_key": "participants_updated",
        "target": "participants",
        "extra_fields": [("项目状态", "内部审核中")],
        "description": "手动发送内部审核中的状态提醒。",
    },
    {
        "key": "status_needs_revision",
        "label": "项目状态：需修改",
        "event_key": "decision_updated",
        "target": "participants_creator",
        "extra_fields": [("审核状态", "需修改")],
        "description": "手动发送需修改状态提醒。",
    },
    {
        "key": "status_approved_internal",
        "label": "项目状态：内部已定稿",
        "event_key": "decision_updated",
        "target": "participants_creator",
        "extra_fields": [("审核状态", "内部已定稿")],
        "description": "手动发送内部已定稿状态提醒。",
    },
    {
        "key": "completed",
        "label": "内部完成",
        "event_key": "completed",
        "target": "participants_creator",
        "description": "通知接收人和设计创建人内部完成。",
    },
    {
        "key": "archived",
        "label": "存档校样",
        "event_key": "archived",
        "target": "participants_creator",
        "description": "通知项目已存档。",
    },
    {
        "key": "deleted",
        "label": "删除校样",
        "event_key": "deleted",
        "target": "participants_creator",
        "description": "通知项目已删除。",
    },
    {
        "key": "restored",
        "label": "恢复校样",
        "event_key": "restored",
        "target": "participants_creator",
        "description": "通知项目已恢复。",
    },
]

PACKAGING_APPROVAL_MANUAL_NOTIFY_TARGET_SCOPES = [
    {"key": "default", "label": "按消息类型默认", "description": "使用上面消息类型的推荐接收范围。"},
    {"key": "participants", "label": "当前项目接收人", "description": "发送给项目里已选的审核接收人。"},
    {"key": "pending", "label": "只发未处理审稿人", "description": "只 @ 当前仍待处理的人。"},
    {"key": "creator", "label": "只发设计/创建人", "description": "只通知项目创建人。"},
    {"key": "participants_creator", "label": "接收人 + 设计", "description": "通知项目接收人，同时带上设计创建人。"},
]


# 包装审批：处理相关业务逻辑，对应 admin_packaging_approval_manual_option_map。
def _admin_packaging_approval_manual_option_map() -> dict[str, dict[str, object]]:
    return {str(item.get("key") or ""): item for item in PACKAGING_APPROVAL_MANUAL_NOTIFY_OPTIONS}


# 包装审批：处理相关业务逻辑，对应 admin_packaging_approval_recent_dingtalk_logs。
def _admin_packaging_approval_recent_dingtalk_logs(limit: int = 8) -> list[dict[str, object]]:
    if not PACKAGING_APPROVAL_DINGTALK_LOG_PATH.exists():
        return []
    rows: list[dict[str, object]] = []
    try:
        lines = PACKAGING_APPROVAL_DINGTALK_LOG_PATH.read_text(encoding="utf-8", errors="ignore").splitlines()
    except Exception:
        return []
    for line in reversed(lines):
        try:
            item = json.loads(line)
        except Exception:
            continue
        event_key = str(item.get("event_key") or "")
        created_at = _packaging_approval_timestamp(item.get("created_at"))
        project_marker = item.get("project_id") or item.get("project_ids")
        version_marker = item.get("version_id") or item.get("version_ids")
        duplicate_key = (
            event_key,
            json.dumps(project_marker, ensure_ascii=False, sort_keys=True, default=str),
            json.dumps(version_marker, ensure_ascii=False, sort_keys=True, default=str),
            str(item.get("user_id") or ""),
            str(item.get("status") or ""),
            str(item.get("message_type") or ""),
            str(item.get("trigger_source") or ""),
        )
        if rows and rows[-1].get("_duplicate_key") == duplicate_key:
            previous_created_at = float(rows[-1].get("_created_at_ts") or 0)
            if not previous_created_at or not created_at or abs(previous_created_at - created_at) <= 60:
                rows[-1]["duplicate_count"] = int(rows[-1].get("duplicate_count") or 1) + 1
                continue
        rows.append(
            {
                "created_at": item.get("created_at"),
                "_created_at_ts": created_at,
                "_duplicate_key": duplicate_key,
                "event_key": event_key,
                "event_label": PACKAGING_APPROVAL_EVENT_LABELS.get(event_key, event_key or "通知"),
                "status": str(item.get("status") or ""),
                "message": str(item.get("message") or ""),
                "errcode": item.get("errcode"),
                "project_id": project_marker,
                "message_type": str(item.get("message_type") or ""),
                "trigger_source": str(item.get("trigger_source") or ""),
                "recipient_count": int(item.get("recipient_count") or item.get("item_count") or 0),
                "at_mobile_count": int(item.get("at_mobile_count") or 0),
                "at_userid_count": int(item.get("at_userid_count") or 0),
                "time_label": _admin_ops_short_time(item.get("created_at")),
                "duplicate_count": 1,
            }
        )
        if len(rows) >= limit:
            break
    for row in rows:
        row.pop("_duplicate_key", None)
        row.pop("_created_at_ts", None)
    return rows


# 包装审批：处理相关业务逻辑，对应 admin_packaging_approval_project_options。
def _admin_packaging_approval_project_options(limit: int = 160) -> list[dict[str, object]]:
    db_path = _ensure_packaging_approval_db()
    raw_projects = [
        *list_packaging_approval_projects(db_path, limit=limit),
        *list_packaging_approval_projects(db_path, status="archived", limit=40),
        *list_packaging_approval_projects(db_path, status="deleted", limit=40),
    ]
    seen_ids: set[int] = set()
    options: list[dict[str, object]] = []
    for raw_project in raw_projects:
        try:
            project_id = int(raw_project.get("id") or 0)
        except Exception:
            continue
        if project_id <= 0 or project_id in seen_ids:
            continue
        seen_ids.add(project_id)
        try:
            project = _packaging_approval_project_view(raw_project)
        except Exception:
            project = raw_project
        summary = project.get("summary") if isinstance(project.get("summary"), dict) else {}
        current_version = project.get("current_version") if isinstance(project.get("current_version"), dict) else {}
        options.append(
            {
                "id": project_id,
                "title": str(project.get("title") or f"包装设计稿 #{project_id}"),
                "status": str(project.get("effective_status") or project.get("status") or ""),
                "status_label": str(project.get("status_label") or _packaging_approval_status_label(project.get("status"))),
                "version_label": str(current_version.get("version_label") or project.get("current_version_label") or "当前版本"),
                "pending_count": int(summary.get("reviewer_pending_count") or summary.get("pending_count") or 0),
                "updated_at": project.get("updated_at"),
                "updated_at_label": _admin_ops_short_time(project.get("updated_at")),
            }
        )
    return options


# 包装审批：处理相关业务逻辑，对应 admin_packaging_approval_manual_notify_context。
def _admin_packaging_approval_manual_notify_context() -> dict[str, object]:
    now = time.time()
    reminder_state = _packaging_approval_read_reminder_state()
    state_items = reminder_state.get("items")
    if not isinstance(state_items, dict):
        state_items = {}
    pending_items = _packaging_approval_pending_reviewer_reminder_items(now)
    due_items = [
        item
        for item in pending_items
        if _packaging_approval_reminder_item_due(item, state_items, now=now)
    ]
    bot = _admin_dingtalk_bot_view("primary")
    return {
        "route": url_for("admin_packaging_approval_manual_notify"),
        "bot": bot,
        "options": PACKAGING_APPROVAL_MANUAL_NOTIFY_OPTIONS,
        "target_scopes": PACKAGING_APPROVAL_MANUAL_NOTIFY_TARGET_SCOPES,
        "projects": _admin_packaging_approval_project_options(),
        "recent_logs": _admin_packaging_approval_recent_dingtalk_logs(),
        "pending_count": len(pending_items),
        "due_count": len(due_items),
        "log_count": _admin_ops_line_count(PACKAGING_APPROVAL_DINGTALK_LOG_PATH),
    }


# 包装审批：处理相关业务逻辑，对应 admin_packaging_approval_manual_notify_redirect_url。
def _admin_packaging_approval_manual_notify_redirect_url() -> str:
    return _safe_next_url(request.form.get("return_to", "")) or url_for(
        "admin_packaging_approval",
        _anchor="manual-dingtalk-notify",
    )


# 包装审批：处理相关业务逻辑，对应 admin_packaging_approval_pending_user_ids。
def _admin_packaging_approval_pending_user_ids(project: dict[str, object]) -> list[int]:
    summary = project.get("summary") if isinstance(project.get("summary"), dict) else {}
    user_ids: list[int] = []
    for person in list(summary.get("pending_reviewer_people") or []):
        try:
            user_id = int(person.get("user_id") or 0)
        except Exception:
            continue
        if user_id > 0 and user_id not in user_ids:
            user_ids.append(user_id)
    return user_ids


# 包装审批：处理相关业务逻辑，对应 admin_packaging_approval_pending_names。
def _admin_packaging_approval_pending_names(project: dict[str, object]) -> list[str]:
    summary = project.get("summary") if isinstance(project.get("summary"), dict) else {}
    names: list[str] = []
    for person in list(summary.get("pending_reviewer_people") or []):
        name = str(person.get("name") or "").strip()
        if name and name not in names:
            names.append(name)
    return names


# 包装审批：处理相关业务逻辑，对应 admin_packaging_approval_manual_target。
def _admin_packaging_approval_manual_target(
    project: dict[str, object],
    *,
    selected_scope: str,
    default_scope: str,
) -> dict[str, object]:
    scope = selected_scope if selected_scope != "default" else default_scope
    valid_scopes = {str(item["key"]) for item in PACKAGING_APPROVAL_MANUAL_NOTIFY_TARGET_SCOPES}
    if scope not in valid_scopes - {"default"}:
        scope = "participants"
    pending_user_ids = _admin_packaging_approval_pending_user_ids(project)
    include_participants = scope in {"participants", "participants_creator"}
    include_creator = scope in {"creator", "participants_creator"}
    include_user_ids: list[int] = []
    if scope == "pending":
        if not pending_user_ids:
            raise ValueError("这个项目当前没有未处理审稿人，不需要发送待办催办。")
        include_participants = False
        include_creator = False
        include_user_ids = pending_user_ids
    label = next(
        (str(item.get("label") or scope) for item in PACKAGING_APPROVAL_MANUAL_NOTIFY_TARGET_SCOPES if str(item.get("key")) == scope),
        scope,
    )
    return {
        "scope": scope,
        "label": label,
        "include_participants": include_participants,
        "include_creator": include_creator,
        "include_user_ids": include_user_ids,
        "pending_user_ids": pending_user_ids,
    }


# 路由：处理 GET/POST f'{ADMIN_CONSOLE_PATH}/packaging-approval'，连接请求与包装审批处理逻辑。
@app.route(f"{ADMIN_CONSOLE_PATH}/packaging-approval", methods=["GET", "POST"])
def admin_packaging_approval():
    if request.method == "POST":
        action = str(request.form.get("action") or "members").strip().lower()
        role_key = str(request.form.get("role_key") or "").strip()
        roles_by_key = {str(role.get("key") or ""): role for role in PACKAGING_APPROVAL_REVIEW_ROLES}
        try:
            if action == "role_order":
                role_sort_orders: dict[str, int] = {}
                for order_role_key in roles_by_key:
                    try:
                        sort_order = int(request.form.get(f"role_sort_order_{order_role_key}") or 0)
                    except Exception:
                        sort_order = 0
                    role_sort_orders[order_role_key] = max(sort_order, 0)
                set_packaging_approval_reviewer_role_sort_orders(
                    _ensure_packaging_approval_db(),
                    role_sort_orders=role_sort_orders,
                    updated_by_user_id=_current_user_id(),
                    updated_by_name=_display_name(getattr(g, "auth_user", None)) or "管理员",
                )
                flash("包装确认部门显示顺序已保存。")
                return redirect(url_for("admin_packaging_approval"))

            role = roles_by_key.get(role_key)
            if role is None:
                raise ValueError("审核部门无效。")
            department_id = str(role.get("department_id") or "").strip().lower()
            department_users = [
                user
                for user in _packaging_approval_active_users()
                if str(user.get("department_id") or "").strip().lower() == department_id
            ]
            valid_user_ids = {int(user["id"]) for user in department_users}
            member_sort_orders: dict[int, int] = {}
            for default_index, user in enumerate(department_users, start=1):
                user_id = int(user["id"])
                try:
                    sort_order = int(request.form.get(f"member_sort_order_{user_id}") or 0)
                except Exception:
                    sort_order = 0
                member_sort_orders[user_id] = sort_order if sort_order > 0 else default_index * 10
            requested_user_ids: list[int] = []
            seen_user_ids: set[int] = set()
            for raw_user_id in request.form.getlist("member_user_ids"):
                try:
                    user_id = int(raw_user_id)
                except Exception:
                    continue
                if user_id in valid_user_ids and user_id not in seen_user_ids:
                    seen_user_ids.add(user_id)
                    requested_user_ids.append(user_id)
            requested_user_ids.sort(key=lambda user_id: (member_sort_orders.get(user_id, 100000), user_id))
            result = set_packaging_approval_reviewer_role_members(
                _ensure_packaging_approval_db(),
                role_key=role_key,
                user_ids=requested_user_ids,
                user_sort_orders=member_sort_orders,
                updated_by_user_id=_current_user_id(),
                updated_by_name=_display_name(getattr(g, "auth_user", None)) or "管理员",
            )
            flash(f"{role.get('label') or role_key}审核人范围与人员顺序已保存：{len(result.get('user_ids') or [])} 人。")
        except Exception as exc:
            flash(f"包装确认人员保存失败：{exc}")
        redirect_target = (
            url_for("admin_packaging_approval", _anchor=f"role-{role_key}")
            if role_key
            else url_for("admin_packaging_approval")
        )
        return redirect(redirect_target)

    return render_template(
        "admin_packaging_approval.html",
        packaging_member_admin=_admin_packaging_approval_member_context(),
        packaging_manual_notify=_admin_packaging_approval_manual_notify_context(),
    )


# 路由：处理 POST f'{ADMIN_CONSOLE_PATH}/packaging-approval/manual-notify'，连接请求与包装审批处理逻辑。
@app.post(f"{ADMIN_CONSOLE_PATH}/packaging-approval/manual-notify")
def admin_packaging_approval_manual_notify():
    option_key = str(request.form.get("notify_key") or "").strip()
    option = _admin_packaging_approval_manual_option_map().get(option_key)
    if option is None:
        flash("请选择有效的机器人消息类型。")
        return redirect(_admin_packaging_approval_manual_notify_redirect_url())

    try:
        project_id = int(request.form.get("project_id") or 0)
    except Exception:
        project_id = 0
    project = get_packaging_approval_project(_ensure_packaging_approval_db(), project_id) if project_id else None
    if project is None:
        flash("请选择有效的包装设计稿项目。")
        return redirect(_admin_packaging_approval_manual_notify_redirect_url())

    config = _dingtalk_bot_config("primary")
    if not config.ready:
        flash("正式钉钉机器人未启用或未配置地址，不能手动发送。")
        return redirect(_admin_packaging_approval_manual_notify_redirect_url())

    project_view = _packaging_approval_project_view(project)
    selected_scope = str(request.form.get("target_scope") or "default").strip()
    try:
        target = _admin_packaging_approval_manual_target(
            project_view,
            selected_scope=selected_scope,
            default_scope=str(option.get("target") or "participants"),
        )
    except Exception as exc:
        flash(str(exc))
        return redirect(_admin_packaging_approval_manual_notify_redirect_url())

    note = str(request.form.get("note") or "").strip()
    if len(note) > 500:
        note = note[:500]
    pending_names = _admin_packaging_approval_pending_names(project_view)
    extra_fields: list[tuple[str, object]] = [
        ("发送方式", "管理员手动发送"),
        ("项目状态", project_view.get("status_label") or _packaging_approval_status_label(project_view.get("status"))),
        ("接收范围", target.get("label") or "按消息类型默认"),
    ]
    extra_fields.extend(list(option.get("extra_fields") or []))
    if pending_names and str(target.get("scope") or "") == "pending":
        extra_fields.append(("待处理人", "、".join(pending_names)))

    event_key = str(option.get("event_key") or option_key)

    def send_manual_message(override_user_ids: list[int] | None = None) -> dict[str, int]:
        include_user_ids = (
            list(override_user_ids)
            if override_user_ids is not None
            else list(target.get("include_user_ids") or [])
        )
        return _packaging_approval_notify_dingtalk(
            event_key,
            project_id=project_id,
            version=project_view.get("current_version") if isinstance(project_view.get("current_version"), dict) else None,
            note=note,
            include_participants=bool(target.get("include_participants")),
            include_creator=bool(target.get("include_creator")),
            include_user_ids=include_user_ids,
            extra_fields=extra_fields,
            trigger_source="admin_manual",
            include_delivery_outcome=True,
        )

    marked_count = 0
    if event_key == "reviewer_daily_reminder":
        counts, marked_count = _packaging_approval_send_manual_reviewer_reminder(
            project_id=project_id,
            user_ids=list(target.get("pending_user_ids") or []),
            message="admin_manual",
            send_callback=send_manual_message,
        )
    else:
        counts = send_manual_message()
    if counts.get("sent"):
        suffix = f"；已同步 {marked_count} 个自动提醒档位" if marked_count else ""
        flash(f"机器人消息已发送：{option.get('label') or option_key}{suffix}。")
    elif counts.get("skipped"):
        flash(f"机器人消息未发送：正式机器人返回 skipped，请查看最近发送记录。")
    else:
        flash("机器人消息发送失败，请查看最近发送记录。")
    return redirect(_admin_packaging_approval_manual_notify_redirect_url())


# 路由：处理 GET /，连接请求与通用逻辑处理逻辑。
@app.get("/")
def index():
    script_directory = _script_directory()
    context = _base_template_context(script_directory)
    auth_user = getattr(g, "auth_user", None)
    if can_access_catalog_key(auth_user, _official_catalog_key("assistant")):
        context["assistant"] = _assistant_view_model(script_directory)
    else:
        context["assistant"] = None
    if can_access_catalog_key(auth_user, _official_catalog_key("packaging_approval")):
        try:
            context["packaging_approval_todo"] = _packaging_approval_personal_todo_home_view(limit=3)
        except Exception:
            context["packaging_approval_todo"] = {"count": 0, "items": [], "route": url_for("packaging_approval_home", todo=1)}
    else:
        context["packaging_approval_todo"] = None
    return render_template("index.html", **context)


# 路由：处理 GET /departments/<department_id>，连接请求与通用逻辑处理逻辑。
@app.get("/departments/<department_id>")
def department_page(department_id: str):
    script_directory = _script_directory()
    department = _department_page_view_model(script_directory, department_id)
    if department is None:
        return redirect(url_for("index"))

    context = _base_template_context(script_directory)
    context["department"] = department
    context["department_tools"] = department["tools"]
    context["department_subsections"] = department["subsections"]
    return render_template("department.html", **context)


# 包装审批：处理相关业务逻辑，对应 packaging_approval_template_context。
def _packaging_approval_template_context(project_id: int | None = None) -> dict[str, object]:
    tool = TOOL_MAP.get("packaging_approval")
    if tool is None:
        return {}
    script_directory = _script_directory()
    context = _base_template_context(script_directory)
    catalog_tool = _catalog_entry_by_key(script_directory, _official_catalog_key("packaging_approval")) or {}
    context["tool"] = {
        **tool,
        **catalog_tool,
        "route": _tool_route(tool),
        "run_route": url_for(str(tool["run_endpoint"])),
        "source_kind": "official",
    }
    context["tool_usage"] = _tool_usage_guide(tool)
    context["packaging_approval"] = _packaging_approval_view_model(project_id)
    return context


# 路由：处理 GET /packaging-approval，连接请求与包装审批处理逻辑。
@app.get("/packaging-approval")
def packaging_approval_home():
    context = _packaging_approval_template_context()
    if not context:
        return redirect(url_for("index"))
    return render_template("packaging_approval.html", **context)


# 路由：处理 POST /packaging-approval/reference-table，连接请求与包装参考表处理逻辑。
@app.post("/packaging-approval/reference-table")
def upload_packaging_reference_table_route():
    started_at = time.time()
    _set_audit_context(tool_key="packaging_approval", tool_name="包装设计稿确认", source_kind="official_tool")
    return_to = _safe_next_url(request.form.get("return_to", "")) or url_for("packaging_approval_home")
    try:
        if not getattr(g, "auth_user", None):
            raise PackagingReferenceError("请先登录后再上传包装信息基准表。")
        if not _packaging_reference_can_upload_table():
            raise PackagingReferenceError("请先登录后再上传包装信息基准表。")
        payload = _save_packaging_reference_upload(request.files.get("reference_file"))
        _record_tool_run_event(
            tool_key="packaging_approval",
            tool_name="包装设计稿确认",
            source_kind="official_tool",
            status="success",
            duration_ms=int((time.time() - started_at) * 1000),
            upload_count=1,
            output_names=[],
            metadata={
                "action": "upload_reference_table",
                "row_count": int(payload.get("uploaded_row_count") or payload.get("row_count") or 0),
                "effective_row_count": int(payload.get("effective_row_count") or payload.get("row_count") or 0),
                "upload_count": int(payload.get("upload_count") or 0),
                "source_filename": payload.get("source_filename") or "",
            },
        )
        uploaded_rows = int(payload.get("uploaded_row_count") or payload.get("latest_upload_row_count") or 0)
        effective_rows = int(payload.get("effective_row_count") or payload.get("row_count") or uploaded_rows)
        upload_count = int(payload.get("upload_count") or 0)
        flash(
            f"包装信息基准表已保存：本次读取 {uploaded_rows} 条产品行；"
            f"后台当前按 keycode 合并后有 {effective_rows} 条有效行，共保存 {upload_count} 份基准表。"
        )
    except Exception as exc:
        _record_tool_run_event(
            tool_key="packaging_approval",
            tool_name="包装设计稿确认",
            source_kind="official_tool",
            status="failed",
            duration_ms=int((time.time() - started_at) * 1000),
            upload_count=0,
            output_names=[],
            error_message=str(exc),
            metadata={"action": "upload_reference_table"},
        )
        flash(f"包装信息基准表上传失败：{exc}")
    return redirect(return_to)


# 路由：处理 GET /packaging-approval/reference-table/download，连接请求与包装参考表处理逻辑。
@app.get("/packaging-approval/reference-table/download")
def download_packaging_reference_table_route():
    payload = _load_packaging_reference_payload()
    try:
        file_bytes = _packaging_reference_merged_workbook_bytes(payload or {})
    except Exception as exc:
        flash(f"包装信息基准表合并版本下载失败：{exc}")
        return redirect(url_for("packaging_approval_home"))

    try:
        version_timestamp = float((payload or {}).get("uploaded_at") or 0)
    except (TypeError, ValueError):
        version_timestamp = 0
    if version_timestamp > 0:
        timestamp = _portal_datetime_from_timestamp(version_timestamp).strftime("%Y%m%d_%H%M")
    else:
        timestamp = _portal_now().strftime("%Y%m%d_%H%M")
    download_name = _safe_upload_name(f"包装信息基准表_合并版本_{timestamp}.xlsx")
    _set_audit_context(tool_key="packaging_approval", tool_name="包装设计稿确认-基准表合并版本", source_kind="official_tool")
    return _send_archived_bytes(
        file_bytes,
        download_name=download_name,
        mimetype="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        metadata={
            "action": "download_reference_table",
            "variant": "merged",
            "row_count": int((payload or {}).get("effective_row_count") or (payload or {}).get("row_count") or 0),
            "upload_count": int((payload or {}).get("upload_count") or (payload or {}).get("stored_upload_count") or (1 if payload else 0)),
            "source_filename": str((payload or {}).get("source_filename") or ""),
        },
    )


# 路由：处理 GET /packaging-approval/projects/<int:project_id>，连接请求与包装审批处理逻辑。
@app.get("/packaging-approval/projects/<int:project_id>")
def packaging_approval_project_detail(project_id: int):
    context = _packaging_approval_template_context(project_id)
    if not context:
        return redirect(url_for("index"))
    if context["packaging_approval"].get("current_project") is None:
        flash("包装设计稿确认项目不存在。")
        return redirect(url_for("packaging_approval_home"))
    return render_template("packaging_approval.html", **context)


# 路由：处理 POST /packaging-approval/projects/<int:project_id>/ai-review，连接请求与包装审批处理逻辑。
@app.post("/packaging-approval/projects/<int:project_id>/ai-review")
def run_packaging_approval_ai_review_route(project_id: int):
    wants_json = _is_packaging_approval_fetch_request()
    project = get_packaging_approval_project(_ensure_packaging_approval_db(), project_id)
    if project is None:
        if wants_json:
            return jsonify({"ok": False, "error": "包装设计稿确认项目不存在。", "redirect_route": url_for("packaging_approval_home")}), 404
        flash("包装设计稿确认项目不存在。")
        return redirect(url_for("packaging_approval_home"))
    participants_by_role = _packaging_approval_project_participants_by_role(project_id)
    if not _packaging_approval_can_interact_with_project(project, participants_by_role):
        if wants_json:
            return jsonify(
                {
                    "ok": False,
                    "error": "当前账号不能运行这个稿件的 AI 预审。",
                    "redirect_route": url_for("packaging_approval_project_detail", project_id=project_id),
                }
            ), 403
        flash("当前账号不能运行这个稿件的 AI 预审。")
        return redirect(url_for("packaging_approval_project_detail", project_id=project_id))

    version_id = project.get("current_version_id")
    try:
        requested_version_id = int(str(request.form.get("version_id") or "").strip())
    except Exception:
        requested_version_id = 0
    if requested_version_id:
        version_id = requested_version_id
    version = get_packaging_approval_version(_ensure_packaging_approval_db(), int(version_id or 0)) if version_id else None
    if version is None or int(version.get("project_id") or 0) != int(project_id):
        if wants_json:
            return jsonify(
                {
                    "ok": False,
                    "error": "当前项目还没有可预审的设计稿版本。",
                    "redirect_route": url_for("packaging_approval_project_detail", project_id=project_id),
                }
            ), 404
        flash("当前项目还没有可预审的设计稿版本。")
        return redirect(url_for("packaging_approval_project_detail", project_id=project_id))
    review = _run_packaging_approval_ai_review_for_version(project, version, flash_result=not wants_json)
    redirect_route = url_for(
        "packaging_approval_project_detail",
        project_id=project_id,
        version_id=version["id"],
        _anchor="ai-review-visible",
    )
    if wants_json:
        return jsonify(
            {
                "ok": True,
                "status": review.get("status"),
                "status_label": PACKAGING_AI_REVIEW_STATUS_LABELS.get(str(review.get("status") or ""), review.get("status")),
                "issue_count": review.get("issue_count", 0),
                "error": review.get("error_message", ""),
                "redirect_route": redirect_route,
            }
        )
    return redirect(redirect_route)


# 路由：处理 POST /packaging-approval/projects/<int:project_id>/ai-reviews/<int:review_id>/issues/ignore，连接请求与包装审批处理逻辑。
@app.post("/packaging-approval/projects/<int:project_id>/ai-reviews/<int:review_id>/issues/ignore")
def ignore_packaging_approval_ai_review_issue_route(project_id: int, review_id: int):
    wants_json = _is_packaging_approval_fetch_request()
    project = get_packaging_approval_project(_ensure_packaging_approval_db(), project_id)
    review = get_packaging_approval_ai_review(_ensure_packaging_approval_db(), review_id)
    detail_route = url_for("packaging_approval_project_detail", project_id=project_id, _anchor="ai-review-visible")
    if project is None or review is None or int(review.get("project_id") or 0) != int(project_id):
        if wants_json:
            return jsonify({"ok": False, "error": "AI预审记录不存在。"}), 404
        flash("AI预审记录不存在。")
        return redirect(url_for("packaging_approval_home"))
    participants_by_role = _packaging_approval_project_participants_by_role(project_id)
    if not _packaging_approval_can_interact_with_project(project, participants_by_role):
        if wants_json:
            return jsonify({"ok": False, "error": "当前账号不能忽略这条 AI 问题。"}), 403
        flash("当前账号不能忽略这条 AI 问题。")
        return redirect(detail_route)

    payload = request.get_json(silent=True) if request.is_json else {}
    payload = payload if isinstance(payload, dict) else {}
    issue_key = str(payload.get("issue_key") or request.form.get("issue_key") or "").strip()
    raw_ignored = payload.get("ignored") if payload else None
    if raw_ignored is None:
        raw_ignored = request.form.get("ignored", "1")
    ignored = str(raw_ignored).strip().lower() in {"1", "true", "yes", "on"}
    try:
        set_packaging_approval_ai_review_issue_ignored(
            _ensure_packaging_approval_db(),
            review_id=review_id,
            issue_key=issue_key,
            ignored=ignored,
            ignored_by_user_id=_current_user_id(),
            ignored_by_name=_display_name(getattr(g, "auth_user", None)),
        )
        if wants_json:
            return jsonify({"ok": True, "ignored": ignored, "issue_key": issue_key})
        flash("这条 AI 问题已忽略。" if ignored else "这条 AI 问题已恢复显示。")
        return redirect(detail_route)
    except Exception as exc:
        if wants_json:
            return jsonify({"ok": False, "error": str(exc)}), 400
        flash(f"AI问题忽略状态保存失败：{exc}")
        return redirect(detail_route)

# 路由：处理 POST /packaging-approval/projects/<int:project_id>/bookmark，连接请求与包装审批处理逻辑。
@app.post("/packaging-approval/projects/<int:project_id>/bookmark")
def toggle_packaging_approval_page_bookmark_route(project_id: int):
    wants_json = _is_packaging_approval_fetch_request()
    payload = request.get_json(silent=True) if request.is_json else {}
    payload = payload if isinstance(payload, dict) else {}
    project = get_packaging_approval_project(_ensure_packaging_approval_db(), project_id)
    if project is None:
        if wants_json:
            return jsonify({"ok": False, "error": "包装设计稿确认项目不存在。"}), 404
        flash("包装设计稿确认项目不存在。")
        return redirect(url_for("packaging_approval_home"))
    participants_by_role = _packaging_approval_project_participants_by_role(project_id)
    if not _packaging_approval_can_interact_with_project(project, participants_by_role):
        if wants_json:
            return jsonify({"ok": False, "error": "当前账号没有书签权限。"}), 403
        flash("当前账号没有书签权限。")
        return redirect(url_for("packaging_approval_project_detail", project_id=project_id))
    try:
        raw_version_id = payload.get("version_id") if payload else None
        if raw_version_id is None:
            raw_version_id = request.form.get("version_id") or project.get("current_version_id")
        version_id = int(raw_version_id or 0)
        raw_page = payload.get("page") if payload else None
        if raw_page is None:
            raw_page = request.form.get("page") or "1"
        page_number = max(int(raw_page or 1), 1)
        raw_bookmarked = payload.get("bookmarked") if payload else None
        if raw_bookmarked is None:
            raw_bookmarked = request.form.get("bookmarked", "1")
        bookmarked = str(raw_bookmarked).strip().lower() in {"1", "true", "yes", "on"}
        set_packaging_approval_page_bookmark(
            _ensure_packaging_approval_db(),
            project_id=project_id,
            version_id=version_id,
            page_number=page_number,
            bookmarked=bookmarked,
            user_id=_current_user_id(),
        )
        if wants_json:
            return jsonify({"ok": True, "bookmarked": bookmarked, "page": page_number, "version_id": version_id})
        flash("书签已添加。" if bookmarked else "书签已取消。")
        return redirect(url_for("packaging_approval_project_detail", project_id=project_id, version_id=version_id, page=page_number))
    except Exception as exc:
        if wants_json:
            return jsonify({"ok": False, "error": str(exc)}), 400
        flash(f"书签更新失败：{exc}")
        return redirect(url_for("packaging_approval_project_detail", project_id=project_id))


# 路由：处理 POST /packaging-approval/projects/<int:project_id>/comments，连接请求与包装审批处理逻辑。
@app.post("/packaging-approval/projects/<int:project_id>/comments")
def add_packaging_approval_comment_route(project_id: int):
    project = get_packaging_approval_project(_ensure_packaging_approval_db(), project_id)
    if project is None:
        flash("包装设计稿确认项目不存在。")
        return redirect(url_for("packaging_approval_home"))
    role_key = str(request.form.get("role_key") or "").strip()
    participants_by_role = _packaging_approval_project_participants_by_role(project_id)
    allowed_comment_role_keys = _packaging_approval_comment_role_keys_for_user(participants_by_role, project)
    if not allowed_comment_role_keys:
        flash("当前账号没有留言权限。")
        return redirect(url_for("packaging_approval_project_detail", project_id=project_id))
    if role_key not in allowed_comment_role_keys:
        if len(allowed_comment_role_keys) == 1 and not role_key:
            role_key = next(iter(allowed_comment_role_keys))
        else:
            flash("当前账号不能以其他部门身份留言。")
            return redirect(url_for("packaging_approval_project_detail", project_id=project_id))
    version_id = int(project["current_version_id"]) if project.get("current_version_id") else None
    try:
        _require_packaging_email_event_outbox_capture()
        marker_x, marker_y, marker_x2, marker_y2, marker_page, marker_tool = _packaging_approval_marker_from_request()
        comment = add_packaging_approval_comment(
            _ensure_packaging_approval_db(),
            project_id=project_id,
            version_id=version_id,
            role_key=role_key,
            comment_text=request.form.get("comment_text", ""),
            marker_x=marker_x,
            marker_y=marker_y,
            marker_x2=marker_x2,
            marker_y2=marker_y2,
            marker_page=marker_page,
            marker_tool=marker_tool,
            created_by_user_id=_current_user_id(),
            created_by_name=_display_name(getattr(g, "auth_user", None)),
        )
        attachments = _packaging_approval_store_comment_attachments(
            int(comment["id"]),
            request.files.getlist("comment_attachments") + request.files.getlist("comment_attachments[]"),
        )
        _packaging_approval_record_event(
            "comment_added",
            project_id=project_id,
            version_id=version_id,
            comment_id=int(comment["id"]),
            message=str(comment.get("comment_text") or "")[:220],
            metadata={
                "role_key": role_key,
                "has_marker": marker_x is not None and marker_y is not None,
                "marker_shape": "area" if marker_x2 is not None and marker_y2 is not None else "point",
                "marker_page": marker_page,
                "marker_tool": marker_tool,
                "attachment_count": len(attachments),
            },
        )
        if not PACKAGING_EMAIL_HOURLY_DIGESTS_ENABLED:
            _packaging_approval_notify_dingtalk(
                "comment_added",
                project_id=project_id,
                version=get_packaging_approval_version(_ensure_packaging_approval_db(), version_id) if version_id else None,
                note=str(comment.get("comment_text") or ""),
                include_creator=True,
                include_version_uploader=True,
                extra_fields=[
                    ("留言角色", _packaging_approval_role_label(role_key) if role_key else "未指定"),
                    ("是否标位置", "是" if marker_x is not None and marker_y is not None else "否"),
                    ("标注方式", PACKAGING_APPROVAL_MARKER_TOOL_LABELS.get(marker_tool, "红笔") if marker_x is not None and marker_y is not None else "无"),
                ],
                source_event_key=f"packaging-comment:{int(comment['id'])}:comment_added",
            )
        flash("留言已保存。")
    except Exception as exc:
        flash(f"留言保存失败：{exc}")
    return redirect(url_for("packaging_approval_project_detail", project_id=project_id))


# 路由：处理 POST /packaging-approval/projects/<int:project_id>/comments/<int:comment_id>/reply，连接请求与包装审批处理逻辑。
@app.post("/packaging-approval/projects/<int:project_id>/comments/<int:comment_id>/reply")
def reply_packaging_approval_comment_route(project_id: int, comment_id: int):
    project = get_packaging_approval_project(_ensure_packaging_approval_db(), project_id)
    parent = get_packaging_approval_comment(_ensure_packaging_approval_db(), comment_id)
    if project is None or parent is None or int(parent.get("project_id") or 0) != int(project_id):
        flash("回复的评论不存在。")
        return redirect(url_for("packaging_approval_home"))
    role_key = str(request.form.get("role_key") or "").strip()
    participants_by_role = _packaging_approval_project_participants_by_role(project_id)
    allowed_comment_role_keys = _packaging_approval_comment_role_keys_for_user(participants_by_role, project)
    if not allowed_comment_role_keys:
        flash("当前账号没有回复权限。")
        return redirect(url_for("packaging_approval_project_detail", project_id=project_id))
    if role_key not in allowed_comment_role_keys:
        if len(allowed_comment_role_keys) == 1 and not role_key:
            role_key = next(iter(allowed_comment_role_keys))
        else:
            flash("当前账号不能以其他部门身份回复。")
            return redirect(url_for("packaging_approval_project_detail", project_id=project_id))
    version_id = int(parent["version_id"]) if parent.get("version_id") else (int(project["current_version_id"]) if project.get("current_version_id") else None)
    try:
        _require_packaging_email_event_outbox_capture()
        comment = add_packaging_approval_comment(
            _ensure_packaging_approval_db(),
            project_id=project_id,
            version_id=version_id,
            parent_comment_id=comment_id,
            role_key=role_key,
            comment_text=request.form.get("comment_text", ""),
            marker_page=int(parent.get("marker_page") or 1),
            created_by_user_id=_current_user_id(),
            created_by_name=_display_name(getattr(g, "auth_user", None)),
        )
        attachments = _packaging_approval_store_comment_attachments(
            int(comment["id"]),
            request.files.getlist("comment_attachments") + request.files.getlist("comment_attachments[]"),
        )
        _packaging_approval_record_event(
            "reply_added",
            project_id=project_id,
            version_id=version_id,
            comment_id=int(comment["id"]),
            message=str(comment.get("comment_text") or "")[:220],
            metadata={"parent_comment_id": comment_id, "role_key": role_key, "attachment_count": len(attachments)},
        )
        if not PACKAGING_EMAIL_HOURLY_DIGESTS_ENABLED:
            _packaging_approval_notify_dingtalk(
                "comment_added",
                project_id=project_id,
                version=get_packaging_approval_version(_ensure_packaging_approval_db(), version_id) if version_id else None,
                note=str(comment.get("comment_text") or ""),
                include_creator=True,
                include_version_uploader=True,
                extra_fields=[("回复评论", f"#{comment_id}"), ("留言角色", _packaging_approval_role_label(role_key) if role_key else "未指定")],
                notification_variant="reply_added",
                source_event_key=f"packaging-comment:{int(comment['id'])}:reply_added",
            )
        flash("回复已保存。")
    except Exception as exc:
        flash(f"回复保存失败：{exc}")
    return redirect(url_for("packaging_approval_project_detail", project_id=project_id))


# 路由：处理 POST /packaging-approval/comments/<int:comment_id>/resolve，连接请求与包装审批处理逻辑。
@app.post("/packaging-approval/comments/<int:comment_id>/resolve")
def resolve_packaging_approval_comment_route(comment_id: int):
    comment = get_packaging_approval_comment(_ensure_packaging_approval_db(), comment_id)
    if comment is None:
        flash("评论不存在。")
        return redirect(url_for("packaging_approval_home"))
    project_id = int(comment["project_id"])
    project = get_packaging_approval_project(_ensure_packaging_approval_db(), project_id)
    participants_by_role = _packaging_approval_project_participants_by_role(project_id)
    if not _packaging_approval_can_interact_with_project(project, participants_by_role):
        flash("当前账号没有处理评论权限。")
        return redirect(url_for("packaging_approval_project_detail", project_id=project_id))
    resolved = str(request.form.get("resolved") or "1").strip() != "0"
    try:
        updated = set_packaging_approval_comment_resolved(
            _ensure_packaging_approval_db(),
            comment_id=comment_id,
            resolved=resolved,
            user_id=_current_user_id(),
        )
        _packaging_approval_record_event(
            "comment_resolved" if resolved else "comment_reopened",
            project_id=project_id,
            version_id=int(updated["version_id"]) if updated.get("version_id") else None,
            comment_id=comment_id,
            message=f"评论 #{comment_id} {'已解决' if resolved else '已重新打开'}",
        )
        flash("评论状态已更新。")
    except Exception as exc:
        flash(f"评论状态更新失败：{exc}")
    return redirect(url_for("packaging_approval_project_detail", project_id=project_id))


# 路由：处理 POST /packaging-approval/comments/<int:comment_id>/star，连接请求与包装审批处理逻辑。
@app.post("/packaging-approval/comments/<int:comment_id>/star")
def star_packaging_approval_comment_route(comment_id: int):
    comment = get_packaging_approval_comment(_ensure_packaging_approval_db(), comment_id)
    if comment is None:
        flash("评论不存在。")
        return redirect(url_for("packaging_approval_home"))
    project_id = int(comment["project_id"])
    project = get_packaging_approval_project(_ensure_packaging_approval_db(), project_id)
    participants_by_role = _packaging_approval_project_participants_by_role(project_id)
    if not _packaging_approval_can_interact_with_project(project, participants_by_role):
        flash("当前账号没有收藏评论权限。")
        return redirect(url_for("packaging_approval_project_detail", project_id=project_id))
    starred = str(request.form.get("starred") or "1").strip() != "0"
    try:
        updated = set_packaging_approval_comment_starred(
            _ensure_packaging_approval_db(),
            comment_id=comment_id,
            starred=starred,
            user_id=_current_user_id(),
        )
        _packaging_approval_record_event(
            "comment_starred" if starred else "comment_unstarred",
            project_id=project_id,
            version_id=int(updated["version_id"]) if updated.get("version_id") else None,
            comment_id=comment_id,
            message=f"评论 #{comment_id} {'已收藏' if starred else '取消收藏'}",
        )
        flash("评论收藏状态已更新。")
    except Exception as exc:
        flash(f"评论收藏状态更新失败：{exc}")
    return redirect(url_for("packaging_approval_project_detail", project_id=project_id))


# 路由：处理 POST /packaging-approval/comments/<int:comment_id>/delete，连接请求与包装审批处理逻辑。
@app.post("/packaging-approval/comments/<int:comment_id>/delete")
def delete_packaging_approval_comment_route(comment_id: int):
    comment = get_packaging_approval_comment(_ensure_packaging_approval_db(), comment_id)
    if comment is None:
        flash("评论不存在或已删除。")
        return redirect(url_for("packaging_approval_home"))
    project_id = int(comment["project_id"])
    project = get_packaging_approval_project(_ensure_packaging_approval_db(), project_id)
    if not _packaging_approval_can_delete_comment(comment, project):
        flash("当前账号没有删除这条评论的权限。")
        return redirect(url_for("packaging_approval_project_detail", project_id=project_id))
    try:
        deleted = delete_packaging_approval_comment(
            _ensure_packaging_approval_db(),
            comment_id=comment_id,
            user_id=_current_user_id(),
        )
        _packaging_approval_record_event(
            "comment_deleted",
            project_id=project_id,
            version_id=int(deleted["version_id"]) if deleted.get("version_id") else None,
            comment_id=comment_id,
            message=f"评论 #{comment_id} 已删除",
        )
        flash("评论已删除。")
    except Exception as exc:
        flash(f"评论删除失败：{exc}")
    return redirect(url_for("packaging_approval_project_detail", project_id=project_id))


# 路由：处理 POST /packaging-approval/projects/<int:project_id>/delete，连接请求与包装审批处理逻辑。
@app.post("/packaging-approval/projects/<int:project_id>/delete")
def delete_packaging_approval_project_route(project_id: int):
    project = get_packaging_approval_project(_ensure_packaging_approval_db(), project_id)
    if project is None:
        flash("包装设计稿确认项目不存在。")
        return redirect(url_for("packaging_approval_home"))
    if project.get("deleted_at") is not None:
        flash("该校样已删除。")
        return redirect(url_for("packaging_approval_home"))
    if not _packaging_approval_can_manage_project(project):
        flash("只有设计部门、创建人或管理员可以删除校样。")
        return redirect(url_for("packaging_approval_project_detail", project_id=project_id))
    try:
        _require_packaging_email_event_outbox_capture()
        deleted_project = soft_delete_packaging_approval_project(
            _ensure_packaging_approval_db(),
            project_id=project_id,
            deleted_by_user_id=_current_user_id(),
        )
        _packaging_approval_record_event(
            "deleted",
            project_id=project_id,
            message="校样已删除。",
        )
        if not PACKAGING_EMAIL_HOURLY_DIGESTS_ENABLED:
            _packaging_approval_notify_dingtalk(
                "deleted",
                project_id=project_id,
                include_creator=True,
                source_event_key=(
                    f"packaging-project:{project_id}:deleted:"
                    f"{float(deleted_project['deleted_at']):.6f}"
                ),
            )
        _packaging_approval_sync_dingtalk_todos(project_id, reason="deleted")
        flash("校样已删除。")
        return redirect(url_for("packaging_approval_home"))
    except Exception as exc:
        flash(f"校样删除失败：{exc}")
        return redirect(url_for("packaging_approval_project_detail", project_id=project_id))


# 路由：处理 POST /packaging-approval/projects/<int:project_id>/restore，连接请求与包装审批处理逻辑。
@app.post("/packaging-approval/projects/<int:project_id>/restore")
def restore_packaging_approval_project_route(project_id: int):
    project = get_packaging_approval_project(_ensure_packaging_approval_db(), project_id)
    if project is None:
        flash("包装设计稿确认项目不存在。")
        return redirect(url_for("packaging_approval_home"))
    if not _packaging_approval_can_manage_project(project):
        flash("只有设计部门、创建人或管理员可以恢复校样。")
        return redirect(url_for("packaging_approval_project_detail", project_id=project_id))
    try:
        restore_packaging_approval_project(
            _ensure_packaging_approval_db(),
            project_id=project_id,
        )
        _packaging_approval_record_event(
            "restored",
            project_id=project_id,
            message="校样已恢复到普通列表",
        )
        _packaging_approval_sync_dingtalk_todos(project_id, reason="restored")
        flash("校样已恢复。")
        return redirect(url_for("packaging_approval_project_detail", project_id=project_id))
    except Exception as exc:
        flash(f"校样恢复失败：{exc}")
        return redirect(url_for("packaging_approval_home"))


# 路由：处理 GET /packaging-approval/projects/<int:project_id>/activity，连接请求与包装审批处理逻辑。
@app.get("/packaging-approval/projects/<int:project_id>/activity")
def packaging_approval_project_activity(project_id: int):
    project = get_packaging_approval_project(_ensure_packaging_approval_db(), project_id)
    if project is None:
        return jsonify({"ok": False, "error": "project_not_found", "events": []}), 404
    events = _packaging_approval_event_views(project_id=project_id, limit=120, include_inactive=True)
    return jsonify({"ok": True, "project_id": project_id, "events": events})


# 路由：处理 GET /packaging-approval/notifications，连接请求与包装审批处理逻辑。
@app.get("/packaging-approval/notifications")
def packaging_approval_notifications():
    status = str(request.args.get("status") or "all").strip().lower()
    if status not in {"all", "todo", "done"}:
        status = "all"
    all_events = _packaging_approval_event_views(limit=120, include_read_state=True, exclude_read=True)
    events = all_events
    if status != "all":
        events = [event for event in events if event.get("status") == status]
    return jsonify(
        {
            "ok": True,
            "status": status,
            "notifications": events,
            "notification_unread_count": len(all_events),
            "notification_todo_count": sum(1 for event in all_events if str(event.get("status") or "") != "done"),
            "notification_done_unread_count": sum(1 for event in all_events if str(event.get("status") or "") == "done"),
        }
    )


# 路由：处理 POST /packaging-approval/notifications/read，连接请求与包装审批处理逻辑。
@app.post("/packaging-approval/notifications/read")
def mark_packaging_approval_notifications_read():
    payload = request.get_json(silent=True) or {}
    event_ids: list[int] = []
    scope = str(payload.get("scope") or payload.get("status") or "").strip().lower()
    if scope in {"done", "completed", "green"}:
        unread_events = _packaging_approval_event_views(limit=1000, include_read_state=True, exclude_read=True)
        event_ids = [
            int(event["id"])
            for event in unread_events
            if event.get("id") and str(event.get("status") or "") == "done"
        ]
    else:
        raw_event_ids = payload.get("event_ids")
        if raw_event_ids is None:
            raw_event_ids = [payload.get("event_id")]
        if not isinstance(raw_event_ids, list):
            raw_event_ids = [raw_event_ids]
        for raw_event_id in raw_event_ids:
            try:
                event_id = int(raw_event_id)
            except Exception:
                continue
            if event_id > 0 and get_packaging_approval_event(_ensure_packaging_approval_db(), event_id):
                event_ids.append(event_id)
    if not event_ids and scope not in {"done", "completed", "green"}:
        return jsonify({"ok": False, "error": "event_required"}), 400
    marked_count = mark_packaging_approval_events_read(
        _ensure_packaging_approval_db(),
        user_key=_packaging_approval_notification_user_key(),
        event_ids=event_ids,
    ) if event_ids else 0
    remaining_events = _packaging_approval_event_views(limit=120, include_read_state=True, exclude_read=True)
    return jsonify(
        {
            "ok": True,
            "marked_count": marked_count,
            "read_event_ids": event_ids,
            "notification_unread_count": len(remaining_events),
            "notification_todo_count": sum(1 for event in remaining_events if str(event.get("status") or "") != "done"),
            "notification_done_unread_count": sum(1 for event in remaining_events if str(event.get("status") or "") == "done"),
        }
    )


# 路由：处理 GET /packaging-approval/versions/<int:version_id>/download，连接请求与包装审批处理逻辑。
@app.get("/packaging-approval/versions/<int:version_id>/download")
def download_packaging_approval_version(version_id: int):
    version = get_packaging_approval_version(_ensure_packaging_approval_db(), version_id)
    if version is None:
        flash("版本文件不存在。")
        return redirect(url_for("packaging_approval_home"))
    file_path = _packaging_approval_version_path(version)
    if file_path is None or not file_path.exists():
        flash("版本文件不存在。")
        return redirect(url_for("packaging_approval_project_detail", project_id=version["project_id"]))
    return send_file(
        file_path,
        as_attachment=True,
        download_name=str(version.get("original_name") or file_path.name),
        mimetype=str(version.get("mimetype") or mimetypes.guess_type(str(file_path))[0] or "application/octet-stream"),
    )


# 路由：处理 GET /packaging-approval/attachments/<int:attachment_id>/download，连接请求与包装审批处理逻辑。
@app.get("/packaging-approval/attachments/<int:attachment_id>/download")
def download_packaging_approval_comment_attachment(attachment_id: int):
    attachment = get_packaging_approval_comment_attachment(_ensure_packaging_approval_db(), attachment_id)
    if attachment is None:
        flash("评论附件不存在。")
        return redirect(url_for("packaging_approval_home"))
    comment = get_packaging_approval_comment(_ensure_packaging_approval_db(), int(attachment["comment_id"]))
    project_id = int((comment or {}).get("project_id") or 0)
    file_path = _packaging_approval_attachment_path(attachment)
    if file_path is None or not file_path.exists():
        flash("评论附件文件不存在。")
        if project_id:
            return redirect(url_for("packaging_approval_project_detail", project_id=project_id))
        return redirect(url_for("packaging_approval_home"))
    return send_file(
        file_path,
        as_attachment=True,
        download_name=str(attachment.get("original_name") or file_path.name),
        mimetype=str(attachment.get("mimetype") or "application/octet-stream"),
    )


# 路由：处理 GET /packaging-approval/download，连接请求与包装审批处理逻辑。
@app.get("/packaging-approval/download")
def download_packaging_approval_archive():
    query = str(request.args.get("q") or "").strip()
    status = str(request.args.get("status") or "").strip().lower()
    if status not in {"", "reviewing", "needs_revision", "approved_internal", "sent_to_customer", "archived", "deleted"}:
        status = ""
    projects = list_packaging_approval_projects(
        _ensure_packaging_approval_db(),
        query=query,
        status=status,
        limit=500,
    )
    buffer = io.BytesIO()
    added = 0
    used_names: set[str] = set()
    with zipfile.ZipFile(buffer, "w", compression=zipfile.ZIP_DEFLATED) as archive:
        for project in projects:
            version_id = project.get("current_version_id")
            if not version_id:
                continue
            version = get_packaging_approval_version(_ensure_packaging_approval_db(), int(version_id))
            if version is None:
                continue
            file_path = _packaging_approval_version_path(version)
            if file_path is None or not file_path.exists():
                continue
            base_name = "_".join(
                part
                for part in [
                    str(project.get("keycode") or "").strip(),
                    str(project.get("title") or "").strip(),
                    str(version.get("version_label") or "").strip(),
                ]
                if part
            )
            base_name = _safe_upload_name(base_name or f"packaging_{project['id']}")
            original = _safe_upload_name(str(version.get("original_name") or file_path.name))
            archive_name = f"{base_name}_{original}"
            stem = Path(archive_name).stem
            suffix = Path(archive_name).suffix or ".pdf"
            index = 2
            while archive_name in used_names:
                archive_name = f"{stem}_{index}{suffix}"
                index += 1
            used_names.add(archive_name)
            archive.write(file_path, archive_name)
            added += 1
    if added == 0:
        flash("当前筛选没有可下载的包装设计稿文件。")
        return redirect(url_for("packaging_approval_home", q=query, status=status))
    buffer.seek(0)
    timestamp = _portal_now().strftime("%Y%m%d_%H%M")
    return send_file(
        buffer,
        as_attachment=True,
        download_name=f"包装设计稿_{timestamp}.zip",
        mimetype="application/zip",
    )


# 路由：处理 GET /packaging-approval/versions/<int:version_id>/preview，连接请求与包装审批处理逻辑。
@app.get("/packaging-approval/versions/<int:version_id>/preview")
def preview_packaging_approval_version(version_id: int):
    version = get_packaging_approval_version(_ensure_packaging_approval_db(), version_id)
    if version is None:
        return "版本文件不存在。", 404
    file_path = _packaging_approval_version_path(version)
    if file_path is None or not file_path.exists():
        return "版本文件不存在。", 404
    if not _packaging_approval_can_preview_version(version):
        return "这个版本无法预览，请上传 PDF 或 PDF 兼容 AI 文件。", 404
    return send_file(
        file_path,
        as_attachment=False,
        download_name=str(version.get("original_name") or file_path.name),
        mimetype="application/pdf",
    )


# 路由：处理 GET /packaging-approval/versions/<int:version_id>/page-image，连接请求与包装审批处理逻辑。
@app.get("/packaging-approval/versions/<int:version_id>/page-image")
def preview_packaging_approval_version_image(version_id: int):
    version = get_packaging_approval_version(_ensure_packaging_approval_db(), version_id)
    if version is None:
        return "版本文件不存在。", 404
    try:
        page_number = int(str(request.args.get("page") or "1").strip())
    except Exception:
        page_number = 1
    dpi = _packaging_approval_preview_dpi(request.args.get("dpi"))
    image_path = _packaging_approval_preview_image_path(version, page_number=page_number, dpi=dpi)
    if image_path is None or not image_path.exists():
        return "版本图片预览生成失败。", 404
    return send_file(
        image_path,
        as_attachment=False,
        mimetype="image/png",
        conditional=True,
        max_age=3600,
    )


# 路由：处理 GET /packaging-approval/versions/<int:version_id>/thumbnail，连接请求与包装审批处理逻辑。
@app.get("/packaging-approval/versions/<int:version_id>/thumbnail")
def preview_packaging_approval_version_thumbnail(version_id: int):
    variant_values = request.args.getlist("variant")
    if len(variant_values) > 1:
        return "无效的缩略图档位。", 404
    variant = _packaging_approval_thumbnail_variant(variant_values[0] if variant_values else None)
    if variant is None:
        return "无效的缩略图档位。", 404
    batch_values = request.args.getlist("batch")
    if len(batch_values) > 1 or (batch_values and batch_values[0] != "1"):
        return "无效的缩略图批量参数。", 404
    batch_pages = bool(batch_values)
    if batch_pages and variant != "compact":
        return "无效的缩略图批量参数。", 404
    version = get_packaging_approval_version(_ensure_packaging_approval_db(), version_id)
    if version is None:
        return "版本文件不存在。", 404
    try:
        page_number = int(str(request.args.get("page") or "1").strip())
    except Exception:
        page_number = 1
    image_path = _packaging_approval_thumbnail_image_path(
        version,
        page_number=page_number,
        variant=variant,
        batch_pages=batch_pages,
    )
    if image_path is None or not image_path.exists():
        return "版本缩略图生成失败。", 404
    return send_file(
        image_path,
        as_attachment=False,
        mimetype="image/png",
        conditional=True,
        max_age=3600,
    )


_TOOL_RENDERER_VIEW_MODELS = {
    "assistant": lambda tool, script_directory: _assistant_view_model(script_directory),
    "sales_email_agent": lambda tool, script_directory: _sales_email_agent_view_model(),
    "ecosurety_components": lambda tool, script_directory: _ecosurety_components_view_model(),
    "changxiang_sales_import": lambda tool, script_directory: _changxiang_sales_import_view_model(),
    "changxiang_customer_map": lambda tool, script_directory: _changxiang_customer_map_view_model(),
    "changxiang_target_map": lambda tool, script_directory: _changxiang_target_map_view_model(),
    "purchase_inbound": lambda tool, script_directory: _purchase_inbound_view_model(),
    "purchase_supplier_map": lambda tool, script_directory: _purchase_supplier_map_view_model(),
    "purchase_supplier_addresses": lambda tool, script_directory: _purchase_supplier_address_view_model(),
    "inspection_spot_report": lambda tool, script_directory: _inspection_spot_report_view_model(),
    "inspection_spot_auditors": lambda tool, script_directory: _inspection_spot_auditors_view_model(),
    "label_splitter": lambda tool, script_directory: _label_splitter_view_model(),
    "mark_tools": lambda tool, script_directory: _mark_tools_view_model(tool.get("id")),
    "inspection_update": lambda tool, script_directory: _inspection_update_view_model(),
    "quality_checklist_spec_agent": lambda tool, script_directory: _checklist_spec_agent_view_model(),
    "quality_translation_agent": lambda tool, script_directory: _translation_agent_view_model(),
}


# 工具入口：按 catalog/renderers.py 的 registry 渲染或跳转工具页。
def _render_registered_tool_page(
    tool: dict[str, object],
    context: dict[str, object],
    script_directory: dict[str, object],
    renderer: ToolRenderer,
):
    if renderer.redirect_builder == "materials_erp_current_view":
        return redirect(_materials_erp_url(_materials_erp_current_view()))
    if renderer.redirect_endpoint:
        return redirect(url_for(renderer.redirect_endpoint))

    if renderer.context_key and renderer.view_model:
        view_model_builder = _TOOL_RENDERER_VIEW_MODELS.get(renderer.view_model)
        if view_model_builder is not None:
            context[renderer.context_key] = view_model_builder(tool, script_directory)
    return render_template(renderer.template, **context)


# 路由：处理 GET /tools/<tool_id>，连接请求与工具入口处理逻辑。
@app.get("/tools/<tool_id>")
def tool_page(tool_id: str):
    tool = TOOL_MAP.get(tool_id)
    if tool is None:
        return redirect(url_for("index"))

    script_directory = _script_directory()
    context = _base_template_context(script_directory)
    catalog_tool = _catalog_entry_by_key(script_directory, _official_catalog_key(tool_id)) or {}
    context["tool"] = {
        **tool,
        **catalog_tool,
        "route": _tool_route(tool),
        "run_route": url_for(str(tool["run_endpoint"])),
        "source_kind": "official",
    }
    context["tool_usage"] = _tool_usage_guide(tool)
    return _render_registered_tool_page(
        tool,
        context,
        script_directory,
        get_tool_renderer(tool.get("kind")),
    )


# 路由：处理 GET /script-tools/<script_id>，连接请求与脚本工具处理逻辑。
@app.get("/script-tools/<script_id>")
def script_tool_page(script_id: str):
    script_directory = _script_directory()
    script = script_directory["by_id"].get(script_id)
    if script is None:
        return redirect(url_for("index"))
    if not _script_is_web_tool(script):
        return redirect(url_for("script_page", script_id=script_id))

    context = _base_template_context(script_directory)
    catalog_tool = _catalog_entry_by_key(script_directory, _script_catalog_key(script["id"])) or {}
    context["tool"] = {
        "id": f"script-tool-{script['id']}",
        "name": script["name"],
        "status": "已上线",
        "summary": str(script["adapter"].get("summary") or script.get("note") or ""),
        "department_id": script["department_id"],
        "department_name": script["department_name"],
        "subsection_id": script.get("subsection_id", ""),
        "subsection_name": script.get("subsection_name", ""),
        "output_tags": _script_tool_tags(script),
        "route": f"/script-tools/{script['id']}",
        "run_route": url_for("run_script_tool", script_id=str(script["id"])),
        "source_kind": "script_tool",
        "fields": list(script["adapter"].get("fields", [])),
        "button_label": str(script["adapter"].get("action_label") or "开始运行"),
        **catalog_tool,
    }
    context["tool_usage"] = _script_usage_guide(script, None)
    context["script_tool"] = script
    if _is_salary_reconcile_script(script):
        context["salary_reconcile"] = build_salary_reconcile_view_model(
            _salary_reconcile_route_deps(),
            str(script["id"]),
            (request.args.get("job_id") or "").strip(),
        )
        return render_template("salary_reconcile.html", **context)
    return render_template("tool.html", **context)




def _salary_reconcile_route_deps() -> SalaryReconcileRouteDeps:
    return SalaryReconcileRouteDeps(
        script_directory=_script_directory,
        is_salary_reconcile_script=_is_salary_reconcile_script,
        base_template_context=_base_template_context,
        catalog_entry_by_key=_catalog_entry_by_key,
        script_catalog_key=_script_catalog_key,
        script_tool_tags=_script_tool_tags,
        script_usage_guide=_script_usage_guide,
        set_audit_context=_set_audit_context,
        save_uploaded_workbook=_save_uploaded_workbook,
        send_archived_file=_send_archived_file,
        download_generated_workbooks=_download_generated_workbooks,
        load_salary_reconcile_module=_load_salary_reconcile_module,
        load_salary_sheet_merge_module=_load_salary_sheet_merge_module,
        state_dir=SALARY_RECONCILE_STATE_DIR,
        session_key=SALARY_RECONCILE_SESSION_KEY,
    )


register_salary_reconcile_routes(app, _salary_reconcile_route_deps())


# 路由：处理 GET /scripts/<script_id>，连接请求与脚本工具处理逻辑。
@app.get("/scripts/<script_id>")
def script_page(script_id: str):
    script_directory = _script_directory()
    script = script_directory["by_id"].get(script_id)
    if script is None:
        return redirect(url_for("index"))
    if _script_is_web_tool(script):
        return redirect(url_for("script_tool_page", script_id=script_id))

    context = _base_template_context(script_directory)
    context["script"] = script
    context["linked_tool"] = TOOL_MAP.get(str(script.get("tool_id", "")))
    context["script_usage"] = _script_usage_guide(script, context["linked_tool"])
    return render_template("script.html", **context)


# 路由：处理 POST /scripts/<script_id>/run，连接请求与脚本工具处理逻辑。
@app.post("/scripts/<script_id>/run")
def run_script(script_id: str):
    script_directory = _script_directory()
    script = script_directory["by_id"].get(script_id)
    if script is None:
        return redirect(url_for("index"))

    adapter = script["adapter"]
    if not adapter.get("runnable"):
        flash("这个文件目前不适合单独运行。")
        return redirect(url_for("script_page", script_id=script_id))

    if adapter["kind"] == "existing_tool":
        tool_id = script.get("tool_id")
        if tool_id:
            return redirect(url_for("tool_page", tool_id=tool_id))
        return redirect(url_for("script_page", script_id=script_id))

    _set_audit_context(tool_key=str(script["id"]), tool_name=str(script["name"]), source_kind="script_tool")
    with tempfile.TemporaryDirectory(prefix="portal_script_exec_") as tmpdir:
        run_root = Path(tmpdir)
        try:
            field_values = _collect_script_field_values(adapter, run_root)
            return _run_script_entry(script, field_values, run_root)
        except Exception as exc:
            flash(f"脚本运行失败：{exc}")
            return redirect(url_for("script_page", script_id=script_id))


# 路由：GET 安全返回工具页，POST 执行脚本工具处理流程。
@app.route("/script-tools/<script_id>/run", methods=["GET", "POST"])
def run_script_tool(script_id: str):
    script_directory = _script_directory()
    script = script_directory["by_id"].get(script_id)
    if script is None:
        return redirect(url_for("index"))
    if not _script_is_web_tool(script):
        return redirect(url_for("script_page", script_id=script_id))

    if request.method != "POST":
        flash("运行地址不能直接打开，已返回工具页面。请重新选择文件或填写参数后运行。")
        return redirect(url_for("script_tool_page", script_id=script_id))

    _set_audit_context(tool_key=str(script["id"]), tool_name=str(script["name"]), source_kind="script_tool")
    with tempfile.TemporaryDirectory(prefix="portal_script_exec_") as tmpdir:
        run_root = Path(tmpdir)
        try:
            field_values = _collect_script_field_values(script["adapter"], run_root)
            return _run_script_entry(script, field_values, run_root)
        except Exception as exc:
            flash(f"工具运行失败：{exc}")
            return redirect(url_for("script_tool_page", script_id=script_id))


def _portal_worker_instance_id() -> str:
    """Return an opaque, fork-safe identifier for the current WSGI process."""

    global PORTAL_WORKER_INSTANCE_ID, PORTAL_WORKER_INSTANCE_PID
    current_pid = os.getpid()
    if PORTAL_WORKER_INSTANCE_ID and PORTAL_WORKER_INSTANCE_PID == current_pid:
        return PORTAL_WORKER_INSTANCE_ID
    with PORTAL_WORKER_INSTANCE_LOCK:
        if not PORTAL_WORKER_INSTANCE_ID or PORTAL_WORKER_INSTANCE_PID != current_pid:
            PORTAL_WORKER_INSTANCE_ID = secrets.token_hex(8)
            PORTAL_WORKER_INSTANCE_PID = current_pid
        return PORTAL_WORKER_INSTANCE_ID


# 健康检查路由：返回服务存活状态，供本地和线上探活使用。
@app.get("/health")
def health():
    quality_worker = quality_job_worker_health()
    product_matcher_worker = _PRODUCT_MATCHER_WORKER.health()
    healthy = (
        bool(quality_worker.get("healthy"))
        and bool(product_matcher_worker.get("healthy"))
    )
    return (
        {
            "ok": healthy,
            "worker_id": _portal_worker_instance_id(),
            "workers": {
                "quality_jobs": quality_worker,
                "product_matcher": product_matcher_worker,
            },
        },
        200 if healthy else 503,
    )


# 路由：处理 POST /run/inspection-update-check，连接请求与通用逻辑处理逻辑。
@app.post("/run/inspection-update-check")
def run_inspection_update_check():
    started_at = time.time()
    tool = TOOL_MAP["inspection_update_check"]
    _set_audit_context(tool_key="inspection_update_check", tool_name=str(tool["name"]), source_kind="official_tool")
    old_upload = request.files.get("old_purchase_file")
    new_upload = request.files.get("new_purchase_file")
    upload_count = int(bool(old_upload and getattr(old_upload, "filename", ""))) + int(
        bool(new_upload and getattr(new_upload, "filename", ""))
    )

    with tempfile.TemporaryDirectory(prefix="portal_inspection_update_") as tmpdir:
        run_root = Path(tmpdir)
        try:
            old_path = _save_uploaded_workbook(old_upload, run_root, "老采购计划文件")
            new_path = _save_uploaded_workbook(new_upload, run_root, "新采购计划文件")
            module = _load_inspection_update_module()
            result = module.compare_purchase_plan_changes(old_path, new_path)
        except Exception as exc:
            _record_tool_run_event(
                tool_key="inspection_update_check",
                tool_name=str(tool["name"]),
                source_kind="official_tool",
                status="failed",
                duration_ms=int((time.time() - started_at) * 1000),
                upload_count=upload_count,
                output_names=[],
                error_message=str(exc),
            )
            flash(f"验货更新核对失败：{exc}")
            return redirect(url_for("tool_page", tool_id="inspection_update_check"))

    _record_tool_run_event(
        tool_key="inspection_update_check",
        tool_name=str(tool["name"]),
        source_kind="official_tool",
        status="success",
        duration_ms=int((time.time() - started_at) * 1000),
        upload_count=2,
        output_names=[],
        metadata={
            "total_changes": result["summary"]["total_changes"],
            "added": result["summary"]["added"],
            "deleted": result["summary"]["deleted"],
            "modified": result["summary"]["modified"],
        },
    )

    script_directory = _script_directory()
    context = _base_template_context(script_directory)
    catalog_tool = _catalog_entry_by_key(script_directory, _official_catalog_key(str(tool["id"]))) or {}
    context["tool"] = {
        **tool,
        **catalog_tool,
        "route": _tool_route(tool),
        "run_route": url_for(str(tool["run_endpoint"])),
        "source_kind": "official",
    }
    context["tool_usage"] = _tool_usage_guide(tool)
    context["inspection_update"] = _inspection_update_view_model(result)
    return render_template("inspection_update_check.html", **context)


# 路由：处理 POST /run/assistant，连接请求与AI 问答助手处理逻辑。
@app.post("/run/assistant")
def run_assistant():
    return run_chat(_assistant_chat_deps())


# 路由：处理 POST /run/assistant/file-guide，按上传文件特征推荐站内工具入口。
@app.post("/run/assistant/file-guide")
def run_assistant_file_guide():
    started_at = time.time()
    assistant_tool = TOOL_MAP["assistant"]
    tool_name = str(assistant_tool.get("name") or "AI问答助手")
    _set_audit_context(tool_key="assistant", tool_name=tool_name, source_kind="official_tool")

    upload = request.files.get("guide_file")
    filename = str(getattr(upload, "filename", "") or "").strip()
    if not upload or not filename:
        _record_tool_run_event(
            tool_key="assistant",
            tool_name=tool_name,
            source_kind="official_tool",
            status="failed",
            duration_ms=int((time.time() - started_at) * 1000),
            upload_count=0,
            output_names=[],
            error_message="请先上传一份要判断的文件。",
        )
        flash("请先上传一份要判断的文件。")
        return redirect(url_for("tool_page", tool_id="assistant"))

    script_directory = _script_directory()
    visible_tools = _assistant_visible_tool_lookup(script_directory)
    sample_text = ""
    guides: list[FileGuideResult] = []
    try:
        with tempfile.TemporaryDirectory(prefix="assistant_file_guide_") as tmpdir:
            saved_path = _save_uploaded_file(
                upload,
                Path(tmpdir),
                "要判断的文件",
                allowed_suffixes=set(ASSISTANT_FILE_GUIDE_SUFFIXES),
            )
            sample_text = extract_file_guide_text(saved_path)
            guides = guess_file_guides(
                filename,
                sample_text,
                available_tool_ids=set(visible_tools),
            )
    except Exception as exc:
        _record_tool_run_event(
            tool_key="assistant",
            tool_name=tool_name,
            source_kind="official_tool",
            status="failed",
            duration_ms=int((time.time() - started_at) * 1000),
            upload_count=1,
            output_names=[],
            error_message=str(exc),
        )
        flash(f"文件入口判断失败：{exc}")
        return redirect(url_for("tool_page", tool_id="assistant"))

    answer = _assistant_file_guide_answer(filename, guides, visible_tools)
    suggestions = _assistant_file_guide_suggestions(guides, visible_tools)
    try:
        append_chat_messages(_assistant_state_path(), _load_assistant_state, [
            {"role": "user", "content": f"上传文件：{filename}\n请帮我判断应该用哪个工具入口。"},
            {"role": "assistant", "content": answer, "suggestions": suggestions},
        ])
    except ChatError as exc:
        flash(str(exc))
        return redirect(url_for("tool_page", tool_id="assistant"))

    ready, _reason = _assistant_ready_status()
    recommended_tool_ids = [guide.tool_id for guide in guides]
    log_ai_event(
        _ensure_analytics_db(),
        actor=_current_actor(),
        channel="assistant_file_guide",
        model=_assistant_model() if ready else "local-file-guide",
        provider_ready=ready,
        prompt_text=f"file:{filename}",
        answer_text=answer,
        response_id="",
        metadata={
            "file_name": filename,
            "recommended_tool_ids": recommended_tool_ids,
            "sample_text_chars": len(sample_text),
        },
    )
    _record_tool_run_event(
        tool_key="assistant",
        tool_name=tool_name,
        source_kind="official_tool",
        status="success",
        duration_ms=int((time.time() - started_at) * 1000),
        upload_count=1,
        output_names=[],
        metadata={"mode": "file_guide", "recommended_tool_ids": recommended_tool_ids},
    )
    return redirect(url_for("tool_page", tool_id="assistant"))


# 路由：处理 POST /run/assistant/reset，连接请求与AI 问答助手处理逻辑。
@app.post("/run/assistant/reset")
def reset_assistant():
    return reset_chat(_assistant_chat_deps())


configure_packaging_approval_view_model_service(
    {
        "MAX_CONTENT_LENGTH_MB": MAX_CONTENT_LENGTH_MB,
        "PACKAGING_APPROVAL_DECISION_LABELS": PACKAGING_APPROVAL_DECISION_LABELS,
        "PACKAGING_APPROVAL_REVIEW_ROLE_KEYS": PACKAGING_APPROVAL_REVIEW_ROLE_KEYS,
        "PACKAGING_APPROVAL_REVIEW_WARNING_SECONDS": PACKAGING_APPROVAL_REVIEW_WARNING_SECONDS,
        "PACKAGING_APPROVAL_REVIEW_WINDOW_SECONDS": PACKAGING_APPROVAL_REVIEW_WINDOW_SECONDS,
        "PACKAGING_APPROVAL_ROLES": PACKAGING_APPROVAL_ROLES,
        "PACKAGING_APPROVAL_STATUS_LABELS": PACKAGING_APPROVAL_STATUS_LABELS,
        "PORTAL_TIMEZONE_NAME": PORTAL_TIMEZONE_NAME,
        "_admin_packaging_approval_manual_notify_context": _admin_packaging_approval_manual_notify_context,
        "_ensure_packaging_approval_db": _ensure_packaging_approval_db,
        "_format_storage_bytes": _format_storage_bytes,
        "_is_admin": _is_admin,
        "_packaging_approval_allowed_comment_role_keys": _packaging_approval_allowed_comment_role_keys,
        "_packaging_approval_allowed_review_role_keys": _packaging_approval_allowed_review_role_keys,
        "_packaging_approval_assigned_review_role_keys": _packaging_approval_assigned_review_role_keys,
        "_packaging_approval_can_create_project": _packaging_approval_can_create_project,
        "_packaging_approval_can_edit_participants": _packaging_approval_can_edit_participants,
        "_packaging_approval_can_interact_with_project": _packaging_approval_can_interact_with_project,
        "_packaging_approval_can_manage_project": _packaging_approval_can_manage_project,
        "_packaging_approval_can_preview_version": _packaging_approval_can_preview_version,
        "_packaging_approval_can_upload_version": _packaging_approval_can_upload_version,
        "_packaging_approval_comment_role_keys_for_user": _packaging_approval_comment_role_keys_for_user,
        "_packaging_approval_comment_roles": _packaging_approval_comment_roles,
        "_packaging_approval_default_comment_role": _packaging_approval_default_comment_role,
        "_packaging_approval_default_review_role": _packaging_approval_default_review_role,
        "_packaging_approval_default_role": _packaging_approval_default_role,
        "_packaging_approval_detail_view": _packaging_approval_detail_view,
        "_packaging_approval_event_views": _packaging_approval_event_views,
        "_packaging_approval_participant_view": _packaging_approval_participant_view,
        "_packaging_approval_participants_by_role": _packaging_approval_participants_by_role,
        "_packaging_approval_pdf_page_count": _packaging_approval_pdf_page_count,
        "_packaging_approval_project_participant_role_keys": _packaging_approval_project_participant_role_keys,
        "_packaging_approval_review_scope_label": _packaging_approval_review_scope_label,
        "_packaging_reference_view_model": _packaging_reference_view_model,
        "_packaging_approval_refresh_status": _packaging_approval_refresh_status,
        "_packaging_approval_review_role_keys_for_user": _packaging_approval_review_role_keys_for_user,
        "_packaging_approval_review_roles": _packaging_approval_review_roles,
        "_packaging_approval_role_label": _packaging_approval_role_label,
        "_packaging_approval_role_sort_order": _packaging_approval_role_sort_order,
        "_packaging_approval_roles_for_keys": _packaging_approval_roles_for_keys,
        "_packaging_approval_status_class": _packaging_approval_status_class,
        "_packaging_approval_status_label": _packaging_approval_status_label,
        "_packaging_approval_user_options_by_role": _packaging_approval_user_options_by_role,
        "_packaging_approval_version_file_label": _packaging_approval_version_file_label,
        "_portal_datetime": _portal_datetime,
        "_portal_datetime_from_timestamp": _portal_datetime_from_timestamp,
        "_request_next_target": _request_next_target,
        "get_packaging_approval_project": get_packaging_approval_project,
        "get_packaging_approval_version": get_packaging_approval_version,
        "list_packaging_approval_comments": list_packaging_approval_comments,
        "list_packaging_approval_decisions": list_packaging_approval_decisions,
        "list_packaging_approval_participants": list_packaging_approval_participants,
        "list_packaging_approval_projects": list_packaging_approval_projects,
        "list_packaging_approval_reviewer_role_member_orders": list_packaging_approval_reviewer_role_member_orders,
        "list_packaging_approval_reviewer_role_settings": list_packaging_approval_reviewer_role_settings,
    }
)


configure_packaging_approval_notification_service(
    {
        "DINGTALK_BOT_AT_ALL": DINGTALK_BOT_AT_ALL,
        "DINGTALK_BOT_ENABLED": DINGTALK_BOT_ENABLED,
        "DINGTALK_BOT_SECRET": DINGTALK_BOT_SECRET,
        "DINGTALK_BOT_TIMEOUT_SECONDS": DINGTALK_BOT_TIMEOUT_SECONDS,
        "DINGTALK_BOT_WEBHOOK": DINGTALK_BOT_WEBHOOK,
        "DINGTALK_TEST_BOT_AT_ALL": DINGTALK_TEST_BOT_AT_ALL,
        "DINGTALK_TEST_BOT_ENABLED": DINGTALK_TEST_BOT_ENABLED,
        "DINGTALK_TEST_BOT_SECRET": DINGTALK_TEST_BOT_SECRET,
        "DINGTALK_TEST_BOT_TIMEOUT_SECONDS": DINGTALK_TEST_BOT_TIMEOUT_SECONDS,
        "DINGTALK_TEST_BOT_WEBHOOK": DINGTALK_TEST_BOT_WEBHOOK,
        "DINGTALK_TODO_APP_KEY": DINGTALK_TODO_APP_KEY,
        "DINGTALK_TODO_APP_SECRET": DINGTALK_TODO_APP_SECRET,
        "DINGTALK_TODO_BASE_URL": DINGTALK_TODO_BASE_URL,
        "DINGTALK_TODO_CREATOR_UNION_ID": DINGTALK_TODO_CREATOR_UNION_ID,
        "DINGTALK_TODO_ENABLED": DINGTALK_TODO_ENABLED,
        "DINGTALK_TODO_TIMEOUT_SECONDS": DINGTALK_TODO_TIMEOUT_SECONDS,
        "PACKAGING_APPROVAL_DINGTALK_LOG_PATH": PACKAGING_APPROVAL_DINGTALK_LOG_PATH,
        "PACKAGING_APPROVAL_DINGTALK_REMINDER_STATE_PATH": PACKAGING_APPROVAL_DINGTALK_REMINDER_STATE_PATH,
        "PACKAGING_APPROVAL_DINGTALK_STATE_PATH": PACKAGING_APPROVAL_DINGTALK_STATE_PATH,
        "PACKAGING_APPROVAL_DINGTALK_TEST_LOG_PATH": PACKAGING_APPROVAL_DINGTALK_TEST_LOG_PATH,
        "PACKAGING_APPROVAL_DINGTALK_TEST_STATE_PATH": PACKAGING_APPROVAL_DINGTALK_TEST_STATE_PATH,
        "PACKAGING_APPROVAL_DINGTALK_TODO_LOG_PATH": PACKAGING_APPROVAL_DINGTALK_TODO_LOG_PATH,
        "PACKAGING_APPROVAL_REVIEW_REMINDER_CHECK_SECONDS": PACKAGING_APPROVAL_REVIEW_REMINDER_CHECK_SECONDS,
        "PACKAGING_APPROVAL_REVIEW_REMINDER_INTERVAL_SECONDS": PACKAGING_APPROVAL_REVIEW_REMINDER_INTERVAL_SECONDS,
        "PACKAGING_APPROVAL_STATE_DIR": PACKAGING_APPROVAL_STATE_DIR,
        "PACKAGING_APPROVAL_SUPERVISOR_MOBILE": PACKAGING_APPROVAL_SUPERVISOR_MOBILE,
        "PORT": PORT,
        "PUBLIC_ACCESS_URLS": PUBLIC_ACCESS_URLS,
        "PUBLIC_BASE_URL": PUBLIC_BASE_URL,
        "app": app,
        "_display_name": _display_name,
        "_ensure_auth_store": _ensure_auth_store,
        "_ensure_packaging_approval_db": _ensure_packaging_approval_db,
        "_external_url_for": _external_url_for,
        "_normalize_external_url": _normalize_external_url,
        "_packaging_approval_active_users": _packaging_approval_active_users,
        "_packaging_approval_dedupe_project_views": _packaging_approval_dedupe_project_views,
        "_packaging_approval_project_view": _packaging_approval_project_view,
        "_packaging_approval_role_label": _packaging_approval_role_label,
        "_packaging_approval_timestamp": _packaging_approval_timestamp,
        "_portal_datetime_from_timestamp": _portal_datetime_from_timestamp,
        "_portal_is_weekend": _portal_is_weekend,
        "_portal_work_seconds_between": _portal_work_seconds_between,
    }
)


register_packaging_product_routes(
    app, ensure_db=_ensure_packaging_approval_db,
    reader_factory=lambda: PackagingProductReader(CHANGXIANG_STATE_DIR),
    current_user=lambda: getattr(g, "auth_user", None),
    can_manage=_packaging_approval_can_manage_project,
    can_read=_packaging_product_can_read,
    csrf_token=lambda: _authenticated_session_csrf_token("packaging_product_link_v1"),
)


register_packaging_approval_workflow_routes(
    app,
    PackagingApprovalWorkflowService(
        PackagingApprovalWorkflowPorts(
            ensure_db=_ensure_packaging_approval_db,
            current_user=lambda: getattr(g, "auth_user", None),
            current_user_id=_current_user_id,
            display_name=_display_name,
            participants_from_request=_packaging_approval_participants_from_request,
            inspect_design_upload=_packaging_approval_design_upload_info,
            store_design_upload=_packaging_approval_store_design_upload,
            set_audit_context=_set_audit_context,
            record_tool_run_event=_record_tool_run_event,
            record_event=_packaging_approval_record_event,
            notify_dingtalk=_packaging_approval_notify_dingtalk,
            sync_dingtalk_todos=_packaging_approval_sync_dingtalk_todos,
            decision_lock_dir=PACKAGING_APPROVAL_STATE_DIR / "decision_locks",
            lock_anchor_dir=PACKAGING_APPROVAL_STATE_DIR.parent,
            remove_design_upload=_packaging_approval_remove_design_upload,
        )
    ),
)


register_admin_management_routes(app, _admin_management_route_deps())


register_admin_observation_routes(
    app,
    AdminObservationRouteDeps(
        admin_console_path=ADMIN_CONSOLE_PATH,
        ensure_analytics_db=_ensure_analytics_db,
        ensure_auth_store=_ensure_auth_store,
        decode_json_text=_decode_json_text,
        download_archived_user_file=_download_archived_user_file,
        upload_archive_dir=UPLOAD_ARCHIVE_DIR,
        generated_file_archive_dir=GENERATED_FILE_ARCHIVE_DIR,
        count_generated_file_events=count_generated_file_events,
        count_upload_events=count_upload_events,
        list_generated_file_events=list_generated_file_events,
        list_upload_events=list_upload_events,
        get_upload_event=get_upload_event,
        get_generated_file_event=get_generated_file_event,
        count_ai_events=count_ai_events,
        list_ai_events=list_ai_events,
        list_tool_run_events=list_tool_run_events,
        script_directory=_script_directory,
        catalog_entries=_catalog_entries,
        catalog_key_for_tool_run=_catalog_key_for_tool_run,
        department_name_by_id=_department_name_by_id,
        catalog_usage_stats=_catalog_usage_stats,
        user_tool_usage_matrix=user_tool_usage_matrix,
        user_usage_summary=user_usage_summary,
        list_users=list_users,
        departments=DEPARTMENTS,
        dingtalk_usage_bot_config=_dingtalk_usage_bot_config,
        dingtalk_usage_dashboard_log=_dingtalk_usage_dashboard_log,
        dingtalk_usage_dashboard_log_path=DINGTALK_USAGE_DASHBOARD_LOG_PATH,
        usage_dashboard_snapshot=_usage_dashboard_snapshot,
        site_analytics_summary=_site_analytics_summary,
        external_url_for=_external_url_for,
        build_dingtalk_usage_markdown=build_dingtalk_usage_markdown,
        send_markdown_message=send_markdown_message,
        current_user_id=_current_user_id,
        display_name=_display_name,
        is_admin=_is_admin,
        storage_status_context=_storage_status_context,
        safe_error_summary=_safe_error_summary,
    ),
)


register_ecosurety_components_routes(
    app,
    EcosuretyComponentsRouteDeps(
        page_context=_ecosurety_components_page_context,
        set_audit_context=_set_audit_context,
        record_tool_run_event=_record_tool_run_event,
        save_uploaded_file=_save_uploaded_file,
        send_archived_bytes=_send_archived_bytes,
    ),
)



register_changxiang_ai_query_routes(
    app,
    ChangxiangAIQueryRouteDeps(
        state_dir=CHANGXIANG_STATE_DIR,
        require_feature_access=_require_feature_access,
        request_next_target=_request_next_target,
        base_template_context=_base_template_context,
        script_directory=_script_directory,
        csrf_token=lambda: _authenticated_session_csrf_token(
            CHANGXIANG_AI_QUERY_CSRF_SESSION_KEY
        ),
        assistant_ready_status=_assistant_ready_status,
        assistant_api_key=_assistant_api_key,
        assistant_base_url=_assistant_base_url,
        assistant_model=_assistant_model,
        assistant_provider_name=_assistant_provider_name,
        now_provider=_portal_now,
        conversation_db_path=CHANGXIANG_AI_CONVERSATION_DB_PATH,
        current_user_id=_current_user_id,
        current_user_is_admin=lambda: _is_admin(getattr(g, "auth_user", None)),
        record_tool_run_event=_record_tool_run_event,
    ),
)



# 路由：处理 POST /run/sales-email-agent，连接请求与外贸邮件 Agent处理逻辑。
@app.post("/run/sales-email-agent")
def run_sales_email_agent():
    customer_email = (request.form.get("customer_email") or "").strip()
    reply_requirements = (request.form.get("reply_requirements") or "").strip()
    preferred_language = (request.form.get("preferred_language") or "").strip()
    tone = (request.form.get("tone") or "").strip()

    if not customer_email:
        flash("请先粘贴客户来信内容。")
        return redirect(url_for("tool_page", tool_id="sales_email_agent"))

    message = _sales_email_agent_user_message(
        customer_email=customer_email,
        reply_requirements=reply_requirements,
        preferred_language=preferred_language,
        tone=tone,
    )
    state = _load_sales_email_agent_state()
    ready, _reason = _assistant_ready_status()

    try:
        if ready:
            answer, _response_id = _sales_email_agent_model_reply(
                message,
                list(state.get("messages", [])),
            )
        else:
            answer = _sales_email_agent_local_reply(
                customer_email=customer_email,
                reply_requirements=reply_requirements,
                preferred_language=preferred_language,
                tone=tone,
            )
    except Exception as exc:
        flash(f"邮件回复生成失败：{exc}")
        return redirect(url_for("tool_page", tool_id="sales_email_agent"))

    messages = list(state.get("messages", []))
    messages.extend(
        [
            {"role": "user", "content": message},
            {"role": "assistant", "content": answer},
        ]
    )
    state["messages"] = messages[-ASSISTANT_HISTORY_LIMIT:]
    _save_sales_email_agent_state(state)
    log_ai_event(
        _ensure_analytics_db(),
        actor=_current_actor(),
        channel="sales_email_agent",
        model=OPENAI_MODEL,
        provider_ready=ready,
        prompt_text=message,
        answer_text=answer,
        response_id="",
        metadata={
            "preferred_language": preferred_language,
            "tone": tone,
        },
    )
    return redirect(url_for("tool_page", tool_id="sales_email_agent"))


# 路由：处理 POST /run/sales-email-agent/reset，连接请求与外贸邮件 Agent处理逻辑。
@app.post("/run/sales-email-agent/reset")
def reset_sales_email_agent():
    _reset_sales_email_agent_state()
    flash("营销邮件 Agent 当前对话已经清空。")
    return redirect(url_for("tool_page", tool_id="sales_email_agent"))


register_quality_ai_routes(
    app,
    QualityAiRouteDeps(
        tool_map=TOOL_MAP,
        set_audit_context=_set_audit_context,
        record_tool_run_event=_record_tool_run_event,
        current_user_id=_current_user_id,
        assistant_ready_status=_assistant_ready_status,
        assistant_api_key=_assistant_api_key,
        assistant_base_url=_assistant_base_url,
        assistant_model=_assistant_model,
        checklist_template_root=CHECKLIST_SPEC_TEMPLATE_ROOT,
        checklist_template_knowledge_path=CHECKLIST_SPEC_TEMPLATE_KNOWLEDGE_PATH,
        checklist_learning_upload_dir=CHECKLIST_SPEC_LEARNING_UPLOAD_DIR,
        create_checklist_spec_job=lambda: create_quality_checklist_spec_job(_QUALITY_CHECKLIST_SPEC_JOB_DEPS),
        checklist_spec_job_path=lambda job_id: quality_checklist_spec_job_path(_QUALITY_CHECKLIST_SPEC_JOB_DEPS, job_id),
        load_checklist_spec_job_status=load_quality_checklist_spec_job_status,
        save_checklist_spec_reference_upload=lambda upload, target_dir, label: save_quality_checklist_spec_reference_upload(
            _QUALITY_CHECKLIST_SPEC_JOB_DEPS,
            upload,
            target_dir,
            label,
        ),
        save_checklist_spec_learning_template=lambda upload, category: save_quality_checklist_spec_learning_template(
            _QUALITY_CHECKLIST_SPEC_JOB_DEPS,
            upload,
            category,
        ),
        save_uploaded_image=_save_uploaded_image,
        enqueue_checklist_spec_job=enqueue_quality_checklist_spec_job,
        cancel_checklist_spec_job=lambda job_dir: request_quality_job_cancellation(
            job_dir,
            quality_checklist_spec_job_status_path(job_dir),
        ),
        build_template_knowledge=_build_template_knowledge,
        create_translation_job=lambda: create_quality_translation_job(_QUALITY_TRANSLATION_JOB_DEPS),
        translation_job_path=lambda job_id: quality_translation_job_path(_QUALITY_TRANSLATION_JOB_DEPS, job_id),
        translation_job_result_path=quality_translation_job_result_path,
        load_translation_job_status=load_quality_translation_job_status,
        enqueue_translation_job=enqueue_quality_translation_job,
        cancel_translation_job=lambda job_dir: request_quality_job_cancellation(
            job_dir,
            quality_translation_job_status_path(job_dir),
        ),
        wake_quality_job_worker=wake_quality_job_worker,
        save_uploaded_pdf=_save_uploaded_pdf,
        sanitize_folder_name=_sanitize_folder_name,
        translation_output_name=_translation_output_name,
        build_translation_pdf_bytes=_build_translation_pdf_bytes,
        send_archived_file=_send_archived_file,
        send_archived_bytes=_send_archived_bytes,
    ),
)


register_quality_tool_routes(
    app,
    QualityToolRouteDeps(
        runtime=_INSPECTION_SPOT_RUNTIME,
        tool_map=TOOL_MAP,
        script_directory=_script_directory,
        base_template_context=_base_template_context,
        catalog_entry_by_key=_catalog_entry_by_key,
        official_catalog_key=_official_catalog_key,
        tool_route=_tool_route,
        tool_usage_guide=_tool_usage_guide,
        set_audit_context=_set_audit_context,
        save_uploaded_workbook=_save_uploaded_workbook,
        save_uploaded_pdf=_save_uploaded_pdf,
        record_tool_run_event=_record_tool_run_event,
        send_archived_bytes=_send_archived_bytes,
        generated_file_archive_dir=GENERATED_FILE_ARCHIVE_DIR,
        download_archived_user_file=_download_archived_user_file,
        current_user_id=_current_user_id,
    ),
)


# 路由：处理 POST /run/pickup-payment-summary，连接请求与通用逻辑处理逻辑。
@app.post("/run/pickup-payment-summary")
def run_pickup_payment_summary():
    from processors import (
        build_payment_workbook_bytes,
        extract_pickup_payment_rows_from_images,
        pickup_payment_output_name,
    )

    started_at = time.time()
    tool_key = "pickup_payment_summary"
    tool_name = "付款清单图片识别"
    _set_audit_context(tool_key=tool_key, tool_name=tool_name, source_kind="official_tool")

    month_value = (request.form.get("month") or "").strip()
    uploads = [
        upload
        for upload in request.files.getlist("images")
        if str(getattr(upload, "filename", "") or "").strip()
    ]
    if not month_value:
        _record_tool_run_event(tool_key=tool_key, tool_name=tool_name, source_kind="official_tool", status="failed", duration_ms=int((time.time() - started_at) * 1000), upload_count=0, output_names=[], error_message="请先输入清单月份。")
        flash("请先输入清单月份。")
        return redirect(url_for("tool_page", tool_id=tool_key))
    if not uploads:
        _record_tool_run_event(tool_key=tool_key, tool_name=tool_name, source_kind="official_tool", status="failed", duration_ms=int((time.time() - started_at) * 1000), upload_count=0, output_names=[], error_message="请先上传付款或物流截图。")
        flash("请先上传付款或物流截图。")
        return redirect(url_for("tool_page", tool_id=tool_key))
    if len(uploads) > 80:
        _record_tool_run_event(tool_key=tool_key, tool_name=tool_name, source_kind="official_tool", status="failed", duration_ms=int((time.time() - started_at) * 1000), upload_count=len(uploads), output_names=[], error_message="一次最多上传 80 张截图。")
        flash("一次最多上传 80 张截图。")
        return redirect(url_for("tool_page", tool_id=tool_key))

    with tempfile.TemporaryDirectory(prefix="pickup_payment_summary_") as tmpdir:
        workdir = Path(tmpdir)
        try:
            image_paths = [
                _save_uploaded_image(upload, workdir, "付款或物流截图")
                for upload in uploads
            ]
            vision_model = (
                os.environ.get("OPENAI_VISION_MODEL")
                or os.environ.get("PORTAL_OPENAI_VISION_MODEL")
                or _assistant_model()
            ).strip()
            rows, notes = extract_pickup_payment_rows_from_images(
                image_paths,
                month_label=month_value,
                api_key=_assistant_api_key(),
                base_url=_assistant_base_url(),
                model=vision_model,
            )
            if not rows:
                detail = "；".join(notes[:3])
                suffix = f"：{detail}" if detail else ""
                raise RuntimeError(f"所有图片都没有识别到可直接填写的明细{suffix}")
            workbook_bytes = build_payment_workbook_bytes(
                rows,
                month_value=month_value,
                notes=notes,
            )
            output_name = pickup_payment_output_name(month_value)
        except Exception as exc:
            _record_tool_run_event(tool_key=tool_key, tool_name=tool_name, source_kind="official_tool", status="failed", duration_ms=int((time.time() - started_at) * 1000), upload_count=len(uploads), output_names=[], error_message=str(exc))
            flash(f"付款清单生成失败：{exc}")
            return redirect(url_for("tool_page", tool_id=tool_key))

    _record_tool_run_event(tool_key=tool_key, tool_name=tool_name, source_kind="official_tool", status="success", duration_ms=int((time.time() - started_at) * 1000), upload_count=len(uploads), output_names=[output_name], metadata={"row_count": len(rows)})
    return _send_archived_bytes(
        workbook_bytes,
        download_name=output_name,
        mimetype="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    )


# 路由：处理 POST /run/purchase-remark-names，连接请求与采购备注补品名处理逻辑。
@app.post("/run/purchase-remark-names")
def run_purchase_remark_names():
    from processors import add_chinese_names_to_purchase_remarks

    started_at = time.time()
    tool_key = "purchase_remark_names"
    tool = TOOL_MAP[tool_key]
    tool_name = str(tool["name"])
    _set_audit_context(tool_key=tool_key, tool_name=tool_name, source_kind="official_tool")

    product_upload = request.files.get("product_file")
    purchase_upload = request.files.get("purchase_file")
    upload_count = int(bool(product_upload and getattr(product_upload, "filename", ""))) + int(
        bool(purchase_upload and getattr(purchase_upload, "filename", ""))
    )

    with tempfile.TemporaryDirectory(prefix="purchase_remark_names_") as tmpdir:
        workdir = Path(tmpdir)
        try:
            purchase_path = _save_uploaded_workbook(purchase_upload, workdir, "采购计划 Excel")
            product_path = None
            if product_upload and str(getattr(product_upload, "filename", "") or "").strip():
                product_path = _save_uploaded_workbook(product_upload, workdir, "产品资料 Excel")
            result = add_chinese_names_to_purchase_remarks(product_path, purchase_path)
        except Exception as exc:
            _record_tool_run_event(
                tool_key=tool_key,
                tool_name=tool_name,
                source_kind="official_tool",
                status="failed",
                duration_ms=int((time.time() - started_at) * 1000),
                upload_count=upload_count,
                output_names=[],
                error_message=str(exc),
            )
            flash(f"采购计划备注补品名失败：{exc}")
            return redirect(url_for("tool_page", tool_id=tool_key))

    _record_tool_run_event(
        tool_key=tool_key,
        tool_name=tool_name,
        source_kind="official_tool",
        status="success",
        duration_ms=int((time.time() - started_at) * 1000),
        upload_count=upload_count,
        output_names=[result.output_name],
        metadata={
            "matched_cells": result.matched_cells,
            "matched_keycodes": result.matched_keycodes,
            "product_name_count": result.product_name_count,
            "remark_columns": result.remark_columns,
        },
    )
    return _send_archived_bytes(
        result.workbook_bytes,
        download_name=result.output_name,
        mimetype="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        metadata={
            "tool_key": tool_key,
            "matched_cells": result.matched_cells,
            "matched_keycodes": result.matched_keycodes,
            "remark_columns": result.remark_columns,
        },
    )


register_purchase_tool_routes(
    app,
    PurchaseToolRouteDeps(
        runtime=_PURCHASE_INBOUND_RUNTIME,
        tool_map=TOOL_MAP,
        set_audit_context=_set_audit_context,
        save_uploaded_workbook=_save_uploaded_workbook,
        record_tool_run_event=_record_tool_run_event,
        send_archived_bytes=_send_archived_bytes,
    ),
)

register_changxiang_sales_import_routes(
    app,
    ChangxiangSalesImportRouteDeps(
        runtime=_CHANGXIANG_SALES_IMPORT_RUNTIME,
        tool_map=TOOL_MAP,
        set_audit_context=_set_audit_context,
        save_uploaded_workbook=_save_uploaded_workbook,
        record_tool_run_event=_record_tool_run_event,
        send_archived_bytes=_send_archived_bytes,
    ),
)


register_product_import_conversion_routes(
    app,
    ProductImportConversionRouteDeps(
        runtime_dir=PRODUCT_IMPORT_CONVERSION_STATE_DIR,
        tool_map=TOOL_MAP,
        script_directory=_script_directory,
        base_template_context=_base_template_context,
        catalog_entry_by_key=_catalog_entry_by_key,
        official_catalog_key=_official_catalog_key,
        tool_route=_tool_route,
        tool_usage_guide=_tool_usage_guide,
        set_audit_context=_set_audit_context,
        save_uploaded_workbook=_save_uploaded_workbook,
        record_tool_run_event=_record_tool_run_event,
        send_archived_bytes=_send_archived_bytes,
    ),
)


# 路由：处理 POST /run/mark-tools/standard，连接请求与唛头生成处理逻辑。
@app.post("/run/mark-tools/standard")
def run_mark_tools_standard():
    from processors import generate_standard_mark_files

    started_at = time.time()
    _set_audit_context(tool_key="mark_tools_standard", tool_name="普通唛头生成", source_kind="official_tool")
    source_upload = request.files.get("source_file")
    if not source_upload or not str(getattr(source_upload, "filename", "") or "").strip():
        _record_tool_run_event(tool_key="mark_tools_standard", tool_name="普通唛头生成", source_kind="official_tool", status="failed", duration_ms=int((time.time() - started_at) * 1000), upload_count=0, output_names=[], error_message="请先上传普通唛头的数据表。")
        flash("请先上传普通唛头的数据表。")
        return redirect(url_for("tool_page", tool_id="mark_tools"))

    template_paths = _ensure_mark_tools_template_paths()
    if template_paths["kmart"] is None or template_paths["target"] is None:
        _record_tool_run_event(tool_key="mark_tools_standard", tool_name="普通唛头生成", source_kind="official_tool", status="failed", duration_ms=int((time.time() - started_at) * 1000), upload_count=0, output_names=[], error_message="模板未配置完整。")
        flash("当前普通唛头模板还没配置完整，暂时无法生成。")
        return redirect(url_for("tool_page", tool_id="mark_tools"))

    with tempfile.TemporaryDirectory(prefix="mark_tools_standard_") as tmpdir:
        workdir = Path(tmpdir)
        output_dir = workdir / "outputs"
        filename_fields = _mark_filename_fields_from_request()
        try:
            source_path = _save_uploaded_workbook(source_upload, workdir, "普通唛头数据表")
            generated_files, issues = generate_standard_mark_files(
                source_path,
                template_paths["kmart"],
                template_paths["target"],
                output_dir,
                filename_fields=filename_fields,
            )
        except Exception as exc:
            _record_tool_run_event(tool_key="mark_tools_standard", tool_name="普通唛头生成", source_kind="official_tool", status="failed", duration_ms=int((time.time() - started_at) * 1000), upload_count=1, output_names=[], error_message=str(exc))
            flash(f"普通唛头生成失败：{exc}")
            return redirect(url_for("tool_page", tool_id="mark_tools"))

        _record_tool_run_event(tool_key="mark_tools_standard", tool_name="普通唛头生成", source_kind="official_tool", status="success", duration_ms=int((time.time() - started_at) * 1000), upload_count=1, output_names=[path.name for path in generated_files], metadata={"issues": issues})
        return _download_generated_workbooks(
            generated_files,
            issues,
            f"{source_path.stem}_普通唛头结果",
        )


# 路由：处理 POST /run/mark-tools/cambodia，连接请求与唛头生成处理逻辑。
@app.post("/run/mark-tools/cambodia")
def run_mark_tools_cambodia():
    from processors import generate_cambodia_mark_files

    started_at = time.time()
    _set_audit_context(tool_key="mark_tools_cambodia", tool_name="柬埔寨唛头生成", source_kind="official_tool")
    source_upload = request.files.get("source_file")
    if not source_upload or not str(getattr(source_upload, "filename", "") or "").strip():
        _record_tool_run_event(tool_key="mark_tools_cambodia", tool_name="柬埔寨唛头生成", source_kind="official_tool", status="failed", duration_ms=int((time.time() - started_at) * 1000), upload_count=0, output_names=[], error_message="请先上传柬埔寨唛头的数据表。")
        flash("请先上传柬埔寨唛头的数据表。")
        return redirect(url_for("tool_page", tool_id="cambodia_mark_tools"))

    template_paths = _ensure_mark_tools_template_paths()
    if template_paths["au"] is None or template_paths["nz"] is None:
        _record_tool_run_event(tool_key="mark_tools_cambodia", tool_name="柬埔寨唛头生成", source_kind="official_tool", status="failed", duration_ms=int((time.time() - started_at) * 1000), upload_count=0, output_names=[], error_message="模板未配置完整。")
        flash("当前柬埔寨唛头模板还没配置完整，暂时无法生成。")
        return redirect(url_for("tool_page", tool_id="cambodia_mark_tools"))

    with tempfile.TemporaryDirectory(prefix="mark_tools_cambodia_") as tmpdir:
        workdir = Path(tmpdir)
        output_dir = workdir / "outputs"
        filename_fields = _mark_filename_fields_from_request()
        try:
            source_path = _save_uploaded_workbook(source_upload, workdir, "柬埔寨唛头数据表")
            generated_files, issues = generate_cambodia_mark_files(
                source_path,
                template_paths["au"],
                template_paths["nz"],
                output_dir,
                filename_fields=filename_fields,
            )
        except Exception as exc:
            _record_tool_run_event(tool_key="mark_tools_cambodia", tool_name="柬埔寨唛头生成", source_kind="official_tool", status="failed", duration_ms=int((time.time() - started_at) * 1000), upload_count=1, output_names=[], error_message=str(exc))
            flash(f"柬埔寨唛头生成失败：{exc}")
            return redirect(url_for("tool_page", tool_id="cambodia_mark_tools"))

        _record_tool_run_event(tool_key="mark_tools_cambodia", tool_name="柬埔寨唛头生成", source_kind="official_tool", status="success", duration_ms=int((time.time() - started_at) * 1000), upload_count=1, output_names=[path.name for path in generated_files], metadata={"issues": issues})
        return _download_generated_workbooks(
            generated_files,
            issues,
            f"{source_path.stem}_柬埔寨唛头结果",
        )


# 路由：处理 POST /run/mark-tools/cambodia-christmas，连接请求与唛头生成处理逻辑。
@app.post("/run/mark-tools/cambodia-christmas")
def run_mark_tools_cambodia_christmas():
    from processors import generate_christmas_mark_files

    started_at = time.time()
    _set_audit_context(tool_key="mark_tools_cambodia_christmas", tool_name="柬埔寨圣诞唛头生成", source_kind="official_tool")
    source_upload = request.files.get("source_file")
    if not source_upload or not str(getattr(source_upload, "filename", "") or "").strip():
        _record_tool_run_event(tool_key="mark_tools_cambodia_christmas", tool_name="柬埔寨圣诞唛头生成", source_kind="official_tool", status="failed", duration_ms=int((time.time() - started_at) * 1000), upload_count=0, output_names=[], error_message="请先上传柬埔寨圣诞唛头的数据表。")
        flash("请先上传柬埔寨圣诞唛头的数据表。")
        return redirect(url_for("tool_page", tool_id="cambodia_christmas_mark_tools"))

    template_paths = _ensure_mark_tools_template_paths()
    christmas_required_templates = ("christmas_au", "christmas_nz", "christmas_target", "christmas_markings")
    if any(template_paths[key] is None for key in christmas_required_templates):
        _record_tool_run_event(tool_key="mark_tools_cambodia_christmas", tool_name="柬埔寨圣诞唛头生成", source_kind="official_tool", status="failed", duration_ms=int((time.time() - started_at) * 1000), upload_count=0, output_names=[], error_message="模板未配置完整。")
        flash("当前柬埔寨圣诞唛头模板还没配置完整，暂时无法生成。")
        return redirect(url_for("tool_page", tool_id="cambodia_christmas_mark_tools"))

    with tempfile.TemporaryDirectory(prefix="mark_tools_cambodia_christmas_") as tmpdir:
        workdir = Path(tmpdir)
        output_dir = workdir / "outputs"
        filename_fields = _mark_filename_fields_from_request()
        try:
            source_path = _save_uploaded_workbook(source_upload, workdir, "柬埔寨圣诞唛头数据表")
            generated_files, issues = generate_christmas_mark_files(
                source_path,
                template_paths["christmas_au"],
                template_paths["christmas_nz"],
                template_paths["christmas_target"],
                template_paths["christmas_markings"],
                output_dir,
                filename_fields=filename_fields,
            )
        except Exception as exc:
            _record_tool_run_event(tool_key="mark_tools_cambodia_christmas", tool_name="柬埔寨圣诞唛头生成", source_kind="official_tool", status="failed", duration_ms=int((time.time() - started_at) * 1000), upload_count=1, output_names=[], error_message=str(exc))
            flash(f"柬埔寨圣诞唛头生成失败：{exc}")
            return redirect(url_for("tool_page", tool_id="cambodia_christmas_mark_tools"))

        _record_tool_run_event(tool_key="mark_tools_cambodia_christmas", tool_name="柬埔寨圣诞唛头生成", source_kind="official_tool", status="success", duration_ms=int((time.time() - started_at) * 1000), upload_count=1, output_names=[path.name for path in generated_files], metadata={"issues": issues})
        return _download_generated_workbooks(
            generated_files,
            issues,
            f"{source_path.stem}_柬埔寨圣诞唛头结果",
        )


# 路由：处理 POST /run/mark-tools/christmas，连接请求与独立圣诞唛头生成逻辑。
@app.post("/run/mark-tools/christmas")
def run_christmas_mark():
    from processors import generate_xmas_mark_files

    started_at = time.time()
    tool_display_name = "040部门圣诞唛头"
    _set_audit_context(tool_key="christmas_mark", tool_name=tool_display_name, source_kind="official_tool")
    source_upload = request.files.get("source_file")
    if not source_upload or not str(getattr(source_upload, "filename", "") or "").strip():
        _record_tool_run_event(tool_key="christmas_mark", tool_name=tool_display_name, source_kind="official_tool", status="failed", duration_ms=int((time.time() - started_at) * 1000), upload_count=0, output_names=[], error_message="请先上传040部门圣诞唛头的数据表。")
        flash("请先上传040部门圣诞唛头的数据表。")
        return redirect(url_for("tool_page", tool_id="christmas_mark"))

    template_paths = _ensure_mark_tools_template_paths()
    christmas_required_templates = ("xmas_au", "xmas_nz", "xmas_tg")
    if any(template_paths[key] is None for key in christmas_required_templates):
        _record_tool_run_event(tool_key="christmas_mark", tool_name=tool_display_name, source_kind="official_tool", status="failed", duration_ms=int((time.time() - started_at) * 1000), upload_count=0, output_names=[], error_message="模板未配置完整。")
        flash("当前040部门圣诞唛头模板还没配置完整，暂时无法生成。")
        return redirect(url_for("tool_page", tool_id="christmas_mark"))

    with tempfile.TemporaryDirectory(prefix="christmas_mark_") as tmpdir:
        workdir = Path(tmpdir)
        output_dir = workdir / "outputs"
        filename_fields = _mark_filename_fields_from_request()
        try:
            source_path = _save_uploaded_workbook(source_upload, workdir, "040部门圣诞唛头数据表")
            generated_files, issues = generate_xmas_mark_files(
                source_path,
                template_paths["xmas_au"],
                template_paths["xmas_nz"],
                template_paths["xmas_tg"],
                output_dir,
                filename_fields=filename_fields,
            )
        except Exception as exc:
            _record_tool_run_event(tool_key="christmas_mark", tool_name=tool_display_name, source_kind="official_tool", status="failed", duration_ms=int((time.time() - started_at) * 1000), upload_count=1, output_names=[], error_message=str(exc))
            flash(f"040部门圣诞唛头生成失败：{exc}")
            return redirect(url_for("tool_page", tool_id="christmas_mark"))

        _record_tool_run_event(tool_key="christmas_mark", tool_name=tool_display_name, source_kind="official_tool", status="success", duration_ms=int((time.time() - started_at) * 1000), upload_count=1, output_names=[path.name for path in generated_files], metadata={"issues": issues})
        return _download_generated_workbooks(
            generated_files,
            issues,
            f"{source_path.stem}_040部门圣诞唛头结果",
        )


register_bts_mark_routes(
    app,
    BtsMarkRouteDeps(
        set_audit_context=_set_audit_context,
        record_tool_run_event=_record_tool_run_event,
        save_uploaded_workbook=_save_uploaded_workbook,
        filename_fields_from_request=_mark_filename_fields_from_request,
        download_generated_workbooks=_download_generated_workbooks,
    ),
)


register_label_splitter_routes(
    app,
    LabelSplitterRouteDeps(
        runtime=_LABEL_SPLITTER_RUNTIME,
        set_audit_context=_set_audit_context,
        save_uploaded_pdfs=_save_uploaded_pdfs,
        save_uploaded_workbook=_save_uploaded_workbook,
        sanitize_folder_name=_sanitize_folder_name,
        record_tool_run_event=_record_tool_run_event,
        send_archived_bytes=_send_archived_bytes,
    ),
)


register_materials_erp_routes(
    app,
    MaterialsErpRouteDeps(
        tool_map=TOOL_MAP,
        script_directory=_script_directory,
        base_template_context=_base_template_context,
        catalog_entry_by_key=_catalog_entry_by_key,
        official_catalog_key=_official_catalog_key,
        tool_route=_tool_route,
        tool_usage_guide=_tool_usage_guide,
        require_feature_access=_require_feature_access,
        is_admin=_is_admin,
        current_view=_materials_erp_current_view,
        current_mode=_materials_erp_current_mode,
        current_order_id=_materials_erp_current_order_id,
        url=_materials_erp_url,
        redirect_to=_materials_erp_redirect,
        view_model=_materials_erp_view_model,
        load_tabs=_load_materials_erp_tabs,
        save_tabs=_save_materials_erp_tabs,
        default_tabs=_materials_erp_default_tabs,
        tab_href=_materials_erp_tab_href,
        csv_bytes=_materials_erp_csv_bytes,
        send_archived_bytes=_send_archived_bytes,
        ensure_db=_ensure_materials_erp_db,
        search_value=_materials_erp_search_value,
        status_value=_materials_erp_status_value,
        low_only=_materials_erp_low_only,
        matches_search=_matches_search,
        filter_materials=_materials_filter_rows,
        list_materials=list_materials_erp_materials,
        list_suppliers=list_materials_erp_suppliers,
        list_units=list_materials_erp_units,
        list_boms=list_materials_erp_boms,
        list_purchase_receipts=list_materials_erp_purchase_receipts,
        list_sales_orders=list_materials_erp_sales_orders,
        create_supplier=create_materials_erp_supplier,
        create_unit=create_materials_erp_unit,
        create_material=create_materials_erp_material,
        update_material=update_materials_erp_material,
        create_bom=create_materials_erp_bom,
        create_purchase_receipt=create_materials_erp_purchase_receipt,
        create_sales_order=create_materials_erp_sales_order,
        create_outbound_batch=create_materials_erp_outbound_batch,
        record_operation=_record_materials_erp_operation,
        current_user_id=_current_user_id,
    ),
)

from portal_tools.materials_erp.permission_store import has_usage_permission as materials_erp_has_permission

def _materials_erp_v2_can_action(module, action):
    return _is_admin(getattr(g, "auth_user", None)) or materials_erp_has_permission(
        MATERIALS_ERP_STATE_DIR / "materials_erp_v2.db", _current_user_id(), module, action
    )

from portal_tools.materials_erp.sales_web import register_sales_v2
register_sales_v2(
    app,
    db_path=lambda: MATERIALS_ERP_STATE_DIR / "materials_erp_v2.db",
    require_access=_require_feature_access,
    current_user_id=_current_user_id,
    csrf_token=lambda: _authenticated_session_csrf_token("materials_erp_v2_csrf"),
    can_write=lambda: _is_admin(getattr(g, "auth_user", None)),
    can_action=_materials_erp_v2_can_action,
)


from portal_tools.materials_erp.operations_web import register_operations_v2
register_operations_v2(
    app,
    db_path=lambda: MATERIALS_ERP_STATE_DIR / "materials_erp_v2.db",
    require_access=_require_feature_access,
    current_user_id=_current_user_id,
    csrf_token=lambda: _authenticated_session_csrf_token("materials_erp_v2_csrf"),
    can_write=lambda: _is_admin(getattr(g, "auth_user", None)),
    can_action=_materials_erp_v2_can_action,
    list_users=lambda: list_users(_ensure_auth_store()),
)


register_product_library_routes(
    app,
    ProductLibraryRouteDeps(
        tool_map=TOOL_MAP,
        script_directory=_script_directory,
        base_template_context=_base_template_context,
        catalog_entry_by_key=_catalog_entry_by_key,
        official_catalog_key=_official_catalog_key,
        tool_route=_tool_route,
        tool_usage_guide=_tool_usage_guide,
        view_model=_product_library_view_model,
        xlsx_bytes=_product_library_xlsx_bytes,
        template_headers=PRODUCT_LIBRARY_TEMPLATE_HEADERS,
        send_archived_bytes=_send_archived_bytes,
        ensure_db=_ensure_product_library_db,
        list_products=list_product_library_products,
        assets_by_product=_product_library_assets_by_product,
        public_field_labels=PRODUCT_LIBRARY_PUBLIC_FIELD_LABELS,
        public_field_keys=_product_library_public_field_keys,
        public_pdf_url=_product_library_public_pdf_url,
        require_editor=_require_product_library_editor,
        set_audit_context=_set_audit_context,
        upsert_product=upsert_product_library_product,
        public_fields_from_form=_product_library_public_fields_from_form,
        current_user_id=_current_user_id,
        save_upload_as_asset=_product_library_save_upload_as_asset,
        record_tool_run_event=_record_tool_run_event,
        update_product=update_product_library_product,
        update_all_public_fields=update_all_product_library_public_fields,
        get_product=get_product_library_product,
        qr_pdf_bytes=_product_library_qr_pdf_bytes,
        safe_path_component=_product_library_safe_path_component,
        soft_delete_product=soft_delete_product_library_product,
        get_asset=get_product_library_asset,
        asset_path=_product_library_asset_path,
        delete_asset=delete_product_library_asset,
        get_product_by_public_token=get_product_library_product_by_public_token,
        list_assets=list_product_library_assets,
        public_pdf_bytes=_product_library_public_pdf_bytes,
        inbox_dir=PRODUCT_LIBRARY_INBOX_DIR,
        workbook_extensions=PRODUCT_LIBRARY_WORKBOOK_EXTENSIONS,
        safe_filename=_product_library_safe_filename,
        log_saved_upload=_log_saved_upload,
        create_import_batch=create_product_library_import_batch,
        import_from_workbook=_product_library_import_from_workbook,
        update_import_batch=update_product_library_import_batch,
        save_inbox_files=save_product_library_inbox_files,
        format_storage_bytes=_format_storage_bytes,
        csrf_token=_product_library_csrf_token,
        csrf_validator=_product_library_csrf_valid,
        list_categories=list_product_library_categories,
        create_category=create_product_library_category,
        update_category=update_product_library_category,
        merge_category=merge_product_library_category,
        queue_reindex=_queue_product_library_reindex,
        list_category_suggestions=list_product_category_suggestions,
        resolve_category_suggestion=resolve_product_category_suggestion,
        resolve_category=resolve_product_library_category,
        set_product_category=set_product_library_category,
    ),
)

register_candidate_pool_routes(
    app,
    CandidatePoolRouteDeps(
        ensure_db=_ensure_product_library_db,
        asset_root=lambda: PRODUCT_LIBRARY_ASSET_DIR,
        page_context=lambda: _base_template_context(_script_directory()),
        can_edit=_product_library_can_edit,
        require_editor=_require_product_library_editor,
        current_user_id=_current_user_id,
        list_categories=list_product_library_categories,
        csrf_token=_candidate_pool_csrf_token,
        csrf_validator=_candidate_pool_csrf_valid,
        candidate_intake_root=lambda: PRODUCT_LIBRARY_CANDIDATE_INTAKE_DIR,
        save_candidate_intake_uploads=save_candidate_intake_uploads,
        list_candidate_intake_batches=list_candidate_intake_batches,
        get_candidate_intake_item=get_candidate_intake_item,
        candidate_intake_stats=candidate_intake_stats,
        safe_candidate_intake_source_path=safe_candidate_intake_source_path,
        create_product_from_candidate=_create_product_from_candidate,
        log_saved_upload=_log_saved_upload,
    ),
)

register_selection_report_routes(
    app,
    SelectionReportRouteDeps(
        report_root=lambda: PRODUCT_MATCHER_SELECTION_REPORT_DIR,
        product_db_path=_ensure_product_library_db,
        page_context=lambda: _base_template_context(_script_directory()),
    ),
)

register_product_matcher_routes(
    app,
    ProductMatcherRouteDeps(
        service=_PRODUCT_MATCHER_SERVICE,
        worker=_PRODUCT_MATCHER_WORKER,
        token=PRODUCT_MATCHER_API_TOKEN,
        allow_insecure_localhost=PRODUCT_MATCHER_ALLOW_INSECURE_LOCALHOST,
        get_product=get_product_library_product,
        get_asset=get_product_library_asset,
        list_assets=list_product_library_assets,
        asset_path=_product_library_asset_path,
    ),
)


register_finance_tool_routes(
    app,
    FinanceToolRouteDeps(
        set_audit_context=_set_audit_context,
        save_uploaded_pdfs=_save_uploaded_pdfs,
        save_uploaded_workbook=_save_uploaded_workbook,
        sanitize_folder_name=_sanitize_folder_name,
        record_tool_run_event=_record_tool_run_event,
        send_archived_bytes=_send_archived_bytes,
    ),
)

register_miscellaneous_routes(
    app,
    MiscellaneousRouteDeps(
        set_audit_context=_set_audit_context,
        save_uploaded_workbook=_save_uploaded_workbook,
        record_tool_run_event=_record_tool_run_event,
        send_archived_bytes=_send_archived_bytes,
    ),
)


def _mailbox_gateway_for_domain(domain: str) -> Mailbox263Gateway:
    return Mailbox263Gateway(
        Mailbox263Config(
            imap_host=MAILBOX_IMAP_HOST,
            imap_port=MAILBOX_IMAP_PORT,
            smtp_host=MAILBOX_SMTP_HOST,
            smtp_port=MAILBOX_SMTP_PORT,
            allowed_domain=domain,
            timeout_seconds=MAILBOX_TIMEOUT_SECONDS,
            max_message_bytes=MAILBOX_MAX_MESSAGE_BYTES,
            max_recent_messages=MAILBOX_RECENT_LIMIT,
        )
    )


_MAILBOX_ROUTE_DEPS = MailboxRouteDeps(
    db_path=MAILBOX_DB_PATH,
    enabled=MAILBOX_ENABLED,
    credential_key=MAILBOX_CREDENTIAL_KEY,
    allowed_domains=MAILBOX_ALLOWED_DOMAINS,
    recent_limit=MAILBOX_RECENT_LIMIT,
    current_user=lambda: getattr(g, "auth_user", None),
    current_user_id=_current_user_id,
    gateway_factory=_mailbox_gateway_for_domain,
    generate_reply=_mailbox_generate_reply,
    ai_service_name=_mailbox_ai_service_name,
    forbidden_credential_keys=(
        SECRET_KEY,
        os.environ.get("CHANGXIANG_SYNC_PUSH_HMAC_SECRET", ""),
        os.environ.get("CHANGXIANG_DOCUMENT_HMAC_KEY", ""),
    ),
)
register_mailbox_routes(app, _MAILBOX_ROUTE_DEPS)


app.register_blueprint(
    create_ai_sales_development_blueprint(
        AiSalesDevelopmentDeps(
            db_path=AI_SALES_DEVELOPMENT_DB_PATH,
            base_template_context=_base_template_context,
            script_directory=_script_directory,
            tool_map=TOOL_MAP,
            catalog_entry_by_key=_catalog_entry_by_key,
            official_catalog_key=_official_catalog_key,
            tool_route=_tool_route,
            tool_usage_guide=_tool_usage_guide,
            current_user=lambda: getattr(g, "auth_user", None),
            current_actor=_current_actor,
            current_user_id=_current_user_id,
            is_admin=_is_admin,
            list_users=lambda: list_users(_ensure_auth_store()),
            set_audit_context=_set_audit_context,
            record_tool_run_event=_record_tool_run_event,
            assistant_ready_status=_assistant_ready_status,
            assistant_api_key=_assistant_api_key,
            assistant_base_url=_assistant_base_url,
            assistant_model=_assistant_model,
            assistant_provider_name=_assistant_provider_name,
            assistant_extract_chat_text=_assistant_extract_chat_text,
            ensure_analytics_db=_ensure_analytics_db,
            log_ai_event=log_ai_event,
        )
    )
)


app.register_blueprint(
    create_design_brainstorm_blueprint(
        DesignBrainstormDeps(
            db_path=DESIGN_BRAINSTORM_DB_PATH,
            product_library_db_path=PRODUCT_LIBRARY_DB_PATH,
            base_template_context=_base_template_context,
            script_directory=_script_directory,
            tool_map=TOOL_MAP,
            catalog_entry_by_key=_catalog_entry_by_key,
            official_catalog_key=_official_catalog_key,
            tool_route=_tool_route,
            tool_usage_guide=_tool_usage_guide,
            current_user=lambda: getattr(g, "auth_user", None),
            current_actor=_current_actor,
            current_user_id=_current_user_id,
            is_admin=_is_admin,
            set_audit_context=_set_audit_context,
            record_tool_run_event=_record_tool_run_event,
            assistant_ready_status=_assistant_ready_status,
            assistant_api_key=_assistant_api_key,
            assistant_base_url=_assistant_base_url,
            assistant_model=_assistant_model,
            assistant_provider_name=_assistant_provider_name,
            assistant_extract_chat_text=_assistant_extract_chat_text,
            ensure_analytics_db=_ensure_analytics_db,
            log_ai_event=log_ai_event,
        )
    )
)


from portal_tools.ai_images.config import Config as ImageConfig
from portal_tools.ai_images.store import Store as ImageStore
from portal_tools.ai_images.routes import create_blueprint as create_image_blueprint

AI_IMAGE_STORE = ImageStore(RUNTIME_DIR / "ai_images", ImageConfig.from_env())
app.register_blueprint(create_image_blueprint(
    AI_IMAGE_STORE, lambda: getattr(g, "auth_user", None),
    lambda: _base_template_context(),
    lambda: _authenticated_session_csrf_token("ai_images_v1"),
    lambda: list_users(AUTH_DB_PATH),
))

SHARED_FILES_STORE = SharedFilesStore(RUNTIME_DIR / "shared_files")
app.register_blueprint(create_shared_files_blueprint(
    store=SHARED_FILES_STORE,
    current_user=lambda: getattr(g, "auth_user", None),
    users=lambda: list_users(AUTH_DB_PATH),
    departments=DEPARTMENTS,
    context=lambda: _base_template_context(),
    csrf_token=lambda: _authenticated_session_csrf_token("shared_files_v1"),
    max_upload_bytes=MAX_CONTENT_LENGTH_MB * 1024 * 1024,
))


CORPORATE_ANALYTICS_DB_PATH = AUTH_STATE_DIR / "corporate_analytics.db"
register_corporate_analytics(
    app, db_path=CORPORATE_ANALYTICS_DB_PATH, secret=SECRET_KEY,
    admin_path=ADMIN_CONSOLE_PATH, is_admin=_is_admin,
)


# 应用启动：存储初始化与后台服务启动只在显式 bootstrap 边界执行。
# Independent product workflow: existing session identity, isolated business storage.
from portal_tools.product_workflow.store import Store as ProductWorkflowStore
from portal_tools.product_workflow.routes import create_blueprint as create_product_workflow_blueprint
from portal_tools.product_workflow.notifications import Notifications as ProductWorkflowNotifications
from portal_tools.dingtalk.todo import DingTalkTodoConfig as ProductWorkflowTodoConfig

_PRODUCT_WORKFLOW_STORE = ProductWorkflowStore(RUNTIME_DIR / "product_workflow")
_PRODUCT_WORKFLOW_NOTIFICATIONS = ProductWorkflowNotifications(
    _PRODUCT_WORKFLOW_STORE,
    lambda: list_users(AUTH_DB_PATH),
    lambda: ProductWorkflowTodoConfig(
        app_key=DINGTALK_TODO_APP_KEY, app_secret=DINGTALK_TODO_APP_SECRET,
        creator_union_id=DINGTALK_TODO_CREATOR_UNION_ID, enabled=True,
    ),
    PUBLIC_BASE_URL,
)
app.register_blueprint(create_product_workflow_blueprint(
    _PRODUCT_WORKFLOW_STORE, lambda: list_users(AUTH_DB_PATH),
    lambda: getattr(g, "auth_user", None),
))

from portal_tools.website_content.store import Store as WebsiteContentStore
from portal_tools.website_content.routes import create_blueprint as create_website_content_blueprint

_WEBSITE_CONTENT_STORE = WebsiteContentStore(
    RUNTIME_DIR / "website_content",
    Path(__file__).parent / "portal_tools" / "website_content" / "seed.json",
)
app.register_blueprint(create_website_content_blueprint(
    _WEBSITE_CONTENT_STORE, lambda: getattr(g, "auth_user", None),
))

from portal_tools.purchase_contracts.store import Store as PurchaseContractStore
from portal_tools.purchase_contracts.routes import create_blueprint as create_purchase_contract_blueprint

_PURCHASE_CONTRACT_STORE = PurchaseContractStore(RUNTIME_DIR / "purchase_contracts")
app.register_blueprint(create_purchase_contract_blueprint(
    _PURCHASE_CONTRACT_STORE, lambda: list_users(AUTH_DB_PATH),
    lambda: getattr(g, "auth_user", None),
    BASE_DIR / "portal_tools" / "purchase_contracts" / "contract_template.xlsx",
    _base_template_context,
))

_APPLICATION_BOOTSTRAP = ApplicationBootstrap(
    storage_lock_path=RUNTIME_DIR / ".application-bootstrap.lock",
    storage_steps=(
        BootstrapStep("purchase_contract_store", _PURCHASE_CONTRACT_STORE.initialize),
        BootstrapStep("ai_images_store", AI_IMAGE_STORE.initialize),
        BootstrapStep("website_content_store", _WEBSITE_CONTENT_STORE.initialize),
        BootstrapStep("product_workflow_store", _PRODUCT_WORKFLOW_STORE.initialize),
        BootstrapStep("shared_files_store", lambda: initialize_shared_files(SHARED_FILES_STORE, DEPARTMENTS)),
        BootstrapStep("auth_store", _ensure_auth_store),
        BootstrapStep("analytics_store", _ensure_analytics_db),
        BootstrapStep("site_analytics_store", _ensure_site_analytics_db),
        BootstrapStep("corporate_analytics_store", lambda: initialize_corporate_analytics(CORPORATE_ANALYTICS_DB_PATH)),
        BootstrapStep("preferences_store", _ensure_preferences_db),
        BootstrapStep(
            "changxiang_ai_conversation_store",
            _ensure_changxiang_ai_conversation_db,
        ),
        BootstrapStep("mailbox_store", _ensure_mailbox_db),
        BootstrapStep("ai_sales_development_store", _ensure_ai_sales_development_db),
        BootstrapStep("product_matcher_store", _ensure_product_matcher_store),
        BootstrapStep("packaging_approval_store", _ensure_packaging_approval_db),
    ),
    worker_steps=(
        BootstrapStep("product_workflow_notifications", _PRODUCT_WORKFLOW_NOTIFICATIONS.start),
        BootstrapStep("quality_jobs", lambda: start_quality_job_worker_services(_QUALITY_JOB_WORKER_RUNTIME)),
        BootstrapStep("product_matcher", _PRODUCT_MATCHER_WORKER.start),
    ),
)


def initialize_application_runtime() -> bool:
    """Initialize runtime stores once in the current process."""

    return _APPLICATION_BOOTSTRAP.initialize_storage()


def start_application_worker_services() -> bool:
    """Initialize stores and start configured worker services once per process."""

    return _APPLICATION_BOOTSTRAP.start_worker_services()


# 程序入口：按当前配置启动本地 Flask 服务。
def main() -> None:
    print("工具站启动中...")
    start_application_worker_services()
    for url in _access_urls():
        print(f"可访问地址: {url}")
    print(f"管理员后台路径: {ADMIN_CONSOLE_PATH}")
    if not PUBLIC_BASE_URL and not PUBLIC_ACCESS_URLS:
        print("如果 .local 在某些设备上打不开，请直接用局域网 IP 地址。")
    app.run(host=HOST, port=PORT, debug=DEBUG, threaded=True)


if __name__ == "__main__":
    main()
