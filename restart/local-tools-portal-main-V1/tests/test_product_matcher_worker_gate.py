from __future__ import annotations

import ast
import io
import json
import os
import subprocess
import sys
import tempfile
import threading
import textwrap
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from flask import Flask
from PIL import Image

from portal_tools.product_matcher.routes import (
    ProductMatcherRouteDeps,
    register_product_matcher_routes,
)
from portal_tools.product_matcher.service import (
    ProductMatcherService,
    ProductMatcherWorker,
)
from portal_tools.product_matcher.store import ensure_matcher_store


ROOT = Path(__file__).resolve().parents[1]


def _run_python_probe(
    source: str,
    *,
    worker_enabled: str | None,
    expect_success: bool = True,
) -> subprocess.CompletedProcess[str]:
    environment = os.environ.copy()
    if worker_enabled is None:
        environment.pop("PRODUCT_MATCHER_WORKER_ENABLED", None)
    else:
        environment["PRODUCT_MATCHER_WORKER_ENABLED"] = worker_enabled
    completed = subprocess.run(
        [sys.executable, "-c", textwrap.dedent(source)],
        cwd=ROOT,
        env=environment,
        check=False,
        capture_output=True,
        text=True,
        timeout=30,
    )
    if expect_success and completed.returncode != 0:
        raise AssertionError(
            f"probe failed ({completed.returncode})\n"
            f"stdout:\n{completed.stdout}\nstderr:\n{completed.stderr}"
        )
    if not expect_success and completed.returncode == 0:
        raise AssertionError("probe unexpectedly succeeded")
    return completed


class ProductMatcherWorkerGateTests(unittest.TestCase):
    def test_worker_setting_is_strict_and_defaults_to_false(self) -> None:
        source = """
            import json
            import portal_settings

            print(json.dumps({
                "enabled": portal_settings.PRODUCT_MATCHER_WORKER_ENABLED,
            }))
        """
        for raw_value, expected in (
            (None, False),
            ("", False),
            ("false", False),
            ("0", False),
            ("true", True),
            ("1", True),
        ):
            with self.subTest(raw_value=raw_value):
                completed = _run_python_probe(source, worker_enabled=raw_value)
                self.assertEqual(
                    json.loads(completed.stdout.splitlines()[-1]),
                    {"enabled": expected},
                )

        invalid = _run_python_probe(
            "import portal_settings",
            worker_enabled="maybe",
            expect_success=False,
        )
        self.assertIn(
            "PRODUCT_MATCHER_WORKER_ENABLED must be an explicit boolean",
            invalid.stderr,
        )

    def test_app_passes_the_explicit_worker_setting(self) -> None:
        tree = ast.parse((ROOT / "app.py").read_text(encoding="utf-8"))
        assignments = [
            node
            for node in ast.walk(tree)
            if isinstance(node, ast.Assign)
            and any(
                isinstance(target, ast.Name)
                and target.id == "_PRODUCT_MATCHER_WORKER"
                for target in node.targets
            )
        ]

        self.assertEqual(len(assignments), 1)
        call = assignments[0].value
        self.assertIsInstance(call, ast.Call)
        self.assertIsInstance(call.func, ast.Name)
        self.assertEqual(call.func.id, "ProductMatcherWorker")
        enabled_keywords = [
            keyword for keyword in call.keywords if keyword.arg == "enabled"
        ]
        self.assertEqual(len(enabled_keywords), 1)
        self.assertIsInstance(enabled_keywords[0].value, ast.Name)
        self.assertEqual(
            enabled_keywords[0].value.id,
            "PRODUCT_MATCHER_WORKER_ENABLED",
        )

    def test_disabled_start_and_wake_do_not_recover_claim_or_create_thread(
        self,
    ) -> None:
        service = SimpleNamespace(
            ai=object(),
            product_db_path=Path("unused-product.db"),
            matcher_db_path=Path("unused-matcher.db"),
            process_once=mock.Mock(),
        )
        worker = ProductMatcherWorker(service)

        with mock.patch(
            "portal_tools.product_matcher.service.recover_stale_claims"
        ) as recover:
            worker.start()
            worker.wake()

        self.assertFalse(worker.enabled)
        self.assertIsNone(worker._thread)
        self.assertFalse(worker._wake.is_set())
        recover.assert_not_called()
        service.process_once.assert_not_called()
        self.assertEqual(
            worker.health(),
            {
                "healthy": True,
                "enabled": False,
                "configured": True,
                "worker_alive": False,
                "last_error": "",
                "last_activity_at": 0.0,
            },
        )

    def test_disabled_api_can_create_and_read_a_queued_case_without_processing(self) -> None:
        with tempfile.TemporaryDirectory(
            prefix="product-matcher-disabled-api-"
        ) as temp_dir:
            root = Path(temp_dir)
            product_db = root / "product-library.db"
            matcher_db = root / "matcher.db"
            asset_dir = root / "assets"
            state_dir = root / "matcher-state"
            asset_dir.mkdir()
            ensure_matcher_store(product_db, matcher_db)
            service = ProductMatcherService(
                product_db_path=product_db,
                matcher_db_path=matcher_db,
                product_asset_dir=asset_dir,
                matcher_state_dir=state_dir,
                ai=SimpleNamespace(
                    vision_model="test-vision",
                    embedding_model="test-embedding",
                ),
            )
            original_process_once = service.process_once
            service.process_once = mock.Mock(wraps=original_process_once)
            worker = ProductMatcherWorker(service)
            token = "t" * 40
            app = Flask(__name__)
            register_product_matcher_routes(
                app,
                ProductMatcherRouteDeps(
                    service=service,
                    worker=worker,
                    token=token,
                    allow_insecure_localhost=True,
                    get_product=lambda *_args, **_kwargs: None,
                    get_asset=lambda *_args, **_kwargs: None,
                    list_assets=lambda *_args, **_kwargs: [],
                    asset_path=lambda _asset: None,
                ),
            )
            image_payload = io.BytesIO()
            Image.new("RGB", (20, 20), (30, 160, 90)).save(
                image_payload,
                format="PNG",
            )
            image_payload.seek(0)
            headers = {"Authorization": f"Bearer {token}"}

            created = app.test_client().post(
                "/api/product-matcher/cases",
                headers=headers,
                data={"file": (image_payload, "trend.png")},
                content_type="multipart/form-data",
            )
            self.assertEqual(created.status_code, 202)
            case_id = created.get_json()["case"]["id"]
            fetched = app.test_client().get(
                f"/api/product-matcher/cases/{case_id}",
                headers=headers,
            )
            status = app.test_client().get(
                "/api/product-matcher/status",
                headers=headers,
            )

            self.assertEqual(fetched.status_code, 200)
            self.assertEqual(fetched.get_json()["case"]["status"], "queued")
            self.assertEqual(
                status.get_json()["worker"],
                {
                    "healthy": True,
                    "enabled": False,
                    "configured": True,
                    "worker_alive": False,
                    "last_error": "",
                    "last_activity_at": 0.0,
                },
            )
            self.assertIsNone(worker._thread)
            self.assertFalse(worker._wake.is_set())
            service.process_once.assert_not_called()

    def test_enabled_worker_keeps_existing_recovery_and_processing_behavior(self) -> None:
        processed = threading.Event()

        class EnabledService:
            ai = object()
            product_db_path = Path("enabled-product.db")
            matcher_db_path = Path("enabled-matcher.db")

            def process_once(self) -> bool:
                processed.set()
                return False

        service = EnabledService()
        worker = ProductMatcherWorker(service, enabled=True, poll_seconds=0.2)
        with mock.patch(
            "portal_tools.product_matcher.service.recover_stale_claims"
        ) as recover:
            worker.start()
            self.assertTrue(processed.wait(timeout=2))
            running_health = worker.health()
            worker.stop()

        recover.assert_called_once_with(
            service.product_db_path,
            service.matcher_db_path,
            older_than=1800,
        )
        self.assertTrue(running_health["enabled"])
        self.assertTrue(running_health["configured"])
        self.assertTrue(running_health["worker_alive"])
        self.assertTrue(running_health["healthy"])
        self.assertFalse(worker.health()["worker_alive"])

    def test_worker_enabled_requires_an_actual_boolean(self) -> None:
        with self.assertRaisesRegex(TypeError, "enabled must be a boolean"):
            ProductMatcherWorker(SimpleNamespace(ai=None), enabled="false")  # type: ignore[arg-type]


if __name__ == "__main__":
    unittest.main()
