from __future__ import annotations

import re
import shutil
import subprocess
from copy import copy
from dataclasses import dataclass
from datetime import date
from io import BytesIO
from pathlib import Path
from typing import Any

from openpyxl import Workbook, load_workbook
from openpyxl.styles import Alignment, Font, PatternFill, Side, Border


AUDITOR_REGISTRY_HEADERS = [
    "验货员中文名",
    "报告识别名",
    "Excel显示名称",
    "证书编号",
    "启用",
]

DEFAULT_AUDITOR_ROWS = [
    {
        "验货员中文名": "苏桥",
        "报告识别名": "Su Qiao; Qiao su",
        "Excel显示名称": "Qiao su",
        "证书编号": "SC-411",
        "启用": "Y",
    },
    {
        "验货员中文名": "张建",
        "报告识别名": "Zhang Jian",
        "Excel显示名称": "Zhang Jian",
        "证书编号": "SC-447",
        "启用": "Y",
    },
    {
        "验货员中文名": "徐琴君",
        "报告识别名": "Qinjun Xu",
        "Excel显示名称": "Qinjun Xu",
        "证书编号": "SC-448",
        "启用": "Y",
    },
    {
        "验货员中文名": "钟桂忠",
        "报告识别名": "Gui zhongyang; Guizhong; Zhong GuiZhong",
        "Excel显示名称": "Gui zhongyang",
        "证书编号": "SC-468",
        "启用": "Y",
    },
    {
        "验货员中文名": "董忠则",
        "报告识别名": "ZhongzeTong; Zhongze Tong",
        "Excel显示名称": "Zhongze Tong",
        "证书编号": "NC-084",
        "启用": "Y",
    },
    {
        "验货员中文名": "许恒亮",
        "报告识别名": "Xu Hengliang",
        "Excel显示名称": "Xu Hengliang",
        "证书编号": "NC-085",
        "启用": "Y",
    },
    {
        "验货员中文名": "卓邓烨",
        "报告识别名": "Dengye Zhuo",
        "Excel显示名称": "Dengye Zhuo",
        "证书编号": "NC-086",
        "启用": "Y",
    },
    {
        "验货员中文名": "秦婉浓",
        "报告识别名": "Qin Wan Nong; Wannong Qin; QinWanNong; Qin WanNong",
        "Excel显示名称": "Wannong Qin",
        "证书编号": "NC-452",
        "启用": "Y",
    },
]

SUMMARY_HEADERS = [
    "FYQ",
    "Period",
    "QC Auditor Office",
    "QC Auditor",
    "Report no.",
    "KC",
    "Inspection Type",
    "Inspector Company",
    "Inspector",
    "Vendor QC Certificate NO.",
    "Vendor Name",
    "Vendor Code",
    "Factory Name",
    "Factory Code",
]
DEFAULT_QC_AUDITOR_OFFICE = "KAS SH"
DEFAULT_QC_AUDITOR = "RITA WANG"
OUTPUT_REPORT_SUFFIX = "抽查报告23.Report Spot Summary & Checklist-中文- 20251023.xlsx"
BLANK_ROW_STOP = 50
FIXED_FACTORY_AUDITOR_RULES = [
    {
        "factory_code": "F102694",
        "factory_name": "PRINTX GP (CAMBODIA) FACTORY",
        "inspector": "Gui zhongyang",
        "certificate_no": "SC-468",
        "source": "工厂固定规则",
    },
]

HEADER_FILL = PatternFill(fill_type="solid", fgColor="FFD9EAD3")
HEADER_FONT = Font(name="微软雅黑", size=10, bold=True)
DEFAULT_FONT = Font(name="微软雅黑", size=10)
CENTER_ALIGNMENT = Alignment(horizontal="center", vertical="center", wrap_text=True)
LEFT_ALIGNMENT = Alignment(horizontal="left", vertical="center", wrap_text=True)
THIN_SIDE = Side(style="thin", color="FFB7B7B7")
DEFAULT_BORDER = Border(left=THIN_SIDE, right=THIN_SIDE, top=THIN_SIDE, bottom=THIN_SIDE)


@dataclass
class InspectionSpotFillResult:
    workbook_bytes: bytes
    output_name: str
    report_count: int
    unresolved_auditors: list[dict[str, str]]
    records: list[dict[str, str]]


def clean_text(value: Any) -> str:
    if value is None:
        return ""
    text = str(value).replace("\u00a0", " ").strip()
    text = re.sub(r"[ \t\r\f\v]+", " ", text)
    if text.lower() in {"none", "null", "nan", "undefined"}:
        return ""
    return text


def _match_key(value: str) -> str:
    return re.sub(r"[^0-9a-z\u4e00-\u9fff]+", "", clean_text(value).lower())


def _enabled(value: Any) -> bool:
    text = clean_text(value).upper()
    return text not in {"N", "NO", "否", "停用", "FALSE", "0"}


def default_auditor_registry_rows() -> list[dict[str, str]]:
    return [dict(row) for row in DEFAULT_AUDITOR_ROWS]


def load_auditor_registry_rows(path: Path) -> list[dict[str, str]]:
    if not path.exists():
        return default_auditor_registry_rows()

    workbook = load_workbook(path, data_only=True, read_only=True)
    try:
        worksheet = workbook.active
        header_row = [clean_text(cell.value) for cell in next(worksheet.iter_rows(min_row=1, max_row=1))]
        index_by_header = {header: index for index, header in enumerate(header_row)}

        rows: list[dict[str, str]] = []
        blank_streak = 0
        for source_row in worksheet.iter_rows(min_row=2, values_only=True):
            row = {
                header: clean_text(source_row[index_by_header[header]])
                if header in index_by_header and index_by_header[header] < len(source_row)
                else ""
                for header in AUDITOR_REGISTRY_HEADERS
            }
            if not any(row.values()):
                blank_streak += 1
                if blank_streak >= BLANK_ROW_STOP:
                    break
                continue
            blank_streak = 0
            if not row["报告识别名"] and row["Excel显示名称"]:
                row["报告识别名"] = row["Excel显示名称"]
            if not row["启用"]:
                row["启用"] = "Y"
            rows.append(row)
    finally:
        workbook.close()

    return rows or default_auditor_registry_rows()


def save_auditor_registry_rows(path: Path, rows: list[dict[str, str]]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    workbook = Workbook()
    worksheet = workbook.active
    worksheet.title = "验货员编号维护"

    for column_index, header in enumerate(AUDITOR_REGISTRY_HEADERS, start=1):
        cell = worksheet.cell(row=1, column=column_index, value=header)
        cell.font = HEADER_FONT
        cell.fill = HEADER_FILL
        cell.alignment = CENTER_ALIGNMENT
        cell.border = DEFAULT_BORDER

    unique_rows: list[dict[str, str]] = []
    seen: set[tuple[str, str, str]] = set()
    for row in rows:
        normalized = {
            "验货员中文名": clean_text(row.get("验货员中文名")),
            "报告识别名": clean_text(row.get("报告识别名")),
            "Excel显示名称": clean_text(row.get("Excel显示名称")),
            "证书编号": clean_text(row.get("证书编号")),
            "启用": clean_text(row.get("启用")) or "Y",
        }
        if not any(normalized.values()):
            continue
        key = (
            _match_key(normalized["报告识别名"]),
            _match_key(normalized["Excel显示名称"]),
            normalized["证书编号"].upper(),
        )
        if key in seen:
            continue
        seen.add(key)
        unique_rows.append(normalized)

    for row_index, row in enumerate(unique_rows, start=2):
        for column_index, header in enumerate(AUDITOR_REGISTRY_HEADERS, start=1):
            cell = worksheet.cell(row=row_index, column=column_index, value=row[header])
            cell.font = DEFAULT_FONT
            cell.alignment = LEFT_ALIGNMENT if column_index in {1, 2, 3} else CENTER_ALIGNMENT
            cell.border = DEFAULT_BORDER

    widths = {
        "A": 16,
        "B": 42,
        "C": 22,
        "D": 16,
        "E": 10,
    }
    for column, width in widths.items():
        worksheet.column_dimensions[column].width = width
    worksheet.freeze_panes = "A2"
    workbook.save(path)


def auditor_registry_stats(rows: list[dict[str, str]]) -> dict[str, int]:
    effective_rows = [row for row in rows if any(clean_text(row.get(header)) for header in AUDITOR_REGISTRY_HEADERS)]
    active = sum(1 for row in effective_rows if _enabled(row.get("启用")))
    pending = sum(
        1
        for row in effective_rows
        if _enabled(row.get("启用"))
        and (not clean_text(row.get("报告识别名")) or not clean_text(row.get("证书编号")))
    )
    return {
        "total": len(effective_rows),
        "active": active,
        "pending": pending,
    }


def _read_pdf_text(path: Path, max_pages: int = 3) -> str:
    pdftotext = shutil.which("pdftotext")
    if pdftotext:
        try:
            completed = subprocess.run(
                [
                    pdftotext,
                    "-f",
                    "1",
                    "-l",
                    str(max_pages),
                    "-layout",
                    "-enc",
                    "UTF-8",
                    str(path),
                    "-",
                ],
                check=False,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                timeout=45,
            )
            if completed.returncode == 0:
                return completed.stdout.decode("utf-8", errors="ignore")
        except Exception:
            pass

    from pypdf import PdfReader

    reader = PdfReader(str(path))
    return "\n".join(page.extract_text() or "" for page in reader.pages[:max_pages])


def _first_match(pattern: str, text: str, flags: int = 0) -> str:
    match = re.search(pattern, text, flags)
    if not match:
        return ""
    return clean_text(match.group(1))


def _ordered_unique(values: list[str]) -> list[str]:
    seen: set[str] = set()
    result: list[str] = []
    for value in values:
        text = clean_text(value)
        if not text or text in seen:
            continue
        seen.add(text)
        result.append(text)
    return result


def _factory_key(value: dict[str, str]) -> str:
    factory_code = clean_text(value.get("factory_code")).upper()
    if factory_code:
        return f"code:{factory_code}"
    factory_name = _match_key(str(value.get("factory_name") or ""))
    if factory_name:
        return f"name:{factory_name}"
    return ""


def _auditor_key(inspector: str, certificate_no: str) -> str:
    return f"{clean_text(inspector)}|{clean_text(certificate_no).upper()}"


def _fixed_factory_auditor(record: dict[str, str]) -> dict[str, str] | None:
    factory_code = clean_text(record.get("factory_code")).upper()
    factory_name_key = _match_key(str(record.get("factory_name") or ""))
    for rule in FIXED_FACTORY_AUDITOR_RULES:
        rule_code = clean_text(rule.get("factory_code")).upper()
        rule_name_key = _match_key(str(rule.get("factory_name") or ""))
        if (rule_code and factory_code == rule_code) or (rule_name_key and factory_name_key == rule_name_key):
            return dict(rule)
    return None


def _add_factory_auditor_candidate(
    factory_map: dict[str, dict[str, dict[str, str]]],
    *,
    factory_code: str,
    factory_name: str,
    inspector: str,
    certificate_no: str,
    source: str,
) -> None:
    candidate = {
        "factory_code": clean_text(factory_code).upper(),
        "factory_name": clean_text(factory_name),
        "inspector": clean_text(inspector),
        "certificate_no": clean_text(certificate_no),
        "source": clean_text(source),
    }
    if not candidate["inspector"] or not candidate["certificate_no"]:
        return
    key = _factory_key(candidate)
    if not key:
        return
    factory_map.setdefault(key, {})[_auditor_key(candidate["inspector"], candidate["certificate_no"])] = candidate


def _build_factory_auditor_map(
    records: list[dict[str, str]],
    factory_auditor_rows: list[dict[str, str]] | None,
) -> dict[str, dict[str, dict[str, str]]]:
    factory_map: dict[str, dict[str, dict[str, str]]] = {}
    for row in factory_auditor_rows or []:
        _add_factory_auditor_candidate(
            factory_map,
            factory_code=str(row.get("factory_code") or row.get("Factory Code") or row.get("工厂编号") or ""),
            factory_name=str(row.get("factory_name") or row.get("Factory Name") or row.get("工厂名称") or ""),
            inspector=str(row.get("inspector") or row.get("Inspector") or row.get("验货员") or ""),
            certificate_no=str(row.get("certificate_no") or row.get("Vendor QC Certificate NO.") or row.get("证书编号") or ""),
            source=str(row.get("source") or "历史工厂绑定"),
        )

    for record in records:
        _add_factory_auditor_candidate(
            factory_map,
            factory_code=record.get("factory_code", ""),
            factory_name=record.get("factory_name", ""),
            inspector=record.get("inspector", ""),
            certificate_no=record.get("certificate_no", ""),
            source="本批次PDF姓名匹配",
        )
    return factory_map


def _candidate_label(candidate: dict[str, str]) -> str:
    label = f"{candidate.get('inspector', '')} / {candidate.get('certificate_no', '')}".strip(" /")
    source = clean_text(candidate.get("source"))
    return f"{label}（{source}）" if source else label


def _apply_factory_auditor_inference(
    records: list[dict[str, str]],
    factory_auditor_rows: list[dict[str, str]] | None,
) -> None:
    factory_map = _build_factory_auditor_map(records, factory_auditor_rows)
    for record in records:
        fixed_auditor = _fixed_factory_auditor(record)
        if fixed_auditor:
            record["factory_auditor_candidates"] = _candidate_label(fixed_auditor)
            record["inspector"] = fixed_auditor["inspector"]
            record["certificate_no"] = fixed_auditor["certificate_no"]
            record["inspector_source"] = fixed_auditor.get("source", "工厂固定规则")
            continue
        if record.get("inspector") and record.get("certificate_no"):
            record["inspector_source"] = "PDF姓名匹配"
            continue
        candidates = sorted(
            factory_map.get(_factory_key(record), {}).values(),
            key=lambda item: (item.get("inspector", ""), item.get("certificate_no", "")),
        )
        record["factory_auditor_candidates"] = "；".join(_candidate_label(candidate) for candidate in candidates)
        if len(candidates) == 1:
            record["inspector"] = candidates[0]["inspector"]
            record["certificate_no"] = candidates[0]["certificate_no"]
            record["inspector_source"] = "按工厂反推"


def _parse_vendor_factory(text: str) -> tuple[str, str, str, str]:
    normalized = re.sub(r"[ \t]+", " ", text)
    match = re.search(
        r"(V\d{6})\s*-\s*(.*?)\s+([A-Z]\d{6})\s*-\s*(.*?)\s+C\d{6}\s*-\s*",
        normalized,
        flags=re.IGNORECASE | re.DOTALL,
    )
    if not match:
        return "", "", "", ""
    vendor_code = clean_text(match.group(1)).upper()
    vendor_name = clean_text(match.group(2))
    factory_code = clean_text(match.group(3)).upper()
    factory_name = clean_text(match.group(4))
    return vendor_name, vendor_code, factory_name, factory_code


def _parse_header(text: str) -> tuple[str, str, str]:
    compact = "\n".join(clean_text(line) for line in text.splitlines() if clean_text(line))
    report_no = _first_match(r"(QCR\d{4}-\d{6})", compact, re.IGNORECASE).upper()
    inspection_date = ""
    if report_no:
        inspection_date = _first_match(
            rf"{re.escape(report_no)}.{{0,140}}?(\d{{2}}/\d{{2}}/\d{{4}})",
            compact,
            re.IGNORECASE | re.DOTALL,
        )
    if not inspection_date:
        inspection_date = _first_match(r"\b(\d{2}/\d{2}/\d{4})\b", compact)
    for inspection_type in (
        "Self-Inspection",
        "Final Random Inspection",
        "Final Inspection",
        "Virtual Inspection",
        "During Production Inspection",
        "Initial Production Inspection",
    ):
        if re.search(re.escape(inspection_type), compact, re.IGNORECASE):
            return report_no, inspection_date, inspection_type
    return report_no, inspection_date, ""


def _parse_item_numbers(text: str) -> list[str]:
    segment = text
    shipment_match = re.search(r"Shipment Items(.+?)(?:Total Actual Qty:|AQL Info)", text, re.S | re.I)
    if shipment_match:
        segment = shipment_match.group(1)

    keycodes: list[str] = []
    for line in segment.splitlines():
        match = re.search(
            r"^\s*\d{8}\s+\d{8}\s+\d{2}/\d{2}/\d{4}\s+\S+\s+(\d{8})\b",
            line,
        )
        if match:
            keycodes.append(match.group(1))
    if keycodes:
        return _ordered_unique(keycodes)

    # Fallback for text extraction layouts that collapse leading columns, but still
    # keep "date / item no. / keycode" in sequence.
    keycodes = re.findall(r"\d{2}/\d{2}/\d{4}\s+\S+\s+(\d{8})\b", segment)
    if keycodes:
        return _ordered_unique(keycodes)

    return _ordered_unique(re.findall(r"\b(\d{8})\b", segment))


def _parse_qrb_comment(text: str) -> str:
    match = re.search(r"QRB Comment\s*(.+?)\s*Defect Details", text, re.S | re.I)
    if not match:
        return ""
    return clean_text(" ".join(line.strip() for line in match.group(1).splitlines() if line.strip()))


def _parse_inspection_office(text: str) -> str:
    for line in text.splitlines():
        if re.search(r"KAS\s+(?:Dongguan|Shanghai|India)\s*-\s*GM", line, re.I):
            return clean_text(re.search(r"(KAS\s+(?:Dongguan|Shanghai|India)\s*-\s*GM)", line, re.I).group(1))
    return ""


def _auditor_candidates(row: dict[str, str]) -> list[str]:
    candidates: list[str] = []
    for field in ("报告识别名", "Excel显示名称", "验货员中文名"):
        value = clean_text(row.get(field))
        if not value:
            continue
        candidates.extend(part.strip() for part in re.split(r"[;；,/，、\n]+", value) if part.strip())
    return _ordered_unique(candidates)


def match_auditor(qrb_comment: str, rows: list[dict[str, str]]) -> tuple[str, str]:
    qrb_key = _match_key(qrb_comment)
    if not qrb_key:
        return "", ""
    best_match: tuple[int, str, str] | None = None
    for row in rows:
        if not _enabled(row.get("启用")):
            continue
        display_name = clean_text(row.get("Excel显示名称")) or clean_text(row.get("报告识别名"))
        certificate_no = clean_text(row.get("证书编号"))
        if not display_name or not certificate_no:
            continue
        for candidate in _auditor_candidates(row):
            candidate_key = _match_key(candidate)
            if not candidate_key or candidate_key not in qrb_key:
                continue
            score = len(candidate_key)
            if best_match is None or score > best_match[0]:
                best_match = (score, display_name, certificate_no)
    if not best_match:
        return "", ""
    return best_match[1], best_match[2]


def extract_inspection_spot_record(path: Path, auditor_rows: list[dict[str, str]]) -> dict[str, str]:
    text = _read_pdf_text(path)
    report_no, inspection_date, inspection_type = _parse_header(text)
    vendor_name, vendor_code, factory_name, factory_code = _parse_vendor_factory(text)
    item_numbers = _parse_item_numbers(text)
    qrb_comment = _parse_qrb_comment(text)
    inspector, certificate_no = match_auditor(qrb_comment, auditor_rows)

    if not inspection_type:
        inspection_type = "Self-Inspection" if "Self-Inspection" in text else ""
    inspector_company = ""
    if inspection_type == "Self-Inspection":
        inspector_company = "Vendor Self-Inspection QC"
    else:
        inspector_company = _parse_inspection_office(text)

    return {
        "source_file": path.name,
        "report_no": report_no,
        "inspection_date": inspection_date,
        "kc": "\n".join(item_numbers),
        "inspection_type": inspection_type,
        "inspector_company": inspector_company,
        "inspector": inspector,
        "certificate_no": certificate_no,
        "vendor_name": vendor_name,
        "vendor_code": vendor_code,
        "factory_name": factory_name,
        "factory_code": factory_code,
        "qrb_comment": qrb_comment,
    }


def _copy_row_style(worksheet, source_row: int, target_row: int, max_column: int = 32) -> None:
    if target_row == source_row:
        return
    worksheet.row_dimensions[target_row].height = worksheet.row_dimensions[source_row].height
    for column in range(1, max_column + 1):
        source = worksheet.cell(source_row, column)
        target = worksheet.cell(target_row, column)
        if source.has_style:
            target._style = copy(source._style)
        if source.number_format:
            target.number_format = source.number_format
        if source.alignment:
            target.alignment = copy(source.alignment)
        if source.font:
            target.font = copy(source.font)
        if source.fill:
            target.fill = copy(source.fill)
        if source.border:
            target.border = copy(source.border)


def _unhide_workbook(workbook) -> None:
    for worksheet in workbook.worksheets:
        worksheet.sheet_state = "visible"
        for row_dimension in worksheet.row_dimensions.values():
            row_dimension.hidden = False
            if row_dimension.height == 0:
                row_dimension.height = None
        for column_dimension in worksheet.column_dimensions.values():
            column_dimension.hidden = False
            if column_dimension.width == 0:
                column_dimension.width = 12


def _keep_summary_and_checklist_sheets(workbook) -> None:
    checklist_title = next(
        (
            title
            for title in workbook.sheetnames
            if title != "Summary" and "checklist" in title.lower()
        ),
        "",
    )
    if not checklist_title:
        raise ValueError("模板里没有找到 Checklist 工作表。")

    keep_titles = {"Summary", checklist_title}
    for worksheet in list(workbook.worksheets):
        if worksheet.title not in keep_titles:
            workbook.remove(worksheet)

    for worksheet in workbook.worksheets:
        worksheet.sheet_state = "visible"


def _clear_summary_rows(worksheet, start_row: int, end_row: int) -> None:
    for row in range(start_row, end_row + 1):
        for column in range(1, 33):
            worksheet.cell(row=row, column=column).value = None


def _missing_auditor_instruction(record: dict[str, str]) -> str:
    qrb_comment = str(record.get("qrb_comment") or "")
    comment = clean_text(qrb_comment)
    factory_code = clean_text(record.get("factory_code"))
    factory_name = clean_text(record.get("factory_name"))
    factory_label = " / ".join(value for value in (factory_code, factory_name) if value)
    candidates = clean_text(record.get("factory_auditor_candidates"))
    base = "到“验货员编号维护”里补齐：报告识别名、Excel显示名称、证书编号，并保持启用为Y。"
    if candidates:
        return f"该工厂{f'（{factory_label}）' if factory_label else ''}出现多个可用验货员：{candidates}。请人工确认本报告对应哪一个；如QRB Comment是编号或别名，把它补到正确验货员的报告识别名。"
    if factory_label:
        factory_note = f"本批次和历史记录里没有找到工厂“{factory_label}”的唯一验货员绑定。"
    else:
        factory_note = "PDF没有抓到可用于反推的工厂信息。"
    if not comment:
        return f"{factory_note} PDF也没有抓到可用的QRB Comment。请人工确认这份报告对应的验货员后，{base}"
    if re.fullmatch(r"\d{1,3}/\d{2,4}", comment):
        return f"{factory_note} PDF里只抓到编号“{comment}”，没有验货员姓名。请先确认这个编号对应哪个验货员，再{base}"
    return f"{factory_note} 把PDF中这个名字或别名加入“报告识别名”，并补齐Excel显示名称和证书编号。QRB Comment：{comment}"


def _date_from_dmy(value: str) -> date | None:
    match = re.fullmatch(r"(\d{2})/(\d{2})/(\d{4})", clean_text(value))
    if not match:
        return None
    try:
        return date(int(match.group(3)), int(match.group(2)), int(match.group(1)))
    except ValueError:
        return None


def _fiscal_period_from_month(month: int) -> str:
    if month >= 7:
        period = month - 6
    else:
        period = month + 6
    return f"P{period:02d}"


def _fyq_from_date(value: date) -> str:
    fiscal_year = value.year + 1 if value.month >= 7 else value.year
    return f"F{fiscal_year % 100:02d}"


def _infer_period_from_filename(path: Path) -> str:
    match = re.search(r"(\d{1,2})月", path.name)
    if not match:
        return ""
    month = int(match.group(1))
    if not 1 <= month <= 12:
        return ""
    return _fiscal_period_from_month(month)


def _infer_fiscal_defaults(records: list[dict[str, str]], template_path: Path) -> dict[str, str]:
    for record in records:
        inspection_date = _date_from_dmy(str(record.get("inspection_date") or ""))
        if inspection_date is not None:
            return {
                "fyq": _fyq_from_date(inspection_date),
                "period": _fiscal_period_from_month(inspection_date.month),
            }
    return {
        "fyq": "",
        "period": _infer_period_from_filename(template_path),
    }


def _output_name(template_path: Path, records: list[dict[str, str]]) -> str:
    for record in records:
        inspection_date = _date_from_dmy(str(record.get("inspection_date") or ""))
        if inspection_date is not None:
            return f"{inspection_date.month}月{OUTPUT_REPORT_SUFFIX}"

    match = re.search(r"(\d{1,2})月", template_path.name)
    if match:
        month = int(match.group(1))
        if 1 <= month <= 12:
            return f"{month}月{OUTPUT_REPORT_SUFFIX}"

    return OUTPUT_REPORT_SUFFIX


def build_inspection_spot_report_workbook_bytes(
    template_path: Path,
    pdf_paths: list[Path],
    auditor_rows: list[dict[str, str]],
    factory_auditor_rows: list[dict[str, str]] | None = None,
    *,
    fyq: str = "",
    period: str = "",
    qc_auditor_office: str = "",
    qc_auditor: str = "",
) -> InspectionSpotFillResult:
    workbook = load_workbook(template_path)
    if "Summary" not in workbook.sheetnames:
        raise ValueError("模板里没有找到 Summary 工作表。")
    worksheet = workbook["Summary"]
    _unhide_workbook(workbook)

    records = [extract_inspection_spot_record(path, auditor_rows) for path in sorted(pdf_paths, key=lambda item: item.name)]
    if not records:
        raise ValueError("没有可处理的 QCR PDF。")
    _apply_factory_auditor_inference(records, factory_auditor_rows)

    start_row = 4
    target_end_row = start_row + len(records) - 1
    clear_end_row = max(worksheet.max_row, target_end_row)
    if target_end_row > worksheet.max_row:
        for row in range(worksheet.max_row + 1, target_end_row + 1):
            _copy_row_style(worksheet, start_row, row)

    template_defaults = {
        "fyq": clean_text(worksheet.cell(start_row, 1).value),
        "period": clean_text(worksheet.cell(start_row, 2).value),
        "qc_auditor_office": clean_text(worksheet.cell(start_row, 3).value),
        "qc_auditor": clean_text(worksheet.cell(start_row, 4).value),
    }
    inferred_defaults = _infer_fiscal_defaults(records, template_path)
    defaults = {
        "fyq": clean_text(fyq) or inferred_defaults["fyq"] or template_defaults["fyq"],
        "period": clean_text(period) or inferred_defaults["period"] or template_defaults["period"],
        "qc_auditor_office": clean_text(qc_auditor_office) or template_defaults["qc_auditor_office"] or DEFAULT_QC_AUDITOR_OFFICE,
        "qc_auditor": clean_text(qc_auditor) or template_defaults["qc_auditor"] or DEFAULT_QC_AUDITOR,
    }
    _clear_summary_rows(worksheet, start_row, clear_end_row)

    unresolved: list[dict[str, str]] = []
    for offset, record in enumerate(records):
        row = start_row + offset
        if row != start_row:
            _copy_row_style(worksheet, start_row, row)
        row_values = [
            defaults["fyq"],
            defaults["period"],
            defaults["qc_auditor_office"] or template_defaults["qc_auditor_office"],
            defaults["qc_auditor"] or template_defaults["qc_auditor"],
            record["report_no"],
            record["kc"],
            record["inspection_type"],
            record["inspector_company"],
            record["inspector"],
            record["certificate_no"],
            record["vendor_name"],
            record["vendor_code"],
            record["factory_name"],
            record["factory_code"],
        ]
        for column, value in enumerate(row_values, start=1):
            cell = worksheet.cell(row=row, column=column, value=value or None)
            if column in {6}:
                cell.alignment = copy(cell.alignment)
                cell.alignment = Alignment(
                    horizontal=cell.alignment.horizontal or "center",
                    vertical=cell.alignment.vertical or "center",
                    wrap_text=True,
                )
        for column in range(15, 33):
            worksheet.cell(row=row, column=column).value = None
        if not record["inspector"] or not record["certificate_no"]:
            unresolved.append(
                {
                    "report_no": record["report_no"],
                    "source_file": record["source_file"],
                    "summary_row": str(row),
                    "qrb_comment": record["qrb_comment"],
                    "factory_code": record["factory_code"],
                    "factory_name": record["factory_name"],
                    "factory_auditor_candidates": record.get("factory_auditor_candidates", ""),
                    "missing_fields": "Summary I列 Inspector / J列 Vendor QC Certificate NO.",
                    "instruction": _missing_auditor_instruction(record),
                }
            )

    _keep_summary_and_checklist_sheets(workbook)

    buffer = BytesIO()
    workbook.save(buffer)
    return InspectionSpotFillResult(
        workbook_bytes=buffer.getvalue(),
        output_name=_output_name(template_path, records),
        report_count=len(records),
        unresolved_auditors=unresolved,
        records=records,
    )
