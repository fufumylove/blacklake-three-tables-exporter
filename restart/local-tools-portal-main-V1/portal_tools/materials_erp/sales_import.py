"""Read sales orders from purchase plans or the existing Kingdee import format."""
from __future__ import annotations

from datetime import date, datetime
from decimal import Decimal, InvalidOperation
from pathlib import Path
import importlib.util
from functools import lru_cache

import openpyxl


def _text(value: object) -> str:
    return "" if value is None else str(value).strip()


def _date(value: object) -> str:
    if isinstance(value, (date, datetime)):
        return value.strftime("%Y-%m-%d")
    try:
        return datetime.strptime(_text(value)[:10], "%Y-%m-%d").strftime("%Y-%m-%d")
    except ValueError as exc:
        raise ValueError("日期须为 YYYY-MM-DD") from exc


def _bounded_decimal(value):
    result = Decimal(_text(value))
    if not result.is_finite() or result < 0 or result > Decimal('999999999999') or result.as_tuple().exponent < -6:
        raise InvalidOperation
    return result


@lru_cache(maxsize=256)
def _customer_code(name: str) -> str:
    from .customer_codes import PURCHASE_PLAN_CUSTOMERS
    if name in PURCHASE_PLAN_CUSTOMERS:
        return PURCHASE_PLAN_CUSTOMERS[name]
    script = Path(__file__).resolve().parents[2] / "tool_library/scripts/金蝶/pythonProject/订单导入.py"
    spec = importlib.util.spec_from_file_location("portal_order_import_rules", script)
    if spec is None or spec.loader is None:
        raise RuntimeError("无法加载订单导入规则")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module.match_codes(name) or ""


def parse_sales_workbook(source: object) -> dict:
    workbook = openpyxl.load_workbook(source, read_only=True, data_only=True)
    try:
        sheet = workbook.worksheets[0]
        if sheet.max_row > 5004 or sheet.max_column > 256:
            raise ValueError("文件行列数量超过允许范围")
        rows = sheet.iter_rows(values_only=True)
        first = next(rows, ())
        headers = {_text(v): i for i, v in enumerate(first) if v is not None}
        purchase = {"销售合同", "合同日期", "客户简称", "客户合同", "产品编号", "合同数量", "厂商简称", "交货日期", "中文品名", "合同备注"}.issubset(headers)
        if purchase:
            data = rows
        elif _text(first[0] if first else "").startswith("销售订单 # sal_bill_order"):
            next(rows, None)
            heading = next(rows, ())
            if len(heading) < 18 or "billno" not in _text(heading[0]) or "materialid.number" not in _text(heading[9]):
                raise ValueError("金蝶订单模板表头不符合预期")
            data = rows
        else:
            raise ValueError("无法识别文件，请使用采购计划或金蝶订单导入文件")
        items, excluded, errors = [], {"数量为零": 0}, []
        for number, row in enumerate(data, 2 if purchase else 4):
            if not any(v is not None and _text(v) for v in row):
                continue
            def get(key):
                index = headers[key]
                return row[index] if index < len(row) else None
            if purchase:
                order, customer = _text(get("销售合同")), _text(get("客户简称"))
                purchaser = _text(get("分配采购员")) if "分配采购员" in headers else ""
                customer_code = _text(get("客户编号")) if "客户编号" in headers else _customer_code(customer)
                # New purchase-plan exports include units. Only older exports
                # without that column use the historical default; a blank cell
                # in the new format must be corrected rather than guessed.
                unit = get("计量单位") if "计量单位" in headers else "个"
                # Procurement costs do not replace the default sales price.
                vals = (order, get("合同日期"), customer_code, customer, get("交货日期"), get("客户合同"), get("合同备注"), _text(get("产品编号")).split("（")[0], get("中文品名"), unit, get("合同数量"), "人民币", 1, 0)
            else:
                purchaser = ""
                row = tuple(row) + (None,) * max(0, 18 - len(row))
                vals = (row[0], row[1], row[2], row[3], row[6], row[7], row[8], row[9], row[16] or row[10], row[11], row[12], row[5], row[13], row[14] if row[14] is not None else 0)
            order, ordered, code, customer, delivery, po, note, product, name, unit, quantity, currency, price, rate = vals
            try:
                qty = _bounded_decimal(quantity)
            except InvalidOperation:
                errors.append({"row": number, "order_no": _text(order), "reason": "数量无效"})
                continue
            # Purchase plans are imported in full, including zero-quantity
            # source lines. Business filtering is deferred to a later step.
            if qty == 0 and not purchase:
                excluded["数量为零"] += 1
                errors.append({"row": number, "order_no": _text(order), "reason": "数量为零，该合同需检查后再导入"})
                continue
            missing = [label for label, value in (("销售合同", order), ("客户编码", code), ("客户简称", customer), ("客户合同（PO）", po), ("商品编码", product), ("单位", unit)) if not _text(value)]
            if missing:
                reason = "缺少：" + "、".join(missing)
                if purchase and not _text(code) and "客户编号" not in headers and customer:
                    reason += f"；客户简称“{customer}”尚未配置客户编码，请补充客户编号列或客户映射"
                errors.append({"row": number, "order_no": _text(order), "reason": reason})
                continue
            try:
                ordered, delivery = _date(ordered), _date(delivery)
            except ValueError as exc:
                errors.append({"row": number, "order_no": _text(order), "reason": str(exc)})
                continue
            try:
                price_value = _bounded_decimal(price)
            except InvalidOperation:
                errors.append({"row": number, "order_no": _text(order), "reason": "含税单价无效"})
                continue
            try:
                rate_value = _bounded_decimal(rate)
                if rate_value > 100:
                    raise InvalidOperation
            except InvalidOperation:
                errors.append({"row": number, "order_no": _text(order), "reason": "增值税税率无效"})
                continue
            items.append(dict(source_row=number, order_no=_text(order), order_on=ordered, customer_code=_text(code), customer_name=_text(customer), delivery_on=delivery, po_number=_text(po), notes=_text(note), product_code=_text(product), product_name=_text(name), unit=_text(unit), quantity=str(qty), currency=_text(currency), tax_price=_text(price), tax_rate=str(rate_value), purchaser=purchaser))
        return {"format": "采购计划" if purchase else "金蝶订单导入", "items": items, "excluded": excluded, "errors": errors}
    finally:
        workbook.close()
