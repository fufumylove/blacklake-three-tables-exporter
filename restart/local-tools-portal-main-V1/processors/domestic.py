from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal, InvalidOperation
from io import BytesIO
from pathlib import Path
from typing import Sequence

import pdfplumber
from openpyxl import Workbook
from openpyxl.styles import Font


ITEM_PATTERN = re.compile(
    r"^(?P<name>.+?)\s+"
    r"(?P<unit>\S+)\s+"
    r"(?P<quantity>-?\d+(?:\.\d+)?)\s+"
    r"(?P<unit_price>-?\d+(?:\.\d+)?)\s+"
    r"(?P<amount>-?\d+(?:\.\d+)?)\s+"
    r"(?P<tax_rate>\d+%|免税|不征税)\s+"
    r"(?P<tax_amount_raw>\*{3}|-?\d+(?:\.\d+)?)$"
)

AMOUNT_RE = r"-?(?:\d{1,3}(?:,\d{3})+|\d+)(?:\.\s*\d{1,2})?"
MONEY_RE = r"-?\d[\d,\s]*(?:\.\s*\d+)?"
TAX_ID_PATTERN = re.compile(r"[0-9A-Z]{15,20}")

MONEY_FORMAT = "#,##0.00"


@dataclass
class InvoiceItem:
    item_name: str
    unit: str
    quantity: Decimal
    unit_price: Decimal
    amount: Decimal
    tax_rate: str
    tax_amount: Decimal
    tax_amount_raw: str


@dataclass
class InvoiceRecord:
    source_file: str
    source_path: str
    invoice_type: str
    invoice_number: str
    issue_date: str
    buyer_name: str
    buyer_tax_id: str
    seller_name: str
    seller_tax_id: str
    subtotal_amount: Decimal
    tax_amount: Decimal
    total_amount: Decimal
    tax_amount_raw: str
    tax_rate_summary: str
    item_count: int
    item_summary: str
    remark: str
    issuer: str
    items: list[InvoiceItem]


@dataclass
class PdfInvoiceContent:
    text: str
    tables: list[list[list[str]]]


def _normalize_text(text: str) -> str:
    normalized = unicodedata.normalize("NFKC", text or "")
    normalized = re.sub(r"\(cid:\d+\)", " ", normalized)
    return normalized.replace("⼦", "子").replace("电⼦", "电子").replace("\u3000", " ")


def _compact_text(text: str) -> str:
    return re.sub(r"\s+", "", _normalize_text(text))


def _flat_text(text: str) -> str:
    return re.sub(r"\s+", " ", _normalize_text(text)).strip()


def _compact_field_text(text: str) -> str:
    return re.sub(r"\s+", "", _normalize_text(text))


def _decimal_or_zero(value: str) -> Decimal:
    try:
        return Decimal(re.sub(r"\s+", "", value).replace(",", ""))
    except InvalidOperation:
        return Decimal("0")


def _extract_pdf_content(pdf_path: Path) -> PdfInvoiceContent:
    texts: list[str] = []
    tables: list[list[list[str]]] = []
    with pdfplumber.open(pdf_path) as pdf:
        for page in pdf.pages:
            texts.append(page.extract_text() or "")
            for table in page.extract_tables() or []:
                normalized_table: list[list[str]] = []
                for row in table:
                    normalized_table.append([_normalize_text(cell or "") for cell in row])
                tables.append(normalized_table)
    return PdfInvoiceContent(text=_normalize_text("\n".join(texts)), tables=tables)


def _extract_pdf_text(pdf_path: Path) -> str:
    return _extract_pdf_content(pdf_path).text


def _parse_invoice_type(full_text: str, pdf_path: Path) -> str:
    compact_full_text = _compact_text(full_text)
    patterns = [
        r"电子发票[（(]([^）)]+)[）)]",
        r"(?:[\u4e00-\u9fff]{1,8})?增值税电子(普通发票|专用发票)",
    ]
    for pattern in patterns:
        match = re.search(pattern, compact_full_text)
        if match:
            return match.group(1)

    if "财政电子票据查验平台" in compact_full_text:
        if "捐赠" in compact_full_text:
            return "公益事业捐赠统一票据（电子）"
        return "财政电子票据"

    raise ValueError(f"无法解析发票类型: {pdf_path.name}")


def _normalize_issue_date(year: str, month: str, day: str) -> str:
    return f"{int(year):04d}年{int(month):02d}月{int(day):02d}日"


def _parse_issue_date(full_text: str, pdf_path: Path) -> str:
    compact_full_text = _compact_text(full_text)
    patterns = [
        r"开票日期[:：]?([0-9]{4})年([0-9]{1,2})月([0-9]{1,2})日",
        r"([0-9]{4})年([0-9]{1,2})月([0-9]{1,2})日",
        r"开票日期[:：]?([0-9]{4})[-./]([0-9]{1,2})[-./]([0-9]{1,2})",
        r"([0-9]{4})[-./]([0-9]{1,2})[-./]([0-9]{1,2})",
        r"([0-9]{4})\s+([0-9]{1,2})\s+([0-9]{1,2})",
    ]
    for pattern in patterns:
        match = re.search(pattern, compact_full_text if "\\s" not in pattern else _flat_text(full_text))
        if match:
            return _normalize_issue_date(*match.groups())
    raise ValueError(f"无法解析开票日期: {pdf_path.name}")


def _parse_invoice_number(full_text: str, invoice_type: str, pdf_path: Path) -> str:
    compact_full_text = _compact_text(full_text)
    if "财政电子票据" in invoice_type or "捐赠统一票据" in invoice_type:
        fiscal_match = re.search(r"(?<!\d)([0-9]{8})\s+([0-9]{8,10})(?!\d)", _flat_text(full_text))
        if fiscal_match:
            return f"{fiscal_match.group(1)}-{fiscal_match.group(2)}"
        filename_match = re.search(r"_(\d{8})_(\d{8,10})", pdf_path.stem)
        if filename_match:
            return f"{filename_match.group(1)}-{filename_match.group(2)}"

    direct_match = re.search(r"(?:发票|票据)号码[:：]?([0-9]{6,24})", compact_full_text)
    if direct_match:
        return direct_match.group(1)

    legacy_heading_match = re.search(r"(?<!\d)([0-9]{12})(?!\d).*?增值税电子.*?(?<!\d)([0-9]{8})(?!\d)", compact_full_text)
    if legacy_heading_match:
        return f"{legacy_heading_match.group(1)}-{legacy_heading_match.group(2)}"

    digital_match = re.search(r"(?<!\d)([0-9]{20})(?!\d)", compact_full_text)
    if digital_match:
        return digital_match.group(1)

    legacy_match = re.search(r"(?<!\d)([0-9]{12})(?!\d).*?(?<!\d)([0-9]{8})(?!\d)", compact_full_text)
    if legacy_match:
        return f"{legacy_match.group(1)}-{legacy_match.group(2)}"

    raise ValueError(f"无法解析发票号码: {pdf_path.name}")


def _parse_party_cell(cell_text: str) -> tuple[str, str] | None:
    text = _normalize_text(cell_text)
    compact_text = _compact_text(text)
    if "名称" not in compact_text or "纳税" not in compact_text:
        return None

    name_match = re.search(r"名\s*称\s*[:：]\s*(.*?)\s*(?:统一社会\s*信用代码|纳税\s*人识别号|$)", text, re.S)
    if name_match is None:
        return None
    name = _flat_text(name_match.group(1))

    tax_match = re.search(r"纳\s*税\s*人\s*识\s*别\s*号\s*[:：]\s*([0-9A-Z]*)", text)
    if tax_match is None:
        tax_match = re.search(r"信用代码\s*/?\s*纳\s*税\s*人\s*识\s*别\s*号\s*[:：]\s*([0-9A-Z]*)", text)
    tax_id = tax_match.group(1) if tax_match else ""
    return name, tax_id


def _parse_party_info_from_tables(tables: Sequence[Sequence[Sequence[str]]]) -> tuple[str, str, str, str] | None:
    parties: list[tuple[str, str]] = []
    for table in tables:
        for row in table:
            for cell in row:
                parsed = _parse_party_cell(cell)
                if parsed and parsed[0] and parsed not in parties:
                    parties.append(parsed)
            if len(parties) >= 2:
                buyer_name, buyer_tax_id = parties[0]
                seller_name, seller_tax_id = parties[1]
                return buyer_name, seller_name, buyer_tax_id, seller_tax_id
    return None


def _split_company_line(line: str) -> tuple[str, str] | None:
    parts = [part.strip() for part in re.split(r"\s{2,}", line) if part.strip()]
    if len(parts) >= 2:
        return parts[0], " ".join(parts[1:])

    suffix_pattern = (
        r"(.+?(?:有限公司|有限责任公司|股份有限公司|俱乐部有限公司|酒店有限公司|饭店|餐厅|"
        r"店[（(]个体工商户[）)]|店|商行|中心|基金会))"
        r"(.+)"
    )
    match = re.match(suffix_pattern, line)
    if match:
        return _flat_text(match.group(1)), _flat_text(match.group(2))
    return None


def _parse_party_info(header_text: str, tables: Sequence[Sequence[Sequence[str]]]) -> tuple[str, str, str, str]:
    table_result = _parse_party_info_from_tables(tables)
    if table_result:
        return table_result

    compact_header = _compact_text(header_text)
    patterns = [
        re.compile(
            r"购名称[:：](.*?)销名称[:：](.*?)买售?.*?方方?信统一社会信用代码/纳税人识别号[:：]([A-Z0-9]*)"
            r"信统一社会信用代码/纳税人识别号[:：]([A-Z0-9]*)"
        ),
        re.compile(
            r"买名称[:：](.*?)售名称[:：](.*?)方方?信统一社会信用代码/纳税人识别号[:：]([A-Z0-9]*)"
            r"信统一社会信用代码/纳税人识别号[:：]([A-Z0-9]*)"
        ),
    ]
    for pattern in patterns:
        match = pattern.search(compact_header)
        if match:
            return tuple(match.groups())  # type: ignore[return-value]

    lines = [_flat_text(line) for line in header_text.splitlines() if _flat_text(line)]
    for index, line in enumerate(lines[:-1]):
        ids = TAX_ID_PATTERN.findall(lines[index + 1])
        if len(ids) >= 2:
            names = _split_company_line(line)
            if names:
                return names[0], names[1], ids[0], ids[1]

    if "财政电子票据查验平台" in _compact_text(header_text):
        names = re.findall(r"[\u4e00-\u9fffA-Za-z0-9（）()·]{2,}(?:有限公司|基金会|公司|中心|商行|店)", header_text)
        if len(names) >= 2:
            return names[0], names[-1], "", ""

    raise ValueError("无法解析购买方/销售方信息。")


def _looks_like_number(value: str) -> bool:
    return re.fullmatch(MONEY_RE, value or "") is not None


def _parse_item_line(line: str) -> InvoiceItem | None:
    parts = _flat_text(line).split()
    if len(parts) < 3:
        return None

    if re.fullmatch(r"不征税|免税", parts[-1]) and _looks_like_number(parts[-2]):
        tax_amount_raw = "0.00"
        tax_rate = parts[-1]
        amount = parts[-2]
        prefix = parts[:-2]
    else:
        if len(parts) < 4:
            return None
        tax_amount_raw = parts[-1]
        tax_rate = parts[-2]
        amount = parts[-3]
        if not re.fullmatch(r"\d+%|免税|不征税", tax_rate) or not re.fullmatch(r"\*{3}|" + MONEY_RE, tax_amount_raw):
            return None
        if not _looks_like_number(amount):
            return None
        prefix = parts[:-3]
    unit = ""
    quantity = Decimal("0")
    unit_price = Decimal("0")
    if len(prefix) >= 2 and _looks_like_number(prefix[-1]) and _looks_like_number(prefix[-2]):
        unit_price = _decimal_or_zero(prefix[-1])
        quantity = _decimal_or_zero(prefix[-2])
        prefix = prefix[:-2]
        if prefix and not prefix[-1].startswith("*"):
            unit = prefix[-1]
            prefix = prefix[:-1]

    item_name = _compact_field_text(" ".join(prefix))
    if not item_name:
        return None

    return InvoiceItem(
        item_name=item_name,
        unit=unit,
        quantity=quantity,
        unit_price=unit_price,
        amount=_decimal_or_zero(amount),
        tax_rate=tax_rate,
        tax_amount=Decimal("0") if tax_amount_raw == "***" else _decimal_or_zero(tax_amount_raw),
        tax_amount_raw=tax_amount_raw,
    )


def _parse_invoice_items(full_text: str) -> list[InvoiceItem]:
    section_lines: list[str] = []
    in_item_section = False
    for raw_line in full_text.splitlines():
        stripped = raw_line.strip()
        if not stripped:
            continue

        compact_line = _compact_text(stripped)
        if not in_item_section:
            if "项目名称" in compact_line or "货物或应税劳务" in compact_line:
                in_item_section = True
            continue

        if (
            compact_line.startswith("合计")
            or compact_line.startswith("价税合计")
            or compact_line.startswith("¥")
            or compact_line.startswith("￥")
            or "小写" in compact_line
        ):
            break
        section_lines.append(raw_line)

    items: list[InvoiceItem] = []
    for raw_line in section_lines:
        line = re.sub(r"\s+", " ", raw_line).strip()
        if not line or "规格型号" in line:
            continue

        match = ITEM_PATTERN.match(line)
        if match:
            groups = match.groupdict()
            tax_amount_raw = groups["tax_amount_raw"]
            items.append(
                InvoiceItem(
                    item_name=_compact_field_text(groups["name"]),
                    unit=groups["unit"],
                    quantity=_decimal_or_zero(groups["quantity"]),
                    unit_price=_decimal_or_zero(groups["unit_price"]),
                    amount=_decimal_or_zero(groups["amount"]),
                    tax_rate=groups["tax_rate"],
                    tax_amount=Decimal("0") if tax_amount_raw == "***" else _decimal_or_zero(tax_amount_raw),
                    tax_amount_raw=tax_amount_raw,
                )
            )
            continue

        parsed_item = _parse_item_line(line)
        if parsed_item:
            items.append(parsed_item)
            continue

        if items:
            items[-1].item_name += _compact_field_text(line)

    return items


def _last_body_line(cell_text: str) -> str:
    ignored_keywords = ("项目名称", "货物或应税劳务", "服务名称", "规格型号", "合计")
    for line in reversed([_flat_text(line) for line in cell_text.splitlines() if _flat_text(line)]):
        compact_line = _compact_text(line)
        if any(keyword in compact_line for keyword in ignored_keywords):
            continue
        return line
    return ""


def _last_number(cell_text: str) -> Decimal:
    values = _money_values(cell_text)
    return values[-1] if values else Decimal("0")


def _parse_invoice_items_from_tables(tables: Sequence[Sequence[Sequence[str]]]) -> list[InvoiceItem]:
    items: list[InvoiceItem] = []
    for table in tables:
        for row in table:
            compact_row = _compact_text(" ".join(row))
            if "货物或应税劳务" not in compact_row and "项目名称" not in compact_row:
                continue
            if len(row) < 6:
                continue

            name = _last_body_line(row[0])
            if not name:
                continue

            unit = _last_body_line(row[3]) if len(row) > 3 else ""
            quantity = _last_number(row[4]) if len(row) > 4 else Decimal("0")
            unit_price = _last_number(row[5]) if len(row) > 5 else Decimal("0")
            amount = _last_number(row[8]) if len(row) > 8 else Decimal("0")
            tax_rate_match = re.search(r"\d+%|免税", row[9] if len(row) > 9 else "")
            tax_rate = tax_rate_match.group(0) if tax_rate_match else ""
            tax_amount_raw = ""
            if len(row) > 10:
                tax_values = _money_values(row[10])
                tax_amount_raw = str(tax_values[-1]) if tax_values else ""

            if not amount:
                continue

            items.append(
                InvoiceItem(
                    item_name=_compact_field_text(name),
                    unit=unit,
                    quantity=quantity,
                    unit_price=unit_price,
                    amount=amount,
                    tax_rate=tax_rate,
                    tax_amount=_decimal_or_zero(tax_amount_raw) if tax_amount_raw else Decimal("0"),
                    tax_amount_raw=tax_amount_raw,
                )
            )
    return items


def _parse_fiscal_invoice_items(tables: Sequence[Sequence[Sequence[str]]]) -> list[InvoiceItem]:
    items: list[InvoiceItem] = []
    for table in tables:
        for row in table:
            cells = [_flat_text(cell) for cell in row]
            if len(cells) < 6:
                continue
            if not cells[0] or not cells[1] or not _looks_like_number(cells[5]):
                continue
            items.append(
                InvoiceItem(
                    item_name=_compact_field_text(cells[1]),
                    unit=cells[2],
                    quantity=_decimal_or_zero(cells[3]),
                    unit_price=_decimal_or_zero(cells[4]),
                    amount=_decimal_or_zero(cells[5]),
                    tax_rate="",
                    tax_amount=Decimal("0"),
                    tax_amount_raw="",
                )
            )
    return items


def _money_values(text: str) -> list[Decimal]:
    return [_decimal_or_zero(value) for value in re.findall(AMOUNT_RE, _normalize_text(text))]


def _invoice_amounts_from_tables(tables: Sequence[Sequence[Sequence[str]]]) -> tuple[Decimal, Decimal, Decimal, str] | None:
    subtotal: Decimal | None = None
    tax_amount: Decimal | None = None
    total: Decimal | None = None

    for table in tables:
        for row in table:
            row_text = " ".join(_flat_text(cell) for cell in row)
            compact_row_text = _compact_text(row_text)
            if "小写" in compact_row_text:
                values = _money_values(row_text)
                if values:
                    total = values[-1]

            if "合计" not in compact_row_text:
                continue
            currency_cells = []
            for cell in row:
                cell_text = _flat_text(cell)
                if "¥" in cell_text or "￥" in cell_text:
                    values = _money_values(cell_text)
                    if values:
                        currency_cells.append(values[-1])
            if len(currency_cells) >= 2:
                subtotal = currency_cells[-2]
                tax_amount = currency_cells[-1]

    if subtotal is not None and tax_amount is not None and total is not None:
        return subtotal, tax_amount, total, str(tax_amount)
    return None


def _parse_amounts(
    full_text: str,
    tables: Sequence[Sequence[Sequence[str]]],
    invoice_type: str,
    pdf_path: Path,
) -> tuple[Decimal, Decimal, Decimal, str]:
    compact_full_text = _compact_text(full_text)
    total_match = re.search(r"(?:价税|金额)合计[（(]大写[）)].*?[（(]小写[）)][¥￥]?(" + AMOUNT_RE + r")", compact_full_text)
    subtotal_match = re.search(r"合计[¥￥]?(" + AMOUNT_RE + r")([¥￥]?(" + AMOUNT_RE + r")|\*{3})", compact_full_text)
    if total_match and subtotal_match:
        tax_amount_raw = subtotal_match.group(2).replace("¥", "").replace("￥", "")
        return (
            _decimal_or_zero(subtotal_match.group(1)),
            Decimal("0") if tax_amount_raw == "***" else _decimal_or_zero(tax_amount_raw),
            _decimal_or_zero(total_match.group(1)),
            tax_amount_raw,
        )

    table_amounts = _invoice_amounts_from_tables(tables)
    if table_amounts:
        return table_amounts

    if "财政电子票据" in invoice_type or "捐赠统一票据" in invoice_type:
        fiscal_items = _parse_fiscal_invoice_items(tables)
        total = sum((item.amount for item in fiscal_items), Decimal("0"))
        if total:
            return total, Decimal("0"), total, ""

    raise ValueError(f"无法解析金额信息: {pdf_path.name}")


def _summarize_tax_rates(items: list[InvoiceItem]) -> str:
    rates: list[str] = []
    for item in items:
        if item.tax_rate not in rates:
            rates.append(item.tax_rate)
    return "、".join(rates)


def _parse_invoice(pdf_path: Path) -> InvoiceRecord:
    content = _extract_pdf_content(pdf_path)
    full_text = content.text
    header_text = full_text.split("项目名称", 1)[0] if "项目名称" in full_text else full_text

    invoice_type = _parse_invoice_type(full_text, pdf_path)
    invoice_number = _parse_invoice_number(full_text, invoice_type, pdf_path)
    issue_date = _parse_issue_date(full_text, pdf_path)
    remark_match = re.search(r"(?:^|\n)备\s*(.*?)\s*注\s*开票人[:：]", full_text, re.S)
    issuer_match = re.search(r"开票人[:：]\s*([^\s]+)", full_text)

    buyer_name, seller_name, buyer_tax_id, seller_tax_id = _parse_party_info(header_text, content.tables)
    if "财政电子票据" in invoice_type or "捐赠统一票据" in invoice_type:
        items = _parse_fiscal_invoice_items(content.tables)
    else:
        items = _parse_invoice_items(full_text)
        if not items:
            items = _parse_invoice_items_from_tables(content.tables)
    subtotal_amount, tax_amount, total_amount, tax_amount_raw = _parse_amounts(full_text, content.tables, invoice_type, pdf_path)

    return InvoiceRecord(
        source_file=pdf_path.name,
        source_path=str(pdf_path),
        invoice_type=invoice_type,
        invoice_number=invoice_number,
        issue_date=issue_date,
        buyer_name=buyer_name,
        buyer_tax_id=buyer_tax_id,
        seller_name=seller_name,
        seller_tax_id=seller_tax_id,
        subtotal_amount=subtotal_amount,
        tax_amount=tax_amount,
        total_amount=total_amount,
        tax_amount_raw=tax_amount_raw,
        tax_rate_summary=_summarize_tax_rates(items),
        item_count=len(items),
        item_summary="；".join(item.item_name for item in items),
        remark=_flat_text(remark_match.group(1)) if remark_match else "",
        issuer=issuer_match.group(1) if issuer_match else "",
        items=items,
    )


def _invoice_sort_key(record: InvoiceRecord) -> tuple[datetime, str]:
    return datetime.strptime(record.issue_date, "%Y年%m月%d日"), record.invoice_number


def _autosize_worksheet(worksheet) -> None:
    for column_cells in worksheet.columns:
        lengths = [len(str(cell.value)) for cell in column_cells if cell.value is not None]
        width = min(max(lengths, default=0) + 2, 80)
        worksheet.column_dimensions[column_cells[0].column_letter].width = max(width, 10)


def _style_header(worksheet) -> None:
    for cell in worksheet[1]:
        cell.font = Font(bold=True)


def domestic_output_name(folder_name: str) -> str:
    return f"{folder_name}发票汇总.xlsx"


def _duplicate_invoice_groups(records: list[InvoiceRecord]) -> dict[str, list[InvoiceRecord]]:
    groups: dict[str, list[InvoiceRecord]] = {}
    for record in records:
        invoice_number = record.invoice_number.strip()
        if not invoice_number:
            continue
        groups.setdefault(invoice_number, []).append(record)
    return {invoice_number: group for invoice_number, group in groups.items() if len(group) > 1}


def _deduplicated_invoice_records(records: list[InvoiceRecord]) -> list[InvoiceRecord]:
    deduplicated_records: list[InvoiceRecord] = []
    seen_invoice_numbers: set[str] = set()
    for record in records:
        invoice_number = record.invoice_number.strip()
        if invoice_number in seen_invoice_numbers:
            continue
        seen_invoice_numbers.add(invoice_number)
        deduplicated_records.append(record)
    return deduplicated_records


def _summary_row(record: InvoiceRecord, duplicate_groups: dict[str, list[InvoiceRecord]]) -> list[object]:
    duplicate_group = duplicate_groups.get(record.invoice_number.strip())
    return [
        record.issue_date,
        record.invoice_number,
        record.invoice_type,
        record.buyer_name,
        record.buyer_tax_id,
        record.seller_name,
        record.seller_tax_id,
        record.item_count,
        record.item_summary,
        record.subtotal_amount,
        record.tax_amount,
        record.tax_amount_raw,
        record.total_amount,
        record.tax_rate_summary,
        record.remark,
        record.issuer,
        record.source_file,
        record.source_path,
        "疑似重复" if duplicate_group else "",
        len(duplicate_group) if duplicate_group else "",
    ]


def build_domestic_invoice_workbook_bytes(pdf_dir: Path) -> bytes:
    pdf_files = sorted(path for path in pdf_dir.glob("*.pdf") if path.is_file())
    if not pdf_files:
        raise ValueError("没有收到 PDF 文件。")

    records = [_parse_invoice(pdf_path) for pdf_path in pdf_files]
    records.sort(key=_invoice_sort_key)
    duplicate_groups = _duplicate_invoice_groups(records)
    deduplicated_records = _deduplicated_invoice_records(records)
    has_duplicates = bool(duplicate_groups)

    workbook = Workbook()
    summary_sheet = workbook.active
    summary_sheet.title = "发票汇总"
    summary_headers = [
        "开票日期",
        "发票号码",
        "发票类型",
        "购买方名称",
        "购买方税号",
        "销售方名称",
        "销售方税号",
        "项目数量",
        "项目名称汇总",
        "不含税金额",
        "税额",
        "税额原文",
        "价税合计",
        "税率摘要",
        "备注",
        "开票人",
        "源文件名",
        "源文件路径",
        "重复标记",
        "重复张数",
    ]
    summary_sheet.append(summary_headers)

    deduplicated_summary_sheet = None
    if has_duplicates:
        deduplicated_summary_sheet = workbook.create_sheet("不重复汇总")
        deduplicated_summary_sheet.append(summary_headers)

    line_item_sheet = workbook.create_sheet("项目明细")
    line_item_headers = [
        "开票日期",
        "发票号码",
        "源文件名",
        "项目序号",
        "项目名称",
        "单位",
        "数量",
        "单价",
        "金额",
        "税率/征收率",
        "税额",
        "税额原文",
    ]
    line_item_sheet.append(line_item_headers)

    duplicate_sheet = None
    if has_duplicates:
        duplicate_sheet = workbook.create_sheet("重复发票")
        duplicate_sheet.append(
            [
                "重复组",
                "发票号码",
                "组内张数",
                "开票日期",
                "发票类型",
                "购买方名称",
                "销售方名称",
                "价税合计",
                "源文件名",
                "源文件路径",
            ]
        )

    stats_sheet = workbook.create_sheet("统计")
    stats_sheet.append(["指标", "值"])

    for record in records:
        summary_sheet.append(_summary_row(record, duplicate_groups))
        for index, item in enumerate(record.items, start=1):
            line_item_sheet.append(
                [
                    record.issue_date,
                    record.invoice_number,
                    record.source_file,
                    index,
                    item.item_name,
                    item.unit,
                    item.quantity,
                    item.unit_price,
                    item.amount,
                    item.tax_rate,
                    item.tax_amount,
                    item.tax_amount_raw,
                ]
            )

    if deduplicated_summary_sheet is not None:
        for record in deduplicated_records:
            deduplicated_summary_sheet.append(_summary_row(record, duplicate_groups))

    if duplicate_sheet is not None:
        for group_index, (invoice_number, duplicate_records) in enumerate(duplicate_groups.items(), start=1):
            group_label = f"重复组{group_index}"
            for record in duplicate_records:
                duplicate_sheet.append(
                    [
                        group_label,
                        invoice_number,
                        len(duplicate_records),
                        record.issue_date,
                        record.invoice_type,
                        record.buyer_name,
                        record.seller_name,
                        record.total_amount,
                        record.source_file,
                        record.source_path,
                    ]
                )

    total_subtotal = sum((record.subtotal_amount for record in records), Decimal("0"))
    total_tax = sum((record.tax_amount for record in records), Decimal("0"))
    total_amount = sum((record.total_amount for record in records), Decimal("0"))
    deduplicated_total_subtotal = sum((record.subtotal_amount for record in deduplicated_records), Decimal("0"))
    deduplicated_total_tax = sum((record.tax_amount for record in deduplicated_records), Decimal("0"))
    deduplicated_total_amount = sum((record.total_amount for record in deduplicated_records), Decimal("0"))
    duplicate_record_count = sum(len(group) for group in duplicate_groups.values())
    stats_sheet.append(["发票总数", len(records)])
    if has_duplicates:
        stats_sheet.append(["不重复发票总数", len(deduplicated_records)])
        stats_sheet.append(["重复发票组数", len(duplicate_groups)])
        stats_sheet.append(["重复发票张数", duplicate_record_count])
        stats_sheet.append(["全部不含税金额合计", total_subtotal])
        stats_sheet.append(["全部税额合计", total_tax])
        stats_sheet.append(["全部价税合计", total_amount])
        stats_sheet.append(["不重复不含税金额合计", deduplicated_total_subtotal])
        stats_sheet.append(["不重复税额合计", deduplicated_total_tax])
        stats_sheet.append(["不重复价税合计", deduplicated_total_amount])
    else:
        stats_sheet.append(["不含税金额合计", total_subtotal])
        stats_sheet.append(["税额合计", total_tax])
        stats_sheet.append(["价税合计", total_amount])

    worksheets = [summary_sheet, line_item_sheet, stats_sheet]
    if deduplicated_summary_sheet is not None:
        worksheets.insert(1, deduplicated_summary_sheet)
    if duplicate_sheet is not None:
        worksheets.insert(-1, duplicate_sheet)

    for worksheet in worksheets:
        _style_header(worksheet)
        worksheet.freeze_panes = "A2"
        worksheet.auto_filter.ref = worksheet.dimensions
        _autosize_worksheet(worksheet)

    money_columns = {
        summary_sheet: ["J", "K", "M"],
        line_item_sheet: ["G", "H", "I", "K"],
        stats_sheet: ["B"],
    }
    if deduplicated_summary_sheet is not None:
        money_columns[deduplicated_summary_sheet] = ["J", "K", "M"]
    if duplicate_sheet is not None:
        money_columns[duplicate_sheet] = ["H"]
    for worksheet, columns in money_columns.items():
        for column_name in columns:
            for cell in worksheet[column_name][1:]:
                if isinstance(cell.value, Decimal):
                    cell.number_format = MONEY_FORMAT

    for cell in stats_sheet["B"][2:]:
        if isinstance(cell.value, Decimal):
            cell.number_format = MONEY_FORMAT

    output = BytesIO()
    workbook.save(output)
    return output.getvalue()
