from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

from flask import session, url_for

from .store import (
    MappingSpec,
    customer_mapping_spec,
    load_mapping_rows,
    mapping_stats,
    target_mapping_spec,
)


MAIN_NOTICE_SESSION_KEY = "changxiang_sales_import_notice"
CUSTOMER_PREVIEW_SESSION_KEY = "changxiang_customer_mapping_preview"
TARGET_PREVIEW_SESSION_KEY = "changxiang_target_mapping_preview"


@dataclass(frozen=True)
class ChangxiangSalesImportRuntimeDeps:
    state_dir: Path
    seed_dir: Path

    @property
    def customer_spec(self) -> MappingSpec:
        return customer_mapping_spec(self.state_dir, self.seed_dir)

    @property
    def target_spec(self) -> MappingSpec:
        return target_mapping_spec(self.state_dir, self.seed_dir)


@dataclass(frozen=True)
class ChangxiangSalesImportViewModelDeps:
    runtime: ChangxiangSalesImportRuntimeDeps


def build_changxiang_sales_import_view_model(
    deps: ChangxiangSalesImportViewModelDeps,
) -> dict[str, object]:
    return {
        "customer_stats": mapping_stats(deps.runtime.customer_spec),
        "target_stats": mapping_stats(deps.runtime.target_spec),
        "customer_map_route": url_for("tool_page", tool_id="changxiang_customer_map"),
        "target_map_route": url_for("tool_page", tool_id="changxiang_target_map"),
        "stage_two_route": url_for("run_changxiang_sales_import_stage_two"),
        "notice": session.pop(MAIN_NOTICE_SESSION_KEY, None),
    }


def _mapping_view_model(
    spec: MappingSpec,
    *,
    title: str,
    description: str,
    preview_session_key: str,
    download_endpoint: str,
    update_endpoint: str,
) -> dict[str, object]:
    rows = load_mapping_rows(spec)
    return {
        "kind": spec.kind,
        "title": title,
        "description": description,
        "headers": spec.headers,
        "stats": mapping_stats(spec),
        "sample_rows": rows[:20],
        "preview": session.get(preview_session_key),
        "download_route": url_for(download_endpoint),
        "update_route": url_for(update_endpoint),
        "generate_route": url_for("tool_page", tool_id="changxiang_sales_import"),
    }


def build_changxiang_customer_map_view_model(
    deps: ChangxiangSalesImportViewModelDeps,
) -> dict[str, object]:
    return _mapping_view_model(
        deps.runtime.customer_spec,
        title="客户信息维护",
        description="维护客户名称和客户编码；可直接上传畅想导出的客户列表，第一步生成时会读取当前最新版本。",
        preview_session_key=CUSTOMER_PREVIEW_SESSION_KEY,
        download_endpoint="download_changxiang_customer_map",
        update_endpoint="update_changxiang_customer_map",
    )


def build_changxiang_target_map_view_model(
    deps: ChangxiangSalesImportViewModelDeps,
) -> dict[str, object]:
    return _mapping_view_model(
        deps.runtime.target_spec,
        title="Target 编号维护",
        description="按 KMART_KEYCODE 维护 TARGET_KEYCODE；已匹配产品输出双编号，未匹配产品保留 KMART 单编号。",
        preview_session_key=TARGET_PREVIEW_SESSION_KEY,
        download_endpoint="download_changxiang_target_map",
        update_endpoint="update_changxiang_target_map",
    )
