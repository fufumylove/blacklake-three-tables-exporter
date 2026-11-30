"""Build completed BOMs and Kingdee product-import workbooks.

The current Kingdee product export is authoritative for existing codes and
five-digit continuation.  In particular, codes such as ``DA0102`` and
``EA0129`` are valid existing items, but do not participate in allocating the
next ``DA00024`` / ``EA00131`` style codes.
"""

from __future__ import annotations

import io
import re
from dataclasses import dataclass, replace
from datetime import date, datetime
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from pathlib import Path
from typing import Any, Callable, Iterable

from openpyxl import load_workbook

from .barcodes import barcode_sequence, product_barcode, shanghai_today


XLSX_MIMETYPE = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
PRODUCT_TEMPLATE_SHEET_NAME = "sheet1（名称勿改）"
PRODUCT_TEMPLATE_HEADER_ROW = 3
PRODUCT_TEMPLATE_DATA_START_ROW = 4
PRODUCT_TEMPLATE_PATH = (
    Path(__file__).resolve().parents[2] / "tool_library" / "data" / "金蝶商品导入模板.xlsx"
)
PRODUCT_TEMPLATE_REQUIRED_FIELDS = {
    "barcode",
    "barcode_unitid.name",
    "barcode_barcode",
    "price_barcode",
    "number",
    "name",
    "parent.name",
    "checktype",
    "model",
    "baseunitid.name",
    "ismulti_unit",
    "fixunit1.name",
    "coefficient1",
    "conversionunitid1.name",
    "purchaseunitid.name",
    "saleunitid.name",
    "storeunitid.name",
    "venderid.name",
    "kfperiodtype",
    "stockid.name",
    "spaceid.name",
    "costmethod",
    "auxunitid.name",
    "billauxunitmatchtype",
    "billauxunitid.name",
    "price_unitid.name",
    "price_purchaseprice",
    "remark",
}

SOURCE_HEADER_ALIASES = {
    "物料编码": ("物料编码", "编码"),
    "物料名称": ("物料名称", "名称"),
    "规格型号": ("规格型号", "规格"),
    "物料描述": ("物料描述", "描述"),
    "单位": ("单位",),
    "材料用量": ("材料用量",),
    "采购参考物料编码": (
        "采购参考物料编码",
        "参考物料编码",
        "参考商品编码",
        "采购参考材料",
        "参考材料",
        "对应材料",
        "相对应的材料",
        "对应物料",
        "参考",
    ),
}
CATALOG_HEADER_ALIASES = {
    "商品编码": ("商品编码",),
    "商品名称": ("商品名称",),
    "商品类别": ("商品类别", "商品类别.名称"),
    "规格型号": ("规格型号",),
    "计量单位": ("计量单位", "计量单位.名称"),
    "描述": ("描述",),
    "辅助单位1": ("固定单位1", "固定单位1.名称", "辅助单位1", "辅助单位1.名称"),
    "换算率1": ("换算系数1", "换算率1"),
    "换算单位1": ("换算单位1", "换算单位1.名称"),
    "辅助单位2": ("固定单位2", "固定单位2.名称", "辅助单位2", "辅助单位2.名称"),
    "换算率2": ("换算系数2", "换算率2"),
    "换算单位2": ("换算单位2", "换算单位2.名称"),
    "辅助单位3": ("固定单位3", "固定单位3.名称", "辅助单位3", "辅助单位3.名称"),
    "换算率3": ("换算系数3", "换算率3"),
    "换算单位3": ("换算单位3", "换算单位3.名称"),
}
PURCHASE_ORDER_HEADER_ALIASES = {
    "单据日期": ("单据日期",),
    "单据编号": ("单据编号",),
    "供应商": ("供应商",),
    "审核状态": ("审核状态",),
    "商品编码": ("商品编码",),
    "商品名称": ("商品名称",),
    "单位": ("单位",),
    "含税单价": ("含税单价",),
}

# Keep the two-character prefixes before their one-character counterparts.
CATEGORY_PREFIXES = (
    ("PP", "配件（PP）"),
    ("EA", "拉链（EA）"),
    ("EB", "拉头（EB）"),
    ("DA", "织带（DA）"),
    ("DB", "包边带（DB）"),
    ("DC", "松紧带（DC）"),
    ("DD", "魔术贴（DD）"),
    ("DE", "绳子及其他（DE）"),
    ("X", "洗标吊牌套卡彩卡（X）"),
    ("K", "外箱（K)"),
    ("S", "其他支出（S）"),
    ("F", "线（F）"),
    ("G", "包材（G）"),
    ("H", "纸板（H）"),
    ("M", "扣具（M）"),
    ("A", "面料（A)"),
    ("B", "棉（B）"),
    ("C", "衬里（C）"),
    ("P", "外协（P）"),
    ("D", "织带、绳子、松紧带、魔术贴（D）"),
    ("E", "拉链、拉头（E）"),
    ("Y", "生产工具（Y）"),
)
CATEGORY_BY_PREFIX = dict(CATEGORY_PREFIXES)
LINE_PREFIX = "F"
LINE_CATEGORY = CATEGORY_BY_PREFIX[LINE_PREFIX]
LINE_BASE_UNIT = "m"
LINE_AUXILIARY_UNIT = "pcs"
LINE_PCS_TO_METERS = 2730
SANDWICH_MESH_BASE_UNIT = "m"
SANDWICH_MESH_AUXILIARY_UNIT = "y"
SANDWICH_MESH_Y_TO_METERS = Decimal("0.9140")
PACKAGING_MULTI_UNIT_PREFIXES = frozenset({"G", "K"})
PACKAGING_BASE_UNIT = "pcs"
PACKAGING_AUXILIARY_UNIT = "个"
DEFAULT_WAREHOUSE = "原辅料仓"
DEFAULT_BIN = "B区"
DEFAULT_SHELF_LIFE_UNIT = "天"
DEFAULT_COST_METHOD = "移动平均法"
QILONG_SUPPLIER = "浙江奇龙塑胶有限公司"
NEWLONG_SUPPLIER = "东莞市新隆纺织有限公司"
DAMAHA_SUPPLIER = "上海大马哈服饰有限公司"
KAICHENG_SUPPLIER = "宁波凯诚线业有限公司"
YUYANG_SUPPLIER = "宁波市鄞州区邱隘宇洋服饰印花厂"
YONGFENG_SUPPLIER = "东钱湖度假区永峰印刷厂"
RONGYI_SUPPLIER = "宁波融怡印刷包装有限公司"
UNIT_ALIASES = {
    "m": "m",
    "pcs": "pcs",
    "kg": "kg",
    "g": "g",
    "米": "米",
    "个": "个",
    "件": "件",
    "公斤": "公斤",
    "卷": "卷",
    "套": "套",
    "箱": "箱",
}


class ProductImportConversionError(ValueError):
    """The uploaded product list or BOM cannot be safely converted."""


@dataclass(frozen=True)
class PriceEntry:
    """One Kingdee price sub-entry attached to a newly-created material."""

    unit: str
    purchase_price: Decimal


@dataclass(frozen=True)
class UnitConversion:
    """An explicit product-master relation such as ``1 y = 0.914 m``."""

    source_unit: str
    coefficient: Decimal
    target_unit: str


@dataclass(frozen=True)
class CatalogItem:
    code: str
    name: str
    category: str
    specification: str
    unit: str
    description: str
    unit_conversions: tuple[UnitConversion, ...]


@dataclass(frozen=True)
class ProductCatalog:
    items_by_code: dict[str, CatalogItem]
    next_numbers: dict[str, int]
    barcodes: frozenset[str] = frozenset()
    next_barcode_sequence: int | None = None
    has_barcode_details: bool = False

    @property
    def item_count(self) -> int:
        return len(self.items_by_code)


@dataclass(frozen=True)
class PurchaseOrderReference:
    code: str
    name: str
    supplier: str
    unit: str
    purchase_price: Decimal
    document_date: date
    document_number: str
    source_row: int


@dataclass(frozen=True)
class PurchaseOrderReferenceIndex:
    records_by_code: dict[str, tuple[PurchaseOrderReference, ...]]
    record_count: int
    latest_document_date: date

    @property
    def reference_count(self) -> int:
        return len(self.records_by_code)


@dataclass(frozen=True)
class BomMaterial:
    worksheet_title: str
    source_row: int
    code_column: int
    description_column: int | None
    code: str
    name: str
    specification: str
    description: str
    unit: str
    material_amount: Decimal | None
    purchase_reference_code: str


@dataclass(frozen=True)
class BomSource:
    metadata: dict[str, object]
    materials: tuple[BomMaterial, ...]


@dataclass(frozen=True)
class ProductImportConversionResult:
    completed_bom_name: str
    completed_bom_bytes: bytes
    import_template_name: str
    import_template_bytes: bytes
    newly_allocated_count: int
    line_multi_unit_count: int
    purchase_reference_fill_count: int
    barcode_count: int = 0


def clean_text(value: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, str):
        return value.replace("\u3000", " ").replace("\t", " ").strip()
    return str(value).strip()


def excel_string(value: Any) -> str:
    if isinstance(value, float) and value.is_integer():
        return str(int(value))
    return clean_text(value)


def normalize_label(value: Any) -> str:
    label = clean_text(value)
    if "#" in label:
        label = label.split("#", 1)[0]
    return (
        label.lstrip("*")
        .replace("（", "(")
        .replace("）", ")")
        .replace(" ", "")
    )


def normalize_unit(value: Any) -> str:
    unit = clean_text(value)
    if not unit:
        return ""
    return UNIT_ALIASES.get(unit.lower(), UNIT_ALIASES.get(unit, unit))


def normalize_material_amount(value: Any) -> Decimal | None:
    """Normalize an Excel material amount for exact printed-fabric matching."""

    text = clean_text(value).replace(",", "")
    if not text:
        return None
    try:
        return Decimal(text)
    except InvalidOperation:
        return None


def _decimal_value(value: Any) -> Decimal | None:
    text = clean_text(value).replace(",", "")
    if not text:
        return None
    try:
        return Decimal(text)
    except InvalidOperation:
        return None


def _excel_date(value: Any) -> date | None:
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    text = clean_text(value)
    if not text:
        return None
    for candidate in (text[:10], text):
        for pattern in ("%Y-%m-%d", "%Y/%m/%d", "%Y.%m.%d"):
            try:
                return datetime.strptime(candidate, pattern).date()
            except ValueError:
                continue
    return None


def _catalog_unit_conversions(values: tuple[object, ...], indexes: dict[str, int]) -> tuple[UnitConversion, ...]:
    conversions: list[UnitConversion] = []
    for number in range(1, 4):
        source_unit = normalize_unit(_optional_row_value(values, indexes, f"辅助单位{number}"))
        coefficient = _decimal_value(_optional_row_value(values, indexes, f"换算率{number}"))
        target_unit = normalize_unit(_optional_row_value(values, indexes, f"换算单位{number}"))
        if source_unit and coefficient is not None and coefficient > 0 and target_unit:
            conversions.append(
                UnitConversion(
                    source_unit=source_unit,
                    coefficient=coefficient,
                    target_unit=target_unit,
                )
            )
    return tuple(conversions)


def _find_header_indexes(row_values: Iterable[Any], aliases: dict[str, tuple[str, ...]], required: set[str]) -> dict[str, int]:
    normalized = {
        normalize_label(value): index
        for index, value in enumerate(row_values)
        if normalize_label(value)
    }
    indexes: dict[str, int] = {}
    missing: list[str] = []
    for field, field_aliases in aliases.items():
        index = next(
            (normalized[normalize_label(alias)] for alias in field_aliases if normalize_label(alias) in normalized),
            None,
        )
        if index is None:
            if field in required:
                missing.append(field)
        else:
            indexes[field] = index
    if missing:
        raise ProductImportConversionError(f"缺少必要列：{'、'.join(missing)}")
    return indexes


def _find_sheet_header(workbook, aliases: dict[str, tuple[str, ...]], required: set[str]):
    for worksheet in workbook.worksheets:
        for row_index, row in enumerate(worksheet.iter_rows(values_only=True), start=1):
            values = list(row)
            try:
                indexes = _find_header_indexes(values, aliases, required)
            except ProductImportConversionError:
                continue
            return worksheet, row_index, indexes
    required_text = "、".join(sorted(required))
    raise ProductImportConversionError(f"没有找到包含 {required_text} 的表头。")


def _optional_row_value(values: tuple[object, ...], indexes: dict[str, int], field: str) -> object | None:
    index = indexes.get(field)
    if index is None or index >= len(values):
        return None
    return values[index]


def read_product_catalog(path: Path) -> ProductCatalog:
    """Read a Kingdee product export in normal mode.

    Kingdee exports can contain an incorrect worksheet dimension of ``A1``;
    read-only mode would then silently return one cell.  Normal mode scans the
    actual cells and is intentionally used here.
    """

    workbook = load_workbook(path, data_only=True, read_only=False)
    try:
        worksheet, header_row, indexes = _find_sheet_header(
            workbook,
            CATALOG_HEADER_ALIASES,
            {"商品编码", "商品名称", "商品类别", "计量单位"},
        )
        items: dict[str, CatalogItem] = {}
        barcode_columns = {}
        for cell in worksheet[header_row]:
            header = clean_text(cell.value)
            field = header.rsplit("#", 1)[-1].strip()
            if field in {"barcode", "barcode_barcode", "price_barcode"} or header == "条形码":
                barcode_columns[cell.column - 1] = field
        has_barcode_details = "barcode_barcode" in barcode_columns.values()
        barcodes: set[str] = set()
        sequences: list[int] = []
        current_code = ""
        today = shanghai_today()
        for values in worksheet.iter_rows(min_row=header_row + 1, values_only=True):
            code = excel_string(values[indexes["商品编码"]] if indexes["商品编码"] < len(values) else None)
            if code:
                current_code = code
            # Detail continuation rows have no product code, but can contain
            # the largest allocated sequence (e.g. a secondary unit).
            for column in barcode_columns:
                barcode = excel_string(values[column] if column < len(values) else None)
                if barcode:
                    barcodes.add(barcode)
                    sequence = barcode_sequence(barcode, current_code, today)
                    if sequence is not None:
                        sequences.append(sequence)
            if not code:
                continue
            normalized_code = code.upper()
            if normalized_code in items:
                raise ProductImportConversionError(f"完整商品列表存在重复商品编码：{code}")
            items[normalized_code] = CatalogItem(
                code=code,
                name=clean_text(values[indexes["商品名称"]] if indexes["商品名称"] < len(values) else None),
                category=clean_text(values[indexes["商品类别"]] if indexes["商品类别"] < len(values) else None),
                specification=clean_text(_optional_row_value(values, indexes, "规格型号")),
                unit=normalize_unit(values[indexes["计量单位"]] if indexes["计量单位"] < len(values) else None),
                description=clean_text(_optional_row_value(values, indexes, "描述")),
                unit_conversions=_catalog_unit_conversions(values, indexes),
            )
    finally:
        workbook.close()

    if not items:
        raise ProductImportConversionError("完整商品列表没有可用的商品编码。")
    next_numbers = _next_numbers(items)
    return ProductCatalog(
        items_by_code=items,
        next_numbers=next_numbers,
        barcodes=frozenset(barcodes),
        next_barcode_sequence=max(sequences) + 1 if sequences else None,
        has_barcode_details=has_barcode_details,
    )


def read_purchase_order_references(path: Path) -> PurchaseOrderReferenceIndex:
    """Index approved, positive-price purchase lines by their exact item code.

    Kingdee leaves order-level cells blank on continuation rows.  Context is
    inherited only within the current non-empty document number; line prices
    are never inherited.
    """

    workbook = load_workbook(path, data_only=True, read_only=False)
    try:
        worksheet, header_row, indexes = _find_sheet_header(
            workbook,
            PURCHASE_ORDER_HEADER_ALIASES,
            set(PURCHASE_ORDER_HEADER_ALIASES),
        )
        records: dict[str, list[PurchaseOrderReference]] = {}
        current_document = ""
        context: dict[str, object] = {}
        valid_count = 0
        latest_document_date: date | None = None
        inherited_fields = ("单据日期", "供应商", "审核状态")

        for row_number, values in enumerate(
            worksheet.iter_rows(min_row=header_row + 1, values_only=True),
            start=header_row + 1,
        ):
            document_number = excel_string(_optional_row_value(values, indexes, "单据编号"))
            if document_number:
                current_document = document_number
                context = {"单据编号": document_number}
            if not current_document:
                continue
            for field in inherited_fields:
                value = _optional_row_value(values, indexes, field)
                if clean_text(value):
                    context[field] = value

            code = excel_string(_optional_row_value(values, indexes, "商品编码")).upper()
            name = clean_text(_optional_row_value(values, indexes, "商品名称"))
            supplier = clean_text(context.get("供应商"))
            audit_status = clean_text(context.get("审核状态"))
            unit = normalize_unit(_optional_row_value(values, indexes, "单位"))
            purchase_price = _decimal_value(_optional_row_value(values, indexes, "含税单价"))
            document_date = _excel_date(context.get("单据日期"))
            if not all((code, name, supplier, unit, document_date)):
                continue
            if audit_status != "已审核" or purchase_price is None or purchase_price <= 0:
                continue

            record = PurchaseOrderReference(
                code=code,
                name=name,
                supplier=supplier,
                unit=unit,
                purchase_price=purchase_price,
                document_date=document_date,
                document_number=current_document,
                source_row=row_number,
            )
            records.setdefault(code, []).append(record)
            valid_count += 1
            if latest_document_date is None or document_date > latest_document_date:
                latest_document_date = document_date
    finally:
        workbook.close()

    if not records or latest_document_date is None:
        raise ProductImportConversionError("采购订单中没有已审核、供应商完整且含税单价大于 0 的有效商品记录。")
    return PurchaseOrderReferenceIndex(
        records_by_code={code: tuple(code_records) for code, code_records in records.items()},
        record_count=valid_count,
        latest_document_date=latest_document_date,
    )


def _next_numbers(items: dict[str, CatalogItem]) -> dict[str, int]:
    next_numbers: dict[str, int] = {}
    for prefix in CATEGORY_BY_PREFIX:
        pattern = re.compile(rf"^{re.escape(prefix)}(\d{{5}})$")
        suffixes = [
            int(match.group(1))
            for code in items
            if (match := pattern.fullmatch(code)) is not None
        ]
        if suffixes:
            next_numbers[prefix] = max(suffixes) + 1
    return next_numbers


def read_bom_source(path: Path) -> BomSource:
    workbook = load_workbook(path, read_only=False)
    try:
        worksheet, header_row, indexes = _find_sheet_header(
            workbook,
            SOURCE_HEADER_ALIASES,
            {"物料编码", "物料名称", "单位"},
        )
        header_values = tuple(cell.value for cell in worksheet[header_row])
        nonempty_header_indexes = [
            index for index, value in enumerate(header_values) if normalize_label(value)
        ]
        reference_index = indexes.get("采购参考物料编码")
        if (
            reference_index is not None
            and nonempty_header_indexes
            and reference_index != nonempty_header_indexes[-1]
        ):
            # The opt-in contract is deliberately narrow: only an explicitly
            # named final column can activate purchase-history lookup.
            indexes.pop("采购参考物料编码", None)
        metadata: dict[str, object] = {}
        for row in worksheet.iter_rows(min_row=1, max_row=header_row - 1, values_only=True):
            first_cell = clean_text(row[0] if row else None)
            if first_cell:
                metadata[first_cell] = row[1] if len(row) > 1 else None
        materials: list[BomMaterial] = []
        for row_number, values in enumerate(worksheet.iter_rows(min_row=header_row + 1, values_only=True), start=header_row + 1):
            code = excel_string(values[indexes["物料编码"]] if indexes["物料编码"] < len(values) else None)
            name = clean_text(values[indexes["物料名称"]] if indexes["物料名称"] < len(values) else None)
            specification = clean_text(_optional_row_value(values, indexes, "规格型号"))
            description = clean_text(_optional_row_value(values, indexes, "物料描述"))
            unit = normalize_unit(values[indexes["单位"]] if indexes["单位"] < len(values) else None)
            if not any((code, name, specification, description, unit)):
                continue
            if not code:
                raise ProductImportConversionError(f"BOM 第 {row_number} 行缺少物料编码。")
            if not name:
                raise ProductImportConversionError(f"BOM 第 {row_number} 行物料 {code} 缺少物料名称。")
            if not unit:
                raise ProductImportConversionError(f"BOM 第 {row_number} 行物料 {code} 缺少单位。")
            materials.append(
                BomMaterial(
                    worksheet_title=worksheet.title,
                    source_row=row_number,
                    code_column=indexes["物料编码"] + 1,
                    description_column=(indexes["物料描述"] + 1) if "物料描述" in indexes else None,
                    code=code,
                    name=name,
                    specification=specification,
                    description=description,
                    unit=unit,
                    material_amount=normalize_material_amount(_optional_row_value(values, indexes, "材料用量")),
                    purchase_reference_code=excel_string(
                        _optional_row_value(values, indexes, "采购参考物料编码")
                    ).upper(),
                )
            )
    finally:
        workbook.close()

    if not materials:
        raise ProductImportConversionError("BOM 没有可用物料明细。")
    return BomSource(metadata=metadata, materials=tuple(materials))


def _product_identity(metadata: dict[str, object]) -> tuple[str, str]:
    code = excel_string(metadata.get("产品编号"))
    name = clean_text(metadata.get("产品描述")) or code
    if not code:
        raise ProductImportConversionError("BOM 缺少“产品编号”。")
    return code, name


def _filename_part(value: object) -> str:
    text = clean_text(value)
    text = re.sub(r'[\\/:*?"<>|]+', "_", text)
    return re.sub(r"\s+", " ", text).strip(" ._") or "未命名"


def _placeholder_prefix(code: str) -> str | None:
    normalized = clean_text(code).upper()
    return normalized if normalized in CATEGORY_BY_PREFIX else None


def _category_prefix_for_code(code: str) -> str | None:
    normalized = clean_text(code).upper()
    return next((prefix for prefix, _category in CATEGORY_PREFIXES if normalized.startswith(prefix)), None)


def _material_fingerprint(material: BomMaterial) -> tuple[str, str, str, str]:
    return (material.name, material.specification, material.description, material.unit)


def _source_category_prefix(material: BomMaterial) -> str | None:
    return _placeholder_prefix(material.code) or _category_prefix_for_code(material.code)


def _is_printed_300d_p(material: BomMaterial) -> bool:
    name = material.name.upper().replace(" ", "")
    return (
        _placeholder_prefix(material.code) == "P"
        and "300D" in name
        and ("印花" in material.name or "印刷" in material.name)
    )


def _is_300d_a(material: BomMaterial) -> bool:
    return _source_category_prefix(material) == "A" and "300D" in material.name.upper().replace(" ", "")


def _compact_material_name(material: BomMaterial) -> str:
    """Keep matching independent of ordinary spaces and separator choice."""

    return re.sub(r"[\s_-]+", "", material.name).upper()


def _is_sandwich_mesh(material: BomMaterial, prefix: str) -> bool:
    return prefix == "A" and "三明治网" in _compact_material_name(material)


def _is_202_thread(material: BomMaterial, prefix: str) -> bool:
    return prefix == LINE_PREFIX and bool(re.match(r"^202(?:线|#)", _compact_material_name(material)))


def _is_standard_300d_print(material: BomMaterial, prefix: str) -> bool:
    return prefix == "P" and "300D细纹印花" in _compact_material_name(material)


def _price_entry(unit: str, amount: str) -> tuple[PriceEntry, ...]:
    return (PriceEntry(unit=unit, purchase_price=Decimal(amount)),)


def _eb_price_entries(material: BomMaterial) -> tuple[PriceEntry, ...]:
    """Return only the EB purchase prices with stable recent-order evidence.

    The user confirmed that short tags use one price regardless of color, and
    that reverse short tags are a separate category.  Generic long tags and
    one-off special pullers still have conflicting recent prices, so they
    deliberately receive no automatic price.
    """

    if material.unit != "pcs":
        return ()
    name = _compact_material_name(material)
    if "D扣" in name and "拉头" in name:
        return _price_entry("pcs", "0.145")
    if "短牌拉头反穿" in name:
        return _price_entry("pcs", "0.160")
    if "短牌拉头" in name:
        return _price_entry("pcs", "0.160")
    if name in {"长牌拉头玫红", "长牌拉头米白", "长牌拉头反穿"}:
        return _price_entry("pcs", "0.190")
    return ()


def _product_template_values(
    material: BomMaterial,
    code: str,
) -> tuple[dict[str, object], tuple[PriceEntry, ...], bool]:
    """Build the user-confirmed master-data defaults for one new material.

    A rule only enriches a new item.  It never copies a historical supplier or
    price from the current catalog, which keeps names that have no confirmed
    rule blank for manual review.
    """

    prefix = _category_prefix_for_code(code)
    if prefix is None:
        raise AssertionError("新增商品必须来自已知类别前缀。")
    category = CATEGORY_BY_PREFIX[prefix]
    values: dict[str, object] = {
        "number": code,
        "name": material.name,
        "parent.name": category,
        "checktype": "普通",
        "model": material.specification,
        "baseunitid.name": material.unit,
        "ismulti_unit": "否",
        "purchaseunitid.name": material.unit,
        "saleunitid.name": material.unit,
        "storeunitid.name": material.unit,
        "kfperiodtype": DEFAULT_SHELF_LIFE_UNIT,
        "stockid.name": DEFAULT_WAREHOUSE,
        "spaceid.name": DEFAULT_BIN,
        "costmethod": DEFAULT_COST_METHOD,
        "remark": material.description,
    }
    price_entries: tuple[PriceEntry, ...] = ()
    line_multi_unit = False
    name = _compact_material_name(material)

    if prefix == LINE_PREFIX:
        values.update(
            {
                "baseunitid.name": LINE_BASE_UNIT,
                "ismulti_unit": "是",
                "fixunit1.name": LINE_AUXILIARY_UNIT,
                "coefficient1": LINE_PCS_TO_METERS,
                "conversionunitid1.name": LINE_BASE_UNIT,
                "purchaseunitid.name": LINE_AUXILIARY_UNIT,
                "saleunitid.name": LINE_AUXILIARY_UNIT,
                "storeunitid.name": LINE_AUXILIARY_UNIT,
                "auxunitid.name": LINE_AUXILIARY_UNIT,
                "billauxunitmatchtype": "手工选择",
                "billauxunitid.name": LINE_AUXILIARY_UNIT,
            }
        )
        line_multi_unit = True
        if _is_202_thread(material, prefix):
            values["venderid.name"] = KAICHENG_SUPPLIER
            price_entries = _price_entry("pcs", "5.20")
        return values, price_entries, line_multi_unit

    if _is_sandwich_mesh(material, prefix):
        values.update(
            {
                "baseunitid.name": SANDWICH_MESH_BASE_UNIT,
                "ismulti_unit": "是",
                "fixunit1.name": SANDWICH_MESH_AUXILIARY_UNIT,
                "coefficient1": SANDWICH_MESH_Y_TO_METERS,
                "conversionunitid1.name": SANDWICH_MESH_BASE_UNIT,
                "purchaseunitid.name": SANDWICH_MESH_BASE_UNIT,
                "saleunitid.name": SANDWICH_MESH_BASE_UNIT,
                "storeunitid.name": SANDWICH_MESH_BASE_UNIT,
                "auxunitid.name": SANDWICH_MESH_AUXILIARY_UNIT,
                "billauxunitmatchtype": "手工选择",
                "billauxunitid.name": SANDWICH_MESH_AUXILIARY_UNIT,
                "venderid.name": NEWLONG_SUPPLIER,
            }
        )
        return (
            values,
            (
                PriceEntry("m", Decimal("8.3479")),
                PriceEntry("y", Decimal("7.6300")),
            ),
            line_multi_unit,
        )

    packaging_ratio_start = re.search(r"(?<![\d./])1\s*/", name)
    if prefix in PACKAGING_MULTI_UNIT_PREFIXES and packaging_ratio_start:
        packaging_ratio_match = re.match(r"1\s*/\s*(\d+)(?![\d./])", name[packaging_ratio_start.start():])
        if packaging_ratio_match is None:
            raise ProductImportConversionError(
                f"BOM 第 {material.source_row} 行包装多单位换算数量必须为正整数。"
            )
        packaging_ratio = int(packaging_ratio_match.group(1))
        if packaging_ratio <= 0:
            raise ProductImportConversionError(
                f"BOM 第 {material.source_row} 行包装多单位换算数量必须大于 0。"
            )
        if _unit_family(material.unit) != "pcs":
            raise ProductImportConversionError(
                f"BOM 第 {material.source_row} 行 1/N 包装需要件数单位，不能将 {material.unit} 自动改为 pcs。"
            )
        values.update(
            {
                "baseunitid.name": PACKAGING_BASE_UNIT,
                "ismulti_unit": "是",
                "fixunit1.name": PACKAGING_AUXILIARY_UNIT,
                "coefficient1": packaging_ratio,
                "conversionunitid1.name": PACKAGING_BASE_UNIT,
                "purchaseunitid.name": PACKAGING_AUXILIARY_UNIT,
                "saleunitid.name": PACKAGING_AUXILIARY_UNIT,
                "storeunitid.name": PACKAGING_AUXILIARY_UNIT,
                "auxunitid.name": PACKAGING_AUXILIARY_UNIT,
                "billauxunitmatchtype": "手工选择",
                "billauxunitid.name": PACKAGING_AUXILIARY_UNIT,
            }
        )
        return values, price_entries, True

    if prefix == "A" and "300D" in name:
        values["venderid.name"] = QILONG_SUPPLIER
        price_entries = _price_entry("m", "1.90")
    elif prefix == "EA":
        values["venderid.name"] = DAMAHA_SUPPLIER
        if "金齿" in name and "拉链" in name:
            price_entries = _price_entry("m", "0.65")
        elif "银齿" in name and "拉链" in name:
            price_entries = _price_entry("m", "0.59")
        elif "普通尼龙拉链" in name:
            price_entries = _price_entry("m", "0.46")
    elif prefix == "EB":
        values["venderid.name"] = DAMAHA_SUPPLIER
        price_entries = _eb_price_entries(material)
    elif _is_standard_300d_print(material, prefix):
        values["venderid.name"] = YUYANG_SUPPLIER
        price_entries = _price_entry("m", "3.00")
    elif prefix == "X":
        if "洗标" in name:
            values["venderid.name"] = YONGFENG_SUPPLIER
            price_entries = _price_entry("pcs", "0.025")
        elif "彩卡" in name:
            values["venderid.name"] = RONGYI_SUPPLIER
            price_entries = _price_entry("pcs", "0.10")
        elif "吊牌" in name:
            values["venderid.name"] = RONGYI_SUPPLIER
            price_entries = _price_entry("pcs", "0.05")

    return values, price_entries, line_multi_unit


def _unit_family(unit: str) -> str:
    """Normalize only unit spellings that are known to be one-for-one."""

    normalized = normalize_unit(unit)
    return {
        "米": "m",
        "个": "pcs",
        "只": "pcs",
        "公斤": "kg",
    }.get(normalized, normalized.lower())


def _converted_unit_price(
    price: Decimal,
    source_unit: str,
    target_unit: str,
    conversions: tuple[UnitConversion, ...],
) -> Decimal | None:
    source_unit = normalize_unit(source_unit)
    target_unit = normalize_unit(target_unit)
    if source_unit == target_unit:
        return price
    source_family = _unit_family(source_unit)
    target_family = _unit_family(target_unit)

    # An explicit 1 个 = N pcs relation takes precedence over the usual
    # one-for-one spelling aliases. Conflicting relations must not pick a price.
    for normalize in (normalize_unit, _unit_family):
        if normalize is _unit_family and source_family == target_family:
            break
        candidates: set[Decimal] = set()
        for conversion in conversions:
            if (normalize(conversion.source_unit), normalize(conversion.target_unit)) == (
                normalize(source_unit), normalize(target_unit)
            ):
                candidates.add(price / conversion.coefficient)
            if (normalize(conversion.target_unit), normalize(conversion.source_unit)) == (
                normalize(source_unit), normalize(target_unit)
            ):
                candidates.add(price * conversion.coefficient)
        if candidates:
            return next(iter(candidates)).quantize(Decimal("0.0001"), rounding=ROUND_HALF_UP) if len(candidates) == 1 else None
    if source_family == target_family:
        if any(
            _unit_family(conversion.source_unit) == source_family
            and _unit_family(conversion.target_unit) == source_family
            and conversion.coefficient != 1
            for conversion in conversions
        ):
            return None
        return price
    return None


def _reference_price_in_unit(
    record: PurchaseOrderReference,
    target_unit: str,
    reference_item: CatalogItem,
) -> Decimal | None:
    return _converted_unit_price(record.purchase_price, record.unit, target_unit, reference_item.unit_conversions)


def _comparable_specification(value: str) -> str:
    comparable = (
        clean_text(value)
        .replace("（", "(")
        .replace("）", ")")
        .replace("，", ",")
        .replace(" ", "")
        .lower()
    )
    # Treat common dimension spellings such as ``72.5mm*40mm`` and
    # ``72.5*40mm`` as the same while retaining the final unit, so cm/mm
    # differences still fail closed.
    dimension = re.fullmatch(r"\d+(?:\.\d+)?(?:(?:mm|cm)?[*x×]\d+(?:\.\d+)?)+(mm|cm)", comparable)
    if dimension:
        final_unit = dimension.group(1)
        units = re.findall(r"mm|cm", comparable)
        if all(unit == final_unit for unit in units):
            return re.sub(r"(?<=\d)(mm|cm)(?=[*x×]\d)", "", comparable)
    return comparable


def _purchase_reference_match(
    material: BomMaterial,
    target_unit: str,
    catalog: ProductCatalog,
    purchase_references: PurchaseOrderReferenceIndex,
    target_conversions: tuple[UnitConversion, ...] = (),
) -> tuple[PurchaseOrderReference, Decimal]:
    reference_code = material.purchase_reference_code.upper()
    if _placeholder_prefix(reference_code) is not None:
        raise ProductImportConversionError(
            f"BOM 第 {material.source_row} 行采购参考材料 {reference_code} 只是类别前缀；"
            "请填写采购订单中的完整商品编码。"
        )
    reference_item = catalog.items_by_code.get(reference_code)
    if reference_item is None:
        raise ProductImportConversionError(
            f"BOM 第 {material.source_row} 行采购参考材料 {reference_code} 不在当前完整商品列表中。"
        )
    material_specification = _comparable_specification(material.specification)
    reference_specification = _comparable_specification(reference_item.specification)
    if (
        material_specification
        and reference_specification
        and material_specification != reference_specification
    ):
        raise ProductImportConversionError(
            f"BOM 第 {material.source_row} 行采购参考材料 {reference_code} 的规格“{reference_item.specification}”"
            f"与新材料规格“{material.specification}”不一致。"
        )

    records = purchase_references.records_by_code.get(reference_code, ())
    converted: list[tuple[PurchaseOrderReference, Decimal]] = []
    for record in records:
        price = _reference_price_in_unit(record, target_unit, reference_item)
        target_price = _converted_unit_price(record.purchase_price, record.unit, target_unit, target_conversions)
        if target_conversions and target_price is not None and target_price != price:
            # New packaging can explicitly distinguish 个 from pcs. A missing
            # or conflicting reference conversion must not fall back to 1:1.
            continue
        if price is not None:
            converted.append((record, price))
    if not converted:
        available_units = "、".join(sorted({record.unit for record in records})) or "无有效记录"
        raise ProductImportConversionError(
            f"BOM 第 {material.source_row} 行采购参考材料 {reference_code} 没有可用于 {target_unit} 的"
            f"已审核正价记录（采购订单单位：{available_units}）。"
        )

    latest_date = max(record.document_date for record, _price in converted)
    latest = [(record, price) for record, price in converted if record.document_date == latest_date]
    distinct_results = {(record.supplier, price) for record, price in latest}
    if len(distinct_results) != 1:
        raise ProductImportConversionError(
            f"BOM 第 {material.source_row} 行采购参考材料 {reference_code} 在 {latest_date.isoformat()} "
            "存在不同供应商或含税单价，不能自动选择。"
        )
    return max(latest, key=lambda item: item[0].source_row)


def _apply_purchase_reference(
    material: BomMaterial,
    values: dict[str, object],
    price_entries: tuple[PriceEntry, ...],
    catalog: ProductCatalog,
    purchase_references: PurchaseOrderReferenceIndex | None,
) -> tuple[dict[str, object], tuple[PriceEntry, ...], bool]:
    """Apply an explicit purchase reference after validating its identity and units."""

    if not material.purchase_reference_code:
        return values, price_entries, False
    if purchase_references is None:
        raise ProductImportConversionError(
            f"BOM 第 {material.source_row} 行填写了采购参考材料 {material.purchase_reference_code}，"
            "但尚未上传采购订单参考库。"
        )

    target_unit = price_entries[0].unit if price_entries else clean_text(values.get("purchaseunitid.name"))
    if not target_unit:
        raise ProductImportConversionError(f"BOM 第 {material.source_row} 行无法确定采购价单位。")
    conversions = tuple(
        UnitConversion(
            clean_text(values.get(f"fixunit{index}.name")),
            Decimal(str(values[f"coefficient{index}"])),
            clean_text(values.get(f"conversionunitid{index}.name")),
        )
        for index in (1, 2, 3)
        if values.get(f"fixunit{index}.name") and values.get(f"coefficient{index}")
        and values.get(f"conversionunitid{index}.name")
    )
    record, matched_price = _purchase_reference_match(
        material,
        target_unit,
        catalog,
        purchase_references,
        conversions,
    )

    existing_supplier = clean_text(values.get("venderid.name"))
    values = dict(values)
    values["venderid.name"] = record.supplier
    updated_entries: list[PriceEntry] = []
    for entry in price_entries:
        price = _converted_unit_price(matched_price, target_unit, entry.unit, conversions)
        if price is None:
            raise ProductImportConversionError(
                f"BOM 第 {material.source_row} 行采购参考单价无法按新材料的明确单位关系换算为 {entry.unit}。"
            )
        updated_entries.append(PriceEntry(entry.unit, price))
    if not updated_entries:
        updated_entries.insert(0, PriceEntry(target_unit, matched_price))
    updated_price_entries = tuple(updated_entries)
    changed = (
        existing_supplier != record.supplier
        or updated_price_entries != price_entries
    )
    return values, updated_price_entries, changed


def _format_amount(amount: Decimal) -> str:
    return format(amount, "f")


def _printed_300d_description_overrides(
    source: BomSource,
    output_codes: dict[tuple[str, int], str],
) -> dict[tuple[str, int], str]:
    """Link a new 300D print service to its A-category fabric by usage.

    A 300D print row is an outsourcing item (P), while the corresponding A
    material is the actual fabric.  The historical Kingdee library keeps the
    resulting A code at the end of the P item's description, so its next P
    code must be allocated only after the A code is known.
    """

    fabric_rows = [material for material in source.materials if _is_300d_a(material)]
    overrides: dict[tuple[str, int], str] = {}
    for material in source.materials:
        if not _is_printed_300d_p(material):
            continue
        if material.description_column is None:
            raise ProductImportConversionError(
                f"BOM 第 {material.source_row} 行 300D 印花缺少“物料描述”列，不能写入对应 A 类编号。"
            )
        if not material.description:
            raise ProductImportConversionError(
                f"BOM 第 {material.source_row} 行 300D 印花缺少物料描述，不能写入对应 A 类编号。"
            )
        if material.material_amount is None:
            raise ProductImportConversionError(
                f"BOM 第 {material.source_row} 行 300D 印花缺少有效的材料用量，不能对应 A 类面料。"
            )
        matches = [candidate for candidate in fabric_rows if candidate.material_amount == material.material_amount]
        if not matches:
            raise ProductImportConversionError(
                f"BOM 第 {material.source_row} 行 300D 印花的材料用量 {_format_amount(material.material_amount)} "
                "没有对应的 A 类 300D 面料。"
            )
        match_codes = {
            output_codes[(candidate.worksheet_title, candidate.source_row)]
            for candidate in matches
        }
        if len(match_codes) != 1:
            rows = "、".join(str(candidate.source_row) for candidate in matches)
            raise ProductImportConversionError(
                f"BOM 第 {material.source_row} 行 300D 印花的材料用量 {_format_amount(material.material_amount)} "
                f"对应多条不同的 A 类 300D 面料（第 {rows} 行），无法确定应追加哪个 A 编号。"
            )
        a_code = match_codes.pop()
        base_description = re.sub(r"\s*-\s*A\d{5}\s*$", "", material.description, flags=re.IGNORECASE).rstrip()
        overrides[(material.worksheet_title, material.source_row)] = f"{base_description}-{a_code}"
    return overrides


def _allocate_codes(
    source: BomSource,
    catalog: ProductCatalog,
) -> tuple[dict[tuple[str, int], str], list[BomMaterial], dict[tuple[str, int], str]]:
    next_numbers = dict(catalog.next_numbers)
    allocated_by_fingerprint: dict[tuple[str, tuple[str, str, str, str]], str] = {}
    references_by_fingerprint: dict[tuple[str, tuple[str, str, str, str]], str] = {}
    reference_rows_by_fingerprint: dict[tuple[str, tuple[str, str, str, str]], int] = {}
    output_codes: dict[tuple[str, int], str] = {}
    new_materials: list[BomMaterial] = []
    used_full_codes: dict[str, tuple[str, str, str, str]] = {}

    for material in source.materials:
        placeholder = _placeholder_prefix(material.code)
        if placeholder is None or not material.purchase_reference_code:
            continue
        fingerprint_key = (placeholder, _material_fingerprint(material))
        existing_reference = references_by_fingerprint.get(fingerprint_key)
        if existing_reference and existing_reference != material.purchase_reference_code:
            previous_row = reference_rows_by_fingerprint[fingerprint_key]
            raise ProductImportConversionError(
                f"BOM 第 {previous_row} 行和第 {material.source_row} 行是同一新增材料，"
                f"但采购参考材料分别为 {existing_reference} 和 {material.purchase_reference_code}。"
            )
        references_by_fingerprint[fingerprint_key] = material.purchase_reference_code
        reference_rows_by_fingerprint[fingerprint_key] = material.source_row

    def allocate(material: BomMaterial) -> None:
        normalized = material.code.upper()
        placeholder = _placeholder_prefix(normalized)
        location = (material.worksheet_title, material.source_row)
        if placeholder is None:
            if normalized not in catalog.items_by_code:
                raise ProductImportConversionError(
                    f"BOM 第 {material.source_row} 行物料编码 {material.code} 不在当前完整商品列表中；"
                    "请先更新商品库或改为类别前缀。"
                )
            fingerprint = _material_fingerprint(material)
            previous = used_full_codes.get(normalized)
            if previous is not None and previous != fingerprint:
                raise ProductImportConversionError(
                    f"BOM 中编码 {material.code} 的名称、规格、描述或单位不一致，不能安全补码。"
                )
            used_full_codes[normalized] = fingerprint
            output_codes[location] = catalog.items_by_code[normalized].code
            return

        fingerprint_key = (placeholder, _material_fingerprint(material))
        allocated = allocated_by_fingerprint.get(fingerprint_key)
        if allocated is None:
            next_number = next_numbers.get(placeholder)
            if next_number is None:
                raise ProductImportConversionError(
                    f"类别 {placeholder} 在当前商品库没有五位尾号编码，不能从四位编码继续编号。"
                )
            if next_number > 99999:
                raise ProductImportConversionError(f"类别 {placeholder} 的五位尾号已用尽。")
            allocated = f"{placeholder}{next_number:05d}"
            allocated_by_fingerprint[fingerprint_key] = allocated
            next_numbers[placeholder] = next_number + 1
            new_materials.append(
                replace(
                    material,
                    purchase_reference_code=references_by_fingerprint.get(
                        fingerprint_key,
                        material.purchase_reference_code,
                    ),
                )
            )
        output_codes[location] = allocated

    # A codes need to exist before the P description can refer to them.  This
    # applies to every A row, while only 300D printed P rows receive the link.
    for material in source.materials:
        if _source_category_prefix(material) == "A":
            allocate(material)

    description_overrides = _printed_300d_description_overrides(source, output_codes)
    for material in source.materials:
        if _source_category_prefix(material) == "A":
            continue
        location = (material.worksheet_title, material.source_row)
        allocate(replace(material, description=description_overrides[location]) if location in description_overrides else material)

    return output_codes, new_materials, description_overrides


def _completed_bom_bytes(
    source_path: Path,
    source: BomSource,
    output_codes: dict[tuple[str, int], str],
    description_overrides: dict[tuple[str, int], str],
) -> bytes:
    workbook = load_workbook(source_path)
    try:
        for material in source.materials:
            location = (material.worksheet_title, material.source_row)
            code = output_codes[location]
            workbook[material.worksheet_title].cell(row=material.source_row, column=material.code_column, value=code)
            if location in description_overrides:
                if material.description_column is None:
                    raise AssertionError("300D 印花描述列应已在分配前验证。")
                workbook[material.worksheet_title].cell(
                    row=material.source_row,
                    column=material.description_column,
                    value=description_overrides[location],
                )
        output = io.BytesIO()
        workbook.save(output)
        return output.getvalue()
    finally:
        workbook.close()


def _template_field_columns(worksheet) -> dict[str, int]:
    """Locate Kingdee import fields by their stable ``# field`` identifiers."""

    columns: dict[str, int] = {}
    for cell in worksheet[PRODUCT_TEMPLATE_HEADER_ROW]:
        header = clean_text(cell.value)
        if "#" not in header:
            continue
        field = header.rsplit("#", 1)[1].strip()
        if field and field not in columns:
            columns[field] = cell.column

    missing = sorted(PRODUCT_TEMPLATE_REQUIRED_FIELDS - columns.keys())
    if missing:
        raise ProductImportConversionError(
            "商品导入模板缺少完整字段：" + "、".join(missing)
        )
    return columns


def _template_bytes(
    new_materials: list[BomMaterial],
    output_codes: dict[tuple[str, int], str],
    catalog: ProductCatalog,
    purchase_references: PurchaseOrderReferenceIndex | None,
    reserve_barcodes: Callable[[int], int] | None = None,
    barcode_day: date | None = None,
) -> tuple[bytes, int, int, int]:
    if not PRODUCT_TEMPLATE_PATH.is_file():
        raise FileNotFoundError(f"商品导入模板缺失：{PRODUCT_TEMPLATE_PATH}")
    workbook = load_workbook(PRODUCT_TEMPLATE_PATH)
    try:
        if PRODUCT_TEMPLATE_SHEET_NAME not in workbook.sheetnames:
            raise ProductImportConversionError(f"商品导入模板缺少工作表：{PRODUCT_TEMPLATE_SHEET_NAME}")
        worksheet = workbook[PRODUCT_TEMPLATE_SHEET_NAME]
        field_columns = _template_field_columns(worksheet)
        for row in worksheet.iter_rows(
            min_row=PRODUCT_TEMPLATE_DATA_START_ROW,
            max_row=worksheet.max_row,
            max_col=worksheet.max_column,
        ):
            for cell in row:
                cell.value = None

        line_count = 0
        purchase_reference_fill_count = 0
        prepared = []
        for material in new_materials:
            code = output_codes[(material.worksheet_title, material.source_row)]
            values, price_entries, line_multi_unit = _product_template_values(material, code)
            values, price_entries, purchase_reference_filled = _apply_purchase_reference(
                material,
                values,
                price_entries,
                catalog,
                purchase_references,
            )
            units = list(dict.fromkeys(
                clean_text(unit) for unit in (
                    values["baseunitid.name"],
                    *(values.get(f"fixunit{i}.name") for i in (1, 2, 3)),
                    *(entry.unit for entry in price_entries),
                ) if clean_text(unit)
            ))
            prepared.append((code, values, price_entries, units))
            line_count += int(line_multi_unit)
            purchase_reference_fill_count += int(purchase_reference_filled)

        barcode_count = sum(len(item[3]) for item in prepared)
        if barcode_count and (not catalog.has_barcode_details or catalog.next_barcode_sequence is None):
            raise ProductImportConversionError(
                "请先上传包含条码分录的金蝶完整引入模板导出；当前商品库缺少条码明细或可识别的流水号，无法安全续号。"
            )
        sequence = (
            reserve_barcodes(barcode_count) if barcode_count and reserve_barcodes
            else catalog.next_barcode_sequence or 1
        )
        day = barcode_day or shanghai_today()
        used_barcodes = set(catalog.barcodes)
        row_number = PRODUCT_TEMPLATE_DATA_START_ROW
        for code, values, price_entries, units in prepared:
            unit_barcodes = {}
            for unit_index, unit in enumerate(units):
                barcode = product_barcode(code, day, sequence)
                sequence += 1
                if barcode in used_barcodes:
                    raise ProductImportConversionError("生成的条形码与商品库重复，请更新完整商品库后重试。")
                used_barcodes.add(barcode)
                unit_barcodes[unit] = barcode
                barcode_row = row_number + unit_index
                worksheet.cell(barcode_row, field_columns["barcode_unitid.name"], unit)
                cell = worksheet.cell(barcode_row, field_columns["barcode_barcode"], barcode)
                cell.number_format = "@"
            values["barcode"] = unit_barcodes[clean_text(values["baseunitid.name"])]
            for field, value in values.items():
                cell = worksheet.cell(row=row_number, column=field_columns[field], value=value)
                if field == "barcode":
                    cell.number_format = "@"

            for price_index, entry in enumerate(price_entries):
                price_row = row_number if price_index == 0 else row_number + price_index
                worksheet.cell(
                    row=price_row,
                    column=field_columns["price_unitid.name"],
                    value=entry.unit,
                )
                worksheet.cell(
                    row=price_row,
                    column=field_columns["price_purchaseprice"],
                    value=entry.purchase_price,
                )
                cell = worksheet.cell(price_row, field_columns["price_barcode"], unit_barcodes[entry.unit])
                cell.number_format = "@"
            row_number += max(1, len(price_entries), len(units))

        output = io.BytesIO()
        workbook.save(output)
        return output.getvalue(), line_count, purchase_reference_fill_count, barcode_count
    finally:
        workbook.close()


def convert_bom(
    source_path: Path,
    catalog: ProductCatalog,
    purchase_references: PurchaseOrderReferenceIndex | None = None,
    purchase_reference_loader: Callable[[], PurchaseOrderReferenceIndex | None] | None = None,
    *,
    reserve_barcodes: Callable[[int], int] | None = None,
    barcode_day: date | None = None,
) -> ProductImportConversionResult:
    source = read_bom_source(source_path)
    if (
        purchase_references is None
        and purchase_reference_loader is not None
        and any(material.purchase_reference_code for material in source.materials)
    ):
        purchase_references = purchase_reference_loader()
    product_code, product_name = _product_identity(source.metadata)
    output_codes, new_materials, description_overrides = _allocate_codes(source, catalog)
    completed_bom = _completed_bom_bytes(source_path, source, output_codes, description_overrides)
    import_template, line_count, purchase_reference_fill_count, barcode_count = _template_bytes(
        new_materials,
        output_codes,
        catalog,
        purchase_references,
        reserve_barcodes,
        barcode_day,
    )
    filename_prefix = f"{_filename_part(product_code)}_{_filename_part(product_name)}"
    return ProductImportConversionResult(
        completed_bom_name=f"{filename_prefix}_完整BOM_补齐编号.xlsx",
        completed_bom_bytes=completed_bom,
        import_template_name=f"{filename_prefix}_新增商品导入模板.xlsx",
        import_template_bytes=import_template,
        newly_allocated_count=len(new_materials),
        line_multi_unit_count=line_count,
        purchase_reference_fill_count=purchase_reference_fill_count,
        barcode_count=barcode_count,
    )
