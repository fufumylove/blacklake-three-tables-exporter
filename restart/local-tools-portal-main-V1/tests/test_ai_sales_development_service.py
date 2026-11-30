from __future__ import annotations

import json
import os
from pathlib import Path
import sqlite3
import tempfile
import unittest

from portal_tools.ai_sales_development import (
    AISalesDevelopmentService,
    AISalesDevelopmentStore,
    EligibilityError,
    IdempotencyConflictError,
    SCORE_DIMENSIONS,
    StateTransitionError,
    StoreConfigurationError,
    ValidationError,
)
from portal_tools.ai_sales_development.ai import (
    AiSalesOutputError,
    build_ai_messages,
    build_local_safe_sequence,
    validate_ai_result,
)


HIGH_SCORES = {
    "icp_fit": 25,
    "product_fit": 20,
    "procurement_likelihood": 12,
    "business_strength": 8,
    "contact_reliability": 6,
    "evidence_sufficiency": 5,
    "compliance_suitability": 4,
}
LOW_SCORES = {
    "icp_fit": 20,
    "product_fit": 18,
    "procurement_likelihood": 10,
    "business_strength": 7,
    "contact_reliability": 5,
    "evidence_sufficiency": 5,
    "compliance_suitability": 4,
}


class AISalesDevelopmentServiceTests(unittest.TestCase):
    def setUp(self) -> None:
        self._temporary_directory = tempfile.TemporaryDirectory(
            prefix="ai-sales-development-test-"
        )
        self.runtime_dir = Path(self._temporary_directory.name) / "runtime"
        self.service = AISalesDevelopmentService.from_runtime(self.runtime_dir)

    def tearDown(self) -> None:
        self._temporary_directory.cleanup()

    def _base_records(self) -> dict[str, dict[str, object]]:
        campaign = self.service.create_campaign(
            name="US Retail Buyers",
            country_code="US",
            country_name="United States",
            target_customer_type="retailer",
            product_direction="reviewed seasonal decorations",
            score_threshold=70,
            daily_limit=10,
            created_by_user_id=1,
        )
        company = self.service.upsert_company(
            name="Buyer Example",
            website="https://buyer.example.com/about",
            country_code="US",
            industry="retail",
            actor_user_id=1,
        )
        self.service.link_company_to_campaign(
            campaign_id=int(campaign["id"]),
            company_id=int(company["id"]),
            actor_user_id=1,
        )
        contact = self.service.upsert_contact(
            company_id=int(company["id"]),
            email="buyer@buyer.example.com",
            name="Buyer",
            verification_status="valid",
            source_url="https://buyer.example.com/contact",
            is_primary=True,
            actor_user_id=1,
        )
        evidence = self.service.add_evidence(
            company_id=int(company["id"]),
            source_url="https://buyer.example.com/about",
            supported_field="industry",
            excerpt="Buyer Example describes its retail business on this page.",
            fact_kind="source_fact",
            source_kind="company_website",
            credibility="high",
            actor_user_id=1,
        )
        product = self.service.upsert_product_profile(
            product_code="SKU-ALPHA",
            name_en="Reviewed Decoration",
            category="Decoration",
            review_status="draft",
            actor_user_id=1,
        )
        product = self.service.review_product(
            int(product["id"]), approved=True, actor_user_id=1
        )
        return {
            "campaign": campaign,
            "company": company,
            "contact": contact,
            "evidence": evidence,
            "product": product,
        }

    def _approve_campaign(self, campaign_id: int) -> None:
        self.service.update_campaign(
            campaign_id,
            compliance_status="allowed",
            sender_identity_ready=True,
            budget_available=True,
            automation_enabled=True,
            actor_user_id=1,
        )
        self.service.submit_campaign(campaign_id, actor_user_id=1)
        self.service.approve_campaign(campaign_id, actor_user_id=1)

    def _qualify(self, records: dict[str, dict[str, object]]) -> dict[str, object]:
        campaign_id = int(records["campaign"]["id"])
        company_id = int(records["company"]["id"])
        evidence_id = int(records["evidence"]["id"])
        self._approve_campaign(campaign_id)
        self.service.set_global_pause(False, actor_user_id=1)
        self.service.update_company_profile(
            company_id,
            profile_summary="Evidence-backed retail company profile.",
            ai_inferences={"evidence_ids": [evidence_id], "unknowns": []},
            confidence=0.8,
            provider="deepseek",
            model="test-model",
            actor_user_id=1,
        )
        score = self.service.score_company(
            campaign_id,
            company_id,
            scores=HIGH_SCORES,
            rationale="Every dimension is bounded by the cited company evidence.",
            confidence=0.8,
            evidence_ids=[evidence_id],
            provider="deepseek",
            model="test-model",
            actor_user_id=1,
        )
        recommendation = self.service.create_recommendation(
            campaign_id=campaign_id,
            company_id=company_id,
            product_profile_id=int(records["product"]["id"]),
            reason="Reviewed product direction matches the sourced company category.",
            confidence=0.75,
            evidence_ids=[evidence_id],
            actor_user_id=1,
        )
        records["score"] = score
        records["recommendation"] = recommendation
        return recommendation

    def _approved_ai_drafts(
        self, records: dict[str, dict[str, object]]
    ) -> list[dict[str, object]]:
        evidence_id = int(records["evidence"]["id"])
        recommendation_id = int(records["recommendation"]["id"])
        messages = [
            {
                "sequence_day": day,
                "subject": f"Reviewed product information — day {day}",
                "body": "Hello, this draft only uses reviewed product information and cited facts.",
                "evidence_ids": [evidence_id],
                "generation_source": "ai",
                "status": "approved",
            }
            for day in (0, 3, 7, 14)
        ]
        return self.service.replace_email_sequence(
            campaign_id=int(records["campaign"]["id"]),
            company_id=int(records["company"]["id"]),
            contact_id=int(records["contact"]["id"]),
            messages=messages,
            recommendation_id=recommendation_id,
            actor_user_id=1,
        )

    def _add_product(
        self,
        *,
        product_code: str,
        approved: bool,
    ) -> dict[str, object]:
        product = self.service.upsert_product_profile(
            product_code=product_code,
            name_en=f"Reviewed product {product_code}",
            category="Decoration",
            review_status="draft",
            actor_user_id=1,
        )
        if approved:
            product = self.service.review_product(
                int(product["id"]), approved=True, actor_user_id=1
            )
        return product

    def _ai_analysis_arguments(
        self,
        records: dict[str, dict[str, object]],
        *,
        product_ids: list[int] | None = None,
        marker: str = "first",
    ) -> dict[str, object]:
        evidence_id = int(records["evidence"]["id"])
        selected_products = product_ids or [int(records["product"]["id"])]
        return {
            "campaign_id": int(records["campaign"]["id"]),
            "company_id": int(records["company"]["id"]),
            "contact_id": int(records["contact"]["id"]),
            "profile": {
                "summary": f"Evidence-backed {marker} company profile.",
                "customer_type": "retailer",
                "unknowns": ["Buying cycle is not yet known."],
                "evidence_ids": [evidence_id],
            },
            "scores": dict(HIGH_SCORES),
            "score_rationale": f"Evidence-backed {marker} score rationale.",
            "score_evidence_ids": [evidence_id],
            "recommendations": [
                {
                    "product_id": product_id,
                    "reason": f"Evidence-backed {marker} fit for product {product_id}.",
                    "confidence": 0.8,
                    "evidence_ids": [evidence_id],
                }
                for product_id in selected_products
            ],
            "messages": [
                {
                    "sequence_day": day,
                    "subject": f"{marker.title()} reviewed product — day {day}",
                    "body": f"This {marker} draft uses reviewed product information.",
                    "evidence_ids": [evidence_id],
                    "product_ids": [
                        selected_products[index % len(selected_products)]
                    ],
                }
                for index, day in enumerate((0, 3, 7, 14))
            ],
            "confidence": 0.8,
            "provider": "deepseek",
            "model": "test-model",
            "actor_user_id": 1,
        }

    @staticmethod
    def _blocker_codes(result: dict[str, object]) -> set[str]:
        return {
            str(item["code"])
            for item in result["blockers"]
            if isinstance(item, dict) and "code" in item
        }

    def test_apply_ai_analysis_rolls_back_on_invalid_recommendation(self) -> None:
        records = self._base_records()
        unapproved = self._add_product(
            product_code="SKU-UNAPPROVED", approved=False
        )
        arguments = self._ai_analysis_arguments(
            records,
            product_ids=[
                int(records["product"]["id"]),
                int(unapproved["id"]),
            ],
        )
        company_before = self.service.get_company(int(records["company"]["id"]))
        audit_count_before = len(self.service.list_audit_events(limit=500))

        with self.assertRaises(ValidationError):
            self.service.apply_ai_analysis(**arguments)

        company_after = self.service.get_company(int(records["company"]["id"]))
        self.assertEqual(company_after["revision"], company_before["revision"])
        self.assertEqual(
            company_after["profile_summary"], company_before["profile_summary"]
        )
        self.assertEqual(self.service.list_scores(current_only=False), [])
        self.assertEqual(self.service.list_recommendations(), [])
        self.assertEqual(self.service.list_email_drafts(), [])
        self.assertEqual(
            len(self.service.list_audit_events(limit=500)), audit_count_before
        )

    def test_apply_ai_analysis_rolls_back_on_invalid_fourth_draft(self) -> None:
        records = self._base_records()
        second_product = self._add_product(product_code="SKU-BETA", approved=True)
        arguments = self._ai_analysis_arguments(
            records,
            product_ids=[
                int(records["product"]["id"]),
                int(second_product["id"]),
            ],
        )
        messages = arguments["messages"]
        self.assertIsInstance(messages, list)
        messages[-1]["evidence_ids"] = [999_999]
        company_before = self.service.get_company(int(records["company"]["id"]))
        audit_count_before = len(self.service.list_audit_events(limit=500))

        with self.assertRaises(ValidationError):
            self.service.apply_ai_analysis(**arguments)

        company_after = self.service.get_company(int(records["company"]["id"]))
        self.assertEqual(company_after["revision"], company_before["revision"])
        self.assertEqual(
            company_after["profile_summary"], company_before["profile_summary"]
        )
        self.assertEqual(self.service.list_scores(current_only=False), [])
        self.assertEqual(self.service.list_recommendations(), [])
        self.assertEqual(self.service.list_email_drafts(), [])
        self.assertEqual(
            len(self.service.list_audit_events(limit=500)), audit_count_before
        )

    def test_apply_ai_analysis_can_repeat_and_binds_each_draft_product(self) -> None:
        records = self._base_records()
        second_product = self._add_product(product_code="SKU-BETA", approved=True)
        product_ids = [
            int(records["product"]["id"]),
            int(second_product["id"]),
        ]

        first_arguments = self._ai_analysis_arguments(
            records, product_ids=product_ids, marker="first"
        )
        first = self.service.apply_ai_analysis(**first_arguments)
        first_recommendation_ids = {
            int(item["product_profile_id"]): int(item["id"])
            for item in first["recommendations"]
        }
        first_draft_ids = {
            int(item["sequence_day"]): int(item["id"])
            for item in first["drafts"]
        }
        for draft, message in zip(first["drafts"], first_arguments["messages"]):
            expected_product_id = int(message["product_ids"][0])
            self.assertEqual(
                int(draft["recommendation_id"]),
                first_recommendation_ids[expected_product_id],
            )

        second_arguments = self._ai_analysis_arguments(
            records, product_ids=product_ids, marker="second"
        )
        second = self.service.apply_ai_analysis(**second_arguments)
        second_recommendation_ids = {
            int(item["product_profile_id"]): int(item["id"])
            for item in second["recommendations"]
        }
        self.assertEqual(second_recommendation_ids, first_recommendation_ids)
        self.assertEqual(second["profile"]["profile_summary"], "Evidence-backed second company profile.")
        self.assertEqual(int(second["score"]["score_revision"]), 2)

        all_scores = self.service.list_scores(current_only=False)
        self.assertEqual(
            sorted(int(item["score_revision"]) for item in all_scores), [1, 2]
        )
        self.assertEqual(sum(bool(item["is_current"]) for item in all_scores), 1)
        recommendations = self.service.list_recommendations()
        self.assertEqual(len(recommendations), 2)
        self.assertTrue(all(int(item["revision"]) == 2 for item in recommendations))

        for draft, message in zip(second["drafts"], second_arguments["messages"]):
            day = int(draft["sequence_day"])
            expected_product_id = int(message["product_ids"][0])
            self.assertEqual(int(draft["id"]), first_draft_ids[day])
            self.assertEqual(
                int(draft["recommendation_id"]),
                second_recommendation_ids[expected_product_id],
            )
            self.assertEqual(int(draft["draft_version"]), 2)
            versions = self.service.list_email_draft_versions(int(draft["id"]))
            self.assertEqual(
                [int(item["draft_version"]) for item in versions], [2, 1]
            )

    def test_ai_regeneration_keeps_human_locks_across_successive_runs(self) -> None:
        records = self._base_records()
        first = self.service.apply_ai_analysis(
            **self._ai_analysis_arguments(records, marker="first")
        )
        day_zero = next(
            item for item in first["drafts"] if int(item["sequence_day"]) == 0
        )
        locked_copy = "Human-reviewed sentence that must remain unchanged."
        manually_locked = self.service.save_email_draft(
            campaign_id=int(records["campaign"]["id"]),
            company_id=int(records["company"]["id"]),
            contact_id=int(records["contact"]["id"]),
            sequence_day=0,
            subject="Human-reviewed subject",
            body=f"Generated introduction. {locked_copy}",
            recommendation_id=int(day_zero["recommendation_id"]),
            evidence_ids=[int(records["evidence"]["id"])],
            locked_sections=[locked_copy],
            generation_source="manual",
            status="draft",
            actor_user_id=1,
            expected_revision=int(day_zero["revision"]),
        )

        second_arguments = self._ai_analysis_arguments(records, marker="second")
        second_day_zero = next(
            item
            for item in second_arguments["messages"]
            if int(item["sequence_day"]) == 0
        )
        second_day_zero["body"] = f"Second generated introduction. {locked_copy}"
        second = self.service.apply_ai_analysis(**second_arguments)
        regenerated = next(
            item for item in second["drafts"] if int(item["sequence_day"]) == 0
        )
        self.assertEqual(regenerated["locked_sections"], [locked_copy])
        self.assertGreater(
            int(regenerated["draft_version"]), int(manually_locked["draft_version"])
        )

        third_arguments = self._ai_analysis_arguments(records, marker="third")
        with self.assertRaisesRegex(
            ValidationError, "重新生成内容不能覆盖已有人工锁定段落"
        ):
            self.service.apply_ai_analysis(**third_arguments)
        after_rejected_regeneration = self.service.get_email_draft(
            int(regenerated["id"])
        )
        self.assertEqual(after_rejected_regeneration["body"], regenerated["body"])
        self.assertEqual(
            after_rejected_regeneration["locked_sections"], [locked_copy]
        )
        self.assertEqual(
            int(after_rejected_regeneration["draft_version"]),
            int(regenerated["draft_version"]),
        )

    def test_paused_campaign_boundary_edit_requires_fresh_admin_approval(self) -> None:
        records = self._base_records()
        campaign_id = int(records["campaign"]["id"])
        self._approve_campaign(campaign_id)
        approved = self.service.get_campaign(campaign_id)
        self.assertEqual(approved["status"], "approved")
        self.assertIsNotNone(approved["approved_at"])

        paused = self.service.pause_campaign(
            campaign_id,
            reason="Review the approved daily limit.",
            actor_user_id=1,
        )
        edited = self.service.update_campaign(
            campaign_id,
            daily_limit=50,
            actor_user_id=1,
            expected_revision=int(paused["revision"]),
        )
        self.assertEqual(edited["status"], "draft")
        self.assertEqual(int(edited["daily_limit"]), 50)
        self.assertIsNone(edited["approved_by_user_id"])
        self.assertIsNone(edited["approved_at"])
        with self.assertRaises(StateTransitionError):
            self.service.resume_campaign(
                campaign_id,
                actor_user_id=1,
                expected_revision=int(edited["revision"]),
            )

    def test_resume_campaign_preserves_original_approval_attribution(self) -> None:
        records = self._base_records()
        campaign_id = int(records["campaign"]["id"])
        self._approve_campaign(campaign_id)
        approved = self.service.get_campaign(campaign_id)

        paused = self.service.pause_campaign(
            campaign_id,
            reason="Temporary operational pause.",
            actor_user_id=2,
            expected_revision=int(approved["revision"]),
        )
        resumed = self.service.resume_campaign(
            campaign_id,
            actor_user_id=2,
            expected_revision=int(paused["revision"]),
        )

        self.assertEqual(resumed["status"], "approved")
        self.assertEqual(
            int(resumed["approved_by_user_id"]),
            int(approved["approved_by_user_id"]),
        )
        self.assertEqual(resumed["approved_at"], approved["approved_at"])

    def test_store_defaults_permissions_and_idempotency(self) -> None:
        with self.assertRaises(StoreConfigurationError):
            AISalesDevelopmentStore("relative.db")
        db_path = self.service.store.db_path
        self.assertTrue(db_path.is_file())
        self.assertEqual(os.stat(db_path).st_mode & 0o777, 0o600)
        self.assertEqual(os.stat(db_path.parent).st_mode & 0o777, 0o700)
        self.assertTrue(self.service.get_global_pause()["global_paused"])

        arguments = {
            "name": "Idempotent Campaign",
            "country_code": "DE",
            "target_customer_type": "distributor",
            "product_direction": "reviewed products",
            "idempotency_key": "campaign-idempotency-1",
        }
        first = self.service.create_campaign(**arguments)
        second = self.service.create_campaign(**arguments)
        self.assertEqual(first["id"], second["id"])
        with self.assertRaises(IdempotencyConflictError):
            self.service.create_campaign(
                **{**arguments, "name": "Different Campaign"}
            )

    def test_score_threshold_is_hard_minimum_and_integer_inputs_are_strict(self) -> None:
        with self.assertRaises(ValidationError):
            self.service.create_campaign(
                name="Unsafe threshold",
                country_code="US",
                target_customer_type="retailer",
                product_direction="decorations",
                score_threshold=69,
            )
        with self.assertRaises(ValidationError):
            self.service.create_campaign(
                name="Unsafe daily limit",
                country_code="US",
                target_customer_type="retailer",
                product_direction="decorations",
                daily_limit=0,
            )
        records = self._base_records()
        self.assertEqual(records["campaign"]["compliance_status"], "unconfirmed")
        self.assertFalse(records["campaign"]["sender_identity_ready"])
        self.assertFalse(records["campaign"]["budget_available"])
        campaign_id = int(records["campaign"]["id"])
        with self.assertRaises(ValidationError):
            self.service.update_campaign(campaign_id, score_threshold=69)
        with self.assertRaises(sqlite3.IntegrityError):
            with self.service.store.transaction() as connection:
                connection.execute(
                    "UPDATE asd_campaigns SET score_threshold = 69 WHERE id = ?",
                    (campaign_id,),
                )
        with self.assertRaises(ValidationError):
            self.service.get_campaign(True)
        with self.assertRaises(ValidationError):
            self.service.get_company(1.0)

        invalid_scores = dict(HIGH_SCORES)
        invalid_scores["icp_fit"] = 24.5
        with self.assertRaises(ValidationError):
            self.service.score_company(
                campaign_id,
                int(records["company"]["id"]),
                scores=invalid_scores,
            )
        with self.assertRaises(ValidationError):
            self.service.save_email_draft(
                campaign_id=campaign_id,
                company_id=int(records["company"]["id"]),
                contact_id=int(records["contact"]["id"]),
                sequence_day=False,
                subject="Generic",
                body="Generic human-review draft.",
                generation_source="local_safe_fallback",
            )
        invalid_sequence = [
            {
                "sequence_day": day,
                "subject": "Generic",
                "body": "Generic human-review draft.",
                "generation_source": "local_safe_fallback",
            }
            for day in (False, 3, 7, 14)
        ]
        with self.assertRaises(ValidationError):
            self.service.replace_email_sequence(
                campaign_id=campaign_id,
                company_id=int(records["company"]["id"]),
                contact_id=int(records["contact"]["id"]),
                messages=invalid_sequence,
            )

    def test_create_campaign_persists_preflight_flags_and_idempotency_payload(self) -> None:
        arguments = {
            "name": "Preflight-ready campaign",
            "country_code": "GB",
            "target_customer_type": "retailer",
            "product_direction": "reviewed products",
            "compliance_status": "allowed",
            "sender_identity_ready": True,
            "budget_available": True,
            "idempotency_key": "campaign-preflight-1",
        }
        campaign = self.service.create_campaign(**arguments)
        self.assertEqual(campaign["compliance_status"], "allowed")
        self.assertTrue(campaign["sender_identity_ready"])
        self.assertTrue(campaign["budget_available"])
        duplicate = self.service.create_campaign(**arguments)
        self.assertEqual(duplicate["id"], campaign["id"])
        with self.assertRaises(IdempotencyConflictError):
            self.service.create_campaign(
                **{**arguments, "budget_available": False}
            )
        with self.assertRaises(ValidationError):
            self.service.create_campaign(
                **{**arguments, "idempotency_key": None, "sender_identity_ready": "true"}
            )
        with self.assertRaises(ValidationError):
            self.service.create_campaign(
                **{**arguments, "idempotency_key": None, "compliance_status": "unknown"}
            )

    def test_source_evidence_fail_closed_and_explicit_local_fallback(self) -> None:
        records = self._base_records()
        campaign_id = int(records["campaign"]["id"])
        company_id = int(records["company"]["id"])
        contact_id = int(records["contact"]["id"])
        evidence_id = int(records["evidence"]["id"])

        with self.assertRaises(ValidationError):
            self.service.update_company_profile(
                company_id,
                profile_summary="Unsupported AI profile",
                ai_inferences={"evidence_ids": []},
                provider="deepseek",
                model="test-model",
            )
        inference_only = self.service.add_evidence(
            company_id=company_id,
            source_url="https://buyer.example.com/inference",
            supported_field="likely_need",
            excerpt="Unverified model inference.",
            fact_kind="ai_inference",
            source_kind="manual",
        )
        with self.assertRaises(ValidationError):
            self.service.update_company_profile(
                company_id,
                profile_summary="Inference-only AI profile",
                ai_inferences={"evidence_ids": [int(inference_only["id"])]},
                provider="deepseek",
                model="test-model",
            )
        self.service.update_company_profile(
            company_id,
            profile_summary="Source-backed AI profile",
            ai_inferences={"evidence_ids": [evidence_id]},
            provider="deepseek",
            model="test-model",
        )

        with self.assertRaises(ValidationError):
            self.service.score_company(
                campaign_id,
                company_id,
                scores=HIGH_SCORES,
                provider="deepseek",
                model="test-model",
            )
        with self.assertRaises(ValidationError):
            self.service.create_recommendation(
                campaign_id=campaign_id,
                company_id=company_id,
                product_profile_id=int(records["product"]["id"]),
                reason="Unsupported recommendation",
                confidence=0.7,
            )
        with self.assertRaises(ValidationError):
            self.service.save_email_draft(
                campaign_id=campaign_id,
                company_id=company_id,
                contact_id=contact_id,
                sequence_day=0,
                subject="Unsupported AI draft",
                body="This draft has no cited source evidence.",
                generation_source="ai",
            )

        fallback = self.service.save_email_draft(
            campaign_id=campaign_id,
            company_id=company_id,
            contact_id=contact_id,
            sequence_day=0,
            subject="Generic human-review draft",
            body="Hello, would this product category be relevant to your team?",
            generation_source="local_safe_fallback",
        )
        self.assertEqual(fallback["generation_source"], "local_safe_fallback")
        self.assertEqual(fallback["evidence_ids"], [])
        revised = self.service.save_email_draft(
            campaign_id=campaign_id,
            company_id=company_id,
            contact_id=contact_id,
            sequence_day=0,
            subject="Human-reviewed generic draft",
            body="Hello, a person reviewed this generic draft before any queue action.",
            generation_source="manual",
            expected_revision=int(fallback["revision"]),
        )
        versions = self.service.list_email_draft_versions(int(revised["id"]))
        self.assertEqual([item["draft_version"] for item in versions], [2, 1])
        self.assertEqual(
            [item["generation_source"] for item in versions],
            ["manual", "local_safe_fallback"],
        )
        with self.assertRaises(ValidationError):
            self.service.save_email_draft(
                campaign_id=campaign_id,
                company_id=company_id,
                contact_id=contact_id,
                sequence_day=3,
                subject="Invalid fallback",
                body="A fallback must remain generic.",
                evidence_ids=[evidence_id],
                generation_source="local_safe_fallback",
            )

    def test_all_required_eligibility_blockers(self) -> None:
        records = self._base_records()
        campaign_id = int(records["campaign"]["id"])
        company_id = int(records["company"]["id"])
        contact_id = int(records["contact"]["id"])
        product_id = int(records["product"]["id"])
        evidence_id = int(records["evidence"]["id"])
        unverified = self.service.upsert_contact(
            company_id=company_id,
            email="unknown@buyer.example.com",
            verification_status="unverified",
            source_url="https://buyer.example.com/contact",
        )
        self.service.score_company(
            campaign_id,
            company_id,
            scores=LOW_SCORES,
            evidence_ids=[evidence_id],
        )

        initial = self.service.evaluate_send_eligibility(
            campaign_id=campaign_id,
            company_id=company_id,
            contact_id=contact_id,
            product_profile_id=product_id,
        )
        initial_codes = self._blocker_codes(initial)
        self.assertIn("system_paused", initial_codes)
        self.assertIn("campaign_not_approved", initial_codes)
        self.assertIn("automation_disabled", initial_codes)
        self.assertIn("score_below_threshold", initial_codes)

        self._approve_campaign(campaign_id)
        self.service.set_global_pause(False, actor_user_id=1)
        below_threshold = self.service.evaluate_send_eligibility(
            campaign_id=campaign_id,
            company_id=company_id,
            contact_id=contact_id,
            product_profile_id=product_id,
        )
        self.assertIn("score_below_threshold", self._blocker_codes(below_threshold))
        missing_contact = self.service.evaluate_send_eligibility(
            campaign_id=campaign_id,
            company_id=company_id,
            product_profile_id=product_id,
        )
        self.assertIn("contact_missing", self._blocker_codes(missing_contact))
        invalid_contact = self.service.evaluate_send_eligibility(
            campaign_id=campaign_id,
            company_id=company_id,
            contact_id=int(unverified["id"]),
            product_profile_id=product_id,
        )
        self.assertIn("email_not_valid", self._blocker_codes(invalid_contact))
        no_product = self.service.evaluate_send_eligibility(
            campaign_id=campaign_id,
            company_id=company_id,
            contact_id=contact_id,
        )
        self.assertIn("approved_product_missing", self._blocker_codes(no_product))

        self.service.add_evidence(
            company_id=company_id,
            source_url="https://buyer.example.com/conflict",
            supported_field="industry",
            excerpt="This source conflicts with the earlier classification.",
            has_conflict=True,
        )
        conflict = self.service.evaluate_send_eligibility(
            campaign_id=campaign_id,
            company_id=company_id,
            contact_id=contact_id,
            product_profile_id=product_id,
        )
        self.assertIn("evidence_conflict", self._blocker_codes(conflict))

        self.service.add_suppression(
            scope_type="email",
            value="buyer@buyer.example.com",
            reason="recipient opted out",
        )
        suppressed = self.service.evaluate_send_eligibility(
            campaign_id=campaign_id,
            company_id=company_id,
            contact_id=contact_id,
            product_profile_id=product_id,
        )
        self.assertIn("email_suppressed", self._blocker_codes(suppressed))

    def test_happy_path_queue_state_machine_and_suppression(self) -> None:
        records = self._base_records()
        self._qualify(records)
        summary = self.service.get_company_summary(int(records["company"]["id"]))
        self.assertEqual(summary["score"], sum(HIGH_SCORES.values()))
        self.assertEqual(summary["evidence_count"], 1)
        self.assertEqual(summary["contact_count"], 1)
        self.assertEqual(summary["verified_email_count"], 1)
        listed = self.service.list_company_summaries(
            campaign_id=int(records["campaign"]["id"])
        )
        self.assertEqual(len(listed), 1)
        self.assertEqual(listed[0]["score"], sum(HIGH_SCORES.values()))
        self.assertEqual(listed[0]["evidence_count"], 1)
        self.assertEqual(listed[0]["contact_count"], 1)
        self.assertEqual(listed[0]["verified_email_count"], 1)
        self.assertEqual(self.service.overview_stats()["qualified_companies"], 1)
        drafts = sorted(self._approved_ai_drafts(records), key=lambda item: item["sequence_day"])
        outbound = [
            self.service.queue_draft(
                int(draft["id"]),
                scheduled_at=f"2030-01-{index + 1:02d}T00:00:00+00:00",
                actor_user_id=1,
            )
            for index, draft in enumerate(drafts)
        ]

        sent = self.service.transition_outbound_message(
            int(outbound[0]["id"]), "locked", actor_user_id=1
        )
        sent = self.service.transition_outbound_message(
            int(sent["id"]), "sending", actor_user_id=1
        )
        sent = self.service.transition_outbound_message(
            int(sent["id"]),
            "sent",
            actor_user_id=1,
            provider_message_id="<test-message@example.invalid>",
        )
        locked = self.service.transition_outbound_message(
            int(outbound[1]["id"]), "locked", actor_user_id=1
        )
        unknown = self.service.transition_outbound_message(
            int(outbound[2]["id"]), "locked", actor_user_id=1
        )
        unknown = self.service.transition_outbound_message(
            int(unknown["id"]), "sending", actor_user_id=1
        )
        unknown = self.service.transition_outbound_message(
            int(unknown["id"]),
            "send_unknown",
            actor_user_id=1,
            error_code="provider_timeout",
            error_message="Delivery result was not confirmed.",
        )

        self.service.add_suppression(
            scope_type="domain",
            value="BUYER.EXAMPLE.COM",
            reason="domain-level opt out",
            actor_user_id=1,
        )
        self.assertEqual(
            self.service.get_outbound_message(int(sent["id"]))["state"], "sent"
        )
        self.assertEqual(
            self.service.get_outbound_message(int(locked["id"]))["state"], "cancelled"
        )
        self.assertEqual(
            self.service.get_outbound_message(int(outbound[3]["id"]))["state"],
            "cancelled",
        )
        self.assertEqual(
            self.service.get_outbound_message(int(unknown["id"]))["state"],
            "send_unknown",
        )
        with self.assertRaises(StateTransitionError):
            self.service.transition_outbound_message(int(unknown["id"]), "queued")

        activity = self.service.add_crm_activity(
            campaign_id=int(records["campaign"]["id"]),
            company_id=int(records["company"]["id"]),
            activity_type="stage_change",
            to_stage="contacted",
            note="First reviewed outreach recorded.",
            actor_user_id=1,
        )
        self.assertEqual(activity["to_stage"], "contacted")
        self.assertGreaterEqual(len(self.service.list_audit_events(limit=200)), 20)
        self.assertEqual(
            self.service.get_company_by_domain("https://BUYER.example.com/contact")["id"],
            records["company"]["id"],
        )
        self.assertEqual(
            self.service.get_product_profile_by_code(" sku-alpha ")["id"],
            records["product"]["id"],
        )

    def test_send_transition_rechecks_gates_and_send_unknown_cannot_retry(self) -> None:
        records = self._base_records()
        self._qualify(records)
        draft = self._approved_ai_drafts(records)[0]
        outbound = self.service.queue_draft(
            int(draft["id"]),
            scheduled_at="2030-01-01T00:00:00+00:00",
            actor_user_id=1,
        )

        self.service.set_global_pause(
            True, reason="Pre-send safety pause.", actor_user_id=1
        )
        with self.assertRaises(EligibilityError):
            self.service.transition_outbound_message(
                int(outbound["id"]), "locked", actor_user_id=1
            )
        self.assertEqual(
            self.service.get_outbound_message(int(outbound["id"]))["state"],
            "queued",
        )

        self.service.set_global_pause(False, actor_user_id=1)
        locked = self.service.transition_outbound_message(
            int(outbound["id"]), "locked", actor_user_id=1
        )
        self.service.review_product(
            int(records["product"]["id"]),
            review_status="disabled",
            actor_user_id=1,
        )
        with self.assertRaises(EligibilityError):
            self.service.transition_outbound_message(
                int(locked["id"]), "sending", actor_user_id=1
            )
        self.assertEqual(
            self.service.get_outbound_message(int(locked["id"]))["state"],
            "locked",
        )

        self.service.review_product(
            int(records["product"]["id"]), approved=True, actor_user_id=1
        )
        self.service.pause_campaign(
            int(records["campaign"]["id"]),
            reason="Pre-send safety pause.",
            actor_user_id=1,
        )
        with self.assertRaises(EligibilityError):
            self.service.transition_outbound_message(
                int(locked["id"]), "sending", actor_user_id=1
            )
        self.service.resume_campaign(
            int(records["campaign"]["id"]), actor_user_id=1
        )

        sending = self.service.transition_outbound_message(
            int(locked["id"]), "sending", actor_user_id=1
        )
        unknown = self.service.transition_outbound_message(
            int(sending["id"]),
            "send_unknown",
            actor_user_id=1,
            error_code="provider_timeout",
        )
        with self.assertRaises(StateTransitionError):
            self.service.transition_outbound_message(
                int(unknown["id"]),
                "failed",
                actor_user_id=1,
                error_code="assumed_failed",
            )
        self.assertEqual(
            self.service.get_outbound_message(int(unknown["id"]))["state"],
            "send_unknown",
        )
        cancelled = self.service.transition_outbound_message(
            int(unknown["id"]), "cancelled", actor_user_id=1
        )
        self.assertEqual(cancelled["state"], "cancelled")

    def test_product_profile_update_makes_old_recommendation_stale(self) -> None:
        records = self._base_records()
        self._qualify(records)
        draft = self._approved_ai_drafts(records)[0]
        outbound = self.service.queue_draft(
            int(draft["id"]),
            scheduled_at="2030-01-05T00:00:00+00:00",
            actor_user_id=1,
        )

        updated_product = self.service.upsert_product_profile(
            product_code="SKU-ALPHA",
            name_en="Reviewed Decoration — revised profile",
            category="Decoration",
            description="A newly revised and reviewed product profile.",
            review_status="approved",
            actor_user_id=1,
        )
        self.assertEqual(int(updated_product["profile_version"]), 2)
        eligibility = self.service.evaluate_send_eligibility(
            campaign_id=int(records["campaign"]["id"]),
            company_id=int(records["company"]["id"]),
            contact_id=int(records["contact"]["id"]),
            recommendation_id=int(records["recommendation"]["id"]),
        )
        self.assertIn("recommendation_stale", self._blocker_codes(eligibility))
        with self.assertRaises(EligibilityError):
            self.service.transition_outbound_message(
                int(outbound["id"]), "locked", actor_user_id=1
            )
        self.assertEqual(
            self.service.get_outbound_message(int(outbound["id"]))["state"],
            "queued",
        )

    def test_reply_stops_future_outreach_without_rewriting_send_outcomes(self) -> None:
        records = self._base_records()
        self._qualify(records)
        with self.assertRaises(ValidationError):
            self.service.add_crm_activity(
                campaign_id=int(records["campaign"]["id"]),
                company_id=int(records["company"]["id"]),
                activity_type="reply",
                to_stage="engaged",
                note="A reply cannot keep an automatically sendable stage.",
                actor_user_id=1,
            )
        drafts = sorted(
            self._approved_ai_drafts(records), key=lambda item: item["sequence_day"]
        )
        outbound = [
            self.service.queue_draft(
                int(draft["id"]),
                scheduled_at=f"2030-02-{index + 1:02d}T00:00:00+00:00",
                actor_user_id=1,
            )
            for index, draft in enumerate(drafts)
        ]
        sent = self.service.transition_outbound_message(
            int(outbound[0]["id"]), "locked", actor_user_id=1
        )
        sent = self.service.transition_outbound_message(
            int(sent["id"]), "sending", actor_user_id=1
        )
        sent = self.service.transition_outbound_message(
            int(sent["id"]),
            "sent",
            actor_user_id=1,
            provider_message_id="<reply-stop-sent@example.invalid>",
        )
        unknown = self.service.transition_outbound_message(
            int(outbound[1]["id"]), "locked", actor_user_id=1
        )
        unknown = self.service.transition_outbound_message(
            int(unknown["id"]), "sending", actor_user_id=1
        )
        unknown = self.service.transition_outbound_message(
            int(unknown["id"]),
            "send_unknown",
            actor_user_id=1,
            error_code="provider_timeout",
        )
        locked = self.service.transition_outbound_message(
            int(outbound[2]["id"]), "locked", actor_user_id=1
        )

        second_contact = self.service.upsert_contact(
            company_id=int(records["company"]["id"]),
            email="second@buyer.example.com",
            verification_status="valid",
            source_url="https://buyer.example.com/contact",
            actor_user_id=1,
        )
        standalone = self.service.save_email_draft(
            campaign_id=int(records["campaign"]["id"]),
            company_id=int(records["company"]["id"]),
            contact_id=int(second_contact["id"]),
            recommendation_id=int(records["recommendation"]["id"]),
            sequence_day=0,
            subject="Standalone future draft",
            body="Reviewed facts for a future human-reviewed draft.",
            evidence_ids=[int(records["evidence"]["id"])],
            status="approved",
            actor_user_id=1,
        )
        failed_draft = self.service.save_email_draft(
            campaign_id=int(records["campaign"]["id"]),
            company_id=int(records["company"]["id"]),
            contact_id=int(second_contact["id"]),
            recommendation_id=int(records["recommendation"]["id"]),
            sequence_day=3,
            subject="Failed future draft",
            body="Reviewed facts for a failed send attempt.",
            evidence_ids=[int(records["evidence"]["id"])],
            status="approved",
            actor_user_id=1,
        )
        failed = self.service.queue_draft(
            int(failed_draft["id"]),
            scheduled_at="2030-02-10T00:00:00+00:00",
            actor_user_id=1,
        )
        failed = self.service.transition_outbound_message(
            int(failed["id"]), "locked", actor_user_id=1
        )
        failed = self.service.transition_outbound_message(
            int(failed["id"]), "sending", actor_user_id=1
        )
        failed = self.service.transition_outbound_message(
            int(failed["id"]),
            "failed",
            actor_user_id=1,
            error_code="provider_rejected",
        )
        sending_draft = self.service.save_email_draft(
            campaign_id=int(records["campaign"]["id"]),
            company_id=int(records["company"]["id"]),
            contact_id=int(second_contact["id"]),
            recommendation_id=int(records["recommendation"]["id"]),
            sequence_day=7,
            subject="In-flight draft",
            body="Reviewed facts for an in-flight send attempt.",
            evidence_ids=[int(records["evidence"]["id"])],
            status="approved",
            actor_user_id=1,
        )
        sending = self.service.queue_draft(
            int(sending_draft["id"]),
            scheduled_at="2030-02-11T00:00:00+00:00",
            actor_user_id=1,
        )
        sending = self.service.transition_outbound_message(
            int(sending["id"]), "locked", actor_user_id=1
        )
        sending = self.service.transition_outbound_message(
            int(sending["id"]), "sending", actor_user_id=1
        )

        reply = self.service.add_crm_activity(
            campaign_id=int(records["campaign"]["id"]),
            company_id=int(records["company"]["id"]),
            activity_type="reply",
            note="Recipient replied; stop all future outreach.",
            actor_user_id=1,
        )
        self.assertEqual(reply["to_stage"], "replied")
        self.assertEqual(
            self.service.get_company(int(records["company"]["id"]))["crm_stage"],
            "replied",
        )
        self.assertEqual(self.service.get_outbound_message(int(sent["id"]))["state"], "sent")
        self.assertEqual(
            self.service.get_outbound_message(int(unknown["id"]))["state"],
            "send_unknown",
        )
        self.assertEqual(
            self.service.get_outbound_message(int(locked["id"]))["state"],
            "cancelled",
        )
        self.assertEqual(
            self.service.get_outbound_message(int(outbound[3]["id"]))["state"],
            "cancelled",
        )
        self.assertEqual(
            self.service.get_outbound_message(int(failed["id"]))["state"],
            "cancelled",
        )
        self.assertEqual(
            self.service.get_outbound_message(int(sending["id"]))["state"],
            "sending",
        )

        self.assertEqual(self.service.get_email_draft(int(drafts[0]["id"]))["status"], "queued")
        self.assertEqual(self.service.get_email_draft(int(drafts[1]["id"]))["status"], "queued")
        self.assertEqual(self.service.get_email_draft(int(drafts[2]["id"]))["status"], "cancelled")
        self.assertEqual(self.service.get_email_draft(int(drafts[3]["id"]))["status"], "cancelled")
        self.assertEqual(
            self.service.get_email_draft(int(standalone["id"]))["status"],
            "cancelled",
        )
        self.assertEqual(
            self.service.get_email_draft(int(failed_draft["id"]))["status"],
            "cancelled",
        )
        self.assertEqual(
            self.service.get_email_draft(int(sending_draft["id"]))["status"],
            "queued",
        )
        with self.assertRaises(StateTransitionError):
            self.service.transition_outbound_message(
                int(failed["id"]), "queued", actor_user_id=1
            )
        self.assertTrue(
            any(
                event["action"] == "outreach.stopped_for_reply"
                for event in self.service.list_audit_events(limit=500)
            )
        )
        post_reply_eligibility = self.service.evaluate_send_eligibility(
            campaign_id=int(records["campaign"]["id"]),
            company_id=int(records["company"]["id"]),
            contact_id=int(second_contact["id"]),
            recommendation_id=int(records["recommendation"]["id"]),
        )
        self.assertIn(
            "crm_stage_not_sendable", self._blocker_codes(post_reply_eligibility)
        )
        post_reply_draft = self.service.save_email_draft(
            campaign_id=int(records["campaign"]["id"]),
            company_id=int(records["company"]["id"]),
            contact_id=int(second_contact["id"]),
            recommendation_id=int(records["recommendation"]["id"]),
            sequence_day=14,
            subject="Post-reply draft",
            body="This draft must remain blocked while the CRM stage is replied.",
            evidence_ids=[int(records["evidence"]["id"])],
            status="approved",
            actor_user_id=1,
        )
        with self.assertRaises(EligibilityError):
            self.service.queue_draft(
                int(post_reply_draft["id"]),
                scheduled_at="2030-02-12T00:00:00+00:00",
                actor_user_id=1,
            )

    def test_queue_rejects_ineligible_draft(self) -> None:
        records = self._base_records()
        draft = self.service.save_email_draft(
            campaign_id=int(records["campaign"]["id"]),
            company_id=int(records["company"]["id"]),
            contact_id=int(records["contact"]["id"]),
            sequence_day=0,
            subject="Manual draft",
            body="Human-authored draft for review.",
            status="approved",
        )
        with self.assertRaises(EligibilityError):
            self.service.queue_draft(
                int(draft["id"]), scheduled_at="2030-01-01T00:00:00+00:00"
            )


class AISalesDevelopmentAIValidationTests(unittest.TestCase):
    def _context(self) -> dict[str, object]:
        return {
            "company": {"id": 1, "name": "Buyer Example"},
            "campaign": {"id": 2, "name": "US Buyers", "language": "en"},
            "evidence": [
                {
                    "id": 11,
                    "supported_field": "industry",
                    "excerpt": "The company describes its retail business.",
                    "source_url": "https://buyer.example.com/about",
                    "fact_kind": "source_fact",
                }
            ],
            "approved_products": [
                {
                    "id": 22,
                    "product_code": "SKU-ALPHA",
                    "name_en": "Reviewed Decoration",
                    "review_status": "approved",
                }
            ],
        }

    def _payload(self) -> dict[str, object]:
        return {
            "profile": {
                "summary": "Evidence-backed retail company.",
                "customer_type": "retailer",
                "target_markets": ["US"],
                "procurement_signals": ["Product category is shown on its site."],
                "likely_needs": [],
                "risks": [],
                "unknowns": ["No current buying cycle is known."],
                "evidence_ids": [11],
            },
            "score": {
                key: {
                    "score": min(maximum, 5),
                    "rationale": "Bounded by evidence 11.",
                    "evidence_ids": [11],
                    "inferred": False,
                }
                for key, maximum in SCORE_DIMENSIONS.items()
            },
            "confidence": 0.7,
            "recommendations": [
                {
                    "product_id": 22,
                    "reason": "Reviewed product category may fit.",
                    "confidence": 0.7,
                    "evidence_ids": [11],
                }
            ],
            "email_sequence": [
                {
                    "sequence_day": day,
                    "subject": f"Product category follow-up {day}",
                    "body": (
                        "Would reviewed product information be useful to your team? "
                        "Reply unsubscribe if you prefer no further contact."
                        if day == 14
                        else "Would reviewed product information be useful to your team?"
                    ),
                    "evidence_ids": [11],
                    "product_ids": [22],
                }
                for day in (0, 3, 7, 14)
            ],
        }

    def test_ai_contract_is_evidence_bounded_and_integer_strict(self) -> None:
        validated = validate_ai_result(json.dumps(self._payload()), self._context())
        self.assertTrue(validated.profile["evidence_ids"])
        self.assertTrue(all(message["generation_source"] == "ai" for message in validated.messages))

        empty_profile_evidence = self._payload()
        empty_profile_evidence["profile"]["evidence_ids"] = []
        with self.assertRaises(AiSalesOutputError):
            validate_ai_result(json.dumps(empty_profile_evidence), self._context())

        boolean_id = self._payload()
        boolean_id["recommendations"][0]["product_id"] = True
        with self.assertRaises(AiSalesOutputError):
            validate_ai_result(json.dumps(boolean_id), self._context())

        float_id = self._payload()
        float_id["recommendations"][0]["product_id"] = 22.0
        with self.assertRaises(AiSalesOutputError):
            validate_ai_result(json.dumps(float_id), self._context())

        boolean_day = self._payload()
        boolean_day["email_sequence"][0]["sequence_day"] = False
        with self.assertRaises(AiSalesOutputError):
            validate_ai_result(json.dumps(boolean_day), self._context())

        float_score = self._payload()
        float_score["score"]["icp_fit"]["score"] = 5.0
        with self.assertRaises(AiSalesOutputError):
            validate_ai_result(json.dumps(float_score), self._context())

    def test_ai_prompt_includes_target_contact_and_reviewed_product_facts(self) -> None:
        context = self._context()
        context["campaign"].update(
            {
                "country_code": "DE",
                "target_customer_type": "retailer",
                "target_industry": "home decoration",
            }
        )
        context["company"].update(
            {
                "country_code": "FR",
                "industry": "specialty retail",
            }
        )
        context["selected_contact"] = {
            "id": 33,
            "name": "Alex Buyer",
            "title": "Senior Buyer",
            "department": "Purchasing",
            "email": "alex@buyer.example.com",
            "contact_type": "named",
            "verification_status": "valid",
        }
        context["approved_products"][0].update(
            {
                "specs": "12 cm, hand-painted wood",
                "moq": "120 pieces",
                "lead_time": "30 days",
                "certifications": "BSCI audit record",
            }
        )

        messages = build_ai_messages(context)
        self.assertEqual([message["role"] for message in messages], ["system", "user"])
        prompt_context = json.loads(
            messages[1]["content"].split("\nEvidence-bounded context:\n", 1)[1]
        )
        self.assertEqual(prompt_context["campaign"]["country"], "DE")
        self.assertEqual(prompt_context["campaign"]["customer_type"], "retailer")
        self.assertEqual(prompt_context["company"]["country"], "FR")
        self.assertEqual(
            prompt_context["selected_contact"],
            {
                "id": 33,
                "name": "Alex Buyer",
                "title": "Senior Buyer",
                "department": "Purchasing",
                "email": "alex@buyer.example.com",
                "contact_type": "named",
                "verification_status": "valid",
            },
        )
        prompted_product = prompt_context["approved_products"][0]
        self.assertEqual(prompted_product["specs"], "12 cm, hand-painted wood")
        self.assertEqual(prompted_product["moq"], "120 pieces")
        self.assertEqual(prompted_product["lead_time"], "30 days")
        self.assertEqual(prompted_product["certifications"], "BSCI audit record")

    def test_ai_contract_rejects_ambiguous_products_and_commercial_claims(self) -> None:
        multi_product_context = self._context()
        multi_product_context["approved_products"].append(
            {
                "id": 23,
                "product_code": "SKU-BETA",
                "name_en": "Second reviewed product",
                "review_status": "approved",
            }
        )
        multi_product = self._payload()
        multi_product["email_sequence"][0]["product_ids"] = [22, 23]
        with self.assertRaises(AiSalesOutputError):
            validate_ai_result(json.dumps(multi_product), multi_product_context)

        forbidden_bodies = {
            "non_usd_price": "The quoted price is €12 per unit.",
            "moq": "Our MOQ is 100 pieces.",
            "certification": "This item is ISO 9001 certified.",
            "duration_lead_time": "Delivery is within 14 days.",
        }
        for label, body in forbidden_bodies.items():
            with self.subTest(label=label):
                payload = self._payload()
                payload["email_sequence"][0]["body"] = body
                with self.assertRaises(AiSalesOutputError):
                    validate_ai_result(json.dumps(payload), self._context())

    def test_explicit_local_fallback_is_generic_and_has_no_evidence_claims(self) -> None:
        sequence = build_local_safe_sequence(self._context())
        self.assertEqual([item["sequence_day"] for item in sequence], [0, 3, 7, 14])
        self.assertTrue(
            all(item["generation_source"] == "local_safe_fallback" for item in sequence)
        )
        self.assertTrue(all(item["evidence_ids"] == [] for item in sequence))


if __name__ == "__main__":
    unittest.main()
