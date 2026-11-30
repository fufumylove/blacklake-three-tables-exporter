from __future__ import annotations

import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable

from flask import Blueprint, flash, jsonify, redirect, render_template, request, url_for

from portal_tools.design_brainstorm.store import (
    ensure_store as ensure_design_brainstorm_store,
    get_generation,
    list_categories,
    list_generations,
    list_prompts,
    set_generation_favorite,
    set_prompt_active,
    store_stats,
    update_category,
    update_prompt,
    upsert_category,
    upsert_prompt,
)
from processors.design_brainstorm import (
    build_deepseek_messages,
    build_product_references,
    generate_product_definition,
    product_reference_seed_items,
    prompts_by_category,
    seed_default_library,
)


@dataclass(frozen=True)
class DesignBrainstormDeps:
    db_path: Path
    product_library_db_path: Path
    base_template_context: Callable[[dict[str, object] | None], dict[str, object]]
    script_directory: Callable[[], dict[str, object]]
    tool_map: dict[str, dict[str, object]]
    catalog_entry_by_key: Callable[[dict[str, object], str], dict[str, object] | None]
    official_catalog_key: Callable[[object], str]
    tool_route: Callable[[dict[str, object]], str]
    tool_usage_guide: Callable[[dict[str, object]], dict[str, object]]
    current_user: Callable[[], dict[str, object] | None]
    current_actor: Callable[[], dict[str, object] | None]
    current_user_id: Callable[[], int | None]
    is_admin: Callable[[dict[str, object] | None], bool]
    set_audit_context: Callable[..., None]
    record_tool_run_event: Callable[..., None]
    assistant_ready_status: Callable[[], tuple[bool, str]]
    assistant_api_key: Callable[[], str]
    assistant_base_url: Callable[[], str]
    assistant_model: Callable[[], str]
    assistant_provider_name: Callable[[], str]
    assistant_extract_chat_text: Callable[[object], str]
    ensure_analytics_db: Callable[[], Path]
    log_ai_event: Callable[..., None]


def create_design_brainstorm_blueprint(deps: DesignBrainstormDeps) -> Blueprint:
    blueprint = Blueprint("design_brainstorm", __name__)

    def _ensure_library_ready() -> None:
        ensure_design_brainstorm_store(deps.db_path)
        if not list_categories(deps.db_path, include_inactive=True):
            seed_default_library(deps.db_path, user_id=deps.current_user_id())

    def _can_edit() -> bool:
        user = deps.current_user()
        if deps.is_admin(user):
            return True
        return str((user or {}).get("department_id") or "").strip().lower() == "design"

    def _require_editor():
        if _can_edit():
            return None
        flash("只有设计部门用户和管理员可以维护 Brainstorm 词库。")
        return redirect(url_for("design_brainstorm.home"))

    def _current_tool_context() -> dict[str, object]:
        script_directory = deps.script_directory()
        context = deps.base_template_context(script_directory)
        tool = deps.tool_map.get("design_brainstorm") or {}
        catalog_tool = deps.catalog_entry_by_key(script_directory, deps.official_catalog_key("design_brainstorm")) or {}
        context["tool"] = {
            **tool,
            **catalog_tool,
            "route": deps.tool_route(tool) if tool else url_for("design_brainstorm.home"),
            "run_route": url_for("design_brainstorm.generate"),
            "source_kind": "official",
        }
        context["tool_usage"] = deps.tool_usage_guide(tool) if tool else {}
        return context

    def _preview_route(asset_id: int) -> str:
        return url_for("preview_product_library_asset", asset_id=int(asset_id))

    def _references() -> list[dict[str, Any]]:
        try:
            return build_product_references(
                deps.product_library_db_path,
                preview_route_for_asset=_preview_route,
                limit=24,
            )
        except Exception:
            return []

    def _with_created_labels(items: list[dict[str, Any]]) -> list[dict[str, Any]]:
        for item in items:
            try:
                item["created_at_label"] = time.strftime("%Y-%m-%d %H:%M", time.localtime(float(item.get("created_at") or 0)))
            except Exception:
                item["created_at_label"] = ""
        return items

    def _manual_category_entries_from_form() -> list[dict[str, Any]]:
        selected_ids = set(request.form.getlist("manual_category_id"))
        categories = list_categories(deps.db_path)
        category_by_id = {int(category["id"]): category for category in categories}
        entries: list[dict[str, Any]] = []
        for raw_id in selected_ids:
            try:
                category_id = int(raw_id)
            except Exception:
                continue
            category = category_by_id.get(category_id)
            if category is None:
                continue
            text = str(request.form.get(f"manual_category_text_{category_id}") or "").strip()
            entries.append(
                {
                    "category_id": category_id,
                    "category_key": str(category.get("category_key") or ""),
                    "category_name": str(category.get("name") or ""),
                    "text": text,
                    "detail": str(category.get("description") or ""),
                    "source": "manual_input",
                }
            )
        entries.sort(key=lambda item: int(category_by_id.get(int(item["category_id"]), {}).get("sort_order") or 0))
        if not entries:
            raise ValueError("请至少选择一个大类。")
        return entries

    def _polish_with_deepseek(local_draft: str, selected: list[dict[str, Any]], references: list[dict[str, Any]]) -> str:
        from openai import OpenAI

        client = OpenAI(
            api_key=deps.assistant_api_key(),
            base_url=deps.assistant_base_url() or None,
        )
        response = client.chat.completions.create(
            model=deps.assistant_model(),
            messages=build_deepseek_messages(
                local_draft=local_draft,
                selected_prompts=selected,
                reference_products=references,
            ),
            temperature=0.65,
        )
        return deps.assistant_extract_chat_text(response) or ""

    def _view_model() -> dict[str, Any]:
        _ensure_library_ready()
        categories = list_categories(deps.db_path, include_inactive=True)
        prompts = list_prompts(deps.db_path, include_inactive=True)
        grouped = prompts_by_category(prompts)
        manual_grouped = {
            category_id: [
                prompt
                for prompt in category_prompts
                if str(prompt.get("source") or "") not in {"system_seed", "product_library_image"}
            ]
            for category_id, category_prompts in grouped.items()
        }
        for category in categories:
            category_prompts = grouped.get(int(category["id"]), [])
            manual_prompts = manual_grouped.get(int(category["id"]), [])
            category["prompt_count"] = len(category_prompts)
            category["active_prompt_count"] = sum(1 for prompt in category_prompts if prompt.get("is_active"))
            category["manual_prompt_count"] = len(manual_prompts)

        generation_id = request.args.get("result_id", type=int)
        current_generation = get_generation(deps.db_path, generation_id) if generation_id else None
        history = _with_created_labels(list_generations(deps.db_path, limit=20))
        if current_generation is None and history:
            current_generation = history[0]
        if current_generation is not None:
            _with_created_labels([current_generation])
        ai_ready, ai_reason = deps.assistant_ready_status()
        active_categories = [category for category in categories if category.get("is_active")]
        input_categories = [category for category in active_categories if category.get("is_core")]
        if not input_categories:
            input_categories = active_categories
        stats = store_stats(deps.db_path)
        stats["prompt_total"] = sum(
            1
            for prompt in prompts
            if prompt.get("is_active") and str(prompt.get("source") or "") not in {"system_seed", "product_library_image"}
        )
        return {
            "categories": categories,
            "prompts_by_category": grouped,
            "manual_prompts_by_category": manual_grouped,
            "input_categories": input_categories,
            "current_generation": current_generation,
            "history": history,
            "favorites": _with_created_labels(list_generations(deps.db_path, limit=10, favorites_only=True)),
            "references": _references(),
            "stats": stats,
            "can_edit": _can_edit(),
            "ai_ready": ai_ready,
            "ai_reason": ai_reason,
            "ai_provider_name": deps.assistant_provider_name(),
            "ai_model": deps.assistant_model(),
            "generate_route": url_for("design_brainstorm.generate"),
            "image_generate_route": url_for("design_brainstorm.generate_image_placeholder"),
            "category_create_route": url_for("design_brainstorm.create_category"),
            "prompt_create_route": url_for("design_brainstorm.create_prompt"),
            "reference_seed_route": url_for("design_brainstorm.seed_from_product_library"),
        }

    @blueprint.get("/design-brainstorm")
    def home():
        context = _current_tool_context()
        context["brainstorm"] = _view_model()
        return render_template("design_brainstorm.html", **context)

    @blueprint.post("/design-brainstorm/generate")
    def generate():
        _ensure_library_ready()
        started_at = time.time()
        deps.set_audit_context(tool_key="design_brainstorm", tool_name="产品定义 Brainstorm", source_kind="official_tool")
        use_ai = request.form.get("use_ai") == "1"
        ai_ready, ai_reason = deps.assistant_ready_status()
        polisher = _polish_with_deepseek if use_ai and ai_ready else None
        try:
            generation = generate_product_definition(
                deps.db_path,
                manual_entries=_manual_category_entries_from_form(),
                references=[],
                use_ai=use_ai,
                ai_provider=deps.assistant_provider_name(),
                ai_model=deps.assistant_model(),
                ai_polisher=polisher,
                created_by_user_id=deps.current_user_id(),
            )
            deps.record_tool_run_event(
                tool_key="design_brainstorm",
                tool_name="产品定义 Brainstorm",
                source_kind="official_tool",
                status="success",
                duration_ms=int((time.time() - started_at) * 1000),
                upload_count=0,
                output_names=[],
                metadata={
                    "generation_id": generation.get("id"),
                    "used_ai": generation.get("used_ai"),
                    "ai_status": generation.get("ai_status"),
                },
            )
            if use_ai:
                try:
                    deps.log_ai_event(
                        deps.ensure_analytics_db(),
                        actor=deps.current_actor(),
                        channel="design_brainstorm",
                        model=deps.assistant_model(),
                        provider_ready=ai_ready,
                        prompt_text=str(generation.get("local_draft_text") or ""),
                        answer_text=str(generation.get("definition_text") or ""),
                        response_id="",
                        metadata={
                            "generation_id": generation.get("id"),
                            "ai_status": generation.get("ai_status"),
                            "ai_reason": "" if ai_ready else ai_reason,
                        },
                    )
                except Exception:
                    pass
            if generation.get("used_ai"):
                flash("已由 AI 生成产品定义。")
            elif use_ai:
                flash(str(generation.get("ai_error") or ai_reason or "AI 暂不可用，已先保存手动输入整理稿。"))
            else:
                flash("已保存手动输入整理稿。")
            return redirect(url_for("design_brainstorm.home", result_id=int(generation["id"])))
        except Exception as exc:
            deps.record_tool_run_event(
                tool_key="design_brainstorm",
                tool_name="产品定义 Brainstorm",
                source_kind="official_tool",
                status="failed",
                duration_ms=int((time.time() - started_at) * 1000),
                upload_count=0,
                output_names=[],
                error_message=str(exc),
            )
            flash(f"生成失败：{exc}")
            return redirect(url_for("design_brainstorm.home"))

    @blueprint.post("/design-brainstorm/generations/<int:generation_id>/favorite")
    def favorite_generation(generation_id: int):
        is_favorite = request.form.get("is_favorite") == "1"
        try:
            set_generation_favorite(deps.db_path, generation_id, is_favorite=is_favorite)
            flash("已收藏这个定义。" if is_favorite else "已取消收藏。")
        except Exception as exc:
            flash(f"收藏状态更新失败：{exc}")
        return redirect(url_for("design_brainstorm.home", result_id=int(generation_id)))

    @blueprint.post("/design-brainstorm/images/generate")
    def generate_image_placeholder():
        prompt = str(request.form.get("image_prompt") or "").strip()
        if not prompt:
            return jsonify({"ok": False, "status": "missing_prompt", "message": "请先输入图片提示词。"})
        return jsonify(
            {
                "ok": False,
                "status": "not_configured",
                "message": "图片生成接口还没有接入，前端和占位接口已准备好。",
                "prompt": prompt,
            }
        )

    @blueprint.post("/design-brainstorm/categories")
    def create_category():
        redirect_response = _require_editor()
        if redirect_response is not None:
            return redirect_response
        name = str(request.form.get("name") or "").strip()
        category_key = str(request.form.get("category_key") or "").strip()
        if not category_key:
            category_key = f"custom_{int(time.time())}"
        try:
            upsert_category(
                deps.db_path,
                category_key=category_key,
                name=name,
                description=request.form.get("description", ""),
                sort_order=request.form.get("sort_order", type=int) or 999,
                pick_count=1,
                required=request.form.get("required") == "1",
                is_core=request.form.get("is_core") == "1",
                is_active=True,
                user_id=deps.current_user_id(),
            )
            flash("大类已保存。")
        except Exception as exc:
            flash(f"大类保存失败：{exc}")
        anchor = "brainstorm-inputs" if request.form.get("redirect_target") == "inputs" else "brainstorm-dictionary"
        return redirect(url_for("design_brainstorm.home") + f"#{anchor}")

    @blueprint.post("/design-brainstorm/categories/<int:category_id>")
    def edit_category(category_id: int):
        redirect_response = _require_editor()
        if redirect_response is not None:
            return redirect_response
        try:
            update_category(
                deps.db_path,
                category_id,
                name=request.form.get("name", ""),
                description=request.form.get("description", ""),
                sort_order=request.form.get("sort_order", type=int) or 0,
                pick_count=1,
                required=request.form.get("required") == "1",
                is_core=request.form.get("is_core") == "1",
                is_active=request.form.get("is_active") == "1",
                user_id=deps.current_user_id(),
            )
            flash("大类已更新。")
        except Exception as exc:
            flash(f"大类更新失败：{exc}")
        return redirect(url_for("design_brainstorm.home") + f"#category-{int(category_id)}")

    @blueprint.post("/design-brainstorm/prompts")
    def create_prompt():
        redirect_response = _require_editor()
        if redirect_response is not None:
            return redirect_response
        category_id = request.form.get("category_id", type=int) or 0
        try:
            upsert_prompt(
                deps.db_path,
                category_id=category_id,
                text=request.form.get("text", ""),
                detail=request.form.get("detail", ""),
                source="manual",
                weight=request.form.get("weight", type=float) or 1,
                is_active=True,
                user_id=deps.current_user_id(),
            )
            flash("提示词已保存。")
        except Exception as exc:
            flash(f"提示词保存失败：{exc}")
        return redirect(url_for("design_brainstorm.home") + f"#category-{int(category_id)}")

    @blueprint.post("/design-brainstorm/prompts/<int:prompt_id>")
    def edit_prompt(prompt_id: int):
        redirect_response = _require_editor()
        if redirect_response is not None:
            return redirect_response
        category_id = request.form.get("category_id", type=int) or 0
        try:
            update_prompt(
                deps.db_path,
                prompt_id,
                text=request.form.get("text", ""),
                detail=request.form.get("detail", ""),
                weight=request.form.get("weight", type=float) or 1,
                is_active=request.form.get("is_active") == "1",
                user_id=deps.current_user_id(),
            )
            flash("提示词已更新。")
        except Exception as exc:
            flash(f"提示词更新失败：{exc}")
        anchor = f"#category-{int(category_id)}" if category_id else "#brainstorm-dictionary"
        return redirect(url_for("design_brainstorm.home") + anchor)

    @blueprint.post("/design-brainstorm/prompts/<int:prompt_id>/active")
    def toggle_prompt(prompt_id: int):
        redirect_response = _require_editor()
        if redirect_response is not None:
            return redirect_response
        category_id = request.form.get("category_id", type=int) or 0
        is_active = request.form.get("is_active") == "1"
        try:
            set_prompt_active(deps.db_path, prompt_id, is_active=is_active, user_id=deps.current_user_id())
            flash("提示词已启用。" if is_active else "提示词已停用。")
        except Exception as exc:
            flash(f"提示词状态更新失败：{exc}")
        anchor = f"#category-{int(category_id)}" if category_id else "#brainstorm-dictionary"
        return redirect(url_for("design_brainstorm.home") + anchor)

    @blueprint.post("/design-brainstorm/seed/product-library")
    def seed_from_product_library():
        redirect_response = _require_editor()
        if redirect_response is not None:
            return redirect_response
        _ensure_library_ready()
        references = _references()
        categories_by_key = {str(category.get("category_key") or ""): category for category in list_categories(deps.db_path, include_inactive=True)}
        created_count = 0
        updated_count = 0
        try:
            for item in product_reference_seed_items(references):
                category = categories_by_key.get(str(item.get("category_key") or ""))
                if not category:
                    continue
                _prompt, created = upsert_prompt(
                    deps.db_path,
                    category_id=int(category["id"]),
                    text=str(item.get("text") or ""),
                    detail=str(item.get("detail") or ""),
                    source=str(item.get("source") or "product_library_image"),
                    weight=1.15,
                    is_active=True,
                    user_id=deps.current_user_id(),
                )
                if created:
                    created_count += 1
                else:
                    updated_count += 1
            flash(f"已从产品库刷新参考词：新增 {created_count} 条，更新 {updated_count} 条。")
        except Exception as exc:
            flash(f"产品库参考词刷新失败：{exc}")
        return redirect(url_for("design_brainstorm.home") + "#brainstorm-dictionary")

    return blueprint
