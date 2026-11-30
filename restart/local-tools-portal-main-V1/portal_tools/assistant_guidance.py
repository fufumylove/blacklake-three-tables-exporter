from __future__ import annotations

import html
import re
import zipfile
from dataclasses import dataclass
from pathlib import Path


ASSISTANT_FILE_GUIDE_SUFFIXES = {
    ".ai",
    ".bmp",
    ".csv",
    ".doc",
    ".docx",
    ".gif",
    ".heic",
    ".heif",
    ".jpeg",
    ".jpg",
    ".pdf",
    ".png",
    ".txt",
    ".webp",
    ".xls",
    ".xlsm",
    ".xlsx",
}


@dataclass(frozen=True)
class FileGuideRule:
    tool_id: str
    suffixes: tuple[str, ...]
    filename_terms: tuple[str, ...]
    content_terms: tuple[str, ...]
    minimum_score: int = 5


@dataclass(frozen=True)
class FileGuideResult:
    tool_id: str
    score: int
    confidence: str
    reasons: tuple[str, ...]
    matched_terms: tuple[str, ...]


_PDF_SUFFIXES = (".pdf", ".ai")
_EXCEL_SUFFIXES = (".xlsx", ".xls", ".xlsm", ".csv")
_IMAGE_SUFFIXES = (".png", ".jpg", ".jpeg", ".webp", ".gif", ".bmp", ".heic", ".heif")


FILE_GUIDE_RULES = (
    FileGuideRule(
        tool_id="customs",
        suffixes=_PDF_SUFFIXES,
        filename_terms=("海关单", "报关单", "customs", "declaration"),
        content_terms=("中华人民共和国海关出口货物报关单", "海关编号", "境内发货人", "境外收货人", "合同协议号", "出口日期", "贸易方式", "征免性质"),
    ),
    FileGuideRule(
        tool_id="domestic",
        suffixes=_PDF_SUFFIXES,
        filename_terms=("发票", "国内发票", "invoice", "发票汇总"),
        content_terms=("发票号码", "发票代码", "购买方", "销售方", "价税合计", "税率", "增值税", "电子发票"),
    ),
    FileGuideRule(
        tool_id="pdf_to_excel",
        suffixes=_PDF_SUFFIXES,
        filename_terms=("pdf转excel", "pdf 转 excel", "转excel", "报关单转excel"),
        content_terms=("sheet", "表格", "合并单元格"),
    ),
    FileGuideRule(
        tool_id="purchase_inbound",
        suffixes=_EXCEL_SUFFIXES,
        filename_terms=("进仓", "tlp", "总数据", "kmart", "target"),
        content_terms=("tlp", "keycode", "po no", "po#", "order qty", "supplier", "进仓", "装车明细"),
    ),
    FileGuideRule(
        tool_id="purchase_supplier_addresses",
        suffixes=_EXCEL_SUFFIXES,
        filename_terms=("供应商地址", "生产任务单", "地址维护"),
        content_terms=("生产任务单", "供应商地址", "工厂地址", "联系人", "联系电话"),
    ),
    FileGuideRule(
        tool_id="pickup_payment_summary",
        suffixes=_IMAGE_SUFFIXES + _PDF_SUFFIXES,
        filename_terms=("付款", "物流", "截图", "付款清单", "payment", "logistics"),
        content_terms=("付款", "物流", "金额", "银行", "收款", "订单截图"),
    ),
    FileGuideRule(
        tool_id="purchase_remark_names",
        suffixes=_EXCEL_SUFFIXES,
        filename_terms=("采购计划", "备注补品名", "补品名"),
        content_terms=("采购计划", "备注", "keycode", "kc", "品名", "产品名称"),
    ),
    FileGuideRule(
        tool_id="purchase_supplier_split",
        suffixes=_EXCEL_SUFFIXES,
        filename_terms=("出货明细", "供应商拆分", "按供应商", "年度出货"),
        content_terms=("出货明细", "供应商", "出货数量", "客户", "合同号", "按供应商"),
    ),
    FileGuideRule(
        tool_id="label_splitter",
        suffixes=_PDF_SUFFIXES,
        filename_terms=("标贴", "标签", "label", "cpid", "keycode"),
        content_terms=("cpid", "keycode", "label", "warning", "barcode", "条码", "标贴"),
    ),
    FileGuideRule(
        tool_id="mark_tools",
        suffixes=_EXCEL_SUFFIXES,
        filename_terms=("唛头", "箱唛", "mark", "shipping mark"),
        content_terms=("c/no", "ctn", "n.w", "g.w", "meas", "唛头", "箱唛", "carton"),
    ),
    FileGuideRule(
        tool_id="cambodia_mark_tools",
        suffixes=_EXCEL_SUFFIXES,
        filename_terms=("柬埔寨唛头", "cambodia", "柬埔寨"),
        content_terms=("cambodia", "柬埔寨", "au", "nz", "carton", "cbm"),
    ),
    FileGuideRule(
        tool_id="cambodia_christmas_mark_tools",
        suffixes=_EXCEL_SUFFIXES,
        filename_terms=("柬埔寨圣诞", "圣诞唛头", "christmas"),
        content_terms=("christmas", "圣诞", "net wt", "grs.wt", "target", "au", "nz"),
    ),
    FileGuideRule(
        tool_id="christmas_mark",
        suffixes=_EXCEL_SUFFIXES,
        filename_terms=("040", "圣诞唛头", "040部门"),
        content_terms=("040", "圣诞", "au", "nz", "target", "唛头"),
    ),
    FileGuideRule(
        tool_id="inspection_update_check",
        suffixes=_EXCEL_SUFFIXES,
        filename_terms=("验货更新", "采购计划更新", "新采购计划", "老采购计划"),
        content_terms=("验货", "采购计划", "交期", "新增", "删除", "变更"),
    ),
    FileGuideRule(
        tool_id="inspection_application_merge",
        suffixes=_EXCEL_SUFFIXES,
        filename_terms=("验货申请", "验货申请合并", "质检申请"),
        content_terms=("验货申请", "验货日期", "工厂", "验货员", "target", "文件来源"),
    ),
    FileGuideRule(
        tool_id="inspection_spot_report",
        suffixes=_PDF_SUFFIXES + _EXCEL_SUFFIXES,
        filename_terms=("抽查报告", "qcr", "spot", "inspection report"),
        content_terms=("qcr", "抽查报告", "inspection report", "summary", "auditor", "certificate"),
    ),
    FileGuideRule(
        tool_id="quality_checklist_spec_agent",
        suffixes=_PDF_SUFFIXES + _EXCEL_SUFFIXES + (".docx", ".doc", ".txt"),
        filename_terms=("checklist", "specification", "规格书", "产品规格", "买手要求"),
        content_terms=("checklist", "specification", "product specification", "规格书", "apn", "testing", "material composition"),
    ),
    FileGuideRule(
        tool_id="product_library",
        suffixes=_EXCEL_SUFFIXES + _IMAGE_SUFFIXES + _PDF_SUFFIXES,
        filename_terms=("产品资料", "产品库", "keycode", "图库", "产品图片"),
        content_terms=("keycode", "中文品名", "英文品名", "产品资料", "barcode", "apn", "材质"),
    ),
    FileGuideRule(
        tool_id="packaging_approval",
        suffixes=_PDF_SUFFIXES + _IMAGE_SUFFIXES,
        filename_terms=("包装设计稿", "包装稿", "artwork", "ai稿", "设计稿", "彩盒"),
        content_terms=("artwork", "packaging", "包装", "设计稿", "warning", "barcode", "logo"),
    ),
    FileGuideRule(
        tool_id="ecosurety_components",
        suffixes=_EXCEL_SUFFIXES,
        filename_terms=("ecosurety", "组件", "component", "packaging component"),
        content_terms=("ecosurety", "component", "packaging material", "material category", "weight"),
    ),
)


def _read_text_file(path: Path, max_chars: int) -> str:
    for encoding in ("utf-8", "utf-8-sig", "gb18030", "latin-1"):
        try:
            return path.read_text(encoding=encoding, errors="ignore")[:max_chars]
        except Exception:
            continue
    return ""


def _extract_pdf_text(path: Path, max_chars: int) -> str:
    try:
        from pypdf import PdfReader

        reader = PdfReader(str(path))
        parts: list[str] = []
        for page in list(reader.pages)[:3]:
            parts.append(page.extract_text() or "")
            if sum(len(part) for part in parts) >= max_chars:
                break
        return "\n".join(parts)[:max_chars]
    except Exception:
        return ""


def _extract_xlsx_text(path: Path, max_chars: int) -> str:
    try:
        from openpyxl import load_workbook

        workbook = load_workbook(path, read_only=True, data_only=True)
    except Exception:
        return ""

    parts: list[str] = []
    try:
        for worksheet in workbook.worksheets[:3]:
            parts.append(str(worksheet.title or ""))
            for row in worksheet.iter_rows(min_row=1, max_row=24, max_col=18, values_only=True):
                values = [str(value).strip() for value in row if value is not None and str(value).strip()]
                if values:
                    parts.append(" ".join(values))
                if sum(len(part) for part in parts) >= max_chars:
                    return "\n".join(parts)[:max_chars]
    finally:
        workbook.close()
    return "\n".join(parts)[:max_chars]


def _extract_docx_text(path: Path, max_chars: int) -> str:
    try:
        with zipfile.ZipFile(path) as archive:
            raw_xml = archive.read("word/document.xml").decode("utf-8", errors="ignore")
    except Exception:
        return ""
    text = re.sub(r"<[^>]+>", " ", raw_xml)
    text = html.unescape(re.sub(r"\s+", " ", text))
    return text[:max_chars]


def extract_file_guide_text(path: Path, max_chars: int = 16000) -> str:
    suffix = path.suffix.lower()
    if suffix in {".txt", ".csv"}:
        return _read_text_file(path, max_chars)
    if suffix in _PDF_SUFFIXES:
        return _extract_pdf_text(path, max_chars)
    if suffix in {".xlsx", ".xlsm"}:
        return _extract_xlsx_text(path, max_chars)
    if suffix == ".docx":
        return _extract_docx_text(path, max_chars)
    return ""


def _contains_term(text: str, term: str) -> bool:
    return term.lower() in text.lower()


def _confidence_label(score: int) -> str:
    if score >= 18:
        return "high"
    if score >= 10:
        return "medium"
    return "low"


def _format_terms(terms: list[str], limit: int = 3) -> str:
    return "、".join(terms[:limit])


def _score_rule(rule: FileGuideRule, suffix: str, filename: str, sample_text: str) -> FileGuideResult | None:
    reasons: list[str] = []
    matched_terms: list[str] = []
    score = 0

    suffix_matched = suffix in rule.suffixes
    if suffix_matched:
        score += 1
        reasons.append(f"文件格式是 {suffix.upper().lstrip('.')}")

    filename_hits = [term for term in rule.filename_terms if _contains_term(filename, term)]
    if filename_hits:
        score += 6 * len(filename_hits)
        matched_terms.extend(filename_hits)
        reasons.append(f"文件名包含“{_format_terms(filename_hits)}”")

    content_hits = [term for term in rule.content_terms if _contains_term(sample_text, term)]
    if content_hits:
        score += 4 * len(content_hits)
        matched_terms.extend(content_hits)
        reasons.append(f"内容出现“{_format_terms(content_hits)}”")

    if score < rule.minimum_score:
        return None

    return FileGuideResult(
        tool_id=rule.tool_id,
        score=score,
        confidence=_confidence_label(score),
        reasons=tuple(reasons[:3]),
        matched_terms=tuple(dict.fromkeys(matched_terms)),
    )


def guess_file_guides(
    original_name: str,
    sample_text: str = "",
    *,
    available_tool_ids: set[str] | None = None,
    limit: int = 3,
) -> list[FileGuideResult]:
    suffix = Path(original_name).suffix.lower()
    filename = Path(original_name).name
    available_tool_ids = available_tool_ids or {rule.tool_id for rule in FILE_GUIDE_RULES}

    results: list[FileGuideResult] = []
    for rule in FILE_GUIDE_RULES:
        if rule.tool_id not in available_tool_ids:
            continue
        result = _score_rule(rule, suffix, filename, sample_text)
        if result is not None:
            results.append(result)

    results.sort(key=lambda item: (-item.score, item.tool_id))
    if results:
        return results[:limit]

    if suffix in _PDF_SUFFIXES and "pdf_to_excel" in available_tool_ids:
        return [
            FileGuideResult(
                tool_id="pdf_to_excel",
                score=2,
                confidence="low",
                reasons=("只识别到它是 PDF，先给你一个通用 PDF 转 Excel 入口",),
                matched_terms=("pdf",),
            )
        ]

    return []
