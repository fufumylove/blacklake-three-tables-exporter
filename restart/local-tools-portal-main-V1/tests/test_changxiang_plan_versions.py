from __future__ import annotations

from copy import deepcopy
import unittest

from portal_tools.changxiang_ai_query.plan_versions import resolve_plan_versions
from portal_tools.changxiang_ai_query.source_integrity import SourceIntegrityError


class PlanVersionTests(unittest.TestCase):
    def setUp(self):
        common = {"PurchasePlanNo": "PLAN", "CustomerNo": "C1", "CustomerContractNo": "PO1", "SalesOrderNo": "SO1"}
        self.headers = [
            {**common, "rid": "old", "sid": 1, "ctime": "2026-08-01 10:00:00", "mtime": "2026-08-02 10:00:00", "Remark": "原备注", "ShippingDate": "2026-09-01"},
            {**common, "rid": "new", "sid": 2, "ctime": "2026-08-20 10:00:00", "mtime": "2026-08-21 10:00:00", "Remark": "原备注\n部分产品取消", "ShippingDate": "2026-09-20"},
        ]
        self.rows = {"old": [{"rid": "L1", "pid": "old", "ItemNo": "K1", "SOL_RecordID": "SOL1", "Unit": "PCS", "OrderQty": "10"}],
                     "new": [{"rid": "L2", "pid": "new", "ItemNo": "K1", "SOL_RecordID": "SOL1", "Unit": "PCS", "OrderQty": "0"}]}
        self.loads = []

    def load(self, header):
        self.loads.append(header["rid"])
        return self.rows[header["rid"]]

    def resolve(self, enabled=True):
        return resolve_plan_versions(self.headers, load_lines=self.load, enabled=enabled)

    def test_rule_is_disabled_by_default_and_marks_conflict_without_loading(self):
        result = resolve_plan_versions(self.headers, load_lines=self.load)
        self.assertEqual(len(result), 2)
        self.assertFalse(self.loads)
        self.assertEqual(result.unresolved_rids, {"old", "new"})
        with self.assertRaises(SourceIntegrityError):
            result.assert_resolved(self.headers[0])

    def test_strict_revision_keeps_latest_zero_quantity_and_changed_date(self):
        before = deepcopy(self.headers)
        result = self.resolve()
        self.assertEqual([row["rid"] for row in result], ["new"])
        self.assertEqual(result[0]["ShippingDate"], "2026-09-20")
        self.assertEqual(self.rows[result[0]["rid"]][0]["OrderQty"], "0")
        self.assertEqual(result.superseded_count, 1)
        self.assertEqual(result.resolved_group_count, 1)
        self.assertFalse(result.version_conflicts)
        self.assertTrue(result.source_warnings)
        self.assertEqual(self.headers, before)

    def test_single_versions_do_not_load_details_and_unrelated_plan_is_usable(self):
        self.headers.append({"rid": "unrelated", "PurchasePlanNo": "OTHER"})
        result = self.resolve(enabled=False)
        result.assert_resolved(self.headers[-1])
        self.assertFalse(self.loads)

    def test_created_modified_and_sequence_order_must_agree(self):
        for field, value in (("ctime", "2026-08-01 10:00:00"), ("mtime", "2026-08-01 10:00:00"),
                             ("sid", 1), ("sid", True), ("ctime", "2026-08-20"), ("mtime", "")):
            with self.subTest(field=field, value=value):
                saved = self.headers[1][field]
                self.headers[1][field] = value
                self.assertEqual(len(self.resolve().version_conflicts), 1)
                self.headers[1][field] = saved

    def test_old_version_modified_after_new_creation_is_not_auto_selected(self):
        self.headers[0]["mtime"] = "2026-08-20 12:00:00"
        self.assertEqual(len(self.resolve().version_conflicts), 1)

    def test_customer_po_sales_identity_cannot_change_or_be_missing(self):
        for field in ("CustomerNo", "CustomerContractNo", "SalesOrderNo"):
            for value in ("OTHER", ""):
                with self.subTest(field=field, value=value):
                    saved = self.headers[1][field]
                    self.headers[1][field] = value
                    self.assertEqual(len(self.resolve().version_conflicts), 1)
                    self.headers[1][field] = saved

    def test_remark_must_extend_prior_revision_even_if_timestamps_advance(self):
        for value in ("", "原备注", "替代但没有延续原备注"):
            with self.subTest(value=value):
                self.headers[1]["Remark"] = value
                self.assertEqual(len(self.resolve().version_conflicts), 1)

    def test_revision_evidence_must_be_in_new_remark_not_only_old_text(self):
        self.headers[0]["Remark"] = "此前其他产品已取消"
        self.headers[1]["Remark"] = "此前其他产品已取消\n请大家查看"
        self.assertEqual(len(self.resolve().version_conflicts), 1)
        self.headers[1]["Remark"] += "\n本次数量增加"
        self.assertFalse(self.resolve().version_conflicts)

    def test_complete_product_multiset_requires_item_unit_sales_line_identity(self):
        for field in ("ItemNo", "Unit", "SOL_RecordID"):
            with self.subTest(field=field):
                saved = self.rows["new"][0][field]
                self.rows["new"][0][field] = "DIFFERENT"
                self.assertEqual(len(self.resolve().version_conflicts), 1)
                self.rows["new"][0][field] = saved
        self.rows["new"].append(dict(self.rows["new"][0], rid="L3"))
        self.assertEqual(len(self.resolve().version_conflicts), 1)

    def test_quantity_increase_does_not_turn_revision_into_two_orders(self):
        self.rows["new"][0]["OrderQty"] = "20"
        self.headers[1]["Remark"] = "原备注\n增加数量"
        self.assertEqual([row["rid"] for row in self.resolve()], ["new"])

    def test_cancelled_latest_is_not_replaced_with_old_active_record(self):
        self.headers[1]["Status"] = "已作废"
        result = self.resolve()
        self.assertEqual(len(result), 1)
        self.assertEqual(result[0]["Status"], "已作废")

    def test_source_failure_cannot_be_reclassified_as_optional_revision_conflict(self):
        def broken(header):
            raise SourceIntegrityError("详情父记录不一致")
        with self.assertRaises(SourceIntegrityError):
            resolve_plan_versions(self.headers, load_lines=broken, enabled=True)


if __name__ == "__main__":
    unittest.main()
