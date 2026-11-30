from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from portal_tools.ai_sales_development.service import (
    AISalesDevelopmentService,
    ValidationError,
)
from portal_tools.ai_sales_development.store import AISalesDevelopmentStore


class AISalesDevelopmentLeaseTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temporary_directory = tempfile.TemporaryDirectory(prefix="ai-sales-lease-")
        self.db_path = Path(self.temporary_directory.name) / "ai-sales.db"
        self.store = AISalesDevelopmentStore(self.db_path)
        self.store.initialize()
        self.service = AISalesDevelopmentService(self.store)
        campaign = self.service.create_campaign(
            name="Lease test",
            country_code="DE",
            target_customer_type="retailer",
            product_direction="decor",
            owner_user_id=1,
            created_by_user_id=1,
        )
        company = self.service.upsert_company(
            name="Lease Buyer",
            website="https://lease-buyer.example",
            assigned_user_id=1,
            actor_user_id=1,
        )
        self.campaign_id = int(campaign["id"])
        self.company_id = int(company["id"])
        self.service.link_company_to_campaign(
            campaign_id=self.campaign_id,
            company_id=self.company_id,
            owner_user_id=1,
            actor_user_id=1,
        )

    def tearDown(self) -> None:
        self.temporary_directory.cleanup()

    def test_lease_is_cross_service_token_owned_and_reacquirable(self) -> None:
        token = self.service.acquire_ai_analysis_lease(
            campaign_id=self.campaign_id,
            company_id=self.company_id,
            actor_user_id=1,
        )
        second_process = AISalesDevelopmentService(AISalesDevelopmentStore(self.db_path))
        with self.assertRaises(ValidationError):
            second_process.acquire_ai_analysis_lease(
                campaign_id=self.campaign_id,
                company_id=self.company_id,
                actor_user_id=1,
            )
        self.assertFalse(
            second_process.release_ai_analysis_lease(
                campaign_id=self.campaign_id,
                company_id=self.company_id,
                lease_token="not-the-owner-token",
                actor_user_id=1,
            )
        )
        self.assertTrue(
            self.service.release_ai_analysis_lease(
                campaign_id=self.campaign_id,
                company_id=self.company_id,
                lease_token=token,
                actor_user_id=1,
            )
        )
        replacement = second_process.acquire_ai_analysis_lease(
            campaign_id=self.campaign_id,
            company_id=self.company_id,
            actor_user_id=1,
        )
        self.assertNotEqual(replacement, token)

    def test_expired_lease_is_reclaimed(self) -> None:
        original = self.service.acquire_ai_analysis_lease(
            campaign_id=self.campaign_id,
            company_id=self.company_id,
            actor_user_id=1,
        )
        with self.store.transaction() as connection:
            connection.execute(
                """
                UPDATE asd_ai_analysis_leases
                SET expires_at = '2000-01-01T00:00:00.000000+00:00'
                WHERE campaign_id = ? AND company_id = ?
                """,
                (self.campaign_id, self.company_id),
            )
        replacement = self.service.acquire_ai_analysis_lease(
            campaign_id=self.campaign_id,
            company_id=self.company_id,
            actor_user_id=1,
        )
        self.assertNotEqual(replacement, original)


if __name__ == "__main__":
    unittest.main()
