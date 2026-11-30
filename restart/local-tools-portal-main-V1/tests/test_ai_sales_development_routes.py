from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path
from typing import Any
from unittest.mock import patch

from flask import Flask

from portal_tools.ai_sales_development.routes import (
    CSRF_SESSION_KEY,
    AiSalesDevelopmentDeps,
    create_ai_sales_development_blueprint,
)
from portal_tools.ai_sales_development.service import (
    AISalesDevelopmentService,
    SCORE_DIMENSIONS,
)
from portal_tools.ai_sales_development.store import AISalesDevelopmentStore


REPO_ROOT = Path(__file__).resolve().parents[1]
BASE_URL = "/ai-sales-development"


class AISalesDevelopmentRouteTests(unittest.TestCase):
    """Exercise the Blueprint against an isolated, real SQLite database."""

    maxDiff = None

    def setUp(self) -> None:
        self._temporary_directory = tempfile.TemporaryDirectory(prefix="ai-sales-routes-")
        self.runtime_dir = Path(self._temporary_directory.name)
        self.db_path = self.runtime_dir / "ai-sales" / "ai-sales.db"
        self.store = AISalesDevelopmentStore(self.db_path)
        self.store.initialize()
        self.service = AISalesDevelopmentService(self.store)

        self.users = [
            self._user(1, "admin", role="admin", department_id="management"),
            self._user(2, "sales-a", department_id="sales"),
            self._user(3, "sales-b", department_id="sales"),
            self._user(4, "reader", department_id="finance"),
        ]
        self.actor: dict[str, Any] | None = dict(self.users[0])
        self.assistant_ready = False
        self.assistant_api_key_value = ""
        self.assistant_base_url_value = ""
        self.assistant_answer = ""

        self.app = Flask(
            __name__,
            template_folder=str(REPO_ROOT / "templates"),
            static_folder=str(REPO_ROOT / "static"),
        )
        self.app.config.update(TESTING=True, SECRET_KEY="route-test-secret")
        self._register_shell_endpoints()
        self.app.register_blueprint(
            create_ai_sales_development_blueprint(
                AiSalesDevelopmentDeps(
                    db_path=self.db_path,
                    base_template_context=self._base_template_context,
                    script_directory=lambda: {},
                    tool_map={
                        "ai_sales_development": {
                            "id": "ai_sales_development",
                            "name": "AI 外贸开发",
                            "department_id": "sales",
                            "department_name": "业务",
                        }
                    },
                    catalog_entry_by_key=lambda _directory, _key: {
                        "id": "ai_sales_development",
                        "name": "AI 外贸开发",
                        "department_id": "sales",
                        "department_name": "业务",
                    },
                    official_catalog_key=lambda value: str(value),
                    tool_route=lambda _tool: BASE_URL,
                    tool_usage_guide=lambda _tool: {},
                    current_user=lambda: dict(self.actor) if self.actor else None,
                    current_actor=lambda: dict(self.actor) if self.actor else None,
                    current_user_id=lambda: int(self.actor["id"]) if self.actor else None,
                    is_admin=lambda user: bool(user and user.get("role") == "admin"),
                    list_users=lambda: [dict(user) for user in self.users],
                    set_audit_context=lambda **_kwargs: None,
                    record_tool_run_event=lambda **_kwargs: None,
                    assistant_ready_status=lambda: (
                        self.assistant_ready,
                        "" if self.assistant_ready else "测试环境未配置模型",
                    ),
                    assistant_api_key=lambda: self.assistant_api_key_value,
                    assistant_base_url=lambda: self.assistant_base_url_value,
                    assistant_model=lambda: "deepseek-chat",
                    assistant_provider_name=lambda: "DeepSeek",
                    assistant_extract_chat_text=lambda _response: self.assistant_answer,
                    ensure_analytics_db=lambda: self.runtime_dir / "analytics.db",
                    log_ai_event=lambda *_args, **_kwargs: None,
                )
            )
        )
        self.client = self.app.test_client()

    def tearDown(self) -> None:
        self._temporary_directory.cleanup()

    @staticmethod
    def _user(
        user_id: int,
        username: str,
        *,
        role: str = "user",
        department_id: str,
    ) -> dict[str, Any]:
        return {
            "id": user_id,
            "username": username,
            "display_name": username,
            "role": role,
            "department_id": department_id,
            "job_title": "测试账号",
            "is_active": True,
        }

    def _base_template_context(self, _directory: dict[str, object] | None) -> dict[str, object]:
        actor = dict(self.actor) if self.actor else None
        return {
            "company_name": "阿拉秀",
            "portal_title": "工具站",
            "auth_user": actor,
            "auth_user_name": str(actor.get("display_name") or "") if actor else "",
            "auth_user_job_title": str(actor.get("job_title") or "") if actor else "",
            "auth_is_admin": bool(actor and actor.get("role") == "admin"),
        }

    def _register_shell_endpoints(self) -> None:
        for endpoint in (
            "index",
            "account_workbench",
            "account_history",
            "account_password",
            "admin_users",
            "logout",
            "favicon",
        ):
            self.app.add_url_rule(
                f"/_test/{endpoint}",
                endpoint=endpoint,
                view_func=lambda: "",
                methods=("GET", "POST"),
            )
        self.app.add_url_rule(
            "/_test/departments/<department_id>",
            endpoint="department_page",
            view_func=lambda department_id: department_id,
        )

    def _as_user(self, user_id: int) -> None:
        self.actor = dict(next(user for user in self.users if int(user["id"]) == user_id))

    def _csrf_token(self) -> str:
        response = self.client.get(BASE_URL)
        self.assertEqual(response.status_code, 200, response.get_data(as_text=True))
        with self.client.session_transaction() as browser_session:
            payload = browser_session.get(CSRF_SESSION_KEY)
        self.assertIsInstance(payload, dict)
        token = str(payload.get("token") or "")
        self.assertTrue(token)
        return token

    def _post(self, path: str, data: dict[str, object] | None = None):
        payload = dict(data or {})
        payload["csrf_token"] = self._csrf_token()
        return self.client.post(path, data=payload)

    def _seed_company_workflow(self) -> dict[str, dict[str, Any]]:
        campaign = self.service.create_campaign(
            name="德国零售客户开发",
            country_code="DE",
            target_customer_type="retailer",
            target_industry="home decoration",
            product_direction="handmade seasonal decoration",
            compliance_status="allowed",
            owner_user_id=2,
            created_by_user_id=2,
        )
        company = self.service.upsert_company(
            name="Example Retail GmbH",
            website="https://example-retail.test/about",
            country_code="DE",
            industry="retail",
            business_summary="A German home-decoration retailer.",
            assigned_user_id=2,
            actor_user_id=2,
        )
        self.service.link_company_to_campaign(
            campaign_id=int(campaign["id"]),
            company_id=int(company["id"]),
            discovery_source="manual",
            owner_user_id=2,
            actor_user_id=2,
        )
        evidence = self.service.add_evidence(
            company_id=int(company["id"]),
            source_url="https://example-retail.test/about",
            supported_field="business_summary",
            excerpt="The company operates home-decoration retail stores in Germany.",
            title="About Example Retail",
            source_kind="company_website",
            credibility="high",
            actor_user_id=2,
        )
        contact = self.service.upsert_contact(
            company_id=int(company["id"]),
            email="buyer@example-retail.test",
            name="Alex Buyer",
            title="Buyer",
            verification_status="valid",
            source_url="https://example-retail.test/contact",
            is_primary=True,
            actor_user_id=2,
        )
        product = self.service.upsert_product_profile(
            product_code="DECOR-001",
            name_en="Handmade seasonal ornament",
            category="seasonal decoration",
            keywords=("handmade", "seasonal ornament"),
            target_industries=("retail",),
            customer_types=("retailer",),
            use_cases=("seasonal display",),
            description="Approved product profile for evidence-bounded draft generation.",
            review_status="approved",
            actor_user_id=1,
        )
        return {
            "campaign": campaign,
            "company": company,
            "evidence": evidence,
            "contact": contact,
            "product": product,
        }

    def _generate_local_fallback(self) -> tuple[dict[str, dict[str, Any]], list[dict[str, Any]]]:
        fixture = self._seed_company_workflow()
        self._as_user(2)
        company_id = int(fixture["company"]["id"])
        response = self._post(
            f"{BASE_URL}/companies/{company_id}/analyze",
            {
                "campaign_id": int(fixture["campaign"]["id"]),
                "contact_id": int(fixture["contact"]["id"]),
                "use_ai": "0",
                "use_local_fallback": "1",
            },
        )
        self.assertEqual(response.status_code, 302, response.get_data(as_text=True))
        return fixture, self.service.list_email_drafts(company_id=company_id)

    @staticmethod
    def _valid_ai_payload(
        fixture: dict[str, dict[str, Any]],
    ) -> dict[str, object]:
        evidence_id = int(fixture["evidence"]["id"])
        product_id = int(fixture["product"]["id"])
        return {
            "profile": {
                "summary": "Evidence-backed German specialty retailer.",
                "customer_type": "retailer",
                "target_markets": ["DE"],
                "procurement_signals": ["The company operates retail stores."],
                "likely_needs": ["Reviewed seasonal decoration information."],
                "risks": [],
                "unknowns": ["Current buying cycle is unknown."],
                "evidence_ids": [evidence_id],
            },
            "score": {
                key: {
                    "score": min(maximum, 5),
                    "rationale": "Bounded by the supplied company evidence.",
                    "evidence_ids": [evidence_id],
                    "inferred": False,
                }
                for key, maximum in SCORE_DIMENSIONS.items()
            },
            "confidence": 0.75,
            "recommendations": [
                {
                    "product_id": product_id,
                    "reason": "The reviewed category may fit the retailer profile.",
                    "confidence": 0.75,
                    "evidence_ids": [evidence_id],
                }
            ],
            "email_sequence": [
                {
                    "sequence_day": day,
                    "subject": f"Reviewed product category — day {day}",
                    "body": (
                        "Would reviewed product information be useful to your team? "
                        "Reply unsubscribe if you prefer not to receive further contact."
                        if day == 14
                        else "Would reviewed product information be useful to your team?"
                    ),
                    "evidence_ids": [evidence_id],
                    "product_ids": [product_id],
                }
                for day in (0, 3, 7, 14)
            ],
        }

    def test_all_empty_views_and_populated_detail_are_private_and_render(self) -> None:
        empty_paths = (
            BASE_URL,
            f"{BASE_URL}/campaigns",
            f"{BASE_URL}/companies",
            f"{BASE_URL}/products",
            f"{BASE_URL}/emails",
            f"{BASE_URL}/queue",
            f"{BASE_URL}/crm",
            f"{BASE_URL}/suppressions",
            f"{BASE_URL}/audit",
        )
        for path in empty_paths:
            with self.subTest(path=path):
                response = self.client.get(path)
                self.assertEqual(response.status_code, 200, response.get_data(as_text=True))
                self.assertEqual(response.headers.get("Cache-Control"), "no-store, private")

        fixture = self._seed_company_workflow()
        self.service.add_crm_activity(
            company_id=int(fixture["company"]["id"]),
            campaign_id=int(fixture["campaign"]["id"]),
            activity_type="note",
            note="Initial account review complete.",
            assigned_to_user_id=2,
            actor_user_id=2,
        )
        response = self.client.get(
            f"{BASE_URL}/companies/{int(fixture['company']['id'])}"
        )
        self.assertEqual(response.status_code, 200, response.get_data(as_text=True))
        self.assertEqual(response.headers.get("Cache-Control"), "no-store, private")
        page = response.get_data(as_text=True)
        self.assertIn("Example Retail GmbH", page)
        self.assertIn("About Example Retail", page)
        self.assertIn("buyer@example-retail.test", page)

    def test_post_without_csrf_is_rejected_before_mutation(self) -> None:
        response = self.client.post(
            f"{BASE_URL}/campaigns",
            data={
                "name": "Should not exist",
                "country_code": "DE",
                "target_customer_type": "retailer",
                "product_direction": "decor",
            },
        )
        self.assertEqual(response.status_code, 400)
        self.assertEqual(self.service.list_campaigns(), [])

    def test_unrelated_department_cannot_read_or_write_sales_data(self) -> None:
        csrf_token = self._csrf_token()
        self._as_user(4)
        for path in (
            BASE_URL,
            f"{BASE_URL}/campaigns",
            f"{BASE_URL}/companies",
            f"{BASE_URL}/products",
            f"{BASE_URL}/emails",
            f"{BASE_URL}/queue",
            f"{BASE_URL}/crm",
            f"{BASE_URL}/suppressions",
        ):
            with self.subTest(path=path):
                self.assertEqual(self.client.get(path).status_code, 403)

        response = self.client.post(
            f"{BASE_URL}/campaigns",
            data={
                "csrf_token": csrf_token,
                "name": "Reader campaign",
                "country_code": "DE",
                "target_customer_type": "retailer",
                "product_direction": "decor",
            },
        )
        self.assertEqual(response.status_code, 403)
        self.assertEqual(self.service.list_campaigns(), [])

    def test_sales_owner_cannot_resume_admin_approval_after_boundary_edit(self) -> None:
        fixture = self._seed_company_workflow()
        campaign_id = int(fixture["campaign"]["id"])
        self.service.update_campaign(
            campaign_id,
            sender_identity_ready=True,
            budget_available=True,
            automation_enabled=True,
            actor_user_id=2,
        )
        self.service.submit_campaign(campaign_id, actor_user_id=2)
        self.service.approve_campaign(campaign_id, actor_user_id=1)
        self._as_user(2)

        current = self.service.get_campaign(campaign_id)
        paused_response = self._post(
            f"{BASE_URL}/campaigns/{campaign_id}/pause",
            {
                "reason": "Review approved campaign limits.",
                "revision": int(current["revision"]),
            },
        )
        self.assertEqual(paused_response.status_code, 302)
        paused = self.service.get_campaign(campaign_id)
        self.assertEqual(paused["status"], "paused")

        edit_response = self._post(
            f"{BASE_URL}/campaigns/{campaign_id}",
            {
                "daily_limit": "50",
                "revision": int(paused["revision"]),
            },
        )
        self.assertEqual(edit_response.status_code, 302)
        edited = self.service.get_campaign(campaign_id)
        self.assertEqual(edited["status"], "draft")
        self.assertEqual(int(edited["daily_limit"]), 50)
        self.assertFalse(edited["automation_enabled"])
        self.assertIsNone(edited["approved_by_user_id"])
        self.assertIsNone(edited["approved_at"])

        resume_response = self._post(
            f"{BASE_URL}/campaigns/{campaign_id}/resume",
            {"revision": int(edited["revision"])},
        )
        self.assertEqual(resume_response.status_code, 302)
        self.assertEqual(self.service.get_campaign(campaign_id)["status"], "draft")

    def test_sales_owner_resume_preserves_admin_approval_attribution(self) -> None:
        fixture = self._seed_company_workflow()
        campaign_id = int(fixture["campaign"]["id"])
        self.service.update_campaign(
            campaign_id,
            sender_identity_ready=True,
            budget_available=True,
            automation_enabled=True,
            actor_user_id=2,
        )
        self.service.submit_campaign(campaign_id, actor_user_id=2)
        self.service.approve_campaign(campaign_id, actor_user_id=1)
        approved = self.service.get_campaign(campaign_id)
        self._as_user(2)

        paused_response = self._post(
            f"{BASE_URL}/campaigns/{campaign_id}/pause",
            {
                "reason": "Temporary operational pause.",
                "revision": int(approved["revision"]),
            },
        )
        self.assertEqual(paused_response.status_code, 302)
        paused = self.service.get_campaign(campaign_id)

        resume_response = self._post(
            f"{BASE_URL}/campaigns/{campaign_id}/resume",
            {"revision": int(paused["revision"])},
        )
        self.assertEqual(resume_response.status_code, 302)
        resumed = self.service.get_campaign(campaign_id)
        self.assertEqual(resumed["status"], "approved")
        self.assertEqual(int(resumed["approved_by_user_id"]), 1)
        self.assertEqual(resumed["approved_at"], approved["approved_at"])

    def test_missing_company_detail_is_404(self) -> None:
        response = self.client.get(f"{BASE_URL}/companies/999999")
        self.assertEqual(response.status_code, 404)

    def test_cross_salesperson_domain_and_product_code_updates_are_forbidden(self) -> None:
        company = self.service.upsert_company(
            name="Owned by Sales A",
            website="https://owned.example/path",
            assigned_user_id=2,
            actor_user_id=2,
        )
        product = self.service.upsert_product_profile(
            product_code="OWNED-001",
            name_en="Existing product",
            review_status="approved",
            actor_user_id=1,
        )
        self._as_user(3)

        company_response = self._post(
            f"{BASE_URL}/companies",
            {
                "name": "Attempted overwrite",
                "website": "https://OWNED.example/another-page",
            },
        )
        self.assertEqual(company_response.status_code, 403)
        current_company = self.service.get_company(int(company["id"]))
        self.assertEqual(current_company["name"], "Owned by Sales A")
        self.assertEqual(int(current_company["assigned_user_id"]), 2)

        product_response = self._post(
            f"{BASE_URL}/products",
            {
                "product_code": "OWNED-001",
                "name_en": "Attempted overwrite",
            },
        )
        self.assertEqual(product_response.status_code, 409)
        current_product = next(
            item
            for item in self.service.list_product_profiles()
            if int(item["id"]) == int(product["id"])
        )
        self.assertEqual(current_product["name_en"], "Existing product")
        self.assertEqual(current_product["review_status"], "approved")

    def test_duplicate_add_forms_do_not_erase_saved_company_contact_or_product(self) -> None:
        fixture = self._seed_company_workflow()
        self._as_user(2)
        company_id = int(fixture["company"]["id"])

        company_response = self._post(
            f"{BASE_URL}/companies",
            {
                "name": "Partial duplicate",
                "website": "https://example-retail.test/another-page",
                "campaign_id": int(fixture["campaign"]["id"]),
            },
        )
        self.assertEqual(company_response.status_code, 302)
        saved_company = self.service.get_company(company_id)
        self.assertEqual(saved_company["name"], "Example Retail GmbH")
        self.assertEqual(saved_company["industry"], "retail")
        self.assertEqual(
            saved_company["business_summary"],
            "A German home-decoration retailer.",
        )

        contact_response = self._post(
            f"{BASE_URL}/companies/{company_id}/contacts",
            {"email": "buyer@example-retail.test"},
        )
        self.assertEqual(contact_response.status_code, 302)
        saved_contact = self.service.list_contacts(company_id=company_id)[0]
        self.assertEqual(saved_contact["name"], "Alex Buyer")
        self.assertEqual(saved_contact["title"], "Buyer")
        self.assertEqual(saved_contact["verification_status"], "valid")
        self.assertTrue(saved_contact["is_primary"])

        self._as_user(1)
        product_response = self._post(
            f"{BASE_URL}/products",
            {
                "product_code": "DECOR-001",
                "name_en": "Partial duplicate",
                "review_status": "pending_review",
            },
        )
        self.assertEqual(product_response.status_code, 409)
        saved_product = self.service.get_product_profile_by_code("DECOR-001")
        self.assertEqual(saved_product["name_en"], "Handmade seasonal ornament")
        self.assertEqual(saved_product["review_status"], "approved")

    def test_latest_activity_score_uses_its_threshold_and_exposes_reasons(self) -> None:
        fixture = self._seed_company_workflow()
        first_campaign_id = int(fixture["campaign"]["id"])
        company_id = int(fixture["company"]["id"])
        evidence_id = int(fixture["evidence"]["id"])
        first_scores = {
            "icp_fit": 25,
            "product_fit": 25,
            "procurement_likelihood": 15,
            "business_strength": 10,
            "contact_reliability": 10,
            "evidence_sufficiency": 5,
            "compliance_suitability": 5,
        }
        self.service.score_company(
            first_campaign_id,
            company_id,
            scores=first_scores,
            rationale="Earlier high score.",
            evidence_ids=[evidence_id],
        )
        latest_campaign = self.service.create_campaign(
            name="高门槛试点",
            country_code="DE",
            target_customer_type="retailer",
            product_direction="decor",
            score_threshold=85,
            owner_user_id=2,
            created_by_user_id=2,
        )
        self.service.link_company_to_campaign(
            campaign_id=int(latest_campaign["id"]),
            company_id=company_id,
            owner_user_id=2,
            actor_user_id=2,
        )
        latest_scores = {
            "icp_fit": 20,
            "product_fit": 20,
            "procurement_likelihood": 10,
            "business_strength": 8,
            "contact_reliability": 8,
            "evidence_sufficiency": 5,
            "compliance_suitability": 4,
        }
        rationale = json.dumps(
            {
                key: {
                    "score": value,
                    "rationale": f"{key} is supported by the saved source.",
                    "evidence_ids": [evidence_id],
                    "inferred": False,
                }
                for key, value in latest_scores.items()
            }
        )
        self.service.score_company(
            int(latest_campaign["id"]),
            company_id,
            scores=latest_scores,
            rationale=rationale,
            evidence_ids=[evidence_id],
        )

        summary = self.service.get_company_summary(company_id)
        self.assertEqual(summary["score"], 75)
        self.assertEqual(summary["score_threshold"], 85)
        self.assertEqual(summary["score_campaign_name"], "高门槛试点")
        self.assertEqual(summary["score_label"], "低于活动门槛")
        response = self.client.get(f"{BASE_URL}/companies/{company_id}")
        page = response.get_data(as_text=True)
        self.assertIn("门槛 85", page)
        self.assertIn("ICP 客户类型匹配", page)
        self.assertIn(f'data-ai-sales-evidence-focus="{evidence_id}"', page)

    def test_crm_form_preserves_current_stage_and_reply_forces_replied(self) -> None:
        fixture = self._seed_company_workflow()
        company_id = int(fixture["company"]["id"])
        self.service.add_crm_activity(
            company_id=company_id,
            activity_type="stage_change",
            from_stage="new",
            to_stage="engaged",
            note="Customer clicked a reviewed link.",
            actor_user_id=2,
        )
        self._as_user(2)
        page = self.client.get(f"{BASE_URL}/companies/{company_id}").get_data(as_text=True)
        self.assertIn('<option value="engaged" selected>', page)

        note_response = self._post(
            f"{BASE_URL}/companies/{company_id}/crm",
            {
                "activity_type": "note",
                "from_stage": "engaged",
                "to_stage": "engaged",
                "note": "Ordinary note without a stage change.",
            },
        )
        self.assertEqual(note_response.status_code, 302)
        self.assertEqual(self.service.get_company(company_id)["crm_stage"], "engaged")

        reply_response = self._post(
            f"{BASE_URL}/companies/{company_id}/crm",
            {
                "activity_type": "reply",
                "from_stage": "engaged",
                # A stale browser default must not override the reply stop state.
                "to_stage": "engaged",
                "note": "Customer replied.",
            },
        )
        self.assertEqual(reply_response.status_code, 302)
        self.assertEqual(self.service.get_company(company_id)["crm_stage"], "replied")

    def test_audit_view_is_admin_only(self) -> None:
        self._as_user(2)
        response = self.client.get(f"{BASE_URL}/audit")
        self.assertEqual(response.status_code, 403)
        self.assertEqual(response.headers.get("Cache-Control"), "no-store, private")

    def test_shanghai_datetime_local_is_persisted_as_utc(self) -> None:
        company = self.service.upsert_company(
            name="Timezone Test",
            website="https://timezone.example",
            assigned_user_id=2,
            actor_user_id=2,
        )
        self._as_user(2)
        response = self._post(
            f"{BASE_URL}/companies/{int(company['id'])}/crm",
            {
                "activity_type": "note",
                "note": "Schedule follow-up",
                "next_action_at": "2026-07-21T10:30",
            },
        )
        self.assertEqual(response.status_code, 302, response.get_data(as_text=True))
        activities = self.service.list_crm_activities(company_id=int(company["id"]))
        self.assertEqual(len(activities), 1)
        self.assertEqual(
            activities[0]["next_action_at"],
            "2026-07-21T02:30:00.000000+00:00",
        )

    def test_local_fallback_creates_four_marked_drafts(self) -> None:
        _fixture, drafts = self._generate_local_fallback()
        self.assertEqual(
            sorted(int(item["sequence_day"]) for item in drafts),
            [0, 3, 7, 14],
        )
        self.assertEqual(
            {str(item["generation_source"]) for item in drafts},
            {"local_safe_fallback"},
        )
        self.assertEqual({str(item["status"]) for item in drafts}, {"draft"})

    def test_omitted_ai_checkbox_never_calls_external_provider(self) -> None:
        fixture = self._seed_company_workflow()
        self._as_user(2)
        self.assistant_ready = True
        company_id = int(fixture["company"]["id"])
        with patch("openai.OpenAI") as openai_client:
            response = self._post(
                f"{BASE_URL}/companies/{company_id}/analyze",
                {
                    "campaign_id": int(fixture["campaign"]["id"]),
                    "contact_id": int(fixture["contact"]["id"]),
                    # Browser checkboxes are omitted when unchecked.
                    "use_local_fallback": "1",
                },
            )
        self.assertEqual(response.status_code, 302, response.get_data(as_text=True))
        openai_client.assert_not_called()
        self.assertEqual(
            {str(item["generation_source"]) for item in self.service.list_email_drafts()},
            {"local_safe_fallback"},
        )

    def test_external_ai_success_uses_atomic_apply_and_saves_four_drafts(self) -> None:
        fixture = self._seed_company_workflow()
        campaign_id = int(fixture["campaign"]["id"])
        company_id = int(fixture["company"]["id"])
        self.service.update_campaign(
            campaign_id,
            budget_available=True,
            actor_user_id=2,
        )
        self._as_user(2)
        self.assistant_ready = True
        self.assistant_api_key_value = "test-api-key"
        self.assistant_base_url_value = "https://api.deepseek.test/v1"
        self.assistant_answer = json.dumps(
            self._valid_ai_payload(fixture), ensure_ascii=False
        )

        apply_calls: list[dict[str, object]] = []
        original_apply = AISalesDevelopmentService.apply_ai_analysis

        def tracked_apply(
            service: AISalesDevelopmentService,
            *args: object,
            **kwargs: object,
        ) -> dict[str, Any]:
            apply_calls.append(dict(kwargs))
            return original_apply(service, *args, **kwargs)

        with (
            patch("openai.OpenAI") as openai_client,
            patch.object(
                AISalesDevelopmentService,
                "apply_ai_analysis",
                new=tracked_apply,
            ),
        ):
            openai_client.return_value.chat.completions.create.return_value = object()
            response = self._post(
                f"{BASE_URL}/companies/{company_id}/analyze",
                {
                    "campaign_id": campaign_id,
                    "contact_id": int(fixture["contact"]["id"]),
                    "use_ai": "1",
                },
            )

        self.assertEqual(response.status_code, 302, response.get_data(as_text=True))
        openai_client.assert_called_once()
        openai_client.return_value.chat.completions.create.assert_called_once()
        self.assertEqual(len(apply_calls), 1)
        self.assertEqual(len(apply_calls[0]["messages"]), 4)
        self.assertEqual(len(apply_calls[0]["recommendations"]), 1)

        drafts = self.service.list_email_drafts(company_id=company_id)
        self.assertEqual(
            sorted(int(item["sequence_day"]) for item in drafts),
            [0, 3, 7, 14],
        )
        self.assertEqual({item["generation_source"] for item in drafts}, {"ai"})
        self.assertEqual({item["status"] for item in drafts}, {"draft"})
        recommendations = self.service.list_recommendations(
            campaign_id=campaign_id,
            company_id=company_id,
        )
        self.assertEqual(len(recommendations), 1)
        self.assertEqual(
            {int(item["recommendation_id"]) for item in drafts},
            {int(recommendations[0]["id"])},
        )
        self.assertIsNotNone(self.service.get_current_score(campaign_id, company_id))
        self.assertEqual(
            self.service.get_company(company_id)["profile_provider"], "DeepSeek"
        )
        self.assertTrue(
            any(
                event["action"] == "ai_analysis.applied"
                for event in self.service.list_audit_events(limit=500)
            )
        )
        with self.store.read_transaction() as connection:
            lease_count = connection.execute(
                "SELECT COUNT(*) FROM asd_ai_analysis_leases"
            ).fetchone()[0]
        self.assertEqual(lease_count, 0)

    def test_external_ai_rejects_non_https_endpoint_before_provider_call(self) -> None:
        fixture = self._seed_company_workflow()
        campaign_id = int(fixture["campaign"]["id"])
        company_id = int(fixture["company"]["id"])
        self.service.update_campaign(
            campaign_id,
            budget_available=True,
            actor_user_id=2,
        )
        self._as_user(2)
        self.assistant_ready = True
        self.assistant_api_key_value = "test-api-key"
        self.assistant_base_url_value = "http://api.deepseek.test/v1"

        with patch("openai.OpenAI") as openai_client:
            response = self._post(
                f"{BASE_URL}/companies/{company_id}/analyze",
                {
                    "campaign_id": campaign_id,
                    "contact_id": int(fixture["contact"]["id"]),
                    "use_ai": "1",
                },
            )
        self.assertEqual(response.status_code, 302)
        openai_client.assert_not_called()
        self.assertEqual(self.service.list_email_drafts(company_id=company_id), [])
        self.assertEqual(self.service.list_recommendations(company_id=company_id), [])

    def test_human_edit_marks_draft_manual(self) -> None:
        _fixture, drafts = self._generate_local_fallback()
        draft = next(item for item in drafts if int(item["sequence_day"]) == 0)
        response = self._post(
            f"{BASE_URL}/drafts/{int(draft['id'])}",
            {
                "subject": "Human reviewed introduction",
                "body": "Human-reviewed copy based on the saved company evidence.",
                "revision": int(draft["revision"]),
                "human_locked": "1",
            },
        )
        self.assertEqual(response.status_code, 302, response.get_data(as_text=True))
        saved = self.service.get_email_draft(int(draft["id"]))
        self.assertEqual(saved["generation_source"], "manual")
        self.assertEqual(saved["subject"], "Human reviewed introduction")
        self.assertTrue(
            any("Human-reviewed copy" in section for section in saved["locked_sections"])
        )

    def test_queue_post_does_not_create_outbound_message(self) -> None:
        _fixture, drafts = self._generate_local_fallback()
        draft = drafts[0]
        self.assertEqual(self.service.list_outbound_messages(), [])
        response = self._post(f"{BASE_URL}/drafts/{int(draft['id'])}/queue")
        self.assertEqual(response.status_code, 302, response.get_data(as_text=True))
        self.assertEqual(self.service.list_outbound_messages(), [])
        self.assertEqual(
            self.service.get_email_draft(int(draft["id"]))["status"],
            "draft",
        )


if __name__ == "__main__":
    unittest.main()
