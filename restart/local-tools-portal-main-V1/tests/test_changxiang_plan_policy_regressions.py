"""Business regressions using synthetic records, including user-supplied codes."""

from __future__ import annotations

from datetime import datetime
from decimal import Decimal
import re
import unittest

from portal_tools.changxiang_ai_query.business_reports import business_report, pin_report_dates
from portal_tools.changxiang_ai_query.service import ChangxiangAIQueryError
import tests.test_changxiang_business_reports as fixtures


NOW = datetime(2026, 9, 14, 12)


class PurchasePlanPolicyRegressionTests(unittest.TestCase):
    # Reuse only the fixture builders.  Inheriting the test class would rerun
    # every older test and conceal this suite's actual coverage.
    add = fixtures.BusinessReportTests.add
    reader = fixtures.BusinessReportTests.reader
    lines = fixtures.BusinessReportTests.lines
    sales_lines = fixtures.BusinessReportTests.sales_lines

    def setUp(self):
        fixtures.BusinessReportTests.setUp(self)
        self.headers.clear()
        self.sales.clear()
        self.details.clear()

    def report(self, **overrides):
        payload = {
            "action": "plan_sales_detail", "customer": "",
            "start_date": "2026-09-01", "end_date_exclusive": "2026-09-15",
            **overrides,
        }
        if payload.get("scope") in {"history", "future"}:
            payload.pop("start_date", None)
            payload.pop("end_date_exclusive", None)
        return business_report(self.reader(), payload, now=NOW)

    def history(self, keycode="K1", **overrides):
        return self.report(action="plan_fulfillment_history", keycode=keycode,
                           scope="history", **overrides)

    def po_count(self, answer):
        facts = [fact for fact in answer.facts
                 if "PO" in str(fact.get("label", "")).upper()
                 and any(term in str(fact.get("label", "")) for term in ("次", "批"))]
        self.assertEqual(len(facts), 1, answer.facts)
        value = str(facts[0]["value"])
        self.assertRegex(value, r"^\d+(?:\s*(?:次|批))?$")
        return int(re.match(r"\d+", value).group())

    @staticmethod
    def visible(answer):
        return "\n".join((answer.answer, *(str(fact) for fact in answer.facts),
                          *answer.warnings, *answer.evidence))

    def assert_undetermined(self, callback, terms):
        try:
            answer = callback()
        except ChangxiangAIQueryError as exc:
            self.assertIn(exc.code, {"source_ambiguous", "source_incomplete", "source_invalid",
                                     "source_integrity_failed", "clarification_required"})
            self.assertTrue(any(term in str(exc) for term in terms), str(exc))
            return
        rendered = self.visible(answer)
        self.assertTrue(any(term in rendered for term in terms), rendered)
        self.assertTrue(any(term in rendered for term in ("无法", "不能", "待确认", "待核对", "未确认")), rendered)
        self.assertFalse(answer.records, "Unresolved records must not look like a complete numeric result")

    def test_po_count_deduplicates_across_plans_dates_and_product_lines(self):
        self.add("p1", "2026-09-01", [("K1", "10", "2", "PCS"), ("K1", "3", "2", "PCS")])
        self.add("p2", "2026-09-02", [("K1", "5", "2", "PCS")])
        for header in self.headers:
            header["CustomerContractNo"] = "SAME-PO"
        answer = self.history()
        self.assertEqual(self.po_count(answer), 1)
        self.assertIn("18 PCS", self.visible(answer))
        self.assertEqual({row["po"] for row in answer.records}, {"SAME-PO"})

    def test_same_po_text_at_different_customers_is_not_one_order(self):
        self.add("p1", "2026-09-01", [("K1", "10", "2", "PCS")])
        self.add("p2", "2026-09-02", [("K1", "5", "2", "PCS")])
        for header in self.headers:
            header["CustomerContractNo"] = "SHARED-TEXT"
        self.headers[1].update(CustomerNo="C2", CustomerShortName="Second customer")
        self.sales[1]["CustomerNo"] = "C2"
        answer = self.history()
        self.assertEqual(self.po_count(answer), 2)
        self.assertIn("15 PCS", self.visible(answer))

    def test_compound_primary_and_secondary_codes_find_same_product_once(self):
        # These are user-supplied identifiers; dates and quantities are synthetic.
        self.add("p1", "2026-09-01", [("43751136（72790618*4A）", "4", "2", "PCS")])
        self.add("p2", "2026-09-02", [("43751136（72790618*8A）", "8", "2", "PCS")])
        for query in ("43751136", "72790618"):
            with self.subTest(query=query):
                answer = self.history(query)
                self.assertEqual(self.po_count(answer), 2)
                self.assertIn("12 PCS", self.visible(answer))
                self.assertEqual({row["keycode"] for row in answer.records}, {"43751136"})
        grouped = self.report(keycode="43751136", group_by="product", metric="quantity")
        self.assertEqual(len(grouped.records), 1)
        self.assertEqual(Decimal(grouped.records[0]["value"]), Decimal("12"))

    def test_history_excludes_future_and_zero_quantity_and_includes_today(self):
        self.add("old", "2024-01-01", [("K1", "5", "2", "PCS")])
        self.add("today", "2026-09-14", [("K1", "2", "2", "PCS")])
        self.add("zero", "2026-09-01", [("K1", "0", "2", "PCS")])
        self.add("future", "2026-09-15", [("K1", "900", "2", "PCS")])
        answer = self.history()
        self.assertEqual(self.po_count(answer), 2)
        self.assertIn("7 PCS", self.visible(answer))
        self.assertEqual({row["po"] for row in answer.records}, {"POold", "POtoday"})

    def test_archived_plan_and_contract_are_not_treated_as_cancelled(self):
        self.add("archived", "2026-09-01", [("K1", "7", "2", "PCS")])
        self.add("cancelled", "2026-09-02", [("K1", "900", "2", "PCS")], status="已作废")
        self.headers[0]["archived"] = 1
        self.sales[0]["archived"] = 1
        answer = self.history()
        self.assertEqual(self.po_count(answer), 1)
        self.assertIn("7 PCS", self.visible(answer))
        self.assertEqual({row["po"] for row in answer.records}, {"POarchived"})

    def test_duplicate_business_plan_number_with_different_rids_blocks_quantity(self):
        self.add("copy1", "2026-09-01", [("K1", "10", "2", "PCS")])
        self.add("copy2", "2026-09-01", [("K1", "10", "2", "PCS")])
        for header in self.headers:
            header["PurchasePlanNo"] = "DUPLICATE-PLAN"
        self.assert_undetermined(lambda: self.report(keycode="K1", metric="quantity"), ("重复", "同一采购计划", "不唯一"))

    def add_confirmed_revision(self, *, latest_day, latest_quantity):
        self.add("old", "2026-09-01", [("K1", "10", "2", "PCS")])
        self.add("new", latest_day, [("K1", latest_quantity, "2", "PCS")])
        self.headers[0].update(PurchasePlanNo="REVISED-PLAN", CustomerContractNo="ONE-PO",
                               ctime="2026-08-01 10:00:00", mtime="2026-08-02 10:00:00", sid=1,
                               Remark="原备注")
        self.headers[1].update(PurchasePlanNo="REVISED-PLAN", CustomerContractNo="ONE-PO", SalesOrderNo="SOold",
                               ctime="2026-08-20 10:00:00", mtime="2026-08-21 10:00:00", sid=2,
                               Remark="原备注\n修订交期或取消数量")
        self.lines("new")[0]["SOL_RecordID"] = self.lines("old")[0]["SOL_RecordID"]

    def test_latest_zero_revision_cannot_restore_old_positive_quantity(self):
        self.add_confirmed_revision(latest_day="2026-09-01", latest_quantity="0")
        answer = self.history()
        self.assertFalse(answer.records)
        self.assertNotIn("10 PCS", self.visible(answer))
        self.assertTrue(any("旧版" in warning for warning in answer.warnings))

    def test_effective_revision_is_selected_before_period_filter(self):
        self.add_confirmed_revision(latest_day="2026-09-20", latest_quantity="10")
        historical = self.history()
        self.assertFalse(historical.records)
        upcoming = business_report(self.reader(), {"action": "next_delivery_products", "customer": "", "keycode": "K1"}, now=NOW)
        self.assertEqual({row["delivery"] for row in upcoming.records}, {"2026-09-20"})
        self.assertIn("10 PCS", self.visible(upcoming))

    def test_linked_contract_customer_conflict_cannot_cancel_another_customers_plan(self):
        self.add("p1", "2026-09-01", [("K1", "10", "2", "PCS")], status="已作废")
        self.sales[0]["CustomerNo"] = "WRONG-CUSTOMER"
        self.assert_undetermined(lambda: self.history(), ("客户", "关联"))

    def test_sales_detail_missing_parent_identity_is_reported_as_partial(self):
        self.add("p1", "2026-09-01", [("K1", "10", "2", "PCS")])
        self.lines("p1")[0]["pid"] = "p1"
        # Historical sales lines may omit pid. The amount is still traceable to
        # the detail receipt, but must not receive an unqualified verified badge.
        answer = self.report(metric="amount")
        self.assertEqual(answer.verification_status, "partial")
        self.assertTrue(any("SalesOrdersline" in warning and "父 RID" in warning
                            for warning in answer.warnings))

    def test_po_mistaken_for_keycode_is_identified_instead_of_zero_claim(self):
        self.add("p1", "2026-09-01", [("OTHER-PRODUCT", "10", "2", "PCS")])
        self.headers[0]["CustomerContractNo"] = "21964864"
        try:
            answer = self.history("21964864")
        except ChangxiangAIQueryError as exc:
            rendered = str(exc)
        else:
            rendered = self.visible(answer)
            self.assertFalse(answer.records)
        self.assertIn("21964864", rendered)
        self.assertTrue("PO" in rendered.upper() or "客户合同" in rendered, rendered)
        self.assertNotIn("完成出货次数为 0", rendered)

    def test_compound_po_cannot_be_guessed_as_one_or_multiple_product_batches(self):
        self.add("p1", "2026-09-01", [("K1", "10", "2", "PCS")])
        self.headers[0]["CustomerContractNo"] = "PO-A/PO-B"
        self.assert_undetermined(lambda: self.history(), ("PO", "客户合同"))

    def test_monthly_sales_amount_is_separate_by_month_and_sales_currency(self):
        self.add("aug", "2026-08-25", [("K1", "4", "5", "PCS")])
        self.add("sep_usd", "2026-09-01", [("K1", "3", "5", "PCS")])
        self.add("sep_cny", "2026-09-02", [("K2", "2", "7", "PCS")], currency="CNY")
        answer = self.report(start_date="2026-08-01", metric="amount", group_by="month")
        actual = {(str(row["month"]), str(row.get("unit") or row.get("currency"))): Decimal(row["value"])
                  for row in answer.records}
        self.assertEqual(actual, {("2026-08", "USD"): Decimal("20"),
                                  ("2026-09", "USD"): Decimal("15"),
                                  ("2026-09", "CNY"): Decimal("14")})

    def test_current_year_default_is_ytd_even_if_model_supplies_full_year(self):
        self.add("past", "2026-01-01", [("K1", "3", "2", "PCS")])
        self.add("today", "2026-09-14", [("K1", "2", "2", "PCS")])
        self.add("future", "2026-10-01", [("K1", "900", "2", "PCS")])
        payload = pin_report_dates({"action": "plan_sales_detail", "customer": "", "metric": "quantity",
                                    "start_date": "2026-01-01", "end_date_exclusive": "2027-01-01"},
                                   "今年销售量是多少", now=NOW)
        self.assertEqual(payload["start_date"], "2026-01-01")
        self.assertEqual(payload["end_date_exclusive"], "2026-09-15")
        answer = business_report(self.reader(), payload, now=NOW)
        self.assertEqual({row["po"] for row in answer.records}, {"POpast", "POtoday"})
        self.assertIn("5 PCS", self.visible(answer))


if __name__ == "__main__":
    unittest.main()
