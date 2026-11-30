from __future__ import annotations

import json
import unittest
from datetime import datetime
from pathlib import Path

from portal_tools.changxiang_ai_query.semantic_layer import (
    MODULE_ALIASES,
    MODULE_NAMES,
    MODULE_PREFERRED_FIELDS,
    build_semantic_hints,
    resolve_compact_months,
    resolve_module_hints,
    resolve_semantic_numeric_tokens,
    resolve_time_windows,
)


class ChangxiangAISemanticLayerTests(unittest.TestCase):
    def test_dot_month_day_is_resolved_when_question_has_time_semantics(self) -> None:
        windows = resolve_time_windows(
            "8.15更新了多少订单", now=datetime(2026, 8, 17, 9, 0)
        )

        self.assertEqual(len(windows), 1)
        self.assertEqual(windows[0].start, datetime(2026, 8, 15, 0, 0))
        self.assertEqual(windows[0].end_exclusive, datetime(2026, 8, 16, 0, 0))

    def test_amount_decimal_is_not_mistaken_for_date_without_time_context(self) -> None:
        windows = resolve_time_windows(
            "这个产品单价是8.15美元吗", now=datetime(2026, 8, 17, 9, 0)
        )

        self.assertEqual(windows, ())

    def test_colloquial_compact_months_are_expanded_without_splitting_codes(self) -> None:
        self.assertEqual(resolve_compact_months("我要的是567三个月分别的销售额"), (5, 6, 7))
        self.assertEqual(resolve_compact_months("Keycode 43701247 的销售额"), ())
        self.assertEqual(resolve_compact_months("PO 2655771 有多少订单"), ())

        windows = resolve_time_windows(
            "我要的是567三个月分别的销售额",
            now=datetime(2026, 8, 17, 9, 0),
        )
        self.assertEqual(
            [window.start for window in windows],
            [
                datetime(2026, 5, 1),
                datetime(2026, 6, 1),
                datetime(2026, 7, 1),
            ],
        )

    def test_monthly_question_emits_time_bucket_and_provenance_hints(self) -> None:
        hints = build_semantic_hints(
            "我要的是567三个月分别的销售额",
            now=datetime(2026, 8, 17, 9, 0),
        )

        self.assertEqual(hints.time_grouping, ("month",))
        self.assertTrue(any("5月、6月、7月" in item for item in hints.normalizations))
        self.assertTrue(any("time_bucket" in item for item in hints.metric_hints))

    def test_relative_and_future_ranges_are_closed_open_windows(self) -> None:
        yesterday = resolve_time_windows(
            "昨天新增了哪些PO", now=datetime(2026, 8, 17, 9, 0)
        )
        future = resolve_time_windows(
            "未来7天有哪些订单要交货", now=datetime(2026, 8, 17, 9, 0)
        )

        self.assertEqual(yesterday[0].start, datetime(2026, 8, 16, 0, 0))
        self.assertEqual(yesterday[0].end_exclusive, datetime(2026, 8, 17, 0, 0))
        self.assertEqual(future[0].start, datetime(2026, 8, 17, 0, 0))
        self.assertEqual(future[0].end_exclusive, datetime(2026, 8, 25, 0, 0))

    def test_chinese_number_quarter_half_year_and_month_ranges_are_resolved(self) -> None:
        recent = resolve_time_windows(
            "最近三个月的销售额", now=datetime(2026, 8, 17, 9, 0)
        )
        quarter = resolve_time_windows(
            "2026年第二季度各客户销售额", now=datetime(2026, 8, 17, 9, 0)
        )
        half_year = resolve_time_windows(
            "上半年采购额", now=datetime(2026, 8, 17, 9, 0)
        )
        month_range = resolve_time_windows(
            "5月至7月每个月销售额", now=datetime(2026, 8, 17, 9, 0)
        )

        self.assertEqual(recent[0].start, datetime(2026, 5, 17, 0, 0))
        self.assertEqual(quarter[0].start, datetime(2026, 4, 1, 0, 0))
        self.assertEqual(quarter[0].end_exclusive, datetime(2026, 7, 1, 0, 0))
        self.assertEqual(half_year[0].end_exclusive, datetime(2026, 7, 1, 0, 0))
        self.assertEqual(len(month_range), 1)
        self.assertEqual(month_range[0].end_exclusive, datetime(2026, 8, 1, 0, 0))

    def test_year_to_date_does_not_expand_to_the_future_full_year(self) -> None:
        windows = resolve_time_windows(
            "今年以来的销售额", now=datetime(2026, 8, 17, 9, 0)
        )

        self.assertEqual(len(windows), 1)
        self.assertEqual(windows[0].label, "年初至今")
        self.assertEqual(windows[0].end_exclusive, datetime(2026, 8, 18, 0, 0))

    def test_business_slang_routes_to_purchase_shipment_and_product_sales(self) -> None:
        factory_open = {item.table for item in resolve_module_hints("厂里还有哪些没交的采购单")}
        shipped = {item.table for item in resolve_module_hints("这批货最近走了几票")}
        best_seller = {item.table for item in resolve_module_hints("哪款产品卖得最好")}

        self.assertTrue({"Suppliers", "PurchaseOrders"} <= factory_open)
        self.assertIn("PurchasePlans", shipped)
        self.assertNotIn("Shipments", shipped)
        self.assertTrue({"Items", "SalesOrders"} <= best_seller)

    def test_chinese_semantic_numbers_are_safe_numeric_provenance(self) -> None:
        self.assertEqual(
            set(resolve_semantic_numeric_tokens("最近三个月看前五名，再看第二个")),
            {"2", "3", "5"},
        )

    def test_status_dimension_and_comparison_hints_are_emitted_together(self) -> None:
        hints = build_semantic_hints(
            "按工厂看未付款采购单前五名并和上月比较",
            now=datetime(2026, 8, 17, 9, 0),
        )

        self.assertTrue(hints.dimension_hints)
        self.assertTrue(hints.status_hints)
        self.assertTrue(hints.comparison_hints)
        self.assertTrue(hints.time_windows)

    def test_business_defaults_keep_customer_po_and_purchase_order_separate(self) -> None:
        customer_po = build_semantic_hints(
            "PO 2655771里面有什么", now=datetime(2026, 8, 17, 9, 0)
        )
        supplier_order = build_semantic_hints(
            "供应商采购订单更新了多少", now=datetime(2026, 8, 17, 9, 0)
        )

        self.assertTrue(
            any("CustomerContractNo" in item for item in customer_po.business_defaults)
        )
        self.assertTrue(
            any("PurchaseOrders" in item for item in supplier_order.business_defaults)
        )
        self.assertNotIn(
            "未限定类型的订单默认先按 SalesOrders 销售合同/客户PO统计，并在答案中明确口径",
            supplier_order.business_defaults,
        )

    def test_update_order_question_prefers_mtime_and_distinct_business_number(self) -> None:
        hints = build_semantic_hints(
            "8.15更新了多少订单", now=datetime(2026, 8, 17, 9, 0)
        )

        self.assertEqual(hints.preferred_time_fields, ("mtime",))
        self.assertTrue(any("count_distinct" in item for item in hints.metric_hints))
        self.assertTrue(any("更新用 mtime" in item for item in hints.metric_hints))

    def test_customer_po_and_supplier_po_route_to_different_modules(self) -> None:
        customer_po = resolve_module_hints("客户PO 2655771里面有哪些货")
        supplier_po = resolve_module_hints("供应商采购订单 PO-88 的交期是什么")

        self.assertEqual(customer_po[0].table, "SalesOrders")
        self.assertEqual(supplier_po[0].table, "PurchaseOrders")

    def test_cross_domain_business_words_return_multiple_candidate_modules(self) -> None:
        hints = resolve_module_hints("这个客户的报关、结汇和回款做到哪里了")

        self.assertTrue(
            {"Customers", "Declarations", "SettlementDocuments", "Incomes"}
            <= {item.table for item in hints}
        )

    def test_vocabulary_covers_every_declared_business_module(self) -> None:
        self.assertEqual(len(MODULE_NAMES), 39)
        self.assertEqual(set(MODULE_NAMES), set(MODULE_ALIASES))
        self.assertTrue(all(MODULE_ALIASES[table] for table in MODULE_NAMES))
        for table, aliases in MODULE_ALIASES.items():
            with self.subTest(table=table, alias=aliases[0]):
                self.assertIn(
                    table,
                    {item.table for item in resolve_module_hints(aliases[0])},
                )

    def test_preferred_fields_match_the_real_mirror_source_contract(self) -> None:
        spec_path = (
            Path(__file__).resolve().parents[1]
            / "portal_tools/q8_data/source_schema.json"
        )
        contract = json.loads(spec_path.read_text(encoding="utf-8"))
        source_fields: dict[str, set[str]] = {}
        for module in contract["modules"]:
            table = str(module["table"])
            fields = source_fields.setdefault(table, set())
            for group in module.get("field_groups") or []:
                for field in group.get("fields") or []:
                    name = str(field.get("field") or "").strip()
                    if name:
                        fields.add(name)
        injected_mirror_fields = {"rid", "sid", "ctime", "mtime", "username"}
        for table, preferred in MODULE_PREFERRED_FIELDS.items():
            with self.subTest(table=table):
                self.assertFalse(
                    set(preferred) - source_fields[table] - injected_mirror_fields
                )


if __name__ == "__main__":
    unittest.main()
