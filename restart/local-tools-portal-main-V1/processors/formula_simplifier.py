from __future__ import annotations

from copy import copy
from dataclasses import dataclass
from io import BytesIO
from pathlib import Path
import re
import zipfile

from openpyxl import load_workbook
from openpyxl.formula.tokenizer import Tokenizer
from openpyxl.formula.translate import Translator, TranslatorError
from openpyxl.utils import column_index_from_string, get_column_letter
from openpyxl.worksheet.dimensions import DimensionHolder, RowDimension


SECTION_LABELS = ("基本信息", "主料信息", "配件信息", "装箱信息", "制作成本")
MAX_ARCHIVE_MEMBERS = 20_000
MAX_UNCOMPRESSED_BYTES = 250 * 1024 * 1024
INVISIBLE_TEXT_CHARACTERS = ("\u00a0", "\u3000", "\u200b", "\u202f", "\u2060", "\ufeff")
CELL_REFERENCE_PATTERN = re.compile(
    r"(?<![A-Za-z0-9_.])(?P<column_absolute>\$?)(?P<column>[A-Z]{1,3})"
    r"(?P<row_absolute>\$?)(?P<row>[1-9][0-9]*)(?![A-Za-z0-9_])"
)


@dataclass(frozen=True)
class FormulaSimplifierResult:
    workbook_bytes: bytes
    output_name: str
    main_material_rows: int
    removed_main_rows: int


def formula_simplifier_output_name(source_name: str) -> str:
    stem = Path(source_name or "报价公式模板").stem.strip() or "报价公式模板"
    return f"{stem}-新.xlsx"


def _validate_workbook_package(path: Path) -> None:
    if path.suffix.lower() not in {".xlsx", ".xltx"}:
        raise ValueError("只支持 .xlsx 或 .xltx 格式的 Excel 文件。")
    if not zipfile.is_zipfile(path):
        raise ValueError("文件不是有效的 Excel 工作簿，请重新选择已完成的公式模板。")

    try:
        with zipfile.ZipFile(path) as archive:
            members = archive.infolist()
            if len(members) > MAX_ARCHIVE_MEMBERS:
                raise ValueError("工作簿包含的文件数量异常，已停止处理。")
            total_size = 0
            for member in members:
                member_path = Path(member.filename)
                if member.flag_bits & 0x1:
                    raise ValueError("暂不支持加密的 Excel 工作簿。")
                if member_path.is_absolute() or ".." in member_path.parts:
                    raise ValueError("工作簿内部路径异常，已停止处理。")
                total_size += member.file_size
                if total_size > MAX_UNCOMPRESSED_BYTES:
                    raise ValueError("工作簿解压后超过 250 MB，请拆分后再处理。")
    except zipfile.BadZipFile as exc:
        raise ValueError("文件不是有效的 Excel 工作簿，请重新选择已完成的公式模板。") from exc


def _display_text(value: object) -> str:
    text = str(value or "")
    for character in INVISIBLE_TEXT_CHARACTERS:
        text = text.replace(character, "")
    return text.strip()


def _is_present(value: object) -> bool:
    if value is None:
        return False
    if isinstance(value, str):
        return bool(_display_text(value))
    return True


def _is_formula(value: object) -> bool:
    return isinstance(value, str) and value.startswith("=")


def _find_sections(sheet) -> dict[str, int]:
    found: dict[str, int] = {}
    for row in range(1, sheet.max_row + 1):
        value = sheet.cell(row=row, column=1).value
        if isinstance(value, str):
            label = _display_text(value)
            if label in SECTION_LABELS and label not in found:
                found[label] = row
    missing = [label for label in SECTION_LABELS if label not in found]
    if missing:
        raise ValueError(f"报价主表缺少分区标记：{'、'.join(missing)}。")
    if [found[label] for label in SECTION_LABELS] != sorted(found.values()):
        raise ValueError("报价主表分区顺序异常，应依次为基本信息、主料信息、配件信息、装箱信息、制作成本。")
    return found


def _main_row_has_input(sheet, row: int) -> bool:
    # Formula columns E:I, N:O and Q are deliberately ignored.  A sub-part can
    # be valid with no material name on its row, so preserve J:M as well.
    return any(
        _is_present(sheet.cell(row=row, column=column).value)
        for column in (1, 2, 3, 4, 10, 11, 12, 13, 16)
    )


def _new_row_index(old_row: int, deleted_rows: list[int]) -> int | None:
    deleted_before = sum(1 for row in deleted_rows if row < old_row)
    if old_row in deleted_rows:
        return None
    return old_row - deleted_before


def _capture_formulas(sheet) -> dict[tuple[int, int], str]:
    return {
        (cell.row, cell.column): cell.value
        for row in sheet.iter_rows()
        for cell in row
        if _is_formula(cell.value)
    }


def _capture_merged_ranges(sheet) -> list[tuple[int, int, int, int]]:
    ranges = [
        (cell_range.min_row, cell_range.min_col, cell_range.max_row, cell_range.max_col)
        for cell_range in sheet.merged_cells.ranges
    ]
    for cell_range in list(sheet.merged_cells.ranges):
        sheet.unmerge_cells(str(cell_range))
    return ranges


def _restore_row_dimensions(sheet, dimensions: dict[int, RowDimension], deleted_rows: list[int]) -> None:
    sheet.row_dimensions = DimensionHolder(worksheet=sheet, default_factory=lambda: RowDimension(sheet))
    for old_index, dimension in dimensions.items():
        new_index = _new_row_index(int(old_index), deleted_rows)
        if new_index is None:
            continue
        restored = copy(dimension)
        restored.index = new_index
        restored.worksheet = sheet
        sheet.row_dimensions[new_index] = restored


def _restore_formulas(sheet, formulas: dict[tuple[int, int], str], deleted_rows: list[int]) -> None:
    for (old_row, old_column), formula in formulas.items():
        new_row = _new_row_index(old_row, deleted_rows)
        if new_row is None:
            continue
        old_coordinate = f"{get_column_letter(old_column)}{old_row}"
        new_coordinate = f"{get_column_letter(old_column)}{new_row}"
        try:
            translated = Translator(formula, origin=old_coordinate).translate_formula(new_coordinate)
        except (TranslatorError, TypeError, ValueError):
            translated = formula
        sheet[new_coordinate] = translated


def _restore_merged_ranges(
    sheet,
    ranges: list[tuple[int, int, int, int]],
    deleted_rows: list[int],
) -> None:
    for min_row, min_col, max_row, max_col in ranges:
        surviving_rows = [
            mapped
            for old_row in range(min_row, max_row + 1)
            if (mapped := _new_row_index(old_row, deleted_rows)) is not None
        ]
        if not surviving_rows:
            continue
        new_min_row = min(surviving_rows)
        new_max_row = max(surviving_rows)
        if new_min_row == new_max_row and min_col == max_col:
            continue
        sheet.merge_cells(
            start_row=new_min_row,
            start_column=min_col,
            end_row=new_max_row,
            end_column=max_col,
        )


def _remove_unused_main_rows(sheet, sections: dict[str, int]) -> list[int]:
    first_data_row = sections["主料信息"] + 2
    last_data_row = sections["配件信息"] - 1
    deleted_rows = [
        row
        for row in range(first_data_row, last_data_row + 1)
        if not _main_row_has_input(sheet, row)
    ]
    if len(deleted_rows) == last_data_row - first_data_row + 1:
        return []
    if not deleted_rows:
        return []

    formulas = _capture_formulas(sheet)
    merged_ranges = _capture_merged_ranges(sheet)
    row_dimensions = {index: copy(dimension) for index, dimension in sheet.row_dimensions.items()}
    for row in reversed(deleted_rows):
        sheet.delete_rows(row)
    _restore_row_dimensions(sheet, row_dimensions, deleted_rows)
    _restore_formulas(sheet, formulas, deleted_rows)
    _restore_merged_ranges(sheet, merged_ranges, deleted_rows)
    return deleted_rows


def _as_width(value: object) -> float | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        return float(value)
    return None


def _main_material_starts(sheet, first_row: int, last_row: int) -> list[int]:
    starts = [
        row
        for row in range(first_row, last_row + 1)
        if _is_present(sheet.cell(row=row, column=2).value)
    ]
    if not starts:
        raise ValueError("主料信息区没有可输出的已填写材料。")
    return starts


def _set_main_formulas(sheet, sections: dict[str, int]) -> int:
    first_data_row = sections["主料信息"] + 2
    last_data_row = sections["配件信息"] - 1
    starts = _main_material_starts(sheet, first_data_row, last_data_row)

    for position, start in enumerate(starts):
        end = starts[position + 1] - 1 if position + 1 < len(starts) else last_data_row
        width = _as_width(sheet.cell(row=start, column=4).value)

        for row in range(start, end + 1):
            # Loss is stored as a decimal (for example 0.05) and must always
            # be shown as a percentage after rows are removed and rebuilt.
            sheet.cell(row=row, column=6).number_format = "0%"
            length_present = _is_present(sheet.cell(row=row, column=11).value)
            part_width_present = _is_present(sheet.cell(row=row, column=12).value)
            pieces_present = _is_present(sheet.cell(row=row, column=13).value)

            if not pieces_present:
                sheet.cell(row=row, column=14).value = None
            elif width is not None and width > 3:
                sheet.cell(row=row, column=14).value = (
                    f"=K{row}*L{row}*M{row}/10000"
                    if length_present and part_width_present else None
                )
            elif length_present and part_width_present:
                sheet.cell(row=row, column=14).value = f"=K{row}*L{row}*M{row}/10000"
            elif length_present:
                sheet.cell(row=row, column=14).value = f"=K{row}*M{row}/100"
            else:
                sheet.cell(row=row, column=14).value = f"=M{row}"

            sheet.cell(row=row, column=15).value = (
                f"=N{row}/(D{start}-3)*100"
                if _is_formula(sheet.cell(row=row, column=14).value) and width is not None and width > 3
                else (f"=N{row}" if _is_formula(sheet.cell(row=row, column=14).value) else None)
            )

            if row != start:
                sheet.cell(row=row, column=5).value = None
                sheet.cell(row=row, column=6).value = None
                sheet.cell(row=row, column=7).value = None
                sheet.cell(row=row, column=8).value = None
                sheet.cell(row=row, column=9).value = None

        # One material can have several part rows.  Total usage is the sum of
        # their converted true usage; loss and cost belong only to this row.
        sheet.cell(row=start, column=5).value = f"=SUM(O{start}:O{end})"
        sheet.cell(row=start, column=7).value = f"=E{start}*(1+F{start})"
        if _is_formula(sheet.cell(row=start, column=8).value):
            sheet.cell(row=start, column=8).value = None
        sheet.cell(row=start, column=9).value = f"=G{start}*H{start}"
    return len(starts)


def _set_accessory_formulas(sheet, sections: dict[str, int]) -> None:
    first_row = sections["配件信息"] + 2
    last_row = sections["装箱信息"] - 1
    packaging_first_row = sections["装箱信息"] + 3
    packaging_last_row = sections["制作成本"] - 2
    carton_row = next(
        (
            row
            for row in range(packaging_first_row, packaging_last_row + 1)
            if _display_text(sheet.cell(row=row, column=2).value) == "纸箱"
        ),
        None,
    )
    for row in range(first_row, last_row + 1):
        material = _display_text(sheet.cell(row=row, column=2).value)
        if not material:
            continue
        sheet.cell(row=row, column=6).number_format = "0%"
        if material == "防伪标":
            sheet.cell(row=row, column=2).value = "防盗标"
            material = "防盗标"
        elif material == "防伪标（带印刷）":
            sheet.cell(row=row, column=2).value = "防盗标（带印刷）"
            material = "防盗标（带印刷）"
        if material == "透明胶带" and carton_row:
            if _is_formula(sheet.cell(row=row, column=5).value):
                sheet.cell(row=row, column=5).value = f"=(2*D{carton_row}+C{carton_row}+7*6)*2/100/F{carton_row}"
            if _is_formula(sheet.cell(row=row, column=6).value):
                sheet.cell(row=row, column=6).value = "=3%"
            if _is_formula(sheet.cell(row=row, column=8).value):
                sheet.cell(row=row, column=8).value = "=3.8/100"
        sheet.cell(row=row, column=7).value = f"=E{row}*(1+F{row})"
        sheet.cell(row=row, column=9).value = f"=G{row}*H{row}"


def _set_packaging_and_summary_formulas(sheet, sections: dict[str, int]) -> None:
    packaging_first_row = sections["装箱信息"] + 3
    material_total_row = sections["制作成本"] - 1
    packaging_last_row = material_total_row - 1
    cost_header_row = material_total_row + 1
    cost_rows_start = cost_header_row + 2
    cost_rows_end = sheet.max_row

    for row in range(packaging_first_row, packaging_last_row + 1):
        name = _display_text(sheet.cell(row=row, column=2).value)
        if name == "展示盒":
            sheet.cell(row=row, column=8).value = (
                f"=((C{row}/100+D{row}/100)*2+0.05)*(D{row}/200+E{row}/100+0.05)*G{row}"
            )
            sheet.cell(row=row, column=9).value = f"=H{row}/F{row}"
        elif name == "纸箱":
            sheet.cell(row=row, column=8).value = (
                f"=(C{row}/100+D{row}/100+0.08)*(D{row}/200+E{row}/100+0.04)*G{row}"
            )
            sheet.cell(row=row, column=9).value = f"=H{row}/F{row}"

    first_main_row = sections["主料信息"] + 2
    sheet.cell(row=material_total_row, column=9).value = f"=SUM(I{first_main_row}:I{packaging_last_row})"

    # The finished template has a short cost summary in H:J.  Keep the user's
    # manual labour rows untouched and make the derived rows direct formulas.
    label_to_row = {
        _display_text(sheet.cell(row=row, column=8).value): row
        for row in range(cost_rows_start, cost_rows_end + 1)
    }
    material_row = label_to_row.get("物料总成")
    freight_row = label_to_row.get("运费")
    labour_row = label_to_row.get("人工")
    quote_row = label_to_row.get("报价")
    subtotal_row = next(
        (
            row
            for row in range(cost_rows_start, cost_rows_end + 1)
            if _display_text(sheet.cell(row=row, column=1).value) == "小计"
        ),
        None,
    )
    carton_row = next(
        (
            row
            for row in range(packaging_first_row, packaging_last_row + 1)
            if _display_text(sheet.cell(row=row, column=2).value) == "纸箱"
        ),
        None,
    )
    if material_row:
        sheet.cell(row=material_row, column=10).value = f"=I{material_total_row}"
    if freight_row and carton_row:
        sheet.cell(row=freight_row, column=10).value = (
            f"=C{carton_row}*D{carton_row}*E{carton_row}/1000000/F{carton_row}*80"
        )
    if labour_row and subtotal_row:
        sheet.cell(row=labour_row, column=10).value = f"=B{subtotal_row}"
    if quote_row and material_row and freight_row and labour_row:
        sheet.cell(row=quote_row, column=10).value = (
            f"=1.1*SUM(J{material_row}:J{labour_row - 1})+2.2*J{labour_row}"
        )


def _keep_only_output_sheet(workbook, sheet) -> None:
    for candidate in list(workbook.worksheets):
        if candidate is not sheet:
            workbook.remove(candidate)


def _shift_formula_range_columns(value: str, *, start_column: int, count: int) -> str:
    end_column = start_column + count - 1

    def replace(match: re.Match[str]) -> str:
        column_index = column_index_from_string(match.group("column"))
        if start_column <= column_index <= end_column:
            raise ValueError("删除辅助列后仍有公式引用这些列，请检查报价模板。")
        if column_index > end_column:
            column_index -= count
        return (
            f"{match.group('column_absolute')}{get_column_letter(column_index)}"
            f"{match.group('row_absolute')}{match.group('row')}"
        )

    return CELL_REFERENCE_PATTERN.sub(replace, value)


def _rebase_formulas_before_column_delete(sheet, *, start_column: int, count: int) -> None:
    end_column = start_column + count - 1
    for row in sheet.iter_rows():
        for cell in row:
            if cell.column in range(start_column, end_column + 1) or not _is_formula(cell.value):
                continue
            tokenizer = Tokenizer(cell.value)
            for token in tokenizer.items:
                if token.type == "OPERAND" and token.subtype == "RANGE":
                    token.value = _shift_formula_range_columns(
                        token.value,
                        start_column=start_column,
                        count=count,
                    )
            cell.value = "=" + "".join(token.value for token in tokenizer.items)


def simplify_formula_workbook(source_path: Path, *, source_name: str | None = None) -> FormulaSimplifierResult:
    _validate_workbook_package(source_path)
    try:
        workbook = load_workbook(source_path, data_only=False)
    except Exception as exc:
        raise ValueError("无法读取 Excel 工作簿，请确认文件没有损坏。") from exc

    try:
        sheet = workbook["复合物料"] if "复合物料" in workbook.sheetnames else workbook.active
        sections = _find_sections(sheet)
        removed_rows = _remove_unused_main_rows(sheet, sections)
        sections = _find_sections(sheet)
        main_material_rows = _set_main_formulas(sheet, sections)
        _set_accessory_formulas(sheet, sections)
        _set_packaging_and_summary_formulas(sheet, sections)

        # Keep O as 真实用量 and P as 备注.  Only Q is a source helper column.
        sheet.cell(row=sections["主料信息"] + 1, column=15).value = "真实用量"
        sheet.cell(row=sections["主料信息"] + 1, column=16).value = "备注"
        _rebase_formulas_before_column_delete(sheet, start_column=17, count=1)
        sheet.delete_cols(17, 1)
        _keep_only_output_sheet(workbook, sheet)
        workbook.calculation.calcMode = "auto"
        workbook.calculation.fullCalcOnLoad = True
        workbook.calculation.forceFullCalc = True

        output = BytesIO()
        workbook.save(output)
    finally:
        workbook.close()

    return FormulaSimplifierResult(
        workbook_bytes=output.getvalue(),
        output_name=formula_simplifier_output_name(source_name or source_path.name),
        main_material_rows=main_material_rows,
        removed_main_rows=len(removed_rows),
    )
