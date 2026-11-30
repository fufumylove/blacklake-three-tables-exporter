from __future__ import annotations

import base64
import json
import mimetypes
import re
import shutil
import subprocess
import tempfile
from datetime import datetime
from io import BytesIO
from pathlib import Path
from typing import Any

from openpyxl import Workbook
from openpyxl.styles import Alignment, Border, Font, PatternFill, Side
from openpyxl.utils import get_column_letter
from PIL import Image, ImageOps


OUTPUT_HEADERS = [
    "序号",
    "日期",
    "类型",
    "订单编号",
    "车型",
    "地址",
    "里程/公里",
    "运费",
    "货物名称",
    "订单号",
    "提货费/货款",
    "供应商",
    "发票",
]

AI_ROW_FIELDS = OUTPUT_HEADERS[1:]

LOGISTICS_KEYWORDS = (
    "货拉拉",
    "德邦",
    "顺丰",
    "京东",
    "京邦达",
    "中通",
    "圆通",
    "申通",
    "韵达",
    "极兔",
    "安能",
    "壹米滴答",
    "顺心捷达",
    "跨越",
    "达达",
    "盛辉",
    "顺天",
    "义顺",
    "老方",
    "汇峰",
    "邮政",
    "直送",
    "直发",
    "托运",
    "货运",
    "物流",
    "快运",
    "快递",
    "运费",
    "打的",
    "打车",
    "高德打车",
    "滴滴",
)

LOGISTICS_TYPE_RULES: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("德邦", ("DPK", "德邦", "精准德邦")),
    ("京东", ("JDK", "京邦达", "京东物流", "京东快递", "京邦达贸易")),
    ("顺丰", ("SF", "顺丰", "丰巢")),
    ("中通", ("ZTO", "中通")),
    ("圆通", ("YT", "圆通")),
    ("申通", ("申通",)),
    ("韵达", ("YD", "韵达")),
    ("极兔", ("JT", "极兔")),
    ("安能", ("安能", "ANE")),
    ("壹米滴答", ("壹米滴答",)),
    ("顺心捷达", ("顺心捷达",)),
    ("跨越", ("KY", "跨越")),
    ("达达", ("达达",)),
    ("货拉拉", ("货拉拉",)),
    ("打的", ("高德打车", "滴滴", "T3出行", "曹操出行", "打的", "打车")),
    ("直送", ("直送", "直发", "送货")),
)

TRACKING_CODE_PATTERNS = (
    r"DPK\d{10,14}",
    r"JDK\d{10,14}",
    r"SF\d{10,15}",
    r"JT\d{10,15}",
    r"KY\d{8,14}",
    r"ZTO\d{8,14}",
    r"AN\d{8,14}",
)

PREFIX_TRACKING_LENGTHS = {
    "DPK": 12,
    "JDK": 12,
    "SF": 13,
}

CENTER_ALIGNMENT = Alignment(horizontal="center", vertical="center", wrap_text=True)
LEFT_ALIGNMENT = Alignment(horizontal="left", vertical="center", wrap_text=True)
HEADER_FONT = Font(name="微软雅黑", size=10, bold=True)
DEFAULT_FONT = Font(name="微软雅黑", size=10)
TITLE_FONT = Font(name="微软雅黑", size=14, bold=True)
HEADER_FILL = PatternFill(fill_type="solid", fgColor="FFD9EAD3")
SUBTOTAL_FILL = PatternFill(fill_type="solid", fgColor="FFFFF2CC")
THIN_SIDE = Side(style="thin", color="FFB7B7B7")
DEFAULT_BORDER = Border(left=THIN_SIDE, right=THIN_SIDE, top=THIN_SIDE, bottom=THIN_SIDE)


def clean_text(value: Any) -> str:
    if value is None:
        return ""
    text = str(value).strip()
    if text.lower() in {"none", "null", "nan", "undefined"}:
        return ""
    return text


def parse_month_label(value: str) -> tuple[str, str]:
    text = clean_text(value)
    match = re.search(r"(?:(20)?(\d{2})|(\d{4}))\D+(\d{1,2})", text)
    if not match:
        now = datetime.now()
        return text or f"{now.year}/{now.month}", re.sub(r"\D+", "", text) or now.strftime("%Y%m")

    if match.group(3):
        year = int(match.group(3))
    else:
        year = 2000 + int(match.group(2))
    month = int(match.group(4))
    return f"{year}/{month}", f"{year:04d}-{month:02d}"


def default_output_name(month_value: str) -> str:
    _, month_code = parse_month_label(month_value)
    return f"付款清单_{month_code}.xlsx"


def _guess_mimetype(path: Path) -> str:
    mimetype, _ = mimetypes.guess_type(path.name)
    if mimetype and mimetype.startswith("image/"):
        return mimetype
    suffix = path.suffix.lower()
    return {
        ".jpg": "image/jpeg",
        ".jpeg": "image/jpeg",
        ".png": "image/png",
        ".webp": "image/webp",
        ".gif": "image/gif",
        ".bmp": "image/bmp",
    }.get(suffix, "application/octet-stream")


def _normalized_image_bytes(path: Path) -> tuple[bytes, str]:
    try:
        image = Image.open(path)
        image = ImageOps.exif_transpose(image)
        if max(image.size) > 1800:
            image.thumbnail((1800, 1800), Image.Resampling.LANCZOS)
        if image.mode not in {"RGB", "L"}:
            background = Image.new("RGB", image.size, "white")
            if "A" in image.getbands():
                background.paste(image, mask=image.getchannel("A"))
                image = background
            else:
                image = image.convert("RGB")
        output = BytesIO()
        image.convert("RGB").save(output, format="JPEG", quality=92, optimize=True)
        return output.getvalue(), "image/jpeg"
    except Exception:
        return path.read_bytes(), _guess_mimetype(path)


def _image_data_url(path: Path) -> str:
    payload, mimetype = _normalized_image_bytes(path)
    encoded = base64.b64encode(payload).decode("ascii")
    return f"data:{mimetype};base64,{encoded}"


def _extract_text_with_tesseract(path: Path) -> str:
    tesseract_bin = shutil.which("tesseract")
    if not tesseract_bin:
        return ""
    try:
        languages_result = subprocess.run(
            [tesseract_bin, "--list-langs"],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            timeout=10,
            check=False,
        )
    except Exception:
        return ""
    available_languages = set(re.findall(r"^[a-zA-Z_]+$", languages_result.stdout, flags=re.MULTILINE))
    language = "eng"
    if "chi_sim" in available_languages and "eng" in available_languages:
        language = "chi_sim+eng"
    elif "chi_sim" in available_languages:
        language = "chi_sim"
    ocr_path = path
    temp_dir = None
    try:
        image = Image.open(path)
        image = ImageOps.exif_transpose(image).convert("L")
        if max(image.size) < 1200:
            scale = min(4, max(2, round(1400 / max(image.size))))
            image = image.resize((image.width * scale, image.height * scale), Image.Resampling.LANCZOS)
        image = ImageOps.autocontrast(image)
        temp_dir = tempfile.TemporaryDirectory(prefix="pickup_payment_tesseract_")
        ocr_path = Path(temp_dir.name) / "prepared.png"
        image.save(ocr_path)
    except Exception:
        ocr_path = path

    try:
        result = subprocess.run(
            [tesseract_bin, str(ocr_path), "stdout", "-l", language, "--psm", "6"],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            timeout=30,
            check=False,
        )
    except Exception:
        return ""
    finally:
        if temp_dir is not None:
            temp_dir.cleanup()
    if result.returncode != 0:
        return ""
    text = clean_text(result.stdout)
    text = re.sub(r"(?<=[\u4e00-\u9fff])\s+(?=[\u4e00-\u9fff])", "", text)
    return text


def extract_text_from_image(path: Path) -> tuple[str, str]:
    text = _extract_text_with_tesseract(path)
    if text:
        return text, "服务器 OCR"
    return "", ""


def _json_from_text(text: str) -> dict[str, Any]:
    content = clean_text(text)
    content = re.sub(r"<think>.*?</think>", "", content, flags=re.IGNORECASE | re.DOTALL).strip()
    content = re.sub(r"```(?:json)?", "", content, flags=re.IGNORECASE).replace("```", "").strip()
    try:
        value = json.loads(content)
    except json.JSONDecodeError:
        decoder = json.JSONDecoder()
        value = None
        for match in re.finditer(r"{", content):
            try:
                value, _ = decoder.raw_decode(content[match.start() :])
                break
            except json.JSONDecodeError:
                continue
        if value is None:
            raise
    return value if isinstance(value, dict) else {"rows": []}


def _message_text(message: Any) -> str:
    content = getattr(message, "content", "")
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts: list[str] = []
        for item in content:
            if isinstance(item, dict):
                parts.append(clean_text(item.get("text")))
            else:
                parts.append(clean_text(getattr(item, "text", "")))
        return "\n".join(part for part in parts if part)
    return clean_text(content)


def _create_openai_client(api_key: str, base_url: str):
    from openai import OpenAI

    kwargs: dict[str, str] = {"api_key": api_key}
    if clean_text(base_url):
        kwargs["base_url"] = clean_text(base_url)
    return OpenAI(**kwargs)


def _completion_json(client: Any, *, model: str, messages: list[dict[str, Any]]) -> dict[str, Any]:
    kwargs = {
        "model": model,
        "messages": messages,
        "temperature": 0,
    }
    try:
        response = client.chat.completions.create(
            **kwargs,
            response_format={"type": "json_object"},
        )
    except Exception as exc:
        if "response_format" not in str(exc).lower():
            raise
        response = client.chat.completions.create(**kwargs)

    message = response.choices[0].message
    return _json_from_text(_message_text(message))


def _model_likely_text_only(model: str, base_url: str) -> bool:
    normalized_model = clean_text(model).lower()
    normalized_base_url = clean_text(base_url).lower()
    text_only_markers = ("m2.7", "m2-", "text", "highspeed")
    if "minimaxi" in normalized_base_url and any(marker in normalized_model for marker in text_only_markers):
        return True
    return False


def _pickup_payment_system_prompt() -> str:
    return """
你是采购报销付款清单的截图识别助手。任务是把一张付款、物流或订单截图转成 Excel 首页“付款清单”的一行或多行。

只输出 JSON 对象，不要输出解释文字。JSON 格式：
{
  "rows": [
    {
      "日期": "YYYY-MM-DD",
      "类型": "",
      "订单编号": "",
      "车型": "",
      "地址": "",
      "里程/公里": "",
      "运费": "",
      "货物名称": "",
      "订单号": "",
      "提货费/货款": "",
      "供应商": "",
      "发票": "",
      "置信度": 0.0,
      "识别备注": ""
    }
  ],
  "notes": ""
}

填写规则：
1. 金额一律填正数。截图里的 -10.00、￥10.00 都填 10。
2. 德邦、顺丰、京东物流、京邦达、中通、圆通、申通、安能、壹米滴答、货拉拉、直送、纸质托运单、打车等运输支出填“运费”；普通材料、样品、办公用品付款填“提货费/货款”。
3. “类型”填平台或运输方式名称，例如德邦、顺丰、京东、货拉拉、中通、安能、直送、支付宝、微信支付；不要只写“运费”。
4. “订单编号”优先填运单号、物流单号、平台订单号，例如 DPK、SF、JDK、安能/中通/圆通单号等。不要把支付宝/微信/银行的交易单号、商户单号、支付单号当成业务订单号。
5. “订单号”只填业务订单号或备注里的 OG、kmart打样、de打样、办公用品等；截图没有就留空。商户单号、交易单号、支付流水号不要填到这里。
6. “货物名称”只填截图里能看见的商品/货品/备注内容；只看到“运单-DPK...”这种文字时不要把“运单”当货物名称。
7. “供应商”填商户全称、店铺名、物流公司或能识别出的供应商；不确定可留空。
8. “发票”只有截图明确显示有发票/电子发票/开票信息时填“有”，明确无票时填“无”，否则留空。
9. 看不清或截图缺失的信息保持空白，识别备注里简单说明。
10. 如果是支付宝、微信或银行转账截图，先判断收款方/商品说明是不是物流公司；是物流就填“运费”，否则按材料或办公用品付款填“提货费/货款”。
11. 如果是淘宝、天猫、拼多多、1688 订单详情截图，优先取商品标题、店铺名、实付款/合计金额和订单编号；商品类付款一般填“提货费/货款”。
12. 如果图片只是实物照片、模糊纸张或不能证明付款，返回空 rows，不要猜。
""".strip()


def _normalize_money(value: Any) -> float | None:
    if value is None:
        return None
    if isinstance(value, (int, float)):
        return abs(float(value))
    text = clean_text(value)
    if not text:
        return None
    matched = re.search(r"-?\d+(?:,\d{3})*(?:\.\d+)?", text)
    if not matched:
        return None
    try:
        return abs(float(matched.group(0).replace(",", "")))
    except ValueError:
        return None


def _normalize_date(value: Any) -> str:
    text = clean_text(value)
    if not text:
        return ""
    normalized = text.replace("年", "-").replace("月", "-").replace("日", " ")
    matched = re.search(r"(\d{4})[-/.](\d{1,2})[-/.](\d{1,2})", normalized)
    if matched:
        return f"{int(matched.group(1)):04d}-{int(matched.group(2)):02d}-{int(matched.group(3)):02d}"
    return text


def _compact_identifier_text(value: Any) -> str:
    return re.sub(r"[^0-9A-Za-z\u4e00-\u9fff]+", "", clean_text(value)).upper()


def _extract_date_from_text(text: str) -> str:
    normalized = clean_text(text).replace("年", "-").replace("月", "-").replace("日", " ")
    matched = re.search(r"(20\d{2})[-/.](\d{1,2})[-/.](\d{1,2})", normalized)
    if matched:
        return f"{int(matched.group(1)):04d}-{int(matched.group(2)):02d}-{int(matched.group(3)):02d}"
    return ""


def _extract_tracking_code(text: str) -> str:
    source = clean_text(text).upper()
    for prefix, digit_count in PREFIX_TRACKING_LENGTHS.items():
        pattern = prefix + r"[\s:-]*((?:\d[\s-]*){" + str(digit_count) + r"})"
        matched = re.search(pattern, source)
        if matched:
            digits = re.sub(r"\D+", "", matched.group(1))
            if len(digits) == digit_count:
                return f"{prefix}{digits}"

    compact = _compact_identifier_text(text)
    for prefix, digit_count in PREFIX_TRACKING_LENGTHS.items():
        marker = compact.find(prefix)
        if marker >= 0:
            after_prefix = compact[marker + len(prefix) :]
            digits = re.match(r"\d{" + str(digit_count) + r"}", after_prefix)
            if digits:
                return f"{prefix}{digits.group(0)}"

    for pattern in TRACKING_CODE_PATTERNS:
        matched = re.search(pattern, compact, flags=re.IGNORECASE)
        if matched:
            return matched.group(0).upper()

    for label in re.finditer(r"(?:运单号|快递单号|物流单号|托运单号|订单编号)[:：]?", clean_text(text), flags=re.IGNORECASE):
        tail = clean_text(text)[label.end() : label.end() + 48]
        labeled = re.search(r"([A-Z]{0,4}\s*\d{8,18})", tail, flags=re.IGNORECASE)
        if labeled:
            value = re.sub(r"\s+", "", labeled.group(1)).upper()
            if 9 <= len(re.sub(r"\D+", "", value)) <= 18:
                return value
    return ""


def _extract_business_order(text: str) -> str:
    source = clean_text(text)
    compact = re.sub(r"\s+", "", source)
    values: list[str] = []
    for pattern in (
        r"OG[0-9A-Z-]{6,}",
        r"XSDD-\d{8}-\d+",
        r"\b[A-Z]{2,5}\d{5,}[A-Z0-9-]*\b",
    ):
        for matched in re.finditer(pattern, compact, flags=re.IGNORECASE):
            value = matched.group(0).upper()
            if value.startswith(("DPK", "JDK", "SF", "ZTO", "JT", "KY", "AN")):
                continue
            if value not in values:
                values.append(value)
    if values:
        return ",".join(values[:4])
    lower_source = source.lower()
    if "kmart" in lower_source or "kmar" in lower_source:
        return "kmart打样"
    if re.search(r"\bde\b", lower_source) and "打样" in source:
        return "de打样"
    if "办公用品" in source:
        return "办公用品"
    return ""


def _has_logistics_context(*values: Any) -> bool:
    haystack = " ".join(clean_text(value) for value in values)
    haystack_upper = haystack.upper()
    return any(keyword.upper() in haystack_upper for keyword in LOGISTICS_KEYWORDS)


def _infer_logistics_type(row: dict[str, Any]) -> str:
    haystack = " ".join(
        clean_text(row.get(field))
        for field in ("类型", "订单编号", "供应商", "货物名称", "_note", "_ocr_text")
    ).upper()
    for label, keywords in LOGISTICS_TYPE_RULES:
        if any(keyword.upper() in haystack for keyword in keywords):
            return label
    return ""


def _normalize_type_label(value: Any) -> str:
    text = clean_text(value)
    if "打车" in text or "打的" in text:
        return "打的"
    mapping = {
        "德邦快递": "德邦",
        "京东物流": "京东",
        "京邦达": "京东",
        "顺丰速运": "顺丰",
        "顺丰快递": "顺丰",
        "中通快递": "中通",
        "安能物流": "安能",
        "安能快运": "安能",
        "圆通速递": "圆通",
        "申通快递": "申通",
        "韵达快递": "韵达",
        "极兔速递": "极兔",
        "京东快递": "京东",
        "京邦达快递": "京东",
        "快递德邦": "德邦",
        "车费（打的）": "打的",
        "打的费": "打的",
    }
    return mapping.get(text, text)


def _looks_like_payment_reference(value: Any) -> bool:
    text = clean_text(value)
    if not text:
        return False
    compact = re.sub(r"\s+", "", text)
    if re.fullmatch(r"\d{16,}", compact):
        return True
    if re.fullmatch(r"[A-Z]{0,4}\d{18,}", compact.upper()):
        return True
    return False


def _normalize_row(row: dict[str, Any], source_name: str, ocr_text: str = "") -> dict[str, Any]:
    normalized: dict[str, Any] = {field: clean_text(row.get(field)) for field in AI_ROW_FIELDS}
    normalized["类型"] = _normalize_type_label(normalized.get("类型"))
    normalized["日期"] = _normalize_date(normalized.get("日期"))
    row_context = {**row, "_ocr_text": clean_text(ocr_text)}

    freight = _normalize_money(row.get("运费"))
    goods_payment = _normalize_money(row.get("提货费/货款"))
    if freight is None and goods_payment is None:
        amount = _normalize_money(row.get("金额") or row.get("付款金额"))
        row_type = clean_text(row.get("类型"))
        haystack = " ".join(
            clean_text(row.get(field))
            for field in ("类型", "商品", "货物名称", "供应商", "备注", "识别备注")
        )
        if amount is not None:
            if row_type and _has_logistics_context(haystack, ocr_text):
                freight = amount
            elif _has_logistics_context(haystack, ocr_text):
                freight = amount
            else:
                goods_payment = amount

    inferred_type = _infer_logistics_type({**row_context, **normalized})
    if freight is None and goods_payment is not None and inferred_type:
        freight = goods_payment
        goods_payment = None

    normalized["运费"] = freight
    normalized["提货费/货款"] = goods_payment

    if inferred_type and normalized.get("类型") in {"", "运费", "物流", "快递"}:
        normalized["类型"] = inferred_type
    elif normalized.get("类型") in {"支付宝", "微信支付", "银行转账", "转账"} and inferred_type:
        normalized["类型"] = inferred_type

    if not normalized.get("日期"):
        normalized["日期"] = _extract_date_from_text(ocr_text)

    tracking_code = _extract_tracking_code(" ".join([clean_text(normalized.get("订单编号")), ocr_text]))
    if tracking_code and (not normalized.get("订单编号") or _looks_like_payment_reference(normalized.get("订单编号"))):
        normalized["订单编号"] = tracking_code
    elif _looks_like_payment_reference(normalized.get("订单编号")):
        normalized["订单编号"] = ""

    normalized["订单编号"] = re.sub(r"^[,，:：\s]+", "", clean_text(normalized.get("订单编号")))

    if _looks_like_payment_reference(normalized.get("订单号")):
        normalized["订单号"] = ""
    if not normalized.get("订单号"):
        normalized["订单号"] = _extract_business_order(ocr_text)

    goods_name = clean_text(normalized.get("货物名称"))
    order_no = clean_text(normalized.get("订单编号"))
    if goods_name in {"运单", "订单", "商品"} or (order_no and order_no in goods_name):
        normalized["货物名称"] = ""

    confidence = _normalize_money(row.get("置信度"))
    normalized["_confidence"] = confidence if confidence is not None else None
    normalized["_source_file"] = source_name
    normalized["_note"] = clean_text(row.get("备注") or row.get("识别备注"))
    return normalized


def extract_rows_from_images(
    image_paths: list[Path],
    *,
    month_label: str,
    api_key: str,
    base_url: str,
    model: str,
) -> tuple[list[dict[str, Any]], list[str]]:
    if not clean_text(api_key):
        raise RuntimeError("还没有配置 AI API Key，暂时不能识别图片。")
    if not clean_text(model):
        raise RuntimeError("还没有配置 AI 模型名称，暂时不能识别图片。")

    client = _create_openai_client(api_key, base_url)
    rows: list[dict[str, Any]] = []
    notes: list[str] = []

    system_prompt = _pickup_payment_system_prompt()

    for path in image_paths:
        ocr_text, ocr_method = extract_text_from_image(path)
        if ocr_text:
            user_text = (
                f"清单月份：{month_label}\n"
                f"源图片文件名：{path.name}\n"
                f"OCR 来源：{ocr_method}\n"
                "下面是从截图提取出的文字，顺序可能和原图略有差异。请只根据这些文字整理清单行，缺失字段留空。\n\n"
                f"{ocr_text}"
            )
            messages = [
                {"role": "system", "content": system_prompt},
                {"role": "user", "content": user_text},
            ]
        else:
            if _model_likely_text_only(model, base_url):
                notes.append(
                    f"{path.name}：当前环境没有可用 OCR，且模型 {model} 不是可靠的视觉模型，已跳过，避免误识别。"
                )
                continue
            user_text = f"清单月份：{month_label}\n源图片文件名：{path.name}\n请识别这张图，填能填的字段，缺失字段留空。"
            messages = [
                {"role": "system", "content": system_prompt},
                {
                    "role": "user",
                    "content": [
                        {"type": "text", "text": user_text},
                        {"type": "image_url", "image_url": {"url": _image_data_url(path)}},
                    ],
                },
            ]
        try:
            payload = _completion_json(client, model=model, messages=messages)
        except Exception as exc:
            notes.append(f"{path.name}：AI 识别失败：{exc}")
            continue

        raw_rows = payload.get("rows")
        if not isinstance(raw_rows, list):
            notes.append(f"{path.name}：AI 没有返回可用 rows。")
            continue

        image_note = clean_text(payload.get("notes"))
        if ocr_method:
            notes.append(f"{path.name}：已先用 {ocr_method} 提取文字。")
        if image_note:
            notes.append(f"{path.name}：{image_note}")

        for raw_row in raw_rows:
            if not isinstance(raw_row, dict):
                continue
            normalized = _normalize_row(raw_row, path.name, ocr_text)
            if any(clean_text(normalized.get(field)) for field in ("日期", "类型", "订单编号", "货物名称", "订单号", "供应商")) or normalized.get("运费") is not None or normalized.get("提货费/货款") is not None:
                rows.append(normalized)

    return rows, notes


def _coerce_excel_date(value: Any) -> datetime | str | None:
    text = clean_text(value)
    if not text:
        return None
    try:
        return datetime.strptime(text, "%Y-%m-%d")
    except ValueError:
        return text


def _write_cell(row, column_index: int, value: Any, *, align: Alignment = CENTER_ALIGNMENT) -> None:
    cell = row[column_index - 1]
    cell.value = value
    cell.font = DEFAULT_FONT
    cell.alignment = align
    cell.border = DEFAULT_BORDER


def build_payment_workbook_bytes(
    rows: list[dict[str, Any]],
    *,
    month_value: str,
    notes: list[str] | None = None,
) -> bytes:
    month_label, _ = parse_month_label(month_value)
    workbook = Workbook()
    worksheet = workbook.active
    worksheet.title = "总计"

    worksheet.merge_cells(start_row=1, start_column=1, end_row=1, end_column=len(OUTPUT_HEADERS))
    title_cell = worksheet.cell(1, 1)
    title_cell.value = f"{month_label}付款清单"
    title_cell.font = TITLE_FONT
    title_cell.alignment = CENTER_ALIGNMENT
    title_cell.border = DEFAULT_BORDER

    for column_index, header in enumerate(OUTPUT_HEADERS, start=1):
        cell = worksheet.cell(2, column_index)
        cell.value = header
        cell.font = HEADER_FONT
        cell.fill = HEADER_FILL
        cell.alignment = CENTER_ALIGNMENT
        cell.border = DEFAULT_BORDER

    for index, item in enumerate(rows, start=1):
        excel_row = worksheet[index + 2]
        values = [
            index,
            _coerce_excel_date(item.get("日期")),
            clean_text(item.get("类型")),
            clean_text(item.get("订单编号")),
            clean_text(item.get("车型")),
            clean_text(item.get("地址")),
            clean_text(item.get("里程/公里")),
            item.get("运费"),
            clean_text(item.get("货物名称")),
            clean_text(item.get("订单号")),
            item.get("提货费/货款"),
            clean_text(item.get("供应商")),
            clean_text(item.get("发票")),
        ]
        for column_index, value in enumerate(values, start=1):
            alignment = LEFT_ALIGNMENT if column_index in {4, 6, 9, 10, 12} else CENTER_ALIGNMENT
            _write_cell(excel_row, column_index, value, align=alignment)
        worksheet.cell(index + 2, 2).number_format = "yyyy/m/d"
        worksheet.cell(index + 2, 8).number_format = "0.00"
        worksheet.cell(index + 2, 11).number_format = "0.00"

    first_data_row = 3
    last_data_row = max(first_data_row, len(rows) + 2)
    subtotal_row = last_data_row + 1
    total_row = subtotal_row + 1

    for column_index in range(1, len(OUTPUT_HEADERS) + 1):
        cell = worksheet.cell(subtotal_row, column_index)
        cell.font = HEADER_FONT
        cell.fill = SUBTOTAL_FILL
        cell.alignment = CENTER_ALIGNMENT
        cell.border = DEFAULT_BORDER
    worksheet.cell(subtotal_row, 7).value = "小计"
    worksheet.cell(subtotal_row, 8).value = f"=SUM(H{first_data_row}:H{last_data_row})"
    worksheet.cell(subtotal_row, 11).value = f"=SUM(K{first_data_row}:K{last_data_row})"
    worksheet.cell(subtotal_row, 8).number_format = "0.00"
    worksheet.cell(subtotal_row, 11).number_format = "0.00"

    for column_index in range(1, len(OUTPUT_HEADERS) + 1):
        cell = worksheet.cell(total_row, column_index)
        cell.font = HEADER_FONT
        cell.fill = SUBTOTAL_FILL
        cell.alignment = CENTER_ALIGNMENT
        cell.border = DEFAULT_BORDER
    worksheet.cell(total_row, 9).value = f"{month_label}总计："
    worksheet.cell(total_row, 10).value = f"=H{subtotal_row}+K{subtotal_row}"
    worksheet.cell(total_row, 10).number_format = "0.00"

    widths = [7, 12, 12, 22, 12, 30, 10, 10, 28, 32, 12, 18, 8]
    for column_index, width in enumerate(widths, start=1):
        worksheet.column_dimensions[get_column_letter(column_index)].width = width
    worksheet.row_dimensions[1].height = 26
    for row_index in range(2, total_row + 1):
        worksheet.row_dimensions[row_index].height = 24
    worksheet.freeze_panes = "A3"
    worksheet.auto_filter.ref = f"A2:M{max(2, last_data_row)}"

    note_sheet = workbook.create_sheet("识别备注")
    note_headers = ["源图片", "置信度", "备注"]
    for column_index, header in enumerate(note_headers, start=1):
        cell = note_sheet.cell(1, column_index)
        cell.value = header
        cell.font = HEADER_FONT
        cell.fill = HEADER_FILL
        cell.alignment = CENTER_ALIGNMENT
        cell.border = DEFAULT_BORDER
    for row_index, item in enumerate(rows, start=2):
        values = [
            clean_text(item.get("_source_file")),
            item.get("_confidence") if item.get("_confidence") is not None else "",
            clean_text(item.get("_note")),
        ]
        for column_index, value in enumerate(values, start=1):
            cell = note_sheet.cell(row_index, column_index)
            cell.value = value
            cell.font = DEFAULT_FONT
            cell.alignment = LEFT_ALIGNMENT
            cell.border = DEFAULT_BORDER
    start_row = len(rows) + 3
    if notes:
        note_sheet.cell(start_row, 1).value = "整体识别提示"
        note_sheet.cell(start_row, 1).font = HEADER_FONT
        for offset, note in enumerate(notes, start=1):
            note_sheet.cell(start_row + offset, 1).value = note
            note_sheet.cell(start_row + offset, 1).alignment = LEFT_ALIGNMENT
    note_sheet.column_dimensions["A"].width = 34
    note_sheet.column_dimensions["B"].width = 10
    note_sheet.column_dimensions["C"].width = 60

    output = BytesIO()
    workbook.save(output)
    return output.getvalue()
