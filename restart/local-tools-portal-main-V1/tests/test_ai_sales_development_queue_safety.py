from __future__ import annotations

from pathlib import Path
import tempfile
import threading
import unittest

from portal_tools.ai_sales_development import (
    AISalesDevelopmentService,
    AISalesDevelopmentStore,
    EligibilityError,
)
from portal_tools.ai_sales_development.store import utc_now_iso


HIGH_SCORES = {
    "icp_fit": 25,
    "product_fit": 20,
    "procurement_likelihood": 12,
    "business_strength": 8,
    "contact_reliability": 6,
    "evidence_sufficiency": 5,
    "compliance_suitability": 4,
}
PROTECTED_STATES = ("queued", "locked", "sending", "sent", "send_unknown")


class AISalesDevelopmentQueueSafetyTests(unittest.TestCase):
    def setUp(self) -> None:
        self._temporary_directory = tempfile.TemporaryDirectory(
            prefix="ai-sales-queue-safety-test-"
        )
        runtime_dir = Path(self._temporary_directory.name) / "runtime"
        self.service = AISalesDevelopmentService.from_runtime(runtime_dir)
        self.service.set_global_pause(False, actor_user_id=1)

        self.company = self.service.upsert_company(
            name="Shared Buyer",
            website="https://shared-buyer.example.com/about",
            country_code="US",
            industry="retail",
            actor_user_id=1,
        )
        self.contact = self.service.upsert_contact(
            company_id=int(self.company["id"]),
            email="buyer@shared-buyer.example.com",
            name="Buyer",
            verification_status="valid",
            source_url="https://shared-buyer.example.com/contact",
            is_primary=True,
            actor_user_id=1,
        )
        self.evidence = self.service.add_evidence(
            company_id=int(self.company["id"]),
            source_url="https://shared-buyer.example.com/about",
            supported_field="industry",
            excerpt="Shared Buyer identifies itself as a retail business.",
            fact_kind="source_fact",
            source_kind="company_website",
            credibility="high",
            actor_user_id=1,
        )
        self.service.update_company_profile(
            int(self.company["id"]),
            profile_summary="Evidence-backed retail company profile.",
            ai_inferences={
                "evidence_ids": [int(self.evidence["id"])],
                "unknowns": [],
            },
            confidence=0.8,
            provider="test",
            model="test-model",
            actor_user_id=1,
        )
        product = self.service.upsert_product_profile(
            product_code="QUEUE-SAFETY-SKU",
            name_en="Reviewed Queue Safety Product",
            category="Decoration",
            review_status="draft",
            actor_user_id=1,
        )
        self.product = self.service.review_product(
            int(product["id"]), approved=True, actor_user_id=1
        )

    def tearDown(self) -> None:
        self._temporary_directory.cleanup()

    def _qualified_campaign(
        self, name: str, *, daily_limit: int = 10
    ) -> tuple[dict[str, object], dict[str, object]]:
        campaign = self.service.create_campaign(
            name=name,
            country_code="US",
            country_name="United States",
            target_customer_type="retailer",
            product_direction="reviewed decorations",
            score_threshold=70,
            daily_limit=daily_limit,
            created_by_user_id=1,
        )
        campaign_id = int(campaign["id"])
        company_id = int(self.company["id"])
        self.service.link_company_to_campaign(
            campaign_id=campaign_id,
            company_id=company_id,
            actor_user_id=1,
        )
        self.service.update_campaign(
            campaign_id,
            compliance_status="allowed",
            sender_identity_ready=True,
            budget_available=True,
            automation_enabled=True,
            actor_user_id=1,
        )
        self.service.submit_campaign(campaign_id, actor_user_id=1)
        campaign = self.service.approve_campaign(campaign_id, actor_user_id=1)
        self.service.score_company(
            campaign_id,
            company_id,
            scores=HIGH_SCORES,
            rationale="The score is bounded by reviewed company evidence.",
            confidence=0.8,
            evidence_ids=[int(self.evidence["id"])],
            provider="test",
            model="test-model",
            actor_user_id=1,
        )
        recommendation = self.service.create_recommendation(
            campaign_id=campaign_id,
            company_id=company_id,
            product_profile_id=int(self.product["id"]),
            reason="The reviewed product fits the sourced company category.",
            confidence=0.8,
            evidence_ids=[int(self.evidence["id"])],
            actor_user_id=1,
        )
        return campaign, recommendation

    def _approved_draft(
        self,
        campaign: dict[str, object],
        recommendation: dict[str, object],
        *,
        sequence_day: int,
    ) -> dict[str, object]:
        return self.service.save_email_draft(
            campaign_id=int(campaign["id"]),
            company_id=int(self.company["id"]),
            contact_id=int(self.contact["id"]),
            recommendation_id=int(recommendation["id"]),
            sequence_day=sequence_day,
            subject=f"Reviewed outreach day {sequence_day}",
            body="This reviewed draft only uses cited company and product facts.",
            evidence_ids=[int(self.evidence["id"])],
            status="approved",
            actor_user_id=1,
        )

    def _insert_legacy_outbound(
        self,
        draft: dict[str, object],
        *,
        scheduled_at: str,
        state: str,
        key: str,
    ) -> dict[str, object]:
        now = utc_now_iso()
        with self.service.store.transaction() as connection:
            cursor = connection.execute(
                """
                INSERT INTO asd_outbound_messages(
                    draft_id, draft_version, campaign_id, company_id, contact_id,
                    idempotency_key, scheduled_at, state, created_by_user_id,
                    updated_by_user_id, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, 1, 1, ?, ?)
                """,
                (
                    draft["id"],
                    draft["draft_version"],
                    draft["campaign_id"],
                    draft["company_id"],
                    draft["contact_id"],
                    key,
                    scheduled_at,
                    state,
                    now,
                    now,
                ),
            )
            message_id = int(cursor.lastrowid)
            connection.execute(
                """
                UPDATE asd_email_drafts
                SET status = 'queued', revision = revision + 1, updated_at = ?
                WHERE id = ?
                """,
                (now, draft["id"]),
            )
        return self.service.get_outbound_message(message_id)

    def _race_queue(
        self,
        drafts: list[dict[str, object]],
        *,
        scheduled_at: str,
    ) -> tuple[list[dict[str, object]], list[BaseException]]:
        services = [
            AISalesDevelopmentService(AISalesDevelopmentStore(self.service.store.db_path))
            for _ in drafts
        ]
        barrier = threading.Barrier(len(drafts) + 1)
        result_lock = threading.Lock()
        successes: list[dict[str, object]] = []
        failures: list[BaseException] = []

        def worker(
            service: AISalesDevelopmentService, draft: dict[str, object]
        ) -> None:
            barrier.wait()
            try:
                result = service.queue_draft(
                    int(draft["id"]), scheduled_at=scheduled_at, actor_user_id=1
                )
                with result_lock:
                    successes.append(result)
            except BaseException as exc:
                with result_lock:
                    failures.append(exc)

        threads = [
            threading.Thread(target=worker, args=(service, draft), daemon=True)
            for service, draft in zip(services, drafts)
        ]
        for thread in threads:
            thread.start()
        barrier.wait()
        for thread in threads:
            thread.join(timeout=10)
            self.assertFalse(thread.is_alive(), "queue race worker did not finish")
        return successes, failures

    def test_same_campaign_sequence_is_allowed_and_second_campaign_is_blocked(
        self,
    ) -> None:
        first_campaign, first_recommendation = self._qualified_campaign(
            "First campaign", daily_limit=4
        )
        same_campaign_outbound = [
            self.service.queue_draft(
                int(
                    self._approved_draft(
                        first_campaign,
                        first_recommendation,
                        sequence_day=day,
                    )["id"]
                ),
                scheduled_at="2031-01-01T00:00:00+00:00",
                actor_user_id=1,
            )
            for day in (0, 3, 7, 14)
        ]
        self.assertEqual(len(same_campaign_outbound), 4)

        second_campaign, second_recommendation = self._qualified_campaign(
            "Second campaign"
        )
        second_draft = self._approved_draft(
            second_campaign, second_recommendation, sequence_day=0
        )
        with self.assertRaisesRegex(EligibilityError, "cross_campaign_duplicate"):
            self.service.queue_draft(
                int(second_draft["id"]),
                scheduled_at="2031-01-02T00:00:00+00:00",
                actor_user_id=1,
            )

    def test_every_protected_state_blocks_a_second_campaign(self) -> None:
        first_campaign, first_recommendation = self._qualified_campaign(
            "Protected-state source"
        )
        first_draft = self._approved_draft(
            first_campaign, first_recommendation, sequence_day=0
        )
        outbound = self.service.queue_draft(
            int(first_draft["id"]),
            scheduled_at="2031-02-01T00:00:00+00:00",
            actor_user_id=1,
        )
        second_campaign, second_recommendation = self._qualified_campaign(
            "Protected-state target"
        )
        second_draft = self._approved_draft(
            second_campaign, second_recommendation, sequence_day=0
        )

        for state in PROTECTED_STATES:
            with self.subTest(state=state):
                with self.service.store.transaction() as connection:
                    connection.execute(
                        "UPDATE asd_outbound_messages SET state = ? WHERE id = ?",
                        (state, outbound["id"]),
                    )
                with self.assertRaisesRegex(
                    EligibilityError, "cross_campaign_duplicate"
                ):
                    self.service.queue_draft(
                        int(second_draft["id"]),
                        scheduled_at="2031-02-01T00:00:00+00:00",
                        actor_user_id=1,
                    )

    def test_cross_campaign_queue_check_is_atomic(self) -> None:
        first_campaign, first_recommendation = self._qualified_campaign(
            "Atomic campaign one"
        )
        second_campaign, second_recommendation = self._qualified_campaign(
            "Atomic campaign two"
        )
        drafts = [
            self._approved_draft(
                first_campaign, first_recommendation, sequence_day=0
            ),
            self._approved_draft(
                second_campaign, second_recommendation, sequence_day=0
            ),
        ]

        successes, failures = self._race_queue(
            drafts, scheduled_at="2031-03-01T00:00:00+00:00"
        )

        self.assertEqual(len(successes), 1)
        self.assertEqual(len(failures), 1)
        self.assertIsInstance(failures[0], EligibilityError)
        self.assertIn("cross_campaign_duplicate", str(failures[0]))

    def test_legacy_transition_only_allows_the_earlier_message(self) -> None:
        first_campaign, first_recommendation = self._qualified_campaign(
            "Legacy earlier campaign"
        )
        second_campaign, second_recommendation = self._qualified_campaign(
            "Legacy later campaign"
        )
        earlier = self._insert_legacy_outbound(
            self._approved_draft(
                first_campaign, first_recommendation, sequence_day=0
            ),
            scheduled_at="2031-04-01T00:00:00.000000+00:00",
            state="queued",
            key="legacy-earlier",
        )
        later = self._insert_legacy_outbound(
            self._approved_draft(
                second_campaign, second_recommendation, sequence_day=0
            ),
            scheduled_at="2031-04-01T00:00:00.000000+00:00",
            state="queued",
            key="legacy-later",
        )
        self.assertLess(int(earlier["id"]), int(later["id"]))

        earlier = self.service.transition_outbound_message(
            int(earlier["id"]), "locked", actor_user_id=1
        )
        earlier = self.service.transition_outbound_message(
            int(earlier["id"]), "sending", actor_user_id=1
        )
        self.assertEqual(earlier["state"], "sending")
        with self.assertRaisesRegex(EligibilityError, "cross_campaign_duplicate"):
            self.service.transition_outbound_message(
                int(later["id"]), "locked", actor_user_id=1
            )
        self.assertEqual(
            self.service.get_outbound_message(int(later["id"]))["state"], "queued"
        )

    def test_daily_limit_boundary_and_date_scope(self) -> None:
        campaign, recommendation = self._qualified_campaign(
            "Daily boundary campaign", daily_limit=2
        )
        drafts = [
            self._approved_draft(campaign, recommendation, sequence_day=day)
            for day in (0, 3, 7)
        ]
        first = self.service.queue_draft(
            int(drafts[0]["id"]),
            scheduled_at="2031-05-01T01:00:00+00:00",
            actor_user_id=1,
        )
        second = self.service.queue_draft(
            int(drafts[1]["id"]),
            scheduled_at="2031-05-01T02:00:00+00:00",
            actor_user_id=1,
        )
        self.assertEqual(first["state"], "queued")
        self.assertEqual(second["state"], "queued")

        first = self.service.transition_outbound_message(
            int(first["id"]), "locked", actor_user_id=1
        )
        second = self.service.transition_outbound_message(
            int(second["id"]), "locked", actor_user_id=1
        )
        self.assertEqual(first["state"], "locked")
        self.assertEqual(second["state"], "locked")

        with self.assertRaisesRegex(EligibilityError, "quota_exhausted"):
            self.service.queue_draft(
                int(drafts[2]["id"]),
                scheduled_at="2031-05-01T03:00:00+00:00",
                actor_user_id=1,
            )
        next_day = self.service.queue_draft(
            int(drafts[2]["id"]),
            scheduled_at="2031-05-02T03:00:00+00:00",
            actor_user_id=1,
        )
        self.assertEqual(next_day["state"], "queued")

    def test_daily_limit_race_is_atomic(self) -> None:
        campaign, recommendation = self._qualified_campaign(
            "Atomic daily limit", daily_limit=1
        )
        drafts = [
            self._approved_draft(campaign, recommendation, sequence_day=day)
            for day in (0, 3)
        ]

        successes, failures = self._race_queue(
            drafts, scheduled_at="2031-06-01T00:00:00+00:00"
        )

        self.assertEqual(len(successes), 1)
        self.assertEqual(len(failures), 1)
        self.assertIsInstance(failures[0], EligibilityError)
        self.assertIn("quota_exhausted", str(failures[0]))

    def test_transition_rechecks_each_counted_state_and_excludes_itself(self) -> None:
        campaign, recommendation = self._qualified_campaign(
            "Transition quota recheck", daily_limit=1
        )
        current_draft = self._approved_draft(
            campaign, recommendation, sequence_day=0
        )
        other_draft = self._approved_draft(
            campaign, recommendation, sequence_day=3
        )
        current = self.service.queue_draft(
            int(current_draft["id"]),
            scheduled_at="2031-07-01T00:00:00+00:00",
            actor_user_id=1,
        )

        current = self.service.transition_outbound_message(
            int(current["id"]), "locked", actor_user_id=1
        )
        self.assertEqual(current["state"], "locked")
        current = self.service.transition_outbound_message(
            int(current["id"]), "queued", actor_user_id=1
        )
        other = self._insert_legacy_outbound(
            other_draft,
            scheduled_at="2031-07-01T00:00:00.000000+00:00",
            state="queued",
            key="legacy-daily-quota",
        )

        for state in PROTECTED_STATES:
            with self.subTest(state=state):
                with self.service.store.transaction() as connection:
                    connection.execute(
                        "UPDATE asd_outbound_messages SET state = ? WHERE id = ?",
                        (state, other["id"]),
                    )
                with self.assertRaisesRegex(EligibilityError, "quota_exhausted"):
                    self.service.transition_outbound_message(
                        int(current["id"]), "locked", actor_user_id=1
                    )
                self.assertEqual(
                    self.service.get_outbound_message(int(current["id"]))["state"],
                    "queued",
                )


if __name__ == "__main__":
    unittest.main()
