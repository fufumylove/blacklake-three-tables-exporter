from __future__ import annotations

import ast
import json
import os
import tempfile
import unittest
from dataclasses import replace
from pathlib import Path
from unittest import mock

import httpx
from openai import OpenAI

from portal_tools.mailbox.ai_service import MailboxAIConfig, MailboxAIError, MailboxAIService
from portal_tools.mailbox.routes import GeneratedMailboxReply
from tests import test_personal_mailbox as mailbox_tests


class MailboxOpenAITests(unittest.TestCase):
    def setUp(self):
        self.config = MailboxAIConfig(api_key="test-only-mailbox-credential")
        self.requests = []

    def transport(self, status=200, output_status="completed", text="Subject: Re: Test\nBody: Thank you."):
        def handle(request):
            self.requests.append(request)
            if status != 200:
                return httpx.Response(status, json={"error": {"message": "PRIVATE_PROVIDER_PAYLOAD", "type": "api_error"}})
            return httpx.Response(200, json={
                "id": "resp_test", "object": "response", "created_at": 0,
                "status": output_status, "model": "gpt-6.1-terra",
                "output": [{"id": "msg_test", "type": "message", "role": "assistant", "status": "completed",
                            "content": [{"type": "output_text", "text": text, "annotations": []}]}],
            })
        def factory(**kwargs):
            existing = kwargs.pop("http_client", None)
            if existing is not None:
                existing.close()
            return OpenAI(**kwargs, http_client=httpx.Client(transport=httpx.MockTransport(handle)))
        return mock.patch("openai.OpenAI", side_effect=factory)

    def test_requests_use_dedicated_key_model_and_stateless_responses(self):
        with self.transport():
            answer = MailboxAIService(self.config).generate_text("SINGLE_MAIL_BODY", "Draft a reply")
        self.assertIn("Thank you.", answer)
        self.assertEqual(len(self.requests), 1)
        request = self.requests[0]
        self.assertEqual(str(request.url), "https://api.openai.com/v1/responses")
        self.assertEqual(request.headers["Authorization"], "Bearer test-only-mailbox-credential")
        payload = json.loads(request.content)
        self.assertEqual(payload["model"], "gpt-6.1-terra")
        self.assertEqual(payload["input"], "SINGLE_MAIL_BODY")
        self.assertFalse(payload["store"])
        self.assertEqual(payload["reasoning"], {"effort": "medium"})
        self.assertNotIn("tools", payload)
        self.assertNotIn("previous_response_id", payload)

    def test_configuration_never_inherits_shared_deepseek_settings(self):
        with tempfile.TemporaryDirectory() as directory, mock.patch.dict(os.environ, {
            "OPENAI_API_KEY": "shared-deepseek-key", "OPENAI_BASE_URL": "https://api.deepseek.com",
            "OPENAI_MODEL": "deepseek-model", "PORTAL_TEST_ISOLATION_ROOT": directory,
        }, clear=True):
            config = MailboxAIConfig.from_env()
            self.assertEqual(config.model, "gpt-6.1-terra")
            with mock.patch("openai.OpenAI") as client, self.assertRaises(MailboxAIError):
                MailboxAIService(config).generate_text("body", "instructions")
            client.assert_not_called()

    def test_proxy_only_accepts_explicit_loopback_tunnel(self):
        for url in ["https://evil.example", "http://127.0.0.1:65536", str(httpx.URL("http://127.0.0.1:18888").copy_with(username="test-user", password="test-password")), "http://127.0.0.1:18888/path", "http://localhost:18888"]:
            with self.subTest(url=url), mock.patch("openai.OpenAI") as client, self.assertRaises(MailboxAIError):
                MailboxAIService(replace(self.config, proxy_url=url)).generate_text("body", "instructions")
            client.assert_not_called()
        with mock.patch.dict(os.environ, {"PORTAL_MAILBOX_OPENAI_PROXY_URL": "http://127.0.0.1:18888"}, clear=True):
            self.assertEqual(MailboxAIConfig.from_env().checked_proxy(), "http://127.0.0.1:18888")
        calls = []
        class RecordingClient(httpx.Client):
            def __init__(self, **kwargs):
                calls.append(kwargs.copy())
                super().__init__(**kwargs)
        with self.transport(), mock.patch("httpx.Client", RecordingClient):
            MailboxAIService(replace(self.config, proxy_url="http://127.0.0.1:18888")).generate_text("body", "instructions")
        self.assertEqual(calls[0], {"proxy": "http://127.0.0.1:18888", "trust_env": False, "timeout": 60.0})
        self.assertEqual(str(self.requests[-1].url), "https://api.openai.com/v1/responses")

    def test_private_key_file_and_explicit_overrides(self):
        with tempfile.TemporaryDirectory() as directory:
            key_file = Path(directory) / "key"
            key_file.write_text("local-test-credential\n")
            key_file.chmod(0o600)
            with mock.patch.dict(os.environ, {"PORTAL_MAILBOX_OPENAI_API_KEY_FILE": str(key_file)}, clear=True):
                config = MailboxAIConfig.from_env()
                self.assertEqual(config.read_key(), "local-test-credential")
                self.assertNotIn("local-test-credential", repr(config))
                key_file.chmod(0o644)
                with self.assertRaises(MailboxAIError):
                    config.read_key()
            with mock.patch.dict(os.environ, {"PORTAL_MAILBOX_OPENAI_API_KEY": "override-test-key", "PORTAL_MAILBOX_OPENAI_MODEL": "explicit-model"}, clear=True):
                config = MailboxAIConfig.from_env()
                self.assertEqual(config.read_key(), "override-test-key")
                self.assertEqual(config.model, "explicit-model")
                self.assertNotIn("override-test-key", repr(config))

    def test_errors_are_redacted_and_requests_are_not_retried(self):
        for status, expected in [(401, "ai_auth_failed"), (403, "ai_auth_failed"), (404, "ai_auth_failed"), (429, "ai_rate_limit"), (500, "ai_unavailable")]:
            with self.subTest(status=status), self.transport(status=status), self.assertRaises(MailboxAIError) as raised:
                MailboxAIService(self.config).generate_text("private incoming body", "instructions")
            self.assertEqual(raised.exception.code, expected)
            self.assertNotIn("PRIVATE_PROVIDER_PAYLOAD", str(raised.exception))
        self.assertEqual(len(self.requests), 5)

    def test_incomplete_and_empty_outputs_do_not_become_drafts(self):
        for status, text in [("incomplete", "partial draft"), ("failed", "partial draft"), ("completed", "")]:
            with self.subTest(status=status, text=text), self.transport(output_status=status, text=text), self.assertRaises(MailboxAIError) as raised:
                MailboxAIService(self.config).generate_text("body", "instructions")
            self.assertEqual(raised.exception.code, "ai_incomplete")

    def test_timeout_is_sanitized(self):
        with mock.patch("openai.OpenAI") as factory:
            from openai import APITimeoutError
            factory.return_value.__enter__.return_value.responses.create.side_effect = APITimeoutError(request=httpx.Request("POST", "https://api.openai.com/v1/responses"))
            with self.assertRaises(MailboxAIError) as raised:
                MailboxAIService(self.config).generate_text("body", "instructions")
        self.assertEqual(raised.exception.code, "ai_timeout")

    def _real_adapter(self):
        # Exercise production composition functions without starting unrelated portal workers.
        source = ast.parse((mailbox_tests.ROOT / "app.py").read_text())
        names = {"_sales_email_agent_user_message", "_mailbox_parse_generated_reply", "_mailbox_generate_reply", "_mailbox_ai_service_name"}
        nodes = [ast.ImportFrom(module="__future__", names=[ast.alias(name="annotations")], level=0)]
        nodes += [node for node in source.body if isinstance(node, ast.FunctionDef) and node.name in names]
        self.audit = mock.Mock()
        namespace = {"MailboxAIService": lambda: MailboxAIService(self.config), "GeneratedMailboxReply": GeneratedMailboxReply,
                     "SALES_EMAIL_AGENT_SYSTEM_PROMPT": "Return Subject and Body for review.", "log_ai_event": self.audit,
                     "_ensure_analytics_db": lambda: None, "_current_actor": lambda: {"id": 1}}
        exec(compile(ast.fix_missing_locations(ast.Module(body=nodes, type_ignores=[])), "app.py", "exec"), namespace)
        return namespace

    def _harness(self):
        helper = mailbox_tests.PersonalMailboxTest()
        helper.setUp()
        self.addCleanup(helper.doCleanups)
        adapter = self._real_adapter()
        original = mailbox_tests.register_mailbox_routes
        def register(app, deps):
            original(app, replace(deps, generate_reply=adapter["_mailbox_generate_reply"], ai_service_name=adapter["_mailbox_ai_service_name"]))
        with mock.patch.object(mailbox_tests, "register_mailbox_routes", side_effect=register):
            harness = helper._build_harness()
        client = harness.app.test_client()
        csrf = helper._connect(harness, client)
        return helper, harness, client, csrf

    def test_real_adapter_route_consent_draft_attribution_and_redacted_audit(self):
        helper, harness, client, csrf = self._harness()
        with self.transport():
            page = client.get(f"/account/mailbox/messages/{mailbox_tests.UID_VALIDITY}/{mailbox_tests.MESSAGE_UID}")
            self.assertIn("OpenAI（gpt-6.1-terra）", page.get_data(as_text=True))
            client.post(f"/account/mailbox/messages/{mailbox_tests.UID_VALIDITY}/{mailbox_tests.MESSAGE_UID}/draft", data={"csrf_token": csrf})
            self.assertEqual(self.requests, [])
            draft = helper._create_draft(harness, client, csrf)
        self.assertEqual(draft.ai_provider, "OpenAI")
        self.assertEqual(draft.ai_model, "gpt-6.1-terra")
        self.assertEqual(draft.body_text, "Thank you.")
        self.assertEqual(draft.send_state.value, "draft")
        self.assertEqual(helper._call_count(harness.gateway, "send"), 0)
        self.assertNotIn(mailbox_tests.INCOMING_BODY, str(self.audit.call_args))
        self.assertNotIn("Thank you.", str(self.audit.call_args))
        payload = json.loads(self.requests[0].content)
        self.assertIn(mailbox_tests.INCOMING_BODY, payload["input"])
        self.assertNotIn("attachments", payload["input"])

    def test_failed_request_shows_safe_error_and_creates_no_draft(self):
        _, harness, client, csrf = self._harness()
        with self.transport(status=429):
            response = client.post(f"/account/mailbox/messages/{mailbox_tests.UID_VALIDITY}/{mailbox_tests.MESSAGE_UID}/draft",
                                   data={"csrf_token": csrf, "confirm_ai": "1"}, follow_redirects=True)
        page = response.get_data(as_text=True)
        self.assertIn("OpenAI 额度不足", page)
        self.assertNotIn("PRIVATE_PROVIDER_PAYLOAD", page)
        self.assertEqual(harness.store().list_reply_drafts(1), [])
        self.audit.assert_not_called()


if __name__ == "__main__":
    unittest.main()
