from __future__ import annotations

import random
import re
from collections import defaultdict
from pathlib import Path
from typing import Any, Callable

from portal_tools.design_brainstorm.store import (
    create_generation,
    list_categories,
    list_prompts,
    upsert_category,
    upsert_prompt,
)
from product_library_store import list_assets as list_product_library_assets
from product_library_store import list_products as list_product_library_products


DEFAULT_CATEGORY_SEEDS: list[dict[str, Any]] = [
    {
        "category_key": "product_shape",
        "name": "产品形态",
        "description": "杯子或瓶子的基础结构和轮廓。",
        "sort_order": 10,
        "required": True,
        "is_core": True,
        "prompts": [],
    },
    {
        "category_key": "capacity",
        "name": "容量段",
        "description": "产品定位需要保留的容量范围。",
        "sort_order": 20,
        "required": True,
        "is_core": True,
        "prompts": [],
    },
    {
        "category_key": "audience",
        "name": "适用人群",
        "description": "产品首先面向的目标用户。",
        "sort_order": 30,
        "required": True,
        "is_core": True,
        "prompts": [],
    },
    {
        "category_key": "scenario",
        "name": "使用场景",
        "description": "用户真正使用产品的环境。",
        "sort_order": 40,
        "prompts": [],
    },
    {
        "category_key": "interaction",
        "name": "交互方式",
        "description": "喝水、携带、开合或取用方式。",
        "sort_order": 50,
        "required": True,
        "is_core": True,
        "prompts": [],
    },
    {
        "category_key": "material",
        "name": "材料结构",
        "description": "主要材质和结构组合。",
        "sort_order": 60,
        "required": True,
        "is_core": True,
        "prompts": [],
    },
    {
        "category_key": "visual_theme",
        "name": "视觉主题",
        "description": "图案、IP、装饰和风格方向。",
        "sort_order": 70,
        "prompts": [],
    },
    {
        "category_key": "finish_color",
        "name": "表面工艺/配色",
        "description": "表面处理、颜色和触感。",
        "sort_order": 80,
        "prompts": [],
    },
    {
        "category_key": "selling_point",
        "name": "核心卖点",
        "description": "一句话定义中需要突出的价值。",
        "sort_order": 90,
        "prompts": [],
    },
    {
        "category_key": "image_visual",
        "name": "图片视觉标签",
        "description": "从图片中沉淀的结构和视觉描述。",
        "sort_order": 100,
        "prompts": [],
    },
]


def seed_default_library(db_path: Path, *, user_id: int | None = None) -> dict[str, int]:
    category_count = 0
    prompt_count = 0
    for seed in DEFAULT_CATEGORY_SEEDS:
        category = upsert_category(
            db_path,
            category_key=str(seed["category_key"]),
            name=str(seed["name"]),
            description=str(seed.get("description") or ""),
            sort_order=int(seed.get("sort_order") or 0),
            pick_count=1,
            required=bool(seed.get("required")),
            is_core=bool(seed.get("is_core")),
            is_active=True,
            user_id=user_id,
        )
        category_count += 1
        for prompt_text in seed.get("prompts", []):
            _prompt, created = upsert_prompt(
                db_path,
                category_id=int(category["id"]),
                text=str(prompt_text),
                detail="系统预置杯类 brainstorm 词条。",
                source="system_seed",
                weight=1,
                is_active=True,
                user_id=user_id,
            )
            prompt_count += 1 if created else 0
    return {"categories": category_count, "created_prompts": prompt_count}


def prompts_by_category(prompts: list[dict[str, Any]]) -> dict[int, list[dict[str, Any]]]:
    grouped: dict[int, list[dict[str, Any]]] = defaultdict(list)
    for prompt in prompts:
        grouped[int(prompt["category_id"])].append(prompt)
    return dict(grouped)


def _weighted_choice(items: list[dict[str, Any]]) -> dict[str, Any] | None:
    if not items:
        return None
    weights = []
    for item in items:
        try:
            weights.append(max(float(item.get("weight") or 1), 0.1))
        except Exception:
            weights.append(1.0)
    return random.SystemRandom().choices(items, weights=weights, k=1)[0]


def compose_local_definition(selected_prompts: list[dict[str, Any]]) -> str:
    lines: list[str] = []
    for item in selected_prompts:
        category_name = str(item.get("category_name") or item.get("category_key") or "自定义大类").strip()
        text = str(item.get("text") or "").strip()
        if not category_name:
            continue
        if text:
            lines.append(f"{category_name}：{text}")
        else:
            lines.append(f"{category_name}：由 AI 自由补充")
    if not lines:
        return "请根据产品设计目标生成一段中文产品定义。"
    return "请基于这些手动输入生成产品定义：" + "；".join(lines) + "。"


def build_generation_title(selected_prompts: list[dict[str, Any]]) -> str:
    parts: list[str] = []
    for item in selected_prompts:
        text = str(item.get("text") or "").strip()
        category_name = str(item.get("category_name") or "").strip()
        parts.append(text or category_name)
        if len(parts) >= 3:
            break
    title = " / ".join(part for part in parts if part)
    if title:
        return title[:80]
    return "产品定义草稿"


def _compact_prompt(prompt: dict[str, Any], *, locked: bool = False) -> dict[str, Any]:
    return {
        "id": int(prompt.get("id") or 0),
        "category_id": int(prompt.get("category_id") or 0),
        "category_key": str(prompt.get("category_key") or ""),
        "category_name": str(prompt.get("category_name") or ""),
        "text": str(prompt.get("text") or ""),
        "detail": str(prompt.get("detail") or ""),
        "source": str(prompt.get("source") or ""),
        "locked": bool(locked),
    }


def compact_manual_entry(entry: dict[str, Any]) -> dict[str, Any]:
    return {
        "id": int(entry.get("id") or 0),
        "category_id": int(entry.get("category_id") or 0),
        "category_key": str(entry.get("category_key") or ""),
        "category_name": str(entry.get("category_name") or ""),
        "text": str(entry.get("text") or "").strip(),
        "detail": str(entry.get("detail") or ""),
        "source": str(entry.get("source") or "manual_input"),
        "locked": True,
    }


def select_prompts(
    categories: list[dict[str, Any]],
    prompts: list[dict[str, Any]],
    *,
    manual_prompt_ids: list[int] | None = None,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    grouped = prompts_by_category(prompts)
    prompt_by_id = {int(prompt["id"]): prompt for prompt in prompts}
    manual_by_category: dict[int, dict[str, Any]] = {}
    for prompt_id in manual_prompt_ids or []:
        prompt = prompt_by_id.get(int(prompt_id))
        if prompt is None:
            continue
        category_id = int(prompt.get("category_id") or 0)
        manual_by_category.setdefault(category_id, prompt)

    selected: list[dict[str, Any]] = []
    missing: list[dict[str, Any]] = []
    for category in categories:
        category_id = int(category["id"])
        options = grouped.get(category_id, [])
        if not options:
            if category.get("required") or category.get("is_core"):
                missing.append(category)
            continue
        locked_prompt = manual_by_category.get(category_id)
        prompt = locked_prompt if locked_prompt is not None else _weighted_choice(options)
        if prompt is not None:
            selected.append(_compact_prompt(prompt, locked=locked_prompt is not None))
    return selected, missing


def _matches_any(text: str, keywords: tuple[str, ...]) -> bool:
    lowered = text.lower()
    return any(keyword.lower() in lowered for keyword in keywords)


def _append_unique(target: list[str], value: str) -> None:
    text = str(value or "").strip()
    if text and text not in target:
        target.append(text)


def _extract_capacity_tags(text: str) -> list[str]:
    tags: list[str] = []
    for number, unit in re.findall(r"(\d+(?:\.\d+)?)\s*(ml|毫升|l|升)\b", text, flags=re.IGNORECASE):
        try:
            value = float(number)
        except Exception:
            continue
        normalized_ml = value * 1000 if unit.lower() in {"l", "升"} and value <= 10 else value
        if normalized_ml <= 300:
            _append_unique(tags, "200ml 迷你")
        elif normalized_ml <= 500:
            _append_unique(tags, "350-500ml 通勤咖啡")
        elif normalized_ml <= 750:
            _append_unique(tags, "600-750ml 日常补水")
        elif normalized_ml <= 1100:
            _append_unique(tags, "840ml-1L 大容量")
        else:
            _append_unique(tags, "1.18-2L 户外补水")
    return tags


def infer_product_reference_tags(product: dict[str, Any], asset: dict[str, Any] | None = None) -> dict[str, list[str]]:
    text = " ".join(
        str(value or "")
        for value in [
            product.get("keycode"),
            product.get("name_zh"),
            product.get("name_en"),
            product.get("material"),
            product.get("price"),
            (asset or {}).get("original_name"),
        ]
    )
    tags: dict[str, list[str]] = {
        "capacity": _extract_capacity_tags(text),
        "product_shape": [],
        "audience": [],
        "material": [],
        "interaction": [],
        "visual_theme": [],
        "finish_color": [],
        "image_visual": [],
        "selling_point": [],
    }

    if _matches_any(text, ("handle", "hndl", "手柄", "手拎", "手提")):
        _append_unique(tags["product_shape"], "手柄杯")
        _append_unique(tags["interaction"], "手柄握持")
        _append_unique(tags["image_visual"], "侧边大手柄")
    if _matches_any(text, ("straw", "吸管")):
        _append_unique(tags["product_shape"], "吸管杯")
        _append_unique(tags["interaction"], "吸管饮用")
        _append_unique(tags["image_visual"], "竖直吸管")
    if _matches_any(text, ("coffee", "咖啡")):
        _append_unique(tags["product_shape"], "咖啡杯")
        _append_unique(tags["interaction"], "咖啡口直饮")
    if _matches_any(text, ("flip", "翻盖")):
        _append_unique(tags["interaction"], "翻盖直饮")
    if _matches_any(text, ("sport", "cycling", "bike", "运动", "骑行")):
        _append_unique(tags["product_shape"], "Tritan 运动瓶")
        _append_unique(tags["audience"], "运动骑行")
    if _matches_any(text, ("spray", "喷雾")):
        _append_unique(tags["product_shape"], "喷雾杯")
        _append_unique(tags["interaction"], "喷雾/泵压")
    if _matches_any(text, ("soup", "food jar", "bowl", "汤", "碗", "食物罐")):
        _append_unique(tags["product_shape"], "保温汤碗")
    if _matches_any(text, ("jumbo", "jug", "2l", "1180ml", "1.18l", "1l", "大容量")):
        _append_unique(tags["product_shape"], "大容量手拎瓶")
        _append_unique(tags["selling_point"], "大容量补水")
    if _matches_any(text, ("bullet", "cola", "flask", "子弹")):
        _append_unique(tags["product_shape"], "子弹杯")

    if _matches_any(text, ("ss", "stainless", "steel", "不锈钢", "保温")):
        _append_unique(tags["material"], "双层不锈钢真空")
    if _matches_any(text, ("tritan",)):
        _append_unique(tags["material"], "Tritan 透明杯身")
        _append_unique(tags["finish_color"], "透明/半透明")
    if _matches_any(text, ("pp", "ps", "plastic", "塑料")):
        _append_unique(tags["material"], "PP/PS 塑料")
    if _matches_any(text, ("glass", "玻璃", "高硼")):
        _append_unique(tags["material"], "高硼玻璃+硅胶")
    if _matches_any(text, ("acrylic", "亚克力")):
        _append_unique(tags["material"], "亚克力")
    if _matches_any(text, ("silicone", "硅胶")):
        _append_unique(tags["material"], "硅胶保护套")

    theme_map = [
        (("fruit", "cherry", "strawberry", "水果", "樱桃", "草莓"), "水果"),
        (("check", "checker", "棋盘", "格子"), "棋盘格"),
        (("bow", "蝴蝶结"), "蝴蝶结"),
        (("dino", "animal", "恐龙", "动物"), "恐龙/动物"),
        (("daisy", "flower", "雏菊", "花"), "雏菊/花朵"),
        (("camo", "迷彩"), "迷彩"),
        (("marble", "gradient", "大理石", "渐变"), "大理石/渐变"),
        (("christmas", "xmas", "ip", "圣诞"), "圣诞/IP"),
        (("leopard", "豹纹"), "豹纹"),
    ]
    for keywords, label in theme_map:
        if _matches_any(text, keywords):
            _append_unique(tags["visual_theme"], label)

    finish_map = [
        (("matte", "亚光", "磨砂"), "亚光磨砂"),
        (("clear", "transparent", "透明"), "透明/半透明"),
        (("metal", "rose gold", "金属", "玫瑰金"), "金属感"),
        (("rainbow", "彩虹"), "彩虹漆"),
        (("pastel", "粉", "浅紫", "浅蓝"), "柔和粉彩"),
    ]
    for keywords, label in finish_map:
        if _matches_any(text, keywords):
            _append_unique(tags["finish_color"], label)

    if _matches_any(text, ("leak", "防漏", "flip", "lock")):
        _append_unique(tags["selling_point"], "防漏便携")
    if _matches_any(text, ("kids", "child", "儿童", "学生", "dino", "unicorn")):
        _append_unique(tags["audience"], "儿童/学生")
        _append_unique(tags["selling_point"], "儿童趣味")
    if _matches_any(text, ("office", "coffee", "通勤", "办公")):
        _append_unique(tags["selling_point"], "办公质感")
    if _matches_any(text, ("full", "wrap", "print", "满版")):
        _append_unique(tags["image_visual"], "满版印刷")
    if _matches_any(text, ("scale", "measure", "刻度")):
        _append_unique(tags["image_visual"], "透明刻度")

    if not tags["product_shape"] and _matches_any(text, ("cup", "tumbler", "mug", "杯")):
        _append_unique(tags["product_shape"], "杯类产品")
    if not tags["image_visual"]:
        _append_unique(tags["image_visual"], "直筒杯身")
    return tags


def _flatten_tags(tags_by_category: dict[str, list[str]]) -> list[str]:
    result: list[str] = []
    for values in tags_by_category.values():
        for value in values:
            _append_unique(result, value)
    return result


def build_product_references(
    product_db_path: Path,
    *,
    preview_route_for_asset: Callable[[int], str],
    limit: int = 24,
) -> list[dict[str, Any]]:
    products = list_product_library_products(product_db_path, limit=200)
    assets = list_product_library_assets(product_db_path)
    image_by_product: dict[int, dict[str, Any]] = {}
    for asset in assets:
        if asset.get("asset_type") != "image":
            continue
        image_by_product.setdefault(int(asset.get("product_id") or 0), asset)

    cup_keywords = ("杯", "瓶", "壶", "碗", "罐", "cup", "bottle", "tumbler", "mug", "flask", "jar", "jug")
    references: list[dict[str, Any]] = []
    fallback: list[dict[str, Any]] = []
    for product in products:
        image = image_by_product.get(int(product.get("id") or 0))
        text = " ".join(str(product.get(key) or "") for key in ("keycode", "name_zh", "name_en", "material"))
        tags_by_category = infer_product_reference_tags(product, image)
        item = {
            "product_id": int(product.get("id") or 0),
            "asset_id": int(image.get("id") or 0) if image else 0,
            "keycode": str(product.get("keycode") or ""),
            "name_zh": str(product.get("name_zh") or ""),
            "name_en": str(product.get("name_en") or ""),
            "material": str(product.get("material") or ""),
            "preview_route": preview_route_for_asset(int(image["id"])) if image else "",
            "tags": _flatten_tags(tags_by_category),
            "category_tags": tags_by_category,
        }
        fallback.append(item)
        if _matches_any(text, cup_keywords):
            references.append(item)

    if not references:
        references = fallback
    return references[: max(int(limit), 1)]


def product_reference_seed_items(references: list[dict[str, Any]]) -> list[dict[str, str]]:
    result: list[dict[str, str]] = []
    seen: set[tuple[str, str]] = set()
    allowed_categories = {
        "capacity",
        "product_shape",
        "audience",
        "material",
        "interaction",
        "visual_theme",
        "finish_color",
        "image_visual",
        "selling_point",
    }
    for reference in references:
        label = str(reference.get("keycode") or reference.get("name_en") or reference.get("name_zh") or "产品库参考")
        category_tags = reference.get("category_tags") or {}
        if not isinstance(category_tags, dict):
            continue
        for category_key, values in category_tags.items():
            if category_key not in allowed_categories or not isinstance(values, list):
                continue
            for value in values:
                text = str(value or "").strip()
                if not text:
                    continue
                key = (category_key, text)
                if key in seen:
                    continue
                seen.add(key)
                result.append(
                    {
                        "category_key": category_key,
                        "text": text,
                        "detail": f"从产品库参考图和产品名提取：{label}",
                        "source": "product_library_image",
                    }
                )
    return result


def choose_reference_products(
    references: list[dict[str, Any]],
    selected_prompts: list[dict[str, Any]],
    *,
    limit: int = 3,
) -> list[dict[str, Any]]:
    if not references:
        return []
    selected_text = " ".join(str(item.get("text") or "") for item in selected_prompts)
    scored: list[tuple[int, dict[str, Any]]] = []
    for reference in references:
        tag_text = " ".join(str(tag) for tag in reference.get("tags", []))
        score = 0
        for token in re.split(r"[/\s,，、]+", selected_text):
            token = token.strip()
            if token and token in tag_text:
                score += 1
        scored.append((score, reference))
    random.SystemRandom().shuffle(scored)
    scored.sort(key=lambda item: item[0], reverse=True)
    return [item for _score, item in scored[: max(int(limit), 1)]]


def build_deepseek_messages(
    *,
    local_draft: str,
    selected_prompts: list[dict[str, Any]],
    reference_products: list[dict[str, Any]],
) -> list[dict[str, str]]:
    prompt_lines = [
        f"- {item.get('category_name')}: {item.get('text') or '未填写，允许你根据其他输入补全'}"
        for item in selected_prompts
    ]
    return [
        {
            "role": "system",
            "content": (
                "你是产品定义助手。请根据设计师选择的大类和手动输入直接生成中文产品定义，"
                "不要套用固定杯类模板，不要写成夸张营销文案。必须保留所有明确填写的内容；"
                "未填写的大类可以合理补全，但不得编造认证、价格、专利、客户承诺或未给出的功能。"
            ),
        },
        {
            "role": "user",
            "content": (
                "请只输出 1 段中文产品定义，不要加标题。\n\n"
                "设计师手动输入：\n"
                + "\n".join(prompt_lines)
                + f"\n\n整理稿：{local_draft}"
            ),
        },
    ]


def clean_ai_definition(text: str) -> str:
    cleaned = str(text or "").strip()
    cleaned = re.sub(r"^```(?:\w+)?", "", cleaned).strip()
    cleaned = re.sub(r"```$", "", cleaned).strip()
    cleaned = re.sub(r"^(产品定义|定义|润色结果)[:：]\s*", "", cleaned).strip()
    cleaned = cleaned.strip("\"'“”‘’")
    return cleaned


def generate_product_definition(
    db_path: Path,
    *,
    manual_prompt_ids: list[int] | None = None,
    manual_entries: list[dict[str, Any]] | None = None,
    references: list[dict[str, Any]] | None = None,
    use_ai: bool = True,
    ai_provider: str = "DeepSeek",
    ai_model: str = "",
    ai_polisher: Callable[[str, list[dict[str, Any]], list[dict[str, Any]]], str] | None = None,
    created_by_user_id: int | None = None,
) -> dict[str, Any]:
    categories = list_categories(db_path)
    prompts = list_prompts(db_path)
    if manual_entries is not None:
        selected = [compact_manual_entry(entry) for entry in manual_entries]
        missing: list[dict[str, Any]] = []
    else:
        selected, missing = select_prompts(categories, prompts, manual_prompt_ids=manual_prompt_ids)
    local_draft = compose_local_definition(selected)
    reference_products = choose_reference_products(references or [], selected, limit=3)

    ai_polished = ""
    ai_error = ""
    ai_status = "disabled"
    if use_ai:
        if ai_polisher is None:
            ai_status = "unavailable"
            ai_error = "DeepSeek 未配置或不可用，已使用本地生成。"
        else:
            try:
                ai_polished = clean_ai_definition(ai_polisher(local_draft, selected, reference_products))
                if ai_polished:
                    ai_status = "success"
                else:
                    ai_status = "empty"
                    ai_error = "DeepSeek 没有返回可用文本，已使用本地生成。"
            except Exception as exc:
                ai_status = "failed"
                ai_error = f"{exc}"

    final_text = ai_polished or local_draft
    generation = create_generation(
        db_path,
        title=build_generation_title(selected),
        definition_text=final_text,
        local_draft_text=local_draft,
        ai_polished_text=ai_polished,
        selected_prompts=selected,
        reference_products=reference_products,
        style="design_definition",
        used_ai=bool(ai_polished),
        ai_provider=ai_provider if use_ai else "",
        ai_model=ai_model if use_ai else "",
        ai_status=ai_status,
        ai_error=ai_error,
        created_by_user_id=created_by_user_id,
    )
    generation["missing_categories"] = missing
    return generation
