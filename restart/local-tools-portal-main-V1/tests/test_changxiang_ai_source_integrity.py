from __future__ import annotations

from copy import deepcopy
from types import SimpleNamespace
import unittest

from portal_tools.changxiang_ai_query.source_integrity import (
    SourceIntegrityError, deduplicate_headers, validate_detail_table,
)
from portal_tools.changxiang_ai_query.product_identity import (
    item_identifiers, matches_keycode, primary_keycode,
)


MODULE = SimpleNamespace(table_name="PurchasePlans", module_name="采购计划")


def detail():
    return {"detail_payload": {
        "rid": "P1", "module_name": "采购计划", "complete": True,
        "dataset": {"data": {
            "PurchasePlans": {"isChild": False, "data": {"rid": "P1", "PurchasePlanNo": "PLAN1"}},
            "PurchasePlansLine": {"isChild": True, "parent_table": "", "data": [
                {"rid": "L1", "pid": "P1", "ItemNo": "K1", "OrderQty": "12"},
                {"rid": "L2", "pid": "P1", "ItemNo": "K1", "OrderQty": "3"},
            ]},
        }},
    }}


def child(wrapped):
    return wrapped["detail_payload"]["dataset"]["data"]["PurchasePlansLine"]


class SourceIntegrityTests(unittest.TestCase):
    def validate(self, wrapped):
        return validate_detail_table(wrapped, MODULE, "P1", "PurchasePlansLine")

    def test_flattened_parent_collapses_once_but_keeps_different_parent_rids(self):
        headers = [
            {"rid": "P1", "ShippingDate": "2026-09-01", "PurchasePlansDelivery_rid__": "A"},
            {"rid": "P1", "ShippingDate": "2026-09-01", "PurchasePlansDelivery_rid__": "B"},
            {"rid": "P2", "ShippingDate": "2026-09-01", "PurchasePlansDelivery_rid__": "C"},
        ]
        before = deepcopy(headers)
        result = deduplicate_headers(headers)
        self.assertEqual(len(result), 2)
        self.assertEqual(result.collapsed_count, 1)
        self.assertTrue(result.source_warnings)
        self.assertEqual(headers, before)

    def test_same_parent_core_conflict_fails_and_caller_can_add_core_fields(self):
        for field in ("ShippingDate", "CustomerContractNo", "CustomerNo", "archived",
                      "ctime", "mtime", "sid", "Remark"):
            with self.subTest(field=field), self.assertRaises(SourceIntegrityError):
                deduplicate_headers([{"rid": "P1", field: "A"}, {"rid": "P1", field: "B"}])
        with self.assertRaises(SourceIntegrityError):
            deduplicate_headers([{"rid": "P1", "Custom": 1}, {"rid": "P1", "Custom": 2}],
                                identity_fields=("Custom",))

    def test_repeated_header_validation_preserves_original_evidence(self):
        original = deduplicate_headers([{"rid": "P1"}, {"rid": "P1"}, {"sid": 3}])
        again = deduplicate_headers(original)
        self.assertEqual(again, original)
        self.assertEqual(again.collapsed_count, 1)
        self.assertEqual(again.missing_identity_count, 1)
        self.assertEqual(again.source_warnings, original.source_warnings)

    def test_missing_core_value_can_be_filled_without_changing_source(self):
        rows = [{"rid": "P1", "CustomerNo": ""}, {"rid": "p1", "CustomerNo": "C1"}]
        result = deduplicate_headers(rows)
        self.assertEqual(result[0]["CustomerNo"], "C1")
        self.assertEqual(rows[0]["CustomerNo"], "")

    def test_same_business_number_with_distinct_rids_is_not_deduplicated(self):
        rows = [{"rid": "P1", "PurchasePlanNo": "SAME"}, {"rid": "P2", "PurchasePlanNo": "SAME"}]
        self.assertEqual(len(deduplicate_headers(rows)), 2)

    def test_missing_header_rid_preserved_with_explicit_limitation(self):
        result = deduplicate_headers([{"sid": 1}, {"sid": 1}])
        self.assertEqual(len(result), 2)
        self.assertEqual(result.missing_identity_count, 2)
        self.assertTrue(result.source_warnings)

    def test_contradictory_rid_aliases_fail(self):
        with self.assertRaises(SourceIntegrityError):
            deduplicate_headers([{"rid": "P1", "RecordID": "P2"}])

    def test_published_children_keep_distinct_lines_of_the_same_product(self):
        wrapped = detail()
        result = self.validate(wrapped)
        self.assertEqual([row["OrderQty"] for row in result], ["12", "3"])
        self.assertEqual(result.unverified_parent_count, 0)
        self.assertFalse(result.source_warnings)
        result[0]["OrderQty"] = "999"
        self.assertEqual(child(wrapped)["data"][0]["OrderQty"], "12")

    def test_historical_optional_metadata_absent_keeps_rows_with_evidence(self):
        wrapped = detail()
        tables = wrapped["detail_payload"]["dataset"]["data"]
        del tables["PurchasePlans"]
        del child(wrapped)["isChild"]
        del child(wrapped)["data"][0]["pid"]
        del child(wrapped)["data"][1]["rid"]
        result = self.validate(wrapped)
        self.assertEqual(len(result), 2)
        self.assertEqual(result.unverified_parent_count, 1)
        self.assertEqual(result.missing_identity_count, 1)
        self.assertEqual(len(result.source_warnings), 3)

    def test_boolean_and_historical_string_flags_accepted(self):
        for flag in (True, "true", "True"):
            with self.subTest(flag=flag):
                wrapped = detail()
                child(wrapped)["isChild"] = flag
                self.assertEqual(len(self.validate(wrapped)), 2)

    def test_contradictory_child_metadata_is_rejected(self):
        for field, value in (("isChild", False), ("isChild", 1), ("parent_table", "SalesOrders"),
                             ("table_name", "OtherLine"), ("row_count", 3), ("row_count", "2"),
                             ("complete", False), ("query_errors", {"x": "failed"})):
            with self.subTest(field=field, value=value), self.assertRaises(SourceIntegrityError):
                wrapped = detail()
                child(wrapped)[field] = value
                self.validate(wrapped)

    def test_parent_rid_aliases_accept_identity_or_reject_conflicts(self):
        for alias in ("parent_rid", "ParentRID", "ParentID", "PurchasePlansRID"):
            with self.subTest(alias=alias):
                wrapped = detail()
                line = child(wrapped)["data"][0]
                del line["pid"]
                line[alias] = "p1"
                self.assertEqual(self.validate(wrapped).unverified_parent_count, 0)
                line["pid"] = "OTHER"
                with self.assertRaises(SourceIntegrityError):
                    self.validate(wrapped)

    def test_duplicate_child_rid_stops_even_if_values_identical(self):
        wrapped = detail()
        child(wrapped)["data"].append(dict(child(wrapped)["data"][0]))
        with self.assertRaises(SourceIntegrityError):
            self.validate(wrapped)

    def test_main_record_and_envelope_identity_must_match(self):
        for location in ("main", "envelope"):
            with self.subTest(location=location), self.assertRaises(SourceIntegrityError):
                wrapped = detail()
                if location == "main":
                    wrapped["detail_payload"]["dataset"]["data"]["PurchasePlans"]["data"]["rid"] = "OTHER"
                else:
                    wrapped["detail_payload"]["rid"] = "OTHER"
                self.validate(wrapped)

    def test_child_business_number_conflict_not_confused_with_related_sales_order(self):
        wrapped = detail()
        line = child(wrapped)["data"][0]
        line["SalesOrderNo"] = "RELATED-SO"
        self.assertEqual(len(self.validate(wrapped)), 2)
        line["PurchasePlanNo"] = "OTHER-PLAN"
        with self.assertRaises(SourceIntegrityError):
            self.validate(wrapped)

    def test_missing_child_is_not_an_empty_complete_result(self):
        wrapped = detail()
        del wrapped["detail_payload"]["dataset"]["data"]["PurchasePlansLine"]
        with self.assertRaises(SourceIntegrityError) as caught:
            self.validate(wrapped)
        self.assertEqual(caught.exception.code, "source_incomplete")

    def test_explicit_empty_child_is_valid(self):
        wrapped = detail()
        child(wrapped)["data"] = []
        child(wrapped)["row_count"] = 0
        self.assertEqual(self.validate(wrapped), [])


class ProductIdentityTests(unittest.TestCase):
    def test_dual_code_pack_note_matches_whole_alias_and_groups_primary_once(self):
        first = {"ItemNo": "100100（200200*4A）"}
        second = {"ItemNo": "100100（200200*8A）"}
        self.assertEqual(primary_keycode(first), "100100")
        self.assertEqual(primary_keycode(second), "100100")
        self.assertEqual(item_identifiers(first), ("100100（200200*4A）", "100100", "200200", "200200*4A"))
        for query in ("100100", "200200", "200200*4A", "100100（200200*4A）"):
            self.assertTrue(matches_keycode(first, query))
        for query in ("100", "2002", "4A", "", "1001000"):
            self.assertFalse(matches_keycode(first, query))

    def test_ascii_dual_code_preserves_leading_zeroes_and_style_punctuation(self):
        row = {"ItemNo": "001-A(002.B)"}
        self.assertEqual(primary_keycode(row), "001-A")
        self.assertTrue(matches_keycode(row, "002.b"))
        self.assertFalse(matches_keycode(row, "2"))

    def test_customer_code_is_only_an_exact_alias_and_does_not_replace_primary(self):
        row = {"ItemNo": "PRODUCT", "CustomerItemNo": "CUSTOMER"}
        self.assertTrue(matches_keycode(row, "customer"))
        self.assertEqual(primary_keycode(row), "PRODUCT")
        self.assertEqual(item_identifiers(row), ("PRODUCT", "CUSTOMER"))

    def test_descriptions_malformed_compounds_and_numeric_objects_not_guessed(self):
        for raw in ("ITEM (blue)", "001（002/003）", "001（002*4A)"):
            self.assertEqual(primary_keycode({"ItemNo": raw}), raw)
            self.assertFalse(matches_keycode({"ItemNo": raw}, "001"))
        self.assertFalse(matches_keycode({"ItemNo": 1234.0}, "1234"))
        self.assertFalse(matches_keycode({"ItemNo": "001"}, 1))
        self.assertFalse(matches_keycode({"CHNItemName": "001", "Remark": "001"}, "001"))


if __name__ == "__main__":
    unittest.main()
