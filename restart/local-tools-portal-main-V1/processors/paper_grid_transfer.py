from __future__ import annotations

from bisect import bisect_left
from copy import copy
from dataclasses import dataclass
from io import BytesIO
from pathlib import Path
import posixpath
import warnings
import zipfile
from xml.etree import ElementTree as ET

from openpyxl import load_workbook
from openpyxl.cell.cell import MergedCell
from openpyxl.formula.translate import Translator, TranslatorError
from openpyxl.styles import PatternFill
from openpyxl.utils import get_column_letter
from openpyxl.worksheet.dimensions import ColumnDimension, DimensionHolder, RowDimension


BOUNDARY_LABELS = ("基本信息", "主料信息", "配件信息", "装箱信息", "制作成本")
HEADER_VALUES = (
    "物料编号",
    "材料",
    "颜色",
    "幅宽",
    "总用量",
    "损耗",
    "实际用量",
    "单价",
    "小计",
    "部位名称",
    "长",
    "宽",
    "件数",
    "用量/m2",
    "备注",
)
EMPTY_TEXT_VALUES = {"", "0", "0%", "na", "n/a"}
INVISIBLE_TEXT_CHARACTERS = ("\u00a0", "\u3000", "\u200b", "\u202f", "\u2060", "\ufeff")
MAIN_MANUAL_INPUT_COLUMNS = (2, 3, 4, 5, 11, 12, 13, 14, 15, 16)
MAX_ARCHIVE_MEMBERS = 20_000
MAX_UNCOMPRESSED_BYTES = 250 * 1024 * 1024
CURRENCY_NUMBER_FORMAT = '"¥"#,##0.00_);[Red]\\("¥"#,##0.00\\)'
PACKAGE_RELATIONSHIP_NS = "http://schemas.openxmlformats.org/package/2006/relationships"
SPREADSHEET_NS = "http://schemas.openxmlformats.org/spreadsheetml/2006/main"
OFFICE_RELATIONSHIP_NS = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"
CONTENT_TYPES_NS = "http://schemas.openxmlformats.org/package/2006/content-types"

ET.register_namespace("", SPREADSHEET_NS)
ET.register_namespace("r", OFFICE_RELATIONSHIP_NS)


@dataclass(frozen=True)
class PaperGridTransferResult:
    workbook_bytes: bytes
    output_name: str
    removed_rows: int
    main_material_rows: int
    packaging_rows: int


def paper_grid_output_name(source_name: str) -> str:
    stem = Path(source_name or "转纸格").stem.strip() or "转纸格"
    return f"{stem}-新.xlsx"


def _validate_xlsx_package(path: Path) -> None:
    if path.suffix.lower() != ".xlsx":
        raise ValueError("只支持 .xlsx 格式的 Excel 文件。")
    if not zipfile.is_zipfile(path):
        raise ValueError("文件不是有效的 .xlsx 工作簿，请重新选择原始 Excel。")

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
        raise ValueError("文件不是有效的 .xlsx 工作簿，请重新选择原始 Excel。") from exc


def _is_effectively_empty(value: object) -> bool:
    if value is None:
        return True
    if isinstance(value, str):
        normalized = value
        for character in INVISIBLE_TEXT_CHARACTERS:
            normalized = normalized.replace(character, "")
        return normalized.strip().lower() in EMPTY_TEXT_VALUES
    if isinstance(value, (int, float)):
        return value == 0
    return False


def _rows_to_delete(cached_sheet) -> list[int]:
    rows: list[int] = []
    for row_index in range(1, cached_sheet.max_row + 1):
        values = (
            cached_sheet.cell(row=row_index, column=column_index).value
            for column_index in range(2, cached_sheet.max_column + 1)
        )
        if all(_is_effectively_empty(value) for value in values):
            rows.append(row_index)
    return rows


def _trailing_main_material_rows_to_delete(
    sheet,
    boundaries: dict[str, int],
) -> list[int]:
    first_data_row = boundaries["主料信息"] + 3
    last_data_row = boundaries["配件信息"] - 1
    last_used_row: int | None = None

    for row_index in range(first_data_row, last_data_row + 1):
        if any(
            not _is_effectively_empty(sheet.cell(row=row_index, column=column_index).value)
            for column_index in MAIN_MANUAL_INPUT_COLUMNS
        ):
            last_used_row = row_index

    first_unused_row = first_data_row if last_used_row is None else last_used_row + 1
    return list(range(first_unused_row, last_data_row + 1))


def _uses_formula_template(sheet, boundaries: dict[str, int]) -> bool:
    first_data_row = boundaries["主料信息"] + 3
    last_data_row = min(boundaries["配件信息"] - 1, first_data_row + 9)
    for row_index in range(first_data_row, last_data_row + 1):
        helper_formula = sheet.cell(row=row_index, column=1).value
        total_formula = sheet.cell(row=row_index, column=6).value
        if not (
            isinstance(helper_formula, str)
            and helper_formula.startswith("=")
            and isinstance(total_formula, str)
            and total_formula.startswith("=")
        ):
            continue
        upper_formula = total_formula.upper()
        if "SUMIF(" in upper_formula and "$A$" in upper_formula:
            return True
    return False


def _has_visible_text(value: object) -> bool:
    return isinstance(value, str) and not _is_effectively_empty(value)


def _new_row_index(old_row: int, deleted_rows: list[int]) -> int | None:
    position = bisect_left(deleted_rows, old_row)
    if position < len(deleted_rows) and deleted_rows[position] == old_row:
        return None
    return old_row - position


def _capture_formulas(sheet) -> dict[tuple[int, int], str]:
    formulas: dict[tuple[int, int], str] = {}
    for row in sheet.iter_rows():
        for cell in row:
            if cell.data_type == "f" and isinstance(cell.value, str):
                formulas[(cell.row, cell.column)] = cell.value
    return formulas


def _capture_merged_ranges(sheet) -> list[tuple[int, int, int, int]]:
    ranges = [
        (cell_range.min_row, cell_range.min_col, cell_range.max_row, cell_range.max_col)
        for cell_range in sheet.merged_cells.ranges
    ]
    for cell_range in list(sheet.merged_cells.ranges):
        sheet.unmerge_cells(str(cell_range))
    return ranges


def _capture_dimensions(sheet):
    row_dimensions = {index: copy(dimension) for index, dimension in sheet.row_dimensions.items()}
    column_dimensions = {
        key: copy(dimension) for key, dimension in sheet.column_dimensions.items()
    }
    return row_dimensions, column_dimensions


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


def _restore_column_dimensions(sheet, dimensions: dict[str, ColumnDimension]) -> None:
    sheet.column_dimensions = DimensionHolder(
        worksheet=sheet,
        default_factory=lambda: ColumnDimension(sheet),
    )
    for dimension in dimensions.values():
        old_min = int(dimension.min or 0)
        old_max = int(dimension.max or old_min)
        if old_max <= 1:
            continue
        new_min = max(1, old_min - 1)
        new_max = max(new_min, old_max - 1)
        restored = copy(dimension)
        restored.min = new_min
        restored.max = new_max
        restored.index = get_column_letter(new_min)
        restored.worksheet = sheet
        sheet.column_dimensions[restored.index] = restored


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
        surviving_columns = [
            old_column - 1
            for old_column in range(min_col, max_col + 1)
            if old_column > 1
        ]
        if not surviving_rows or not surviving_columns:
            continue
        new_min_row = min(surviving_rows)
        new_max_row = max(surviving_rows)
        new_min_col = min(surviving_columns)
        new_max_col = max(surviving_columns)
        if new_min_row == new_max_row and new_min_col == new_max_col:
            continue
        sheet.merge_cells(
            start_row=new_min_row,
            start_column=new_min_col,
            end_row=new_max_row,
            end_column=new_max_col,
        )


def _restore_formulas(
    sheet,
    formulas: dict[tuple[int, int], str],
    deleted_rows: list[int],
) -> None:
    for (old_row, old_column), formula in formulas.items():
        new_row = _new_row_index(old_row, deleted_rows)
        if new_row is None or old_column <= 1:
            continue
        old_coordinate = f"{get_column_letter(old_column)}{old_row}"
        new_coordinate = f"{get_column_letter(old_column - 1)}{new_row}"
        try:
            translated = Translator(formula, origin=old_coordinate).translate_formula(new_coordinate)
        except (TranslatorError, TypeError, ValueError):
            translated = formula
        sheet[new_coordinate] = translated


def _delete_leading_column_and_empty_rows(sheet, deleted_rows: list[int]) -> None:
    formulas = _capture_formulas(sheet)
    merged_ranges = _capture_merged_ranges(sheet)
    row_dimensions, column_dimensions = _capture_dimensions(sheet)

    sheet.delete_cols(1)
    for row_index in reversed(deleted_rows):
        sheet.delete_rows(row_index)

    _restore_row_dimensions(sheet, row_dimensions, deleted_rows)
    _restore_column_dimensions(sheet, column_dimensions)
    _restore_formulas(sheet, formulas, deleted_rows)
    _restore_merged_ranges(sheet, merged_ranges, deleted_rows)


def _find_boundary_rows(sheet, *, column: int = 1) -> dict[str, int]:
    found: dict[str, int] = {}
    for row_index in range(1, sheet.max_row + 1):
        value = sheet.cell(row=row_index, column=column).value
        if isinstance(value, str):
            label = value.strip()
            if label in BOUNDARY_LABELS and label not in found:
                found[label] = row_index
    missing = [label for label in BOUNDARY_LABELS if label not in found]
    if missing:
        raise ValueError(f"第一个工作表缺少分区标记：{'、'.join(missing)}。")
    if [found[label] for label in BOUNDARY_LABELS] != sorted(found.values()):
        raise ValueError("工作表分区顺序异常，应依次为基本信息、主料信息、配件信息、装箱信息、制作成本。")
    return found


def _resolved_package_target(relationship_path: str, target: str) -> str:
    base_dir = posixpath.dirname(posixpath.dirname(relationship_path))
    return posixpath.normpath(posixpath.join(base_dir, target))


def _worksheet_path_from_relationships(relationship_path: str) -> str:
    directory = posixpath.dirname(posixpath.dirname(relationship_path))
    filename = posixpath.basename(relationship_path)
    if filename.endswith(".rels"):
        filename = filename[:-5]
    return posixpath.join(directory, filename)


def _next_relationship_id(used_ids: set[str]) -> str:
    index = 1
    while f"rId{index}" in used_ids:
        index += 1
    return f"rId{index}"


def _preserve_unsupported_drawings(source_path: Path, generated_bytes: bytes) -> bytes:
    with zipfile.ZipFile(source_path) as source, zipfile.ZipFile(BytesIO(generated_bytes)) as generated:
        source_names = set(source.namelist())
        generated_names = set(generated.namelist())
        unsupported_media = {
            name
            for name in source_names
            if name.lower().startswith("xl/media/") and name.lower().endswith((".emf", ".wmf"))
        }
        if not unsupported_media:
            return generated_bytes

        preserved_drawings: set[str] = set()
        preserved_parts: set[str] = set(unsupported_media)
        for relationship_path in source_names:
            if not (
                relationship_path.startswith("xl/drawings/_rels/")
                and relationship_path.endswith(".rels")
            ):
                continue
            root = ET.fromstring(source.read(relationship_path))
            targets = {
                _resolved_package_target(relationship_path, relationship.get("Target", ""))
                for relationship in root
            }
            if not targets.intersection(unsupported_media):
                continue
            drawing_path = _worksheet_path_from_relationships(relationship_path)
            preserved_drawings.add(drawing_path)
            preserved_parts.add(relationship_path)
            preserved_parts.add(drawing_path)
            preserved_parts.update(target for target in targets if target in source_names)

        if not preserved_drawings:
            return generated_bytes

        output_parts = {name: generated.read(name) for name in generated_names}
        output_infos = {name: generated.getinfo(name) for name in generated_names}
        for part_name in preserved_parts:
            if part_name in source_names:
                output_parts[part_name] = source.read(part_name)
                output_infos[part_name] = source.getinfo(part_name)

        for relationship_path in source_names:
            if not (
                relationship_path.startswith("xl/worksheets/_rels/")
                and relationship_path.endswith(".rels")
            ):
                continue
            source_relationships = ET.fromstring(source.read(relationship_path))
            drawing_relationships = [
                relationship
                for relationship in source_relationships
                if relationship.get("Type", "").endswith("/drawing")
                and _resolved_package_target(
                    relationship_path,
                    relationship.get("Target", ""),
                )
                in preserved_drawings
            ]
            if not drawing_relationships:
                continue

            if relationship_path in output_parts:
                generated_relationships = ET.fromstring(output_parts[relationship_path])
            else:
                generated_relationships = ET.Element(
                    f"{{{PACKAGE_RELATIONSHIP_NS}}}Relationships"
                )
            used_ids = {
                relationship.get("Id", "")
                for relationship in generated_relationships
                if relationship.get("Id")
            }

            worksheet_path = _worksheet_path_from_relationships(relationship_path)
            if worksheet_path not in source_names or worksheet_path not in output_parts:
                continue
            source_sheet = ET.fromstring(source.read(worksheet_path))
            generated_sheet = ET.fromstring(output_parts[worksheet_path])

            for source_relationship in drawing_relationships:
                source_id = source_relationship.get("Id", "")
                relationship_id = source_id
                if relationship_id in used_ids:
                    relationship_id = _next_relationship_id(used_ids)
                used_ids.add(relationship_id)
                relationship = ET.SubElement(
                    generated_relationships,
                    f"{{{PACKAGE_RELATIONSHIP_NS}}}Relationship",
                )
                relationship.attrib.update(source_relationship.attrib)
                relationship.set("Id", relationship_id)

                for drawing_element in source_sheet.findall(f"{{{SPREADSHEET_NS}}}drawing"):
                    if drawing_element.get(f"{{{OFFICE_RELATIONSHIP_NS}}}id") != source_id:
                        continue
                    restored_element = ET.fromstring(ET.tostring(drawing_element))
                    restored_element.set(f"{{{OFFICE_RELATIONSHIP_NS}}}id", relationship_id)
                    existing_drawings = generated_sheet.findall(f"{{{SPREADSHEET_NS}}}drawing")
                    for existing in existing_drawings:
                        generated_sheet.remove(existing)
                    extension_list = generated_sheet.find(f"{{{SPREADSHEET_NS}}}extLst")
                    if extension_list is None:
                        generated_sheet.append(restored_element)
                    else:
                        generated_sheet.insert(list(generated_sheet).index(extension_list), restored_element)

            output_parts[relationship_path] = ET.tostring(
                generated_relationships,
                encoding="utf-8",
                xml_declaration=True,
            )
            output_parts[worksheet_path] = ET.tostring(
                generated_sheet,
                encoding="utf-8",
                xml_declaration=True,
            )
            if relationship_path not in output_infos:
                output_infos[relationship_path] = source.getinfo(relationship_path)

        content_types_path = "[Content_Types].xml"
        source_types = ET.fromstring(source.read(content_types_path))
        generated_types = ET.fromstring(output_parts[content_types_path])
        existing_type_keys = {
            (element.tag, element.get("Extension", ""), element.get("PartName", ""))
            for element in generated_types
        }
        for element in source_types:
            extension = element.get("Extension", "").lower()
            part_name = element.get("PartName", "").lstrip("/")
            if extension not in {"emf", "wmf"} and part_name not in preserved_drawings:
                continue
            key = (element.tag, element.get("Extension", ""), element.get("PartName", ""))
            if key not in existing_type_keys:
                generated_types.append(ET.fromstring(ET.tostring(element)))
                existing_type_keys.add(key)
        output_parts[content_types_path] = ET.tostring(
            generated_types,
            encoding="utf-8",
            xml_declaration=True,
        )

        output = BytesIO()
        with zipfile.ZipFile(output, "w") as archive:
            for name in sorted(output_parts):
                info = output_infos.get(name)
                if info is None:
                    archive.writestr(name, output_parts[name], compress_type=zipfile.ZIP_DEFLATED)
                else:
                    archive.writestr(info, output_parts[name])
        return output.getvalue()


def _is_blank(value: object) -> bool:
    return value is None or (isinstance(value, str) and not value.strip())


def _fill_main_material_columns(sheet, boundaries: dict[str, int]) -> int:
    first_row = boundaries["主料信息"] + 1
    last_row = boundaries["配件信息"] - 1
    clear_fill = PatternFill(fill_type=None)

    for row_index in range(first_row, last_row + 1):
        for column_index in range(1, sheet.max_column + 1):
            sheet.cell(row=row_index, column=column_index).fill = copy(clear_fill)

        if _is_blank(sheet.cell(row=row_index, column=11).value):
            sheet.cell(row=row_index, column=11).value = 100
        if _is_blank(sheet.cell(row=row_index, column=12).value):
            sheet.cell(row=row_index, column=12).value = 100

        sheet.cell(row=row_index, column=14).value = (
            f"=IFERROR(K{row_index}*L{row_index}*M{row_index}/10000,0)"
        )
        sheet.cell(row=row_index, column=14).number_format = "0.000"

        total_usage = sheet.cell(row=row_index, column=5)
        loss = sheet.cell(row=row_index, column=6)
        loss.value = 0.05
        loss.number_format = "0%"
        total_usage.number_format = "0.000"
        if _is_blank(total_usage.value):
            sheet.cell(row=row_index, column=7).value = None
            sheet.cell(row=row_index, column=9).value = None
            continue

        if not _is_blank(sheet.cell(row=row_index, column=4).value):
            old_formula = str(total_usage.value)
            if old_formula.startswith("="):
                old_formula = old_formula[1:]
            total_usage.value = (
                f"=IFERROR(({old_formula})/(D{row_index}-3)*100,0)"
            )
        elif isinstance(total_usage.value, str) and total_usage.value.startswith("="):
            total_usage.value = f"=IFERROR({total_usage.value[1:]},0)"
        sheet.cell(row=row_index, column=7).value = (
            f'=IFERROR(IF(E{row_index}="",0,E{row_index}*(1+F{row_index})),0)'
        )
        sheet.cell(row=row_index, column=7).number_format = "0.000"

    return max(0, last_row - first_row + 1)


def _fill_formula_template_main_material_columns(
    sheet,
    boundaries: dict[str, int],
) -> int:
    header_row = boundaries["主料信息"] + 1
    first_data_row = header_row + 1
    last_data_row = boundaries["配件信息"] - 1
    clear_fill = PatternFill(fill_type=None)

    for row_index in range(header_row, last_data_row + 1):
        for column_index in range(6, 11):
            sheet.cell(row=row_index, column=column_index).fill = copy(clear_fill)

    group_starts = [
        row_index
        for row_index in range(first_data_row, last_data_row + 1)
        if _has_visible_text(sheet.cell(row=row_index, column=2).value)
    ]
    group_ends = {
        row_index: (
            group_starts[position + 1] - 1
            if position + 1 < len(group_starts)
            else last_data_row
        )
        for position, row_index in enumerate(group_starts)
    }

    for row_index in range(first_data_row, last_data_row + 1):
        if _is_blank(sheet.cell(row=row_index, column=11).value):
            sheet.cell(row=row_index, column=11).value = 100
        if _is_blank(sheet.cell(row=row_index, column=12).value):
            sheet.cell(row=row_index, column=12).value = 100

        sheet.cell(row=row_index, column=14).value = (
            f"=IFERROR(K{row_index}*L{row_index}*M{row_index}/10000,0)"
        )
        sheet.cell(row=row_index, column=14).number_format = "0.000"

        total_usage = sheet.cell(row=row_index, column=5)
        total_usage.number_format = "0.000"
        if row_index in group_ends:
            usage_formula = f"SUM(N{row_index}:N{group_ends[row_index]})"
            if _is_blank(sheet.cell(row=row_index, column=4).value):
                total_usage.value = f"=IFERROR({usage_formula},0)"
            else:
                total_usage.value = (
                    f"=IFERROR(({usage_formula})/(D{row_index}-3)*100,0)"
                )
        else:
            total_usage.value = None

        loss = sheet.cell(row=row_index, column=6)
        loss.value = 0.05
        loss.number_format = "0%"

        actual_usage = sheet.cell(row=row_index, column=7)
        actual_usage.value = (
            f'=IFERROR(IF(E{row_index}="",0,E{row_index}*(1+F{row_index})),0)'
        )
        actual_usage.number_format = "0.000"

        unit_price = sheet.cell(row=row_index, column=8)
        unit_price.value = f'=IFERROR(IF(E{row_index}="","",0),0)'

        subtotal = sheet.cell(row=row_index, column=9)
        subtotal.value = (
            f'=IFERROR(IF(H{row_index}="",0,G{row_index}*H{row_index}),0)'
        )

    return max(0, last_data_row - header_row + 1)


def _fill_packaging_columns(sheet, cached_sheet, boundaries: dict[str, int]) -> int:
    title_row = boundaries["装箱信息"] + 1
    first_row = title_row + 2
    last_row = boundaries["制作成本"] - 2

    for row_index in range(title_row, last_row + 1):
        target_cell = sheet.cell(row=row_index, column=7)
        if not isinstance(target_cell, MergedCell):
            source_value = cached_sheet.cell(row=row_index, column=8).value
            source_format = sheet.cell(row=row_index, column=8).number_format
            if isinstance(source_value, (int, float)) and any(
                symbol in source_format for symbol in ("¥", "$", "￥")
            ):
                source_value = round(source_value, 2)
            target_cell.value = source_value

    sheet.cell(row=title_row, column=8).value = "单价"
    sheet.cell(row=title_row, column=9).value = "小计"

    for row_index in range(first_row, last_row + 1):
        sheet.cell(row=row_index, column=8).value = (
            f"=((C{row_index}/100 + D{row_index}/100)*2 + 0.05)"
            f"*(D{row_index}/200 + E{row_index}/100 + 0.05)*G{row_index}"
        )
        sheet.cell(row=row_index, column=9).value = f"=H{row_index}/F{row_index}"

    return max(0, last_row - first_row + 1)


def _format_currency_columns(sheet, boundaries: dict[str, int]) -> None:
    first_row = boundaries["主料信息"] + 2
    last_row = boundaries["制作成本"] - 1
    for row_index in range(first_row, last_row + 1):
        sheet.cell(row=row_index, column=8).number_format = CURRENCY_NUMBER_FORMAT
        sheet.cell(row=row_index, column=9).number_format = CURRENCY_NUMBER_FORMAT


def _format_sheet(sheet, boundaries: dict[str, int]) -> None:
    for row in sheet.iter_rows():
        for cell in row:
            font = copy(cell.font)
            font.name = "微软雅黑"
            font.sz = 10
            cell.font = font
            alignment = copy(cell.alignment)
            alignment.horizontal = "center"
            alignment.vertical = "center"
            cell.alignment = alignment

    for column_index, value in enumerate(HEADER_VALUES, start=1):
        cell = sheet.cell(row=9, column=column_index)
        cell.value = value
        font = copy(cell.font)
        font.bold = True
        cell.font = font

    for row_index in (1, 2):
        for cell in sheet[row_index]:
            font = copy(cell.font)
            font.sz = 14
            cell.font = font

    for row_index in boundaries.values():
        for cell in sheet[row_index]:
            font = copy(cell.font)
            font.sz = 12
            cell.font = font


def transfer_paper_grid_workbook(
    source_path: str | Path,
    *,
    source_name: str | None = None,
) -> PaperGridTransferResult:
    path = Path(source_path)
    _validate_xlsx_package(path)

    try:
        with warnings.catch_warnings():
            warnings.filterwarnings(
                "ignore",
                message=".*image format is not supported.*",
                category=UserWarning,
                module="openpyxl.reader.drawings",
            )
            workbook = load_workbook(path, data_only=False)
            cached_workbook = load_workbook(path, data_only=True)
    except Exception as exc:
        raise ValueError(f"无法读取 Excel 工作簿：{exc}") from exc

    if not workbook.worksheets:
        raise ValueError("Excel 中没有可处理的工作表。")

    sheet = workbook.worksheets[0]
    cached_sheet = cached_workbook.worksheets[0]
    source_boundaries = _find_boundary_rows(sheet, column=2)
    uses_formula_template = _uses_formula_template(sheet, source_boundaries)

    deleted_rows = sorted(
        set(_rows_to_delete(cached_sheet))
        | set(_trailing_main_material_rows_to_delete(sheet, source_boundaries))
    )
    _delete_leading_column_and_empty_rows(sheet, deleted_rows)
    _delete_leading_column_and_empty_rows(cached_sheet, deleted_rows)

    boundaries = _find_boundary_rows(sheet)
    if uses_formula_template:
        main_material_rows = _fill_formula_template_main_material_columns(sheet, boundaries)
    else:
        main_material_rows = _fill_main_material_columns(sheet, boundaries)
    packaging_rows = _fill_packaging_columns(sheet, cached_sheet, boundaries)
    _format_currency_columns(sheet, boundaries)
    _format_sheet(sheet, boundaries)

    price_row = boundaries["制作成本"] - 1
    price_start = boundaries["主料信息"] + 1
    sheet.cell(row=price_row, column=9).value = f"=SUM(I{price_start}:I{price_row - 1})"
    merged_row = boundaries["制作成本"] + 2
    sheet.cell(row=merged_row, column=10).value = f"=I{price_row}"

    workbook.active = 0
    sheet.sheet_view.selection[0].activeCell = "A1"
    sheet.sheet_view.selection[0].sqref = "A1"
    workbook.calculation.calcMode = "auto"
    workbook.calculation.fullCalcOnLoad = True
    workbook.calculation.forceFullCalc = True

    output = BytesIO()
    workbook.save(output)
    workbook_bytes = _preserve_unsupported_drawings(path, output.getvalue())
    return PaperGridTransferResult(
        workbook_bytes=workbook_bytes,
        output_name=paper_grid_output_name(source_name or path.name),
        removed_rows=len(deleted_rows),
        main_material_rows=main_material_rows,
        packaging_rows=packaging_rows,
    )
