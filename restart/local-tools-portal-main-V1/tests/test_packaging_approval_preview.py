from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import textwrap
import unittest
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
PNG_BYTES = (
    b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR\x00\x00\x00\x01\x00\x00\x00\x01\x08\x04\x00\x00\x00"
    b"\xb5\x1c\x0c\x02\x00\x00\x00\x0bIDATx\xdacd\xf8\x0f\x00\x01\x05\x01\x01'\x18\xe3f"
    b"\x00\x00\x00\x00IEND\xaeB`\x82"
)


def _run_preview_probe(source: str) -> dict[str, object]:
    with tempfile.TemporaryDirectory(prefix="packaging-approval-preview-probe-") as runtime_dir:
        environment = os.environ.copy()
        environment.update(
            {
                "PORTAL_RUNTIME_DIR": runtime_dir,
                "PORTAL_SECRET_KEY": "local-tools-portal-test-key",
                "PORTAL_DINGTALK_BOT_ENABLED": "0",
                "PORTAL_DINGTALK_TEST_BOT_ENABLED": "0",
                "PORTAL_DINGTALK_USAGE_BOT_ENABLED": "0",
                "PORTAL_DINGTALK_TODO_ENABLED": "0",
                "CHANGXIANG_NODE_ROLE": "receiver",
                "CHANGXIANG_AUTO_SYNC": "false",
                "CHANGXIANG_SYNC_PUSH_TOKEN": "",
                "CHANGXIANG_SYNC_PUSH_HMAC_SECRET": "",
            }
        )
        completed = subprocess.run(
            [sys.executable, "-c", textwrap.dedent(source)],
            cwd=ROOT,
            env=environment,
            check=False,
            capture_output=True,
            text=True,
            timeout=30,
        )
    if completed.returncode != 0:
        raise AssertionError(
            f"preview probe failed ({completed.returncode})\nstdout:\n{completed.stdout}\nstderr:\n{completed.stderr}"
        )
    lines = [line for line in completed.stdout.splitlines() if line.strip()]
    if not lines:
        raise AssertionError("preview probe produced no JSON result")
    return json.loads(lines[-1])


class PackagingApprovalPreviewCacheTests(unittest.TestCase):
    def test_page_menu_template_prefers_thumbnail_without_changing_main_canvas(self) -> None:
        template = (ROOT / "templates" / "packaging_approval.html").read_text(encoding="utf-8")

        self.assertEqual(template.count("page.thumbnail_route or page.image_route"), 2)
        self.assertIn('src="{{ current.selected_page_image_route }}"', template)

    def test_thumbnail_endpoint_accepts_only_named_variants_before_store_lookup(self) -> None:
        result = _run_preview_probe(
            f"""
            import json
            from pathlib import Path
            from unittest.mock import patch

            import app as portal_app

            image_path = portal_app.PACKAGING_APPROVAL_PREVIEW_DIR / "served.png"
            image_path.parent.mkdir(parents=True, exist_ok=True)
            image_path.write_bytes({PNG_BYTES!r})
            cases = [
                ("", 200, "card", False),
                ("?variant=card", 200, "card", False),
                ("?variant=compact", 200, "compact", False),
                ("?variant=COMPACT", 200, "compact", False),
                ("?variant=compact&batch=1", 200, "compact", True),
                ("?batch=1", 404, None, False),
                ("?variant=compact&batch=0", 404, None, False),
                ("?variant=compact&batch=1&batch=1", 404, None, False),
                ("?variant=", 404, None, False),
                ("?variant=360", 404, None, False),
                ("?variant=unknown", 404, None, False),
                ("?variant=compact&variant=card", 404, None, False),
            ]
            observations = []

            with (
                patch.object(portal_app, "get_packaging_approval_version", return_value={{"id": 1}}) as get_version,
                patch.object(portal_app, "_packaging_approval_thumbnail_image_path", return_value=image_path) as thumbnail_path,
                patch.object(portal_app, "send_file", return_value="image"),
            ):
                for query, expected_status, expected_variant, expected_batch in cases:
                    get_version.reset_mock()
                    thumbnail_path.reset_mock()
                    with portal_app.app.test_request_context(
                        f"/packaging-approval/versions/1/thumbnail{{query}}"
                    ):
                        response = portal_app.preview_packaging_approval_version_thumbnail(1)
                    status = response[1] if isinstance(response, tuple) else 200
                    observations.append({{
                        "expected_status": expected_status,
                        "status": status,
                        "expected_variant": expected_variant,
                        "variant": (
                            thumbnail_path.call_args.kwargs.get("variant")
                            if thumbnail_path.called
                            else None
                        ),
                        "expected_batch": expected_batch,
                        "batch_pages": (
                            thumbnail_path.call_args.kwargs.get("batch_pages")
                            if thumbnail_path.called
                            else False
                        ),
                        "store_calls": get_version.call_count,
                        "render_calls": thumbnail_path.call_count,
                    }})

            print(json.dumps(observations))
            """
        )

        for observation in result:
            self.assertEqual(observation["status"], observation["expected_status"])
            self.assertEqual(observation["variant"], observation["expected_variant"])
            self.assertEqual(observation["batch_pages"], observation["expected_batch"])
            expected_calls = 1 if observation["expected_status"] == 200 else 0
            self.assertEqual(observation["store_calls"], expected_calls)
            self.assertEqual(observation["render_calls"], expected_calls)

    def test_oversized_page_uses_safe_subtier_dpi_and_poppler_axis_limit(self) -> None:
        result = _run_preview_probe(
            f"""
            import json
            from pathlib import Path
            from types import SimpleNamespace
            from unittest.mock import patch
            import app as portal_app

            source_path = portal_app.PACKAGING_APPROVAL_FILE_DIR / "5" / "oversized.pdf"
            source_path.parent.mkdir(parents=True, exist_ok=True)
            source_path.write_bytes(b"%PDF-1.4\\noversized")
            version = {{"id": 5, "original_name": "oversized.pdf", "stored_relpath": "5/oversized.pdf"}}
            commands = []

            def render_png(command, **_kwargs):
                commands.append(command)
                Path(str(command[-1]) + ".png").write_bytes({PNG_BYTES!r})
                return object()

            with (
                patch.object(portal_app, "_packaging_approval_version_path", return_value=source_path),
                patch.object(portal_app, "_packaging_approval_can_preview_version", return_value=True),
                patch.object(portal_app.shutil, "which", return_value="/usr/bin/tool"),
                patch.object(
                    portal_app,
                    "_packaging_approval_pdf_metadata",
                    return_value=SimpleNamespace(
                        page_count=1,
                        page_number=1,
                        page_size_points=(2000000.0, 100.0),
                    ),
                ),
                patch.object(portal_app.subprocess, "run", side_effect=render_png),
            ):
                image_path = portal_app._packaging_approval_preview_image_path(
                    version,
                    page_number=1,
                    dpi=220,
                )

            command = commands[0]
            print(json.dumps({{
                "rendered": image_path is not None,
                "dpi": command[command.index("-r") + 1],
                "scale_to": command[command.index("-scale-to") + 1],
            }}))
            """
        )

        self.assertTrue(result["rendered"])
        self.assertEqual(result["dpi"], "1")
        self.assertEqual(result["scale_to"], "22000")

    def test_detail_only_probes_selected_version_and_preserves_page_routes(self) -> None:
        result = _run_preview_probe(
            """
            import json
            from urllib.parse import parse_qs, urlsplit
            from unittest.mock import patch

            import app as portal_app
            from packaging_approval_store import add_version, create_project
            from portal_tools.packaging_approval import view_model

            project = create_project(portal_app._ensure_packaging_approval_db(), title="detail-contract")
            versions = []
            for number in range(1, 4):
                versions.append(
                    add_version(
                        portal_app._ensure_packaging_approval_db(),
                        project_id=project["id"],
                        version_label=f"V{number}",
                        original_name=f"v{number}.pdf",
                        stored_relpath=f'{project["id"]}/v{number}.pdf',
                        mimetype="application/pdf",
                        size_bytes=100,
                    )
                )
            selected_id = int(versions[1]["id"])
            probed_version_ids = []

            def page_count(version):
                probed_version_ids.append(int(version["id"]))
                return 12

            route = f'/packaging-approval/projects/{project["id"]}?version_id={selected_id}&page=99'
            with (
                patch.object(view_model, "_packaging_approval_can_preview_version", return_value=True),
                patch.object(view_model, "_packaging_approval_pdf_page_count", side_effect=page_count),
                patch.object(view_model.shutil, "which", return_value="/usr/bin/pdftoppm"),
                portal_app.app.test_request_context(route),
            ):
                detail = portal_app._packaging_approval_detail_view(int(project["id"]))

            selected_route_queries = [
                parse_qs(urlsplit(item["view_route"]).query)
                for item in detail["selected_page_routes"]
            ]
            selected_image_urls = [
                urlsplit(item["image_route"])
                for item in detail["selected_page_routes"]
            ]
            selected_thumbnail_urls = [
                urlsplit(item["thumbnail_route"])
                for item in detail["selected_page_routes"]
            ]
            version_route_queries = [
                parse_qs(urlsplit(item["view_route"]).query)
                for item in detail["versions"]
            ]
            selected_main_image_url = urlsplit(detail["selected_page_image_route"])
            print(json.dumps({
                "probed_version_ids": probed_version_ids,
                "selected_version_id": detail["selected_version_id"],
                "selected_page_number": detail["selected_page_number"],
                "selected_page_count": detail["selected_page_count"],
                "selected_page_route_count": len(detail["selected_page_routes"]),
                "selected_page_route_version_ids": [query.get("version_id") for query in selected_route_queries],
                "selected_page_route_pages": [query.get("page") for query in selected_route_queries],
                "selected_page_image_paths": [item.path for item in selected_image_urls],
                "selected_page_image_queries": [parse_qs(item.query) for item in selected_image_urls],
                "selected_page_thumbnail_paths": [item.path for item in selected_thumbnail_urls],
                "selected_page_thumbnail_queries": [parse_qs(item.query) for item in selected_thumbnail_urls],
                "version_ids": [item["id"] for item in detail["versions"]],
                "version_route_ids": [query.get("version_id") for query in version_route_queries],
                "nonselected_page_route_counts": [
                    len(item["page_routes"])
                    for item in detail["versions"]
                    if int(item["id"]) != selected_id
                ],
                "image_path": selected_main_image_url.path,
                "image_query": parse_qs(selected_main_image_url.query),
                "previous_query": parse_qs(urlsplit(detail["previous_page_route"]).query),
                "next_query": parse_qs(urlsplit(detail["next_page_route"]).query),
            }))
            """
        )

        self.assertEqual(result["probed_version_ids"], [2])
        self.assertEqual(result["selected_version_id"], 2)
        self.assertEqual(result["selected_page_number"], 12)
        self.assertEqual(result["selected_page_count"], 12)
        self.assertEqual(result["selected_page_route_count"], 12)
        self.assertEqual(result["selected_page_route_version_ids"], [["2"]] * 12)
        self.assertEqual(result["selected_page_route_pages"], [[str(page)] for page in range(1, 13)])
        self.assertEqual(result["selected_page_image_paths"], ["/packaging-approval/versions/2/page-image"] * 12)
        self.assertEqual(
            result["selected_page_image_queries"],
            [{"page": [str(page)]} for page in range(1, 13)],
        )
        self.assertEqual(result["selected_page_thumbnail_paths"], ["/packaging-approval/versions/2/thumbnail"] * 12)
        self.assertEqual(
            result["selected_page_thumbnail_queries"],
            [{"page": [str(page)], "variant": ["compact"], "batch": ["1"]} for page in range(1, 13)],
        )
        self.assertEqual(result["version_ids"], [3, 2, 1])
        self.assertEqual(result["version_route_ids"], [["3"], ["2"], ["1"]])
        self.assertEqual(result["nonselected_page_route_counts"], [0, 0])
        self.assertEqual(result["image_path"], "/packaging-approval/versions/2/page-image")
        self.assertEqual(result["image_query"], {"page": ["12"], "dpi": ["220"]})
        self.assertEqual(result["previous_query"], {"version_id": ["2"], "page": ["11"]})
        self.assertEqual(result["next_query"], {"version_id": ["2"], "page": ["12"]})

    def test_notification_teaser_prefers_thumbnail_for_fallback_and_unread_event(self) -> None:
        result = _run_preview_probe(
            """
            import json
            from flask import g
            from urllib.parse import parse_qs, urlsplit
            from unittest.mock import patch

            import app as portal_app
            from packaging_approval_store import add_event, add_version, create_project
            from portal_tools.packaging_approval import view_model

            db_path = portal_app._ensure_packaging_approval_db()
            project = create_project(
                db_path,
                title="teaser-thumbnail-contract",
                created_by_user_id=1,
            )
            version = add_version(
                db_path,
                project_id=project["id"],
                version_label="V1",
                original_name="design.pdf",
                stored_relpath=f'{project["id"]}/design.pdf',
                mimetype="application/pdf",
                size_bytes=100,
                uploaded_by_user_id=1,
            )
            source_path = portal_app.PACKAGING_APPROVAL_FILE_DIR / str(version["stored_relpath"])
            source_path.parent.mkdir(parents=True, exist_ok=True)
            source_path.write_bytes(b"%PDF-1.4\\n%%EOF")
            user = {
                "id": 1,
                "username": "designer",
                "role": "user",
                "display_name": "设计",
                "department_id": "design",
            }

            with (
                patch.object(view_model.shutil, "which", return_value="/usr/bin/pdftoppm"),
                portal_app.app.test_request_context("/packaging-approval"),
            ):
                g.auth_user = user
                fallback_view = portal_app._packaging_approval_view_model()
                add_event(
                    db_path,
                    event_type="version_uploaded",
                    project_id=project["id"],
                    version_id=version["id"],
                    actor_user_id=1,
                    actor_name="设计",
                    message="上传 V1",
                )
                event_view = portal_app._packaging_approval_view_model()

            fallback_url = urlsplit(fallback_view["notification_teaser"]["preview_image_route"])
            event_url = urlsplit(event_view["notification_teaser"]["preview_image_route"])
            print(json.dumps({
                "fallback_path": fallback_url.path,
                "fallback_query": parse_qs(fallback_url.query),
                "event_path": event_url.path,
                "event_query": parse_qs(event_url.query),
            }))
            """
        )

        self.assertEqual(
            result["fallback_path"],
            "/packaging-approval/versions/1/thumbnail",
        )
        self.assertEqual(result["fallback_query"], {"page": ["1"], "variant": ["compact"]})
        self.assertEqual(
            result["event_path"],
            "/packaging-approval/versions/1/thumbnail",
        )
        self.assertEqual(result["event_query"], {"page": ["1"], "variant": ["compact"]})

    def test_metadata_failure_does_not_render_or_publish_a_canonical_cache(self) -> None:
        result = _run_preview_probe(
            """
            import json
            from unittest.mock import patch
            import app as portal_app

            source_path = portal_app.PACKAGING_APPROVAL_FILE_DIR / "6" / "design.pdf"
            source_path.parent.mkdir(parents=True, exist_ok=True)
            source_path.write_bytes(b"%PDF-1.4\\nmetadata-failure")
            version = {"id": 6, "original_name": "design.pdf", "stored_relpath": "6/design.pdf"}

            with (
                patch.object(portal_app, "_packaging_approval_version_path", return_value=source_path),
                patch.object(portal_app, "_packaging_approval_can_preview_version", return_value=True),
                patch.object(portal_app.shutil, "which", return_value="/usr/bin/tool"),
                patch.object(portal_app, "_packaging_approval_pdf_metadata", return_value=None),
                patch.object(portal_app.subprocess, "run") as run_process,
            ):
                page_path = portal_app._packaging_approval_preview_image_path(version, page_number=1, dpi=220)
                thumbnail_path = portal_app._packaging_approval_thumbnail_image_path(version, page_number=1)

            published_pngs = list(portal_app.PACKAGING_APPROVAL_PREVIEW_DIR.glob("*.png"))
            print(json.dumps({
                "page_failed": page_path is None,
                "thumbnail_failed": thumbnail_path is None,
                "external_processes": run_process.call_count,
                "published_pngs": len(published_pngs),
            }))
            """
        )

        self.assertTrue(result["page_failed"])
        self.assertTrue(result["thumbnail_failed"])
        self.assertEqual(result["external_processes"], 0)
        self.assertEqual(result["published_pngs"], 0)

    def test_page_and_thumbnail_hot_hits_skip_all_external_processes(self) -> None:
        result = _run_preview_probe(
            f"""
            import json
            from pathlib import Path
            from types import SimpleNamespace
            from unittest.mock import patch
            import app as portal_app

            source_path = portal_app.PACKAGING_APPROVAL_FILE_DIR / "7" / "design.pdf"
            source_path.parent.mkdir(parents=True, exist_ok=True)
            source_path.write_bytes(b"%PDF-1.4\\npreview-cache")
            version = {{"id": 7, "original_name": "design.pdf", "stored_relpath": "7/design.pdf"}}

            def render_png(command, **_kwargs):
                Path(str(command[-1]) + ".png").write_bytes({PNG_BYTES!r})
                return object()

            with (
                patch.object(portal_app, "_packaging_approval_version_path", return_value=source_path),
                patch.object(portal_app, "_packaging_approval_can_preview_version", return_value=True),
                patch.object(portal_app.shutil, "which", return_value="/usr/bin/tool"),
                patch.object(
                    portal_app,
                    "_packaging_approval_pdf_metadata",
                    return_value=SimpleNamespace(page_count=3, page_number=2, page_size_points=(612.0, 792.0)),
                ) as metadata,
                patch.object(portal_app, "_packaging_approval_effective_preview_dpi", return_value=220) as effective_dpi,
                patch.object(portal_app.subprocess, "run", side_effect=render_png) as run_process,
            ):
                first_page = portal_app._packaging_approval_preview_image_path(version, page_number=2, dpi=220)
                page_cold_processes = run_process.call_count
                run_process.reset_mock()
                metadata.reset_mock()
                effective_dpi.reset_mock()
                second_page = portal_app._packaging_approval_preview_image_path(version, page_number=2, dpi=220)
                page_hot_processes = run_process.call_count
                page_hot_metadata_calls = metadata.call_count + effective_dpi.call_count

                run_process.reset_mock()
                metadata.reset_mock()
                first_thumbnail = portal_app._packaging_approval_thumbnail_image_path(
                    version, page_number=2, variant="card"
                )
                thumbnail_cold_processes = run_process.call_count
                run_process.reset_mock()
                metadata.reset_mock()
                second_thumbnail = portal_app._packaging_approval_thumbnail_image_path(
                    version, page_number=2, variant="card"
                )
                thumbnail_hot_processes = run_process.call_count
                thumbnail_hot_metadata_calls = metadata.call_count

            print(json.dumps({{
                "page_same_path": str(first_page) == str(second_page),
                "page_cold_processes": page_cold_processes,
                "page_hot_processes": page_hot_processes,
                "page_hot_metadata_calls": page_hot_metadata_calls,
                "thumbnail_same_path": str(first_thumbnail) == str(second_thumbnail),
                "thumbnail_cold_processes": thumbnail_cold_processes,
                "thumbnail_hot_processes": thumbnail_hot_processes,
                "thumbnail_hot_metadata_calls": thumbnail_hot_metadata_calls,
            }}))
            """
        )

        self.assertTrue(result["page_same_path"])
        self.assertEqual(result["page_cold_processes"], 1)
        self.assertEqual(result["page_hot_processes"], 0)
        self.assertEqual(result["page_hot_metadata_calls"], 0)
        self.assertTrue(result["thumbnail_same_path"])
        self.assertEqual(result["thumbnail_cold_processes"], 1)
        self.assertEqual(result["thumbnail_hot_processes"], 0)
        self.assertEqual(result["thumbnail_hot_metadata_calls"], 0)

    def test_request_settings_and_source_changes_invalidate_the_cache(self) -> None:
        result = _run_preview_probe(
            f"""
            import json
            import os
            from pathlib import Path
            from types import SimpleNamespace
            from unittest.mock import patch
            import app as portal_app

            source_path = portal_app.PACKAGING_APPROVAL_FILE_DIR / "8" / "design.pdf"
            source_path.parent.mkdir(parents=True, exist_ok=True)
            source_path.write_bytes(b"%PDF-1.4\\nsource-a")
            version = {{"id": 8, "original_name": "design.pdf", "stored_relpath": "8/design.pdf"}}

            def render_png(command, **_kwargs):
                Path(str(command[-1]) + ".png").write_bytes({PNG_BYTES!r})
                return object()

            with (
                patch.object(portal_app, "_packaging_approval_version_path", return_value=source_path),
                patch.object(portal_app, "_packaging_approval_can_preview_version", return_value=True),
                patch.object(portal_app.shutil, "which", return_value="/usr/bin/tool"),
                patch.object(
                    portal_app,
                    "_packaging_approval_pdf_metadata",
                    return_value=SimpleNamespace(page_count=3, page_number=1, page_size_points=(612.0, 792.0)),
                ),
                patch.object(portal_app, "_packaging_approval_effective_preview_dpi", return_value=220),
                patch.object(portal_app.subprocess, "run", side_effect=render_png) as run_process,
            ):
                page_220 = portal_app._packaging_approval_preview_image_path(version, page_number=1, dpi=220)
                run_process.reset_mock()
                page_320 = portal_app._packaging_approval_preview_image_path(version, page_number=1, dpi=320)
                dpi_change_processes = run_process.call_count

                run_process.reset_mock()
                thumb_card = portal_app._packaging_approval_thumbnail_image_path(
                    version, page_number=1, variant="card"
                )
                run_process.reset_mock()
                thumb_compact = portal_app._packaging_approval_thumbnail_image_path(
                    version, page_number=1, variant="compact"
                )
                variant_change_processes = run_process.call_count

                old_stat = source_path.stat()
                replacement_path = source_path.with_suffix(".replacement")
                replacement_path.write_bytes(b"%PDF-1.4\\nsource-b")
                os.utime(replacement_path, ns=(old_stat.st_atime_ns, old_stat.st_mtime_ns))
                os.replace(replacement_path, source_path)
                run_process.reset_mock()
                page_replaced = portal_app._packaging_approval_preview_image_path(
                    version, page_number=1, dpi=220
                )
                source_change_processes = run_process.call_count

            print(json.dumps({{
                "dpi_paths_differ": str(page_220) != str(page_320),
                "dpi_change_processes": dpi_change_processes,
                "variant_paths_differ": str(thumb_card) != str(thumb_compact),
                "compact_cache_uses_360": "thumb-360" in str(thumb_compact),
                "variant_change_processes": variant_change_processes,
                "source_paths_differ": str(page_220) != str(page_replaced),
                "source_change_processes": source_change_processes,
            }}))
            """
        )

        self.assertTrue(result["dpi_paths_differ"])
        self.assertEqual(result["dpi_change_processes"], 1)
        self.assertTrue(result["variant_paths_differ"])
        self.assertTrue(result["compact_cache_uses_360"])
        self.assertEqual(result["variant_change_processes"], 1)
        self.assertTrue(result["source_paths_differ"])
        self.assertEqual(result["source_change_processes"], 1)

    def test_linked_cache_entry_is_rejected_and_rebuilt(self) -> None:
        result = _run_preview_probe(
            f"""
            import json
            import os
            from pathlib import Path
            from types import SimpleNamespace
            from unittest.mock import patch
            import app as portal_app

            source_path = portal_app.PACKAGING_APPROVAL_FILE_DIR / "9" / "design.pdf"
            source_path.parent.mkdir(parents=True, exist_ok=True)
            source_path.write_bytes(b"%PDF-1.4\\nlinked-cache")
            version = {{"id": 9, "original_name": "design.pdf", "stored_relpath": "9/design.pdf"}}
            portal_app.PACKAGING_APPROVAL_PREVIEW_DIR.mkdir(parents=True, exist_ok=True)
            target_path = portal_app._packaging_approval_preview_cache_path(
                version,
                source_path,
                page_number=1,
                cache_kind="page",
                cache_setting=220,
            )
            linked_source = portal_app.PACKAGING_APPROVAL_PREVIEW_DIR / "linked-source.png"
            linked_source.write_bytes({PNG_BYTES!r})
            os.link(linked_source, target_path)

            def render_png(command, **_kwargs):
                Path(str(command[-1]) + ".png").write_bytes({PNG_BYTES!r})
                return object()

            with (
                patch.object(portal_app, "_packaging_approval_version_path", return_value=source_path),
                patch.object(portal_app, "_packaging_approval_can_preview_version", return_value=True),
                patch.object(portal_app.shutil, "which", return_value="/usr/bin/tool"),
                patch.object(
                    portal_app,
                    "_packaging_approval_pdf_metadata",
                    return_value=SimpleNamespace(page_count=1, page_number=1, page_size_points=(612.0, 792.0)),
                ),
                patch.object(portal_app, "_packaging_approval_effective_preview_dpi", return_value=220),
                patch.object(portal_app.subprocess, "run", side_effect=render_png) as run_process,
            ):
                rebuilt_path = portal_app._packaging_approval_preview_image_path(
                    version, page_number=1, dpi=220
                )

            print(json.dumps({{
                "render_processes": run_process.call_count,
                "returned_expected_path": str(rebuilt_path) == str(target_path),
                "rebuilt_link_count": rebuilt_path.stat().st_nlink if rebuilt_path else 0,
                "linked_source_unchanged": linked_source.read_bytes() == {PNG_BYTES!r},
            }}))
            """
        )

        self.assertEqual(result["render_processes"], 1)
        self.assertTrue(result["returned_expected_path"])
        self.assertEqual(result["rebuilt_link_count"], 1)
        self.assertTrue(result["linked_source_unchanged"])

    def test_concurrent_cold_requests_publish_once_and_never_expose_a_partial_png(self) -> None:
        result = _run_preview_probe(
            f"""
            import json
            import threading
            from concurrent.futures import ThreadPoolExecutor
            from pathlib import Path
            from types import SimpleNamespace
            from unittest.mock import patch
            import app as portal_app

            source_path = portal_app.PACKAGING_APPROVAL_FILE_DIR / "10" / "design.pdf"
            source_path.parent.mkdir(parents=True, exist_ok=True)
            source_path.write_bytes(b"%PDF-1.4\\nconcurrent-cache")
            version = {{"id": 10, "original_name": "design.pdf", "stored_relpath": "10/design.pdf"}}
            render_started = threading.Event()
            release_render = threading.Event()
            second_metadata_seen = threading.Event()
            metadata_lock = threading.Lock()
            metadata_calls = 0

            def read_metadata(_version, **_kwargs):
                global metadata_calls
                with metadata_lock:
                    metadata_calls += 1
                    if metadata_calls >= 2:
                        second_metadata_seen.set()
                return SimpleNamespace(page_count=1, page_number=1, page_size_points=(612.0, 792.0))

            def render_png(command, **_kwargs):
                temporary_png = Path(str(command[-1]) + ".png")
                temporary_png.write_bytes({PNG_BYTES!r}[:9])
                render_started.set()
                if not release_render.wait(timeout=5):
                    raise RuntimeError("concurrent render release timed out")
                temporary_png.write_bytes({PNG_BYTES!r})
                return object()

            with (
                patch.object(portal_app, "_packaging_approval_version_path", return_value=source_path),
                patch.object(portal_app, "_packaging_approval_can_preview_version", return_value=True),
                patch.object(portal_app.shutil, "which", return_value="/usr/bin/tool"),
                patch.object(portal_app, "_packaging_approval_pdf_metadata", side_effect=read_metadata),
                patch.object(portal_app, "_packaging_approval_effective_preview_dpi", return_value=220),
                patch.object(portal_app.subprocess, "run", side_effect=render_png) as run_process,
            ):
                with ThreadPoolExecutor(max_workers=2) as executor:
                    first = executor.submit(
                        portal_app._packaging_approval_preview_image_path,
                        version,
                        page_number=1,
                        dpi=220,
                    )
                    if not render_started.wait(timeout=5):
                        raise RuntimeError("first render did not start")
                    second = executor.submit(
                        portal_app._packaging_approval_preview_image_path,
                        version,
                        page_number=1,
                        dpi=220,
                    )
                    if not second_metadata_seen.wait(timeout=5):
                        raise RuntimeError("second request did not reach metadata")
                    second_finished_while_partial = second.done()
                    release_render.set()
                    first_path = first.result(timeout=5)
                    second_path = second.result(timeout=5)

            print(json.dumps({{
                "render_processes": run_process.call_count,
                "same_path": str(first_path) == str(second_path),
                "second_finished_while_partial": second_finished_while_partial,
                "final_bytes_complete": first_path.read_bytes() == {PNG_BYTES!r} if first_path else False,
            }}))
            """
        )

        self.assertEqual(result["render_processes"], 1)
        self.assertTrue(result["same_path"])
        self.assertFalse(result["second_finished_while_partial"])
        self.assertTrue(result["final_bytes_complete"])

    def test_compact_cold_request_batches_once_and_sibling_page_is_hot(self) -> None:
        result = _run_preview_probe(
            f"""
            import json
            from pathlib import Path
            from types import SimpleNamespace
            from unittest.mock import patch
            import app as portal_app

            source_path = portal_app.PACKAGING_APPROVAL_FILE_DIR / "11" / "design.pdf"
            source_path.parent.mkdir(parents=True, exist_ok=True)
            source_path.write_bytes(b"%PDF-1.4\\ncompact-batch")
            version = {{"id": 11, "original_name": "design.pdf", "stored_relpath": "11/design.pdf"}}
            commands = []

            def render_png(command, **_kwargs):
                commands.append(list(command))
                prefix = Path(command[-1])
                for page in range(int(command[command.index("-f") + 1]), int(command[command.index("-l") + 1]) + 1):
                    Path(f"{{prefix}}-{{page}}.png").write_bytes({PNG_BYTES!r})
                return object()

            with (
                patch.object(portal_app, "_packaging_approval_version_path", return_value=source_path),
                patch.object(portal_app, "_packaging_approval_can_preview_version", return_value=True),
                patch.object(portal_app.shutil, "which", return_value="/usr/bin/tool"),
                patch.object(
                    portal_app,
                    "_packaging_approval_pdf_metadata",
                    return_value=SimpleNamespace(page_count=3, page_number=1, page_size_points=(612.0, 792.0)),
                ) as metadata,
                patch.object(portal_app.subprocess, "run", side_effect=render_png),
            ):
                page_two = portal_app._packaging_approval_thumbnail_image_path(
                    version, page_number=2, variant="compact", batch_pages=True
                )
                cold_commands = len(commands)
                cold_metadata = metadata.call_count
                metadata.reset_mock()
                page_three = portal_app._packaging_approval_thumbnail_image_path(
                    version, page_number=3, variant="compact", batch_pages=True
                )
                hot_commands = len(commands) - cold_commands
                hot_metadata = metadata.call_count

            canonical = sorted(portal_app.PACKAGING_APPROVAL_PREVIEW_DIR.glob("11-p*-thumb-360-*.png"))
            command = commands[0]
            print(json.dumps({{
                "page_two_safe": portal_app._packaging_approval_cached_png_is_safe(page_two),
                "page_three_safe": portal_app._packaging_approval_cached_png_is_safe(page_three),
                "canonical_count": len(canonical),
                "all_safe": all(portal_app._packaging_approval_cached_png_is_safe(path) for path in canonical),
                "cold_commands": cold_commands,
                "cold_metadata": cold_metadata,
                "hot_commands": hot_commands,
                "hot_metadata": hot_metadata,
                "first_page": command[command.index("-f") + 1],
                "last_page": command[command.index("-l") + 1],
                "is_batch": "-singlefile" not in command,
                "scale_to": command[command.index("-scale-to") + 1],
                "render_dpi": command[command.index("-r") + 1],
                "force_numbered": "-forcenum" in command,
                "separator": command[command.index("-sep") + 1],
            }}))
            """
        )

        self.assertTrue(result["page_two_safe"])
        self.assertTrue(result["page_three_safe"])
        self.assertEqual(result["canonical_count"], 3)
        self.assertTrue(result["all_safe"])
        self.assertEqual(result["cold_commands"], 1)
        self.assertEqual(result["cold_metadata"], 1)
        self.assertEqual(result["hot_commands"], 0)
        self.assertEqual(result["hot_metadata"], 0)
        self.assertEqual(result["first_page"], "1")
        self.assertEqual(result["last_page"], "3")
        self.assertTrue(result["is_batch"])
        self.assertEqual(result["scale_to"], "360")
        self.assertEqual(result["render_dpi"], "96")
        self.assertTrue(result["force_numbered"])
        self.assertEqual(result["separator"], "-")

    def test_concurrent_compact_pages_share_one_batch_without_partial_publication(self) -> None:
        result = _run_preview_probe(
            f"""
            import json
            import threading
            from concurrent.futures import ThreadPoolExecutor
            from pathlib import Path
            from types import SimpleNamespace
            from unittest.mock import patch
            import app as portal_app

            source_path = portal_app.PACKAGING_APPROVAL_FILE_DIR / "12" / "design.pdf"
            source_path.parent.mkdir(parents=True, exist_ok=True)
            source_path.write_bytes(b"%PDF-1.4\\ncompact-concurrent")
            version = {{"id": 12, "original_name": "design.pdf", "stored_relpath": "12/design.pdf"}}
            render_started = threading.Event()
            release_render = threading.Event()

            def render_png(command, **_kwargs):
                prefix = Path(command[-1])
                Path(f"{{prefix}}-1.png").write_bytes({PNG_BYTES!r}[:9])
                render_started.set()
                if not release_render.wait(timeout=5):
                    raise RuntimeError("compact batch release timed out")
                for page in range(1, 4):
                    Path(f"{{prefix}}-{{page}}.png").write_bytes({PNG_BYTES!r})
                return object()

            with (
                patch.object(portal_app, "_packaging_approval_version_path", return_value=source_path),
                patch.object(portal_app, "_packaging_approval_can_preview_version", return_value=True),
                patch.object(portal_app.shutil, "which", return_value="/usr/bin/tool"),
                patch.object(
                    portal_app,
                    "_packaging_approval_pdf_metadata",
                    return_value=SimpleNamespace(page_count=3, page_number=1, page_size_points=(612.0, 792.0)),
                ) as metadata,
                patch.object(portal_app.subprocess, "run", side_effect=render_png) as run_process,
            ):
                with ThreadPoolExecutor(max_workers=2) as executor:
                    first = executor.submit(
                        portal_app._packaging_approval_thumbnail_image_path,
                        version,
                        page_number=1,
                        variant="compact",
                        batch_pages=True,
                    )
                    if not render_started.wait(timeout=5):
                        raise RuntimeError("compact batch did not start")
                    second = executor.submit(
                        portal_app._packaging_approval_thumbnail_image_path,
                        version,
                        page_number=2,
                        variant="compact",
                        batch_pages=True,
                    )
                    second_finished_while_partial = second.done()
                    canonical_while_partial = len(list(portal_app.PACKAGING_APPROVAL_PREVIEW_DIR.glob("12-p*-thumb-360-*.png")))
                    release_render.set()
                    first_path = first.result(timeout=5)
                    second_path = second.result(timeout=5)

            print(json.dumps({{
                "render_processes": run_process.call_count,
                "metadata_calls": metadata.call_count,
                "second_finished_while_partial": second_finished_while_partial,
                "canonical_while_partial": canonical_while_partial,
                "first_safe": portal_app._packaging_approval_cached_png_is_safe(first_path),
                "second_safe": portal_app._packaging_approval_cached_png_is_safe(second_path),
            }}))
            """
        )

        self.assertEqual(result["render_processes"], 1)
        self.assertEqual(result["metadata_calls"], 1)
        self.assertFalse(result["second_finished_while_partial"])
        self.assertEqual(result["canonical_while_partial"], 0)
        self.assertTrue(result["first_safe"])
        self.assertTrue(result["second_safe"])

    def test_compact_batch_failure_marker_suppresses_repeated_batch_attempts(self) -> None:
        result = _run_preview_probe(
            f"""
            import json
            import os
            import time
            from pathlib import Path
            from types import SimpleNamespace
            from unittest.mock import patch
            import app as portal_app

            source_path = portal_app.PACKAGING_APPROVAL_FILE_DIR / "13" / "design.pdf"
            source_path.parent.mkdir(parents=True, exist_ok=True)
            source_path.write_bytes(b"%PDF-1.4\\ncompact-failure")
            version = {{"id": 13, "original_name": "design.pdf", "stored_relpath": "13/design.pdf"}}
            commands = []

            def render_png(command, **_kwargs):
                commands.append(list(command))
                if "-singlefile" not in command:
                    raise RuntimeError("simulated batch failure")
                Path(str(command[-1]) + ".png").write_bytes({PNG_BYTES!r})
                return object()

            with (
                patch.object(portal_app, "_packaging_approval_version_path", return_value=source_path),
                patch.object(portal_app, "_packaging_approval_can_preview_version", return_value=True),
                patch.object(portal_app.shutil, "which", return_value="/usr/bin/tool"),
                patch.object(
                    portal_app,
                    "_packaging_approval_pdf_metadata",
                    return_value=SimpleNamespace(page_count=3, page_number=1, page_size_points=(612.0, 792.0)),
                ),
                patch.object(portal_app.subprocess, "run", side_effect=render_png),
            ):
                page_one = portal_app._packaging_approval_thumbnail_image_path(
                    version, page_number=1, variant="compact", batch_pages=True
                )
                page_two = portal_app._packaging_approval_thumbnail_image_path(
                    version, page_number=2, variant="compact", batch_pages=True
                )
                marker = next(portal_app.PACKAGING_APPROVAL_PREVIEW_DIR.glob(".compact-batch-*.failed"))
                expired_at = time.time() - portal_app.PACKAGING_APPROVAL_COMPACT_THUMBNAIL_BATCH_FAILURE_TTL_SECONDS - 1
                os.utime(marker, (expired_at, expired_at))
                with portal_app.PACKAGING_APPROVAL_COMPACT_BATCH_FAILURES_GUARD:
                    portal_app.PACKAGING_APPROVAL_COMPACT_BATCH_FAILURES.pop(
                        portal_app._packaging_approval_compact_batch_failure_marker_key(marker),
                        None,
                    )
                expired_marker_is_fresh = portal_app._packaging_approval_compact_batch_failure_marker_is_fresh(marker)
                page_three = portal_app._packaging_approval_thumbnail_image_path(
                    version, page_number=3, variant="compact", batch_pages=True
                )

            batch_commands = [command for command in commands if "-singlefile" not in command]
            single_commands = [command for command in commands if "-singlefile" in command]
            markers = list(portal_app.PACKAGING_APPROVAL_PREVIEW_DIR.glob(".compact-batch-*.failed"))
            print(json.dumps({{
                "batch_commands": len(batch_commands),
                "single_commands": len(single_commands),
                "single_pages": [command[command.index("-f") + 1] for command in single_commands],
                "page_one_safe": portal_app._packaging_approval_cached_png_is_safe(page_one),
                "page_two_safe": portal_app._packaging_approval_cached_png_is_safe(page_two),
                "page_three_safe": portal_app._packaging_approval_cached_png_is_safe(page_three),
                "fresh_marker": len(markers) == 1 and portal_app._packaging_approval_compact_batch_failure_marker_is_fresh(markers[0]),
                "expired_marker_is_fresh": expired_marker_is_fresh,
            }}))
            """
        )

        self.assertEqual(result["batch_commands"], 2, result)
        self.assertFalse(result["expired_marker_is_fresh"])
        self.assertEqual(result["single_commands"], 3)
        self.assertEqual(result["single_pages"], ["1", "2", "3"])
        self.assertTrue(result["page_one_safe"])
        self.assertTrue(result["page_two_safe"])
        self.assertTrue(result["page_three_safe"])
        self.assertTrue(result["fresh_marker"])

    def test_incomplete_compact_batch_publishes_nothing_before_single_page_fallback(self) -> None:
        result = _run_preview_probe(
            f"""
            import json
            from pathlib import Path
            from types import SimpleNamespace
            from unittest.mock import patch
            import app as portal_app

            source_path = portal_app.PACKAGING_APPROVAL_FILE_DIR / "14" / "design.pdf"
            source_path.parent.mkdir(parents=True, exist_ok=True)
            source_path.write_bytes(b"%PDF-1.4\\nincomplete-batch")
            version = {{"id": 14, "original_name": "design.pdf", "stored_relpath": "14/design.pdf"}}
            commands = []

            def render_png(command, **_kwargs):
                commands.append(list(command))
                if "-singlefile" in command:
                    Path(str(command[-1]) + ".png").write_bytes({PNG_BYTES!r})
                else:
                    prefix = Path(command[-1])
                    Path(f"{{prefix}}-1.png").write_bytes({PNG_BYTES!r})
                    Path(f"{{prefix}}-2.png").write_bytes({PNG_BYTES!r})
                return object()

            with (
                patch.object(portal_app, "_packaging_approval_version_path", return_value=source_path),
                patch.object(portal_app, "_packaging_approval_can_preview_version", return_value=True),
                patch.object(portal_app.shutil, "which", return_value="/usr/bin/tool"),
                patch.object(
                    portal_app,
                    "_packaging_approval_pdf_metadata",
                    return_value=SimpleNamespace(page_count=3, page_number=1, page_size_points=(612.0, 792.0)),
                ),
                patch.object(portal_app.subprocess, "run", side_effect=render_png),
            ):
                requested_path = portal_app._packaging_approval_thumbnail_image_path(
                    version, page_number=3, variant="compact", batch_pages=True
                )

            canonical = sorted(portal_app.PACKAGING_APPROVAL_PREVIEW_DIR.glob("14-p*-thumb-360-*.png"))
            print(json.dumps({{
                "command_count": len(commands),
                "batch_first": "-singlefile" not in commands[0],
                "fallback_page": commands[1][commands[1].index("-f") + 1],
                "requested_safe": portal_app._packaging_approval_cached_png_is_safe(requested_path),
                "canonical_names": [path.name for path in canonical],
                "staging_left": len(list(portal_app.PACKAGING_APPROVAL_PREVIEW_DIR.glob(".compact-thumbnail-batch.*"))),
            }}))
            """
        )

        self.assertEqual(result["command_count"], 2)
        self.assertTrue(result["batch_first"])
        self.assertEqual(result["fallback_page"], "3")
        self.assertTrue(result["requested_safe"])
        self.assertEqual(len(result["canonical_names"]), 1)
        self.assertIn("-p3-", result["canonical_names"][0])
        self.assertEqual(result["staging_left"], 0)

    def test_batch_and_single_compact_requests_share_one_generation_lock(self) -> None:
        result = _run_preview_probe(
            f"""
            import json
            import threading
            from concurrent.futures import ThreadPoolExecutor
            from pathlib import Path
            from types import SimpleNamespace
            from unittest.mock import patch
            import app as portal_app

            source_path = portal_app.PACKAGING_APPROVAL_FILE_DIR / "16" / "design.pdf"
            source_path.parent.mkdir(parents=True, exist_ok=True)
            source_path.write_bytes(b"%PDF-1.4\\nshared-compact-lock")
            version = {{"id": 16, "original_name": "design.pdf", "stored_relpath": "16/design.pdf"}}
            render_started = threading.Event()
            release_render = threading.Event()
            second_reached_lock = threading.Event()
            state_guard = threading.Lock()
            state = {{"active": 0, "peak": 0, "lock_targets": 0}}
            commands = []
            real_lock_target = portal_app._packaging_approval_compact_thumbnail_batch_lock_target

            def observe_lock_target(*args, **kwargs):
                with state_guard:
                    state["lock_targets"] += 1
                    if state["lock_targets"] >= 2:
                        second_reached_lock.set()
                return real_lock_target(*args, **kwargs)

            def render_png(command, **_kwargs):
                with state_guard:
                    commands.append(list(command))
                    state["active"] += 1
                    state["peak"] = max(state["peak"], state["active"])
                try:
                    prefix = Path(command[-1])
                    if "-singlefile" in command:
                        Path(str(prefix) + ".png").write_bytes({PNG_BYTES!r})
                    else:
                        render_started.set()
                        if not release_render.wait(timeout=5):
                            raise RuntimeError("shared compact render release timed out")
                        for page in range(1, 4):
                            Path(f"{{prefix}}-{{page}}.png").write_bytes({PNG_BYTES!r})
                    return object()
                finally:
                    with state_guard:
                        state["active"] -= 1

            with (
                patch.object(portal_app, "_packaging_approval_version_path", return_value=source_path),
                patch.object(portal_app, "_packaging_approval_can_preview_version", return_value=True),
                patch.object(portal_app.shutil, "which", return_value="/usr/bin/tool"),
                patch.object(
                    portal_app,
                    "_packaging_approval_pdf_metadata",
                    return_value=SimpleNamespace(page_count=3, page_number=1, page_size_points=(612.0, 792.0)),
                ),
                patch.object(
                    portal_app,
                    "_packaging_approval_compact_thumbnail_batch_lock_target",
                    side_effect=observe_lock_target,
                ),
                patch.object(portal_app.subprocess, "run", side_effect=render_png),
            ):
                with ThreadPoolExecutor(max_workers=2) as executor:
                    batch_request = executor.submit(
                        portal_app._packaging_approval_thumbnail_image_path,
                        version,
                        page_number=1,
                        variant="compact",
                        batch_pages=True,
                    )
                    if not render_started.wait(timeout=5):
                        raise RuntimeError("batch compact render did not start")
                    single_request = executor.submit(
                        portal_app._packaging_approval_thumbnail_image_path,
                        version,
                        page_number=1,
                        variant="compact",
                        batch_pages=False,
                    )
                    if not second_reached_lock.wait(timeout=5):
                        raise RuntimeError("single compact request did not reach generation lock")
                    single_finished_while_batch_active = single_request.done()
                    commands_while_batch_active = len(commands)
                    release_render.set()
                    batch_path = batch_request.result(timeout=5)
                    single_path = single_request.result(timeout=5)

            print(json.dumps({{
                "command_count": len(commands),
                "commands_while_batch_active": commands_while_batch_active,
                "peak_processes": state["peak"],
                "single_finished_while_batch_active": single_finished_while_batch_active,
                "same_path": str(batch_path) == str(single_path),
                "batch_safe": portal_app._packaging_approval_cached_png_is_safe(batch_path),
                "single_safe": portal_app._packaging_approval_cached_png_is_safe(single_path),
            }}))
            """
        )

        self.assertEqual(result["command_count"], 1)
        self.assertEqual(result["commands_while_batch_active"], 1)
        self.assertEqual(result["peak_processes"], 1)
        self.assertFalse(result["single_finished_while_batch_active"])
        self.assertTrue(result["same_path"])
        self.assertTrue(result["batch_safe"])
        self.assertTrue(result["single_safe"])

    def test_source_replacement_during_batch_never_returns_or_deletes_the_wrong_generation(self) -> None:
        result = _run_preview_probe(
            f"""
            import json
            import os
            from pathlib import Path
            from types import SimpleNamespace
            from unittest.mock import patch
            import app as portal_app

            source_path = portal_app.PACKAGING_APPROVAL_FILE_DIR / "17" / "design.pdf"
            source_path.parent.mkdir(parents=True, exist_ok=True)
            source_path.write_bytes(b"%PDF-1.4\\nsource-old")
            replacement_path = source_path.with_suffix(".replacement")
            replacement_path.write_bytes(b"%PDF-1.4\\nsource-new")
            old_stat = source_path.stat()
            os.utime(replacement_path, ns=(old_stat.st_atime_ns, old_stat.st_mtime_ns))
            version = {{"id": 17, "original_name": "design.pdf", "stored_relpath": "17/design.pdf"}}
            commands = []
            swapped = [False]
            real_replace = portal_app.os.replace

            def render_png(command, **_kwargs):
                commands.append(list(command))
                prefix = Path(command[-1])
                for page in range(1, 4):
                    Path(f"{{prefix}}-{{page}}.png").write_bytes({PNG_BYTES!r})
                return object()

            def replace_and_swap_source(source, destination):
                result = real_replace(source, destination)
                destination_path = Path(destination)
                if not swapped[0] and destination_path.name.startswith("17-p1-thumb-360-"):
                    swapped[0] = True
                    real_replace(replacement_path, source_path)
                return result

            with (
                patch.object(portal_app, "_packaging_approval_version_path", return_value=source_path),
                patch.object(portal_app, "_packaging_approval_can_preview_version", return_value=True),
                patch.object(portal_app.shutil, "which", return_value="/usr/bin/tool"),
                patch.object(
                    portal_app,
                    "_packaging_approval_pdf_metadata",
                    return_value=SimpleNamespace(page_count=3, page_number=1, page_size_points=(612.0, 792.0)),
                ),
                patch.object(portal_app.subprocess, "run", side_effect=render_png),
                patch.object(portal_app.os, "replace", side_effect=replace_and_swap_source),
            ):
                old_fingerprint = portal_app._packaging_approval_preview_source_fingerprint(source_path)
                first_path = portal_app._packaging_approval_thumbnail_image_path(
                    version, page_number=1, variant="compact", batch_pages=True
                )
                new_fingerprint = portal_app._packaging_approval_preview_source_fingerprint(source_path)
                second_path = portal_app._packaging_approval_thumbnail_image_path(
                    version, page_number=1, variant="compact", batch_pages=True
                )

            old_paths = [
                portal_app._packaging_approval_preview_cache_path(
                    version,
                    source_path,
                    page_number=page,
                    cache_kind="thumbnail",
                    cache_setting=360,
                    source_fingerprint=old_fingerprint,
                )
                for page in range(1, 4)
            ]
            new_paths = [
                portal_app._packaging_approval_preview_cache_path(
                    version,
                    source_path,
                    page_number=page,
                    cache_kind="thumbnail",
                    cache_setting=360,
                    source_fingerprint=new_fingerprint,
                )
                for page in range(1, 4)
            ]
            print(json.dumps({{
                "source_swapped": swapped[0],
                "fingerprints_differ": old_fingerprint != new_fingerprint,
                "first_rejected": first_path is None,
                "second_is_new_generation": str(second_path) == str(new_paths[0]),
                "generations_have_distinct_paths": str(old_paths[0]) != str(new_paths[0]),
                "old_generation_safe": all(portal_app._packaging_approval_cached_png_is_safe(path) for path in old_paths),
                "new_generation_safe": all(portal_app._packaging_approval_cached_png_is_safe(path) for path in new_paths),
                "batch_commands": len(commands),
            }}))
            """
        )

        self.assertTrue(result["source_swapped"])
        self.assertTrue(result["fingerprints_differ"])
        self.assertTrue(result["first_rejected"])
        self.assertTrue(result["second_is_new_generation"])
        self.assertTrue(result["generations_have_distinct_paths"])
        self.assertTrue(result["old_generation_safe"])
        self.assertTrue(result["new_generation_safe"])
        self.assertEqual(result["batch_commands"], 2)

    def test_compact_batch_flock_coalesces_separate_worker_processes(self) -> None:
        result = _run_preview_probe(
            f"""
            import json
            import os
            import subprocess
            import sys
            import textwrap
            from pathlib import Path

            import app as portal_app

            source_path = portal_app.PACKAGING_APPROVAL_FILE_DIR / "18" / "design.pdf"
            source_path.parent.mkdir(parents=True, exist_ok=True)
            source_path.write_bytes(b"%PDF-1.4\\ncross-worker-batch")
            wrapper_dir = Path(os.environ["PORTAL_RUNTIME_DIR"]) / "benchmark-bin"
            wrapper_dir.mkdir(parents=True, exist_ok=True)
            count_file = wrapper_dir / "pdftoppm-count.txt"
            count_file.write_text("0", encoding="utf-8")
            wrapper = wrapper_dir / "pdftoppm"
            png_hex = "{PNG_BYTES.hex()}"
            wrapper.write_text(
                "#!" + sys.executable + "\\n"
                "import fcntl, os, sys, time\\n"
                "from pathlib import Path\\n"
                "PNG_BYTES = bytes.fromhex('" + png_hex + "')\\n"
                "count_path = Path(os.environ['COUNT_FILE'])\\n"
                "with count_path.open('r+', encoding='utf-8') as handle:\\n"
                "    fcntl.flock(handle.fileno(), fcntl.LOCK_EX)\\n"
                "    value = int(handle.read().strip() or '0') + 1\\n"
                "    handle.seek(0); handle.truncate(); handle.write(str(value)); handle.flush()\\n"
                "    fcntl.flock(handle.fileno(), fcntl.LOCK_UN)\\n"
                "time.sleep(0.35)\\n"
                "args = sys.argv[1:]\\n"
                "first = int(args[args.index('-f') + 1])\\n"
                "last = int(args[args.index('-l') + 1])\\n"
                "prefix = Path(args[-1])\\n"
                "if '-singlefile' in args:\\n"
                "    Path(str(prefix) + '.png').write_bytes(PNG_BYTES)\\n"
                "else:\\n"
                "    for page in range(first, last + 1):\\n"
                "        Path(str(prefix) + '-' + str(page) + '.png').write_bytes(PNG_BYTES)\\n",
                encoding="utf-8",
            )
            wrapper.chmod(0o755)
            child_environment = os.environ.copy()
            child_environment["PATH"] = str(wrapper_dir) + os.pathsep + child_environment.get("PATH", "")
            child_environment["COUNT_FILE"] = str(count_file)
            child_code = textwrap.dedent(
                '''
                import sys
                from pathlib import Path
                from types import SimpleNamespace
                from unittest.mock import patch
                import app as portal_app

                source_path = Path(sys.argv[2])
                page_number = int(sys.argv[1])
                version = dict(id=18, original_name="design.pdf", stored_relpath="18/design.pdf")
                with (
                    patch.object(portal_app, "_packaging_approval_version_path", return_value=source_path),
                    patch.object(portal_app, "_packaging_approval_can_preview_version", return_value=True),
                    patch.object(
                        portal_app,
                        "_packaging_approval_pdf_metadata",
                        return_value=SimpleNamespace(
                            page_count=3,
                            page_number=1,
                            page_size_points=(612.0, 792.0),
                        ),
                    ),
                ):
                    result = portal_app._packaging_approval_thumbnail_image_path(
                        version,
                        page_number=page_number,
                        variant="compact",
                        batch_pages=True,
                    )
                raise SystemExit(0 if result is not None else 3)
                '''
            )
            workers = [
                subprocess.Popen(
                    [sys.executable, "-c", child_code, str(page), str(source_path)],
                    env=child_environment,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                    text=True,
                )
                for page in (1, 2)
            ]
            worker_results = [worker.communicate(timeout=20) for worker in workers]
            canonical = sorted(portal_app.PACKAGING_APPROVAL_PREVIEW_DIR.glob("18-p*-thumb-360-*.png"))
            print(json.dumps({{
                "return_codes": [worker.returncode for worker in workers],
                "pdftoppm_processes": int(count_file.read_text(encoding="utf-8")),
                "canonical_count": len(canonical),
                "all_complete": all(
                    path.read_bytes().startswith({PNG_BYTES[:8]!r})
                    and path.read_bytes().endswith({PNG_BYTES[-12:]!r})
                    for path in canonical
                ),
                "stderr": [stderr for _stdout, stderr in worker_results],
            }}))
            """
        )

        self.assertEqual(result["return_codes"], [0, 0], result["stderr"])
        self.assertEqual(result["pdftoppm_processes"], 1)
        self.assertEqual(result["canonical_count"], 3)
        self.assertTrue(result["all_complete"])

    def test_compact_batch_cap_and_noncompact_routes_keep_single_page_contracts(self) -> None:
        result = _run_preview_probe(
            f"""
            import json
            from pathlib import Path
            from types import SimpleNamespace
            from unittest.mock import patch
            import app as portal_app

            source_path = portal_app.PACKAGING_APPROVAL_FILE_DIR / "15" / "design.pdf"
            source_path.parent.mkdir(parents=True, exist_ok=True)
            source_path.write_bytes(b"%PDF-1.4\\nbatch-boundary")
            version = {{"id": 15, "original_name": "design.pdf", "stored_relpath": "15/design.pdf"}}
            commands = []

            def metadata(_version, *, page_number=1, **_kwargs):
                return SimpleNamespace(page_count=4, page_number=min(page_number, 4), page_size_points=(612.0, 792.0))

            def render_png(command, **_kwargs):
                commands.append(list(command))
                prefix = Path(command[-1])
                if "-singlefile" in command:
                    Path(str(prefix) + ".png").write_bytes({PNG_BYTES!r})
                else:
                    for page in range(int(command[command.index("-f") + 1]), int(command[command.index("-l") + 1]) + 1):
                        Path(f"{{prefix}}-{{page}}.png").write_bytes({PNG_BYTES!r})
                return object()

            with (
                patch.object(portal_app, "PACKAGING_APPROVAL_COMPACT_THUMBNAIL_BATCH_MAX_PAGES", 3),
                patch.object(portal_app, "_packaging_approval_version_path", return_value=source_path),
                patch.object(portal_app, "_packaging_approval_can_preview_version", return_value=True),
                patch.object(portal_app.shutil, "which", return_value="/usr/bin/tool"),
                patch.object(portal_app, "_packaging_approval_pdf_metadata", side_effect=metadata),
                patch.object(portal_app, "_packaging_approval_effective_preview_dpi", return_value=220),
                patch.object(portal_app.subprocess, "run", side_effect=render_png),
            ):
                source_fingerprint = portal_app._packaging_approval_preview_source_fingerprint(source_path)
                over_cap_rejected = not portal_app._packaging_approval_render_compact_thumbnail_batch_atomic(
                    version=version,
                    file_path=source_path,
                    last_page=4,
                    max_axis=360,
                    source_fingerprint=source_fingerprint,
                )
                wrong_axis_rejected = not portal_app._packaging_approval_render_compact_thumbnail_batch_atomic(
                    version=version,
                    file_path=source_path,
                    last_page=2,
                    max_axis=1100,
                    source_fingerprint=source_fingerprint,
                )
                compact_inside = portal_app._packaging_approval_thumbnail_image_path(
                    version, page_number=2, variant="compact", batch_pages=True
                )
                compact_outside = portal_app._packaging_approval_thumbnail_image_path(
                    version, page_number=4, variant="compact", batch_pages=True
                )
                card = portal_app._packaging_approval_thumbnail_image_path(
                    version, page_number=1, variant="card", batch_pages=False
                )
                main = portal_app._packaging_approval_preview_image_path(version, page_number=2, dpi=220)

            print(json.dumps({{
                "command_count": len(commands),
                "batch_range": [commands[0][commands[0].index("-f") + 1], commands[0][commands[0].index("-l") + 1]],
                "remaining_are_single": all("-singlefile" in command for command in commands[1:]),
                "single_pages": [command[command.index("-f") + 1] for command in commands[1:]],
                "compact_inside_safe": portal_app._packaging_approval_cached_png_is_safe(compact_inside),
                "compact_outside_safe": portal_app._packaging_approval_cached_png_is_safe(compact_outside),
                "card_uses_1100": "thumb-1100" in str(card),
                "main_uses_220": "req220dpi" in str(main),
                "over_cap_rejected": over_cap_rejected,
                "wrong_axis_rejected": wrong_axis_rejected,
                "card_dpi": commands[2][commands[2].index("-r") + 1],
                "card_has_scale_to": "-scale-to" in commands[2],
                "main_dpi": commands[3][commands[3].index("-r") + 1],
                "main_has_scale_to": "-scale-to" in commands[3],
            }}))
            """
        )

        self.assertEqual(result["command_count"], 4)
        self.assertEqual(result["batch_range"], ["1", "3"])
        self.assertTrue(result["remaining_are_single"])
        self.assertEqual(result["single_pages"], ["4", "1", "2"])
        self.assertTrue(result["compact_inside_safe"])
        self.assertTrue(result["compact_outside_safe"])
        self.assertTrue(result["card_uses_1100"])
        self.assertTrue(result["main_uses_220"])
        self.assertTrue(result["over_cap_rejected"])
        self.assertTrue(result["wrong_axis_rejected"])
        self.assertEqual(result["card_dpi"], "96")
        self.assertFalse(result["card_has_scale_to"])
        self.assertEqual(result["main_dpi"], "220")
        self.assertFalse(result["main_has_scale_to"])


if __name__ == "__main__":
    unittest.main()
