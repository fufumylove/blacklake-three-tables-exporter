from __future__ import annotations

import io
import json
import re
from pathlib import Path

import pdfplumber
from pypdf import PdfReader, PdfWriter
from reportlab.lib import colors
from reportlab.lib.styles import ParagraphStyle
from reportlab.pdfbase import pdfmetrics
from reportlab.pdfbase.ttfonts import TTFont
from reportlab.pdfgen import canvas
from reportlab.platypus import Paragraph


TRANSLATION_SEGMENT_CHAR_LIMIT = 4200
REVIEW_CHAR_LIMIT = 22000
TRANSLATION_BATCH_CHAR_LIMIT = 12000
TRANSLATION_BATCH_ITEM_LIMIT = 24
PDF_FONT_NAME = "ArialUnicode"
PDF_FONT_CANDIDATES = [
    "/Library/Fonts/Arial Unicode.ttf",
    "/System/Library/Fonts/Supplemental/Arial Unicode.ttf",
]


def _normalize_text(text: str) -> str:
    cleaned = str(text or "").replace("\r\n", "\n").replace("\r", "\n").replace("\u00a0", " ")
    cleaned = re.sub(r"[ \t]+\n", "\n", cleaned)
    cleaned = re.sub(r"\n{3,}", "\n\n", cleaned)
    return cleaned.strip()


def _register_pdf_font() -> str:
    try:
        pdfmetrics.getFont(PDF_FONT_NAME)
        return PDF_FONT_NAME
    except KeyError:
        pass

    for candidate in PDF_FONT_CANDIDATES:
        if Path(candidate).exists():
            pdfmetrics.registerFont(TTFont(PDF_FONT_NAME, candidate))
            return PDF_FONT_NAME

    raise RuntimeError("没有找到可用的中文 PDF 字体，请先安装 Arial Unicode 或补充字体路径。")


def _extract_chat_text(response) -> str:
    choices = getattr(response, "choices", None) or []
    if not choices:
        return ""

    message = getattr(choices[0], "message", None)
    content = getattr(message, "content", "") if message is not None else ""
    if isinstance(content, str):
        return content.strip()

    parts: list[str] = []
    for item in content or []:
        if isinstance(item, dict):
            if item.get("type") == "text" and item.get("text"):
                parts.append(str(item["text"]).strip())
            continue
        text = getattr(item, "text", "") or ""
        if text:
            parts.append(str(text).strip())
    return "\n\n".join(part for part in parts if part).strip()


def _join_words(words: list[dict[str, object]]) -> str:
    text = " ".join(str(word.get("text", "") or "").strip() for word in words if str(word.get("text", "") or "").strip())
    text = re.sub(r"\s+([,.;:?!\)\]])", r"\1", text)
    text = re.sub(r"([\(\[])\s+", r"\1", text)
    return text.strip()


def _group_words_into_lines(words: list[dict[str, object]]) -> list[dict[str, object]]:
    ordered_words = sorted(words, key=lambda item: (round(float(item.get("top", 0.0)), 1), float(item.get("x0", 0.0))))
    lines: list[dict[str, object]] = []

    for word in ordered_words:
        text = str(word.get("text", "") or "").strip()
        if not text:
            continue
        top = float(word.get("top", 0.0))
        bottom = float(word.get("bottom", 0.0))
        size = float(word.get("size", max(bottom - top, 1.0)) or max(bottom - top, 1.0))
        if lines:
            current = lines[-1]
            top_threshold = max(1.8, min(size, float(current["size"])) * 0.42)
            size_threshold = max(0.8, min(size, float(current["size"])) * 0.25)
            if abs(top - float(current["top"])) <= top_threshold and abs(size - float(current["size"])) <= size_threshold:
                current["words"].append(word)
                current["x0"] = min(float(current["x0"]), float(word.get("x0", 0.0)))
                current["x1"] = max(float(current["x1"]), float(word.get("x1", 0.0)))
                current["top"] = min(float(current["top"]), top)
                current["bottom"] = max(float(current["bottom"]), bottom)
                current["size"] = max(float(current["size"]), size)
                continue

        lines.append(
            {
                "words": [word],
                "x0": float(word.get("x0", 0.0)),
                "x1": float(word.get("x1", 0.0)),
                "top": top,
                "bottom": bottom,
                "size": size,
            }
        )

    normalized_lines: list[dict[str, object]] = []
    for line in lines:
        ordered_line_words = sorted(line["words"], key=lambda item: float(item.get("x0", 0.0)))
        text = _join_words(ordered_line_words)
        if not text:
            continue
        normalized_lines.append(
            {
                "text": text,
                "x0": float(line["x0"]),
                "x1": float(line["x1"]),
                "top": float(line["top"]),
                "bottom": float(line["bottom"]),
                "size": float(line["size"]),
            }
        )
    return normalized_lines


def _group_lines_into_blocks(lines: list[dict[str, object]]) -> list[dict[str, object]]:
    blocks: list[dict[str, object]] = []
    current: dict[str, object] | None = None

    for line in lines:
        if current is None:
            current = {
                "lines": [line],
                "x0": float(line["x0"]),
                "x1": float(line["x1"]),
                "top": float(line["top"]),
                "bottom": float(line["bottom"]),
                "size": float(line["size"]),
            }
            continue

        previous_line = current["lines"][-1]
        vertical_gap = float(line["top"]) - float(previous_line["bottom"])
        indent_shift = abs(float(line["x0"]) - float(previous_line["x0"]))
        size_shift = abs(float(line["size"]) - float(previous_line["size"]))
        starts_new_block = (
            vertical_gap > max(4.5, float(previous_line["size"]) * 0.85)
            or indent_shift > max(22.0, float(previous_line["size"]) * 2.5)
            or size_shift > max(1.2, float(previous_line["size"]) * 0.25)
        )

        if starts_new_block:
            blocks.append(current)
            current = {
                "lines": [line],
                "x0": float(line["x0"]),
                "x1": float(line["x1"]),
                "top": float(line["top"]),
                "bottom": float(line["bottom"]),
                "size": float(line["size"]),
            }
            continue

        current["lines"].append(line)
        current["x0"] = min(float(current["x0"]), float(line["x0"]))
        current["x1"] = max(float(current["x1"]), float(line["x1"]))
        current["top"] = min(float(current["top"]), float(line["top"]))
        current["bottom"] = max(float(current["bottom"]), float(line["bottom"]))
        current["size"] = max(float(current["size"]), float(line["size"]))

    if current is not None:
        blocks.append(current)

    normalized_blocks: list[dict[str, object]] = []
    for block in blocks:
        line_texts = [str(line["text"]) for line in block["lines"] if str(line["text"]).strip()]
        text = "\n".join(line_texts).strip()
        if not text:
            continue
        normalized_blocks.append(
            {
                "text": text,
                "x0": float(block["x0"]),
                "x1": float(block["x1"]),
                "top": float(block["top"]),
                "bottom": float(block["bottom"]),
                "size": float(block["size"]),
            }
        )
    return normalized_blocks


def _extract_pdf_text_pages(pdf_path: Path) -> list[dict[str, object]]:
    plumber_pdf = pdfplumber.open(str(pdf_path))
    pages: list[dict[str, object]] = []
    try:
        for index, page in enumerate(plumber_pdf.pages, start=1):
            words = page.extract_words(use_text_flow=True, extra_attrs=["size", "fontname"]) or []
            lines = _group_words_into_lines(words)
            blocks = _group_lines_into_blocks(lines)
            source_text = "\n\n".join(str(block["text"]) for block in blocks).strip()
            warning = ""

            if not source_text:
                warning = f"第 {index} 页未提取到有效文本，可能是扫描件或版式过于特殊。"
            elif len(source_text) < 80:
                warning = f"第 {index} 页提取到的文本较少，建议人工抽查译文。"

            pages.append(
                {
                    "page_no": index,
                    "width": float(page.width),
                    "height": float(page.height),
                    "source_text": source_text,
                    "blocks": blocks,
                    "warning": warning,
                }
            )
    finally:
        plumber_pdf.close()

    return pages


def _split_text_segments(text: str, limit: int = TRANSLATION_SEGMENT_CHAR_LIMIT) -> list[str]:
    cleaned = _normalize_text(text)
    if not cleaned:
        return []
    if len(cleaned) <= limit:
        return [cleaned]

    paragraphs = [part.strip() for part in re.split(r"\n{2,}", cleaned) if part.strip()]
    if not paragraphs:
        paragraphs = [cleaned]

    segments: list[str] = []
    current: list[str] = []
    current_len = 0

    def flush() -> None:
        nonlocal current, current_len
        if current:
            segments.append("\n\n".join(current).strip())
            current = []
            current_len = 0

    for paragraph in paragraphs:
        if len(paragraph) > limit:
            flush()
            lines = [line.strip() for line in paragraph.splitlines() if line.strip()]
            if not lines:
                lines = [paragraph]
            line_bucket: list[str] = []
            line_len = 0
            for line in lines:
                candidate_len = line_len + len(line) + (1 if line_bucket else 0)
                if line_bucket and candidate_len > limit:
                    segments.append("\n".join(line_bucket).strip())
                    line_bucket = [line]
                    line_len = len(line)
                else:
                    line_bucket.append(line)
                    line_len = candidate_len
            if line_bucket:
                segments.append("\n".join(line_bucket).strip())
            continue

        candidate_len = current_len + len(paragraph) + (2 if current else 0)
        if current and candidate_len > limit:
            flush()

        current.append(paragraph)
        current_len += len(paragraph) + (2 if len(current) > 1 else 0)

    flush()
    return segments


def _build_translation_system_prompt(target_language: str, translation_purpose: str, tone: str, glossary_text: str) -> str:
    purpose = translation_purpose.strip() or "质检、验货、产品规格与供应商要求场景"
    tone_text = tone.strip() or "专业、准确、术语统一、便于内部直接使用"
    glossary_block = glossary_text.strip() or "（本次未提供专用术语表）"
    return "\n".join(
        [
            f"你是资深英文文件翻译与审校专家，目标语言是{target_language.strip() or '中文（简体）'}。",
            f"本次文件用途：{purpose}",
            f"译文风格要求：{tone_text}",
            "请严格遵守以下规则：",
            "1. 忠实完整翻译，不得遗漏标题、条款、编号、警告、表头、脚注和备注。",
            "2. 面向质检与规格书场景，术语要稳定、专业、可直接给业务同事使用。",
            "3. 品牌名、料号、标准号、法规编号、文件编号、版本号保持原文。",
            "4. 如果原文已经是通用缩写，如 REACH、ISO 9001:2015，请保留原文；必要时可在首次出现时补中文。",
            "5. 不要增加解释，不要总结，不要改写成口语，不要编造缺失内容。",
            "6. 如果遇到难以确定的词，优先保留原文并在括号中补“待确认”。",
            "7. 保留原有段落层次、项目符号和编号结构。",
            "",
            "本次术语表：",
            glossary_block,
        ]
    )


def _normalize_cache_key(text: str) -> str:
    return re.sub(r"\s+", " ", _normalize_text(text)).strip().lower()


def _should_translate_block(text: str) -> bool:
    cleaned = _normalize_text(text)
    if not cleaned:
        return False
    if not re.search(r"[A-Za-z]", cleaned):
        return False
    if re.fullmatch(r"[0-9A-Z .:/\\_\-\(\)\[\]]+", cleaned):
        return False
    return True


def _translate_segment(
    client,
    model: str,
    system_prompt: str,
    page_no: int,
    segment_text: str,
    segment_index: int,
    segment_total: int,
    extra_requirements: str,
) -> str:
    extra_block = extra_requirements.strip() or "（无额外要求）"
    user_prompt = "\n".join(
        [
            f"请翻译 PDF 第 {page_no} 页的内容片段 {segment_index}/{segment_total}。",
            "输出要求：只输出译文正文，不要添加任何解释、前言或总结。",
            f"额外要求：{extra_block}",
            "",
            "原文：",
            segment_text,
        ]
    )
    response = client.chat.completions.create(
        model=model,
        messages=[
            {"role": "system", "content": system_prompt},
            {"role": "user", "content": user_prompt},
        ],
    )
    translated = _extract_chat_text(response)
    if not translated:
        raise RuntimeError(f"第 {page_no} 页片段 {segment_index}/{segment_total} 没有拿到可显示的译文。")
    return translated


def _translation_batches(items: list[dict[str, object]]) -> list[list[dict[str, object]]]:
    batches: list[list[dict[str, object]]] = []
    current: list[dict[str, object]] = []
    current_chars = 0

    for item in items:
        text = str(item.get("text", "") or "")
        item_chars = len(text)
        would_overflow = (
            current
            and (
                len(current) >= TRANSLATION_BATCH_ITEM_LIMIT
                or current_chars + item_chars > TRANSLATION_BATCH_CHAR_LIMIT
            )
        )
        if would_overflow:
            batches.append(current)
            current = []
            current_chars = 0

        current.append(item)
        current_chars += item_chars

    if current:
        batches.append(current)
    return batches


def _extract_json_payload(text: str):
    cleaned = str(text or "").strip()
    if not cleaned:
        raise ValueError("模型没有返回可解析内容。")

    if cleaned.startswith("```"):
        cleaned = re.sub(r"^```[a-zA-Z0-9_-]*\n?", "", cleaned)
        cleaned = re.sub(r"\n?```$", "", cleaned).strip()

    start_candidates = [index for index in [cleaned.find("["), cleaned.find("{")] if index >= 0]
    if not start_candidates:
        raise ValueError("模型返回内容里没有 JSON 起始符。")
    start = min(start_candidates)
    end_array = cleaned.rfind("]")
    end_object = cleaned.rfind("}")
    end = max(end_array, end_object)
    if end < start:
        raise ValueError("模型返回内容里的 JSON 结束位置异常。")

    payload = cleaned[start : end + 1]
    return json.loads(payload)


def _translate_block_batch(
    client,
    model: str,
    system_prompt: str,
    batch_items: list[dict[str, object]],
    extra_requirements: str,
) -> dict[str, str]:
    request_items = [
        {
            "id": str(item["id"]),
            "page_no": int(item["page_no"]),
            "text": str(item["text"]),
        }
        for item in batch_items
    ]
    user_prompt = "\n".join(
        [
            "请把下面这些英文文本块逐条翻译成目标语言。",
            "你必须只输出 JSON，不要输出 Markdown，不要输出解释。",
            '输出格式必须是 JSON 数组，例如：[{"id":"p1b1","translated_text":"译文"}]',
            "规则：",
            "1. 每个 id 必须原样保留，不能新增也不能遗漏。",
            "2. 每个 translated_text 只填写对应区块的译文。",
            "3. 不要把多个区块合并，也不要补充说明。",
            "4. 译文会直接覆盖回原 PDF，对应文本要尽量紧凑、专业、自然。",
            f"5. 额外要求：{extra_requirements.strip() or '（无额外要求）'}",
            "",
            "待翻译区块：",
            json.dumps(request_items, ensure_ascii=False, indent=2),
        ]
    )
    response = client.chat.completions.create(
        model=model,
        messages=[
            {"role": "system", "content": system_prompt},
            {"role": "user", "content": user_prompt},
        ],
    )
    content = _extract_chat_text(response)
    parsed = _extract_json_payload(content)
    if isinstance(parsed, dict):
        parsed = parsed.get("translations", [])
    if not isinstance(parsed, list):
        raise ValueError("模型返回的批量翻译结果不是数组。")

    translation_map: dict[str, str] = {}
    for item in parsed:
        if not isinstance(item, dict):
            continue
        item_id = str(item.get("id", "") or "").strip()
        translated_text = _normalize_text(str(item.get("translated_text", "") or ""))
        if item_id and translated_text:
            translation_map[item_id] = translated_text

    expected_ids = {str(item["id"]) for item in batch_items}
    if translation_map.keys() >= expected_ids:
        return {item_id: translation_map[item_id] for item_id in expected_ids}

    missing_ids = expected_ids - set(translation_map.keys())
    raise ValueError(f"批量翻译结果缺少区块：{', '.join(sorted(missing_ids))}")


def translation_output_name(document_name: str) -> str:
    return f"{document_name}_中文译文.pdf"


def _paragraph_markup(text: str) -> str:
    normalized = _normalize_text(text)
    if not normalized:
        return "（空）"
    lines = [line.strip().replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;") for line in normalized.splitlines()]
    return "<br/>".join(line for line in lines if line)


def _fit_paragraph(text: str, *, width: float, height: float, font_name: str, base_font_size: float) -> tuple[Paragraph, float, float]:
    candidate = max(5.0, min(base_font_size, 16.0))
    while candidate >= 4.0:
        style = ParagraphStyle(
            f"OverlayParagraph{candidate}",
            fontName=font_name,
            fontSize=candidate,
            leading=max(candidate * 1.32, candidate + 1.8),
            textColor=colors.black,
        )
        paragraph = Paragraph(_paragraph_markup(text), style)
        _, rendered_height = paragraph.wrap(width, max(height, 1.0))
        if rendered_height <= max(height, 1.0):
            return paragraph, rendered_height, candidate
        candidate -= 0.4

    fallback_style = ParagraphStyle(
        "OverlayParagraphFallback",
        fontName=font_name,
        fontSize=4.0,
        leading=5.4,
        textColor=colors.black,
    )
    paragraph = Paragraph(_paragraph_markup(text), fallback_style)
    _, rendered_height = paragraph.wrap(width, max(height, 1.0))
    return paragraph, rendered_height, 4.0


def _build_translation_overlay_pdf_bytes(
    pages: list[dict[str, object]],
    *,
    source_name: str,
) -> bytes:
    font_name = _register_pdf_font()
    buffer = io.BytesIO()
    overlay_canvas = None

    for page in pages:
        page_width = float(page["width"])
        page_height = float(page["height"])
        if overlay_canvas is None:
            overlay_canvas = canvas.Canvas(buffer, pagesize=(page_width, page_height))
        else:
            overlay_canvas.setPageSize((page_width, page_height))

        for block in page.get("blocks", []):
            translated_text = str(block.get("translated_text", "") or "").strip()
            if not translated_text:
                continue

            x0 = max(float(block["x0"]) - 1.2, 0.0)
            x1 = min(float(block["x1"]) + 1.2, page_width)
            top = max(float(block["top"]) - 0.8, 0.0)
            bottom = min(float(block["bottom"]) + 0.8, page_height)
            box_width = max(x1 - x0, 6.0)
            box_height = max(bottom - top, 6.0)
            y_bottom = page_height - bottom

            overlay_canvas.saveState()
            overlay_canvas.setFillColor(colors.white)
            overlay_canvas.rect(x0, y_bottom, box_width, box_height, fill=1, stroke=0)

            paragraph, rendered_height, _font_size = _fit_paragraph(
                translated_text,
                width=max(box_width - 1.0, 4.0),
                height=max(box_height - 1.0, 4.0),
                font_name=font_name,
                base_font_size=max(min(float(block.get("size", 9.5)) * 0.92, 15.0), 6.0),
            )
            draw_x = x0 + 0.5
            draw_y = page_height - top - rendered_height
            paragraph.drawOn(overlay_canvas, draw_x, draw_y)
            overlay_canvas.restoreState()

        overlay_canvas.showPage()

    if overlay_canvas is None:
        raise RuntimeError("没有生成任何可叠加的译文页面。")

    overlay_canvas.save()
    buffer.seek(0)
    return buffer.getvalue()


def build_translation_pdf_bytes(
    pdf_path: Path,
    *,
    api_key: str,
    base_url: str,
    model: str,
    target_language: str,
    translation_purpose: str,
    tone: str,
    glossary_text: str,
    extra_requirements: str,
    progress_callback=None,
) -> bytes:
    from openai import OpenAI

    def notify(progress: int, step_text: str) -> None:
        if progress_callback is None:
            return
        # Progress persistence is also the durable worker's cancellation and
        # lease-loss boundary. Swallowing callback exceptions would let model
        # work continue after cancellation or after another worker reclaimed
        # the job, so every callback failure must stop processing.
        progress_callback(progress, step_text)

    if not pdf_path.exists():
        raise ValueError("待翻译 PDF 不存在。")

    notify(6, "正在读取 PDF 文本位置...")
    pages = _extract_pdf_text_pages(pdf_path)
    if not pages:
        raise ValueError("没有读取到任何 PDF 页面。")
    if not any(str(page.get("source_text", "") or "").strip() for page in pages):
        raise ValueError("整个 PDF 都没有提取到有效文本，当前版本更适合可复制文本的英文 PDF。")

    client = OpenAI(api_key=api_key, base_url=base_url or None)
    system_prompt = _build_translation_system_prompt(
        target_language=target_language,
        translation_purpose=translation_purpose,
        tone=tone,
        glossary_text=glossary_text,
    )
    translated_pages: list[dict[str, object]] = []
    translatable_items: list[dict[str, object]] = []

    for page in pages:
        blocks = list(page.get("blocks", []))
        translated_blocks: list[dict[str, object]] = []
        for block_index, block in enumerate(blocks, start=1):
            source_text = str(block.get("text", "") or "").strip()
            block_id = f"p{int(page['page_no'])}b{block_index}"
            translated_block = {
                **block,
                "block_id": block_id,
                "translated_text": source_text,
            }
            translated_blocks.append(translated_block)
            if _should_translate_block(source_text):
                translatable_items.append(
                    {
                        "id": block_id,
                        "page_no": int(page["page_no"]),
                        "block_index": block_index,
                        "block_total": len(blocks),
                        "text": source_text,
                    }
                )

        translated_pages.append(
            {
                **page,
                "blocks": translated_blocks,
            }
        )

    translatable_block_total = len(translatable_items)
    processed_block_count = 0
    if translatable_block_total:
        notify(14, f"已读取 {len(pages)} 页，准备翻译 {translatable_block_total} 个文本区块...")
    else:
        notify(24, f"已读取 {len(pages)} 页，当前文件没有检测到需要翻译的英文正文。")

    translation_cache: dict[str, str] = {}
    translated_text_by_id: dict[str, str] = {}

    if translatable_items:
        batches = _translation_batches(translatable_items)
        total_batches = len(batches)
        for batch_index, batch_items in enumerate(batches, start=1):
            batch_translation_map: dict[str, str] = {}
            uncached_items: list[dict[str, object]] = []

            for item in batch_items:
                cache_key = _normalize_cache_key(str(item.get("text", "") or ""))
                cached_translation = translation_cache.get(cache_key, "")
                if cached_translation:
                    batch_translation_map[str(item["id"])] = cached_translation
                    continue
                uncached_items.append(item)

            if uncached_items:
                try:
                    batch_translation_map.update(
                        _translate_block_batch(
                            client=client,
                            model=model,
                            system_prompt=system_prompt,
                            batch_items=uncached_items,
                            extra_requirements=extra_requirements,
                        )
                    )
                except Exception:
                    for item in uncached_items:
                        source_text = str(item.get("text", "") or "").strip()
                        segments = _split_text_segments(source_text)
                        translated_segments: list[str] = []
                        for segment_index, segment_text in enumerate(segments, start=1):
                            translated_segments.append(
                                _translate_segment(
                                    client=client,
                                    model=model,
                                    system_prompt=system_prompt,
                                    page_no=int(item["page_no"]),
                                    segment_text=segment_text,
                                    segment_index=segment_index,
                                    segment_total=len(segments),
                                    extra_requirements="\n".join(
                                        part
                                        for part in [
                                            extra_requirements.strip(),
                                            (
                                                f"这是页面中的第 {item['block_index']}/{item['block_total']} 个文本块，"
                                                "译文需要适合直接覆盖回原 PDF 版面，不要加多余解释。"
                                            ),
                                        ]
                                        if part
                                    ),
                                )
                            )
                        batch_translation_map[str(item["id"])] = _normalize_text("\n\n".join(translated_segments))

            for item in batch_items:
                item_id = str(item["id"])
                source_text = str(item.get("text", "") or "").strip()
                translated_text = _normalize_text(batch_translation_map.get(item_id, "") or source_text) or source_text
                translated_text_by_id[item_id] = translated_text
                translation_cache[_normalize_cache_key(source_text)] = translated_text

            processed_block_count += len(batch_items)
            batch_pages = sorted({int(item["page_no"]) for item in batch_items})
            if batch_pages:
                page_label = (
                    f"第 {batch_pages[0]} 页"
                    if len(batch_pages) == 1
                    else f"第 {batch_pages[0]}-{batch_pages[-1]} 页"
                )
            else:
                page_label = "当前页"
            progress = 14 + round((processed_block_count / max(translatable_block_total, 1)) * 72)
            notify(
                min(progress, 88),
                (
                    f"正在翻译 {page_label} 的内容，"
                    f"已完成 {processed_block_count}/{translatable_block_total} 个文本区块"
                    f"（第 {batch_index}/{total_batches} 批）..."
                ),
            )

    for page in translated_pages:
        resolved_blocks: list[dict[str, object]] = []
        for block in page.get("blocks", []):
            block_id = str(block.get("block_id", "") or "")
            source_text = str(block.get("text", "") or "").strip()
            resolved_blocks.append(
                {
                    **block,
                    "translated_text": translated_text_by_id.get(block_id, source_text) or source_text,
                }
            )
        page["blocks"] = resolved_blocks

    notify(92, "正在把中文回填到原 PDF 版式中...")
    overlay_bytes = _build_translation_overlay_pdf_bytes(
        translated_pages,
        source_name=pdf_path.name,
    )
    if not overlay_bytes:
        raise RuntimeError("译文覆盖层生成失败。")

    notify(96, "正在合成最终中文 PDF...")
    source_reader = PdfReader(str(pdf_path))
    overlay_reader = PdfReader(io.BytesIO(overlay_bytes))
    if len(source_reader.pages) != len(overlay_reader.pages):
        raise RuntimeError("覆盖层页数与原 PDF 不一致，无法合成最终译文 PDF。")

    writer = PdfWriter()
    for source_page, overlay_page in zip(source_reader.pages, overlay_reader.pages):
        source_page.merge_page(overlay_page)
        writer.add_page(source_page)

    output_buffer = io.BytesIO()
    writer.write(output_buffer)
    output_buffer.seek(0)
    notify(100, "翻译完成，可以下载中文 PDF 了。")
    return output_buffer.getvalue()
