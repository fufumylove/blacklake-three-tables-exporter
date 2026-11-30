from __future__ import annotations

import hashlib
import io
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import threading
import time
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from flask import Flask
from werkzeug.datastructures import FileStorage

from portal_tools.quality import routes, service


class QualityDurableQueueTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp_dir = tempfile.TemporaryDirectory(prefix="quality-durable-queue-")
        self.root = Path(self.temp_dir.name)
        self.translation_deps = service.QualityTranslationJobDeps(self.root / "translation")
        self.checklist_deps = service.QualityChecklistSpecJobDeps(
            state_dir=self.root / "checklist",
            learning_upload_dir=self.root / "learning",
            safe_upload_name=lambda value: value,
            log_saved_upload=lambda *_args, **_kwargs: None,
        )

    def tearDown(self) -> None:
        service.stop_quality_job_worker_for_tests()
        self.temp_dir.cleanup()

    def _translation_worker(self, builder) -> service.QualityTranslationWorkerDeps:
        return service.QualityTranslationWorkerDeps(
            job_deps=self.translation_deps,
            assistant_api_key=lambda: "test-key",
            assistant_base_url=lambda: "https://example.invalid",
            assistant_model=lambda: "test-model",
            build_translation_pdf_bytes=builder,
        )

    def _checklist_worker(self, builder) -> service.QualityChecklistSpecWorkerDeps:
        return service.QualityChecklistSpecWorkerDeps(
            job_deps=self.checklist_deps,
            tool_map={"quality_checklist_spec_agent": {"id": "quality", "name": "Quality"}},
            template_root=self.root / "templates",
            learning_upload_dir=self.root / "learning",
            assistant_api_key=lambda: "test-key",
            assistant_base_url=lambda: "https://example.invalid",
            assistant_model=lambda: "test-model",
            build_checklist_spec_package=builder,
            record_tool_run_event=lambda **_kwargs: None,
            ensure_analytics_db=lambda: object(),
            log_ai_event=lambda *_args, **_kwargs: None,
        )

    def _enqueue_translation(self, *, owner: int = 0, content: bytes = b"source") -> tuple[str, Path]:
        job_id, job_dir = service.create_quality_translation_job(self.translation_deps)
        source_path = job_dir / "source.pdf"
        source_path.write_bytes(content)
        service.enqueue_quality_translation_job(
            job_dir,
            job_id=job_id,
            source_path=source_path,
            target_language="中文（简体）",
            translation_purpose="采购审核",
            tone="正式",
            glossary_text="SKU=款号",
            extra_requirements="保留表格",
            output_name="translated.pdf",
            created_by_user_id=owner,
        )
        return job_id, job_dir

    def _enqueue_checklist(self, *, owner: int = 0) -> tuple[str, Path]:
        job_id, job_dir = service.create_quality_checklist_spec_job(self.checklist_deps)
        source_path = job_dir / "uploads" / "source.xlsx"
        image_path = job_dir / "images" / "photo.png"
        source_path.parent.mkdir(parents=True, exist_ok=True)
        image_path.parent.mkdir(parents=True, exist_ok=True)
        source_path.write_bytes(b"workbook")
        image_path.write_bytes(b"image")
        service.enqueue_quality_checklist_spec_job(
            job_dir,
            job_id=job_id,
            source_paths=[source_path],
            image_paths=[image_path],
            product_info="keycode 123",
            output_mode="both",
            product_category="bottle",
            extra_requirements="保留旧格式",
            created_by_user_id=owner,
        )
        return job_id, job_dir

    @staticmethod
    def _status(job_dir: Path) -> dict[str, object]:
        return json.loads((job_dir / "status.json").read_text(encoding="utf-8"))

    def test_enqueue_persists_complete_relative_translation_request(self) -> None:
        _job_id, job_dir = self._enqueue_translation()

        payload = self._status(job_dir)

        self.assertEqual(payload["job_type"], "translation")
        self.assertEqual(payload["request_schema_version"], 3)
        identity = payload["request"]["source_identity"]
        self.assertEqual(
            set(identity),
            {"device", "inode", "size", "mtime_ns", "ctime_ns", "sha256"},
        )
        self.assertEqual(identity["size"], len(b"source"))
        self.assertEqual(identity["sha256"], hashlib.sha256(b"source").hexdigest())
        self.assertEqual(
            {key: value for key, value in payload["request"].items() if key != "source_identity"},
            {
                "source_relpath": "source.pdf",
                "target_language": "中文（简体）",
                "translation_purpose": "采购审核",
                "tone": "正式",
                "glossary_text": "SKU=款号",
                "extra_requirements": "保留表格",
                "output_name": "translated.pdf",
            },
        )
        self.assertNotIn(str(job_dir), json.dumps(payload, ensure_ascii=False))

    def test_legacy_v2_identity_without_hash_fails_closed_before_builder(self) -> None:
        job_id, job_dir = self._enqueue_translation()
        payload = self._status(job_dir)
        payload["request_schema_version"] = 2
        identity = payload["request"]["source_identity"]
        identity.pop("sha256")
        identity.pop("ctime_ns")
        (job_dir / "status.json").write_text(json.dumps(payload), encoding="utf-8")
        builder = Mock(return_value=b"pdf")

        claimed = service.execute_quality_translation_queued_job(
            self._translation_worker(builder),
            job_id,
            job_dir,
            worker_id="legacy-v2",
        )

        self.assertFalse(claimed)
        builder.assert_not_called()
        final = self._status(job_dir)
        self.assertEqual(final["status"], "failed")
        self.assertEqual(final["error_code"], "job_payload_invalid")

    def test_same_inode_same_size_restored_mtime_still_fails_hash_identity(self) -> None:
        job_id, job_dir = self._enqueue_translation(content=b"original-content")
        source_path = job_dir / "source.pdf"
        before = source_path.stat()
        source_path.write_bytes(b"modified-content")
        os.utime(source_path, ns=(before.st_atime_ns, before.st_mtime_ns))
        after = source_path.stat()
        self.assertEqual(after.st_ino, before.st_ino)
        self.assertEqual(after.st_size, before.st_size)
        self.assertEqual(after.st_mtime_ns, before.st_mtime_ns)
        builder = Mock(return_value=b"pdf")

        claimed = service.execute_quality_translation_queued_job(
            self._translation_worker(builder),
            job_id,
            job_dir,
            worker_id="same-inode-content-change",
        )

        self.assertFalse(claimed)
        builder.assert_not_called()
        final = self._status(job_dir)
        self.assertEqual(final["status"], "failed")
        self.assertEqual(final["error_code"], "job_payload_invalid")

    def test_status_symlink_and_hardlink_are_rejected_for_reads_and_writes(self) -> None:
        for link_kind in ("symlink", "hardlink"):
            with self.subTest(link_kind=link_kind):
                _job_id, job_dir = self._enqueue_translation()
                status_path = job_dir / "status.json"
                outside = self.root / f"outside-status-{link_kind}.json"
                outside.write_bytes(status_path.read_bytes())
                status_path.unlink()
                if link_kind == "symlink":
                    status_path.symlink_to(outside)
                else:
                    status_path.hardlink_to(outside)
                before = outside.read_bytes()

                with self.assertRaises(ValueError):
                    service.load_quality_translation_job_status(job_dir)
                with self.assertRaises(ValueError):
                    service.save_quality_translation_job_status(job_dir, {"status": "failed"})

                self.assertEqual(outside.read_bytes(), before)

    def test_status_replacement_between_read_and_commit_fails_closed(self) -> None:
        _job_id, job_dir = self._enqueue_translation()
        status_path = job_dir / "status.json"
        _content, expected_identity = service._quality_job_read_status_bytes(status_path)
        replacement = self.root / "replacement-status.json"
        replacement.write_text('{"status":"attacker"}', encoding="utf-8")
        replacement.replace(status_path)
        before = status_path.read_bytes()

        with self.assertRaisesRegex(ValueError, "发生变化"):
            service._quality_job_atomic_write_status(
                status_path,
                b'{"status":"completed"}',
                expected_identity=expected_identity,
            )

        self.assertEqual(status_path.read_bytes(), before)

    def test_enqueue_rejects_input_outside_job_directory(self) -> None:
        job_id, job_dir = service.create_quality_translation_job(self.translation_deps)
        outside = self.root / "outside.pdf"
        outside.write_bytes(b"outside")

        with self.assertRaisesRegex(ValueError, "不在任务目录"):
            service.enqueue_quality_translation_job(
                job_dir,
                job_id=job_id,
                source_path=outside,
                target_language="zh-CN",
                translation_purpose="",
                tone="",
                glossary_text="",
                extra_requirements="",
                output_name="translated.pdf",
            )

    def test_enqueue_rejects_parent_directory_swap_after_path_validation(self) -> None:
        job_id, job_dir = service.create_quality_checklist_spec_job(self.checklist_deps)
        source_path = job_dir / "uploads" / "source.xlsx"
        source_path.write_bytes(b"trusted-workbook")
        outside = self.root / "outside-uploads"
        outside.mkdir()
        (outside / "source.xlsx").write_bytes(b"attacker-workbook")
        displaced = job_dir / "uploads.displaced"
        original_validate = service._quality_job_validate_input_reference
        swapped = False

        def validate_then_swap(*args, **kwargs):
            nonlocal swapped
            result = original_validate(*args, **kwargs)
            if not swapped:
                swapped = True
                (job_dir / "uploads").rename(displaced)
                (job_dir / "uploads").symlink_to(outside, target_is_directory=True)
            return result

        with patch.object(
            service,
            "_quality_job_validate_input_reference",
            side_effect=validate_then_swap,
        ):
            with self.assertRaises(ValueError):
                service.enqueue_quality_checklist_spec_job(
                    job_dir,
                    job_id=job_id,
                    source_paths=[source_path],
                    image_paths=[],
                    product_info="product",
                    output_mode="both",
                    product_category="bottle",
                    extra_requirements="",
                )

        self.assertTrue(swapped)
        self.assertFalse((job_dir / "status.json").exists())
        self.assertEqual((outside / "source.xlsx").read_bytes(), b"attacker-workbook")

    def test_enqueue_and_download_reject_hardlinked_regular_files(self) -> None:
        outside = self.root / "outside.pdf"
        outside.write_bytes(b"outside")
        job_id, job_dir = service.create_quality_translation_job(self.translation_deps)
        source_path = job_dir / "source.pdf"
        source_path.hardlink_to(outside)

        with self.assertRaisesRegex(ValueError, "硬链接|唯一链接"):
            service.enqueue_quality_translation_job(
                job_dir,
                job_id=job_id,
                source_path=source_path,
                target_language="zh-CN",
                translation_purpose="",
                tone="",
                glossary_text="",
                extra_requirements="",
                output_name="translated.pdf",
                created_by_user_id=101,
            )

        outputs = job_dir / "outputs"
        outputs.mkdir(exist_ok=True)
        result_path = outputs / ("translation-a1-" + "a" * 24 + ".pdf")
        result_path.hardlink_to(outside)
        self.assertIsNone(
            routes._completed_quality_job_result(
                job_dir,
                {
                    "status": "completed",
                    "job_type": "translation",
                    "created_by_user_id": 101,
                    "attempt": 1,
                    "result_attempt": 1,
                    "result_relpath": result_path.relative_to(job_dir).as_posix(),
                },
                created_by_user_id=101,
            )
        )

    def test_source_inode_replacement_after_claim_fails_without_reading_replacement(self) -> None:
        job_id, job_dir = self._enqueue_translation(owner=101, content=b"original-inode")
        replacement = self.root / "replacement.pdf"
        replacement.write_bytes(b"replacement-inode")
        builder = Mock(return_value=b"pdf")
        original_update = service._quality_job_update_claimed
        swapped = False

        def update_then_swap(*args, **kwargs):
            nonlocal swapped
            result = original_update(*args, **kwargs)
            if not swapped:
                swapped = True
                replacement.replace(job_dir / "source.pdf")
            return result

        with patch.object(service, "_quality_job_update_claimed", side_effect=update_then_swap):
            claimed = service.execute_quality_translation_queued_job(
                self._translation_worker(builder),
                job_id,
                job_dir,
                worker_id="inode-test",
            )

        self.assertTrue(claimed)
        builder.assert_not_called()
        payload = self._status(job_dir)
        self.assertEqual(payload["status"], "failed")
        self.assertEqual(payload["error_code"], "worker_failed")

    def test_processor_reads_private_snapshot_if_source_changes_after_snapshot(self) -> None:
        job_id, job_dir = self._enqueue_translation(owner=101, content=b"original-inode")
        replacement = self.root / "replacement-after-snapshot.pdf"
        replacement.write_bytes(b"replacement-inode")
        observed: list[bytes] = []
        original_snapshot = service._quality_job_snapshot_input

        def snapshot_then_swap(*args, **kwargs):
            snapshot = original_snapshot(*args, **kwargs)
            replacement.replace(job_dir / "source.pdf")
            return snapshot

        def builder(source_path: Path, **_kwargs) -> bytes:
            observed.append(Path(source_path).read_bytes())
            return b"pdf"

        with patch.object(service, "_quality_job_snapshot_input", side_effect=snapshot_then_swap):
            service.execute_quality_translation_queued_job(
                self._translation_worker(builder),
                job_id,
                job_dir,
                worker_id="snapshot-test",
            )

        self.assertEqual(observed, [b"original-inode"])
        self.assertEqual(self._status(job_dir)["status"], "completed")

    def test_unexpired_lease_is_not_reclaimed(self) -> None:
        job_id, job_dir = self._enqueue_translation()
        service.save_quality_translation_job_status(
            job_dir,
            {"status": "running", "lease_token": "active", "lease_expires_at": 500.0},
        )
        builder = Mock(return_value=b"pdf")

        claimed = service.execute_quality_translation_queued_job(
            self._translation_worker(builder),
            job_id,
            job_dir,
            worker_id="worker-b",
            now=100.0,
        )

        self.assertFalse(claimed)
        builder.assert_not_called()
        self.assertEqual(self._status(job_dir)["lease_token"], "active")

    def test_expired_lease_is_recovered_and_partial_output_is_replaced(self) -> None:
        job_id, job_dir = self._enqueue_translation()
        (job_dir / "translated.pdf").write_bytes(b"partial")
        service.save_quality_translation_job_status(
            job_dir,
            {"status": "running", "attempt": 1, "lease_token": "dead", "lease_expires_at": 10.0},
        )

        claimed = service.execute_quality_translation_queued_job(
            self._translation_worker(lambda *_args, **_kwargs: b"%PDF-recovered"),
            job_id,
            job_dir,
            worker_id="worker-restart",
            now=11.0,
        )

        payload = self._status(job_dir)
        self.assertTrue(claimed)
        self.assertEqual(payload["status"], "completed")
        self.assertTrue(payload["recovered"])
        self.assertEqual(payload["attempt"], 2)
        self.assertEqual(payload["lease_token"], "")
        self.assertFalse((job_dir / "translated.pdf").exists())
        result_path = job_dir / str(payload["result_relpath"])
        self.assertEqual(payload["result_attempt"], 2)
        self.assertEqual(result_path.read_bytes(), b"%PDF-recovered")

    def test_checklist_result_is_promoted_from_attempt_directory(self) -> None:
        job_id, job_dir = self._enqueue_checklist()

        def builder(**kwargs):
            output_path = Path(kwargs["output_dir"]) / "generated.zip"
            output_path.write_bytes(b"zip-result")
            return SimpleNamespace(
                output_path=output_path,
                download_name="result.zip",
                mimetype="application/zip",
                metadata={"uncertain_fields": []},
            )

        claimed = service.execute_quality_checklist_spec_queued_job(
            self._checklist_worker(builder),
            job_id,
            job_dir,
            worker_id="worker-a",
        )

        payload = self._status(job_dir)
        self.assertTrue(claimed)
        self.assertEqual(payload["status"], "completed")
        self.assertEqual(payload["result_attempt"], 1)
        self.assertEqual((job_dir / str(payload["result_relpath"])).read_bytes(), b"zip-result")
        self.assertEqual(list((job_dir / "work").glob("*")), [])

    def test_queued_cancellation_is_terminal_and_never_executes(self) -> None:
        job_id, job_dir = self._enqueue_translation()
        payload = service.request_quality_job_cancellation(
            job_dir,
            service.quality_translation_job_status_path(job_dir),
        )
        builder = Mock(return_value=b"pdf")

        service.execute_quality_translation_queued_job(
            self._translation_worker(builder),
            job_id,
            job_dir,
            worker_id="worker-a",
        )

        self.assertEqual(payload["status"], "cancelled")
        self.assertEqual(self._status(job_dir)["status"], "cancelled")
        builder.assert_not_called()

    def test_cancellation_during_progress_stops_before_result_publish(self) -> None:
        job_id, job_dir = self._enqueue_translation()

        def builder(*_args, **kwargs):
            (job_dir / "cancel.requested").write_text("cancel\n", encoding="utf-8")
            kwargs["progress_callback"](50, "half")
            return b"should-not-publish"

        service.execute_quality_translation_queued_job(
            self._translation_worker(builder),
            job_id,
            job_dir,
            worker_id="worker-a",
        )

        self.assertEqual(self._status(job_dir)["status"], "cancelled")
        self.assertFalse((job_dir / "translated.pdf").exists())

    def test_cancel_request_wins_claimed_worker_failure_cas(self) -> None:
        job_id, job_dir = self._enqueue_translation()

        def builder(*_args, **_kwargs):
            payload = service.request_quality_job_cancellation(
                job_dir,
                service.quality_translation_job_status_path(job_dir),
            )
            self.assertEqual(payload["status"], "cancellation_requested")
            raise RuntimeError("builder failed after cancellation")

        service.execute_quality_translation_queued_job(
            self._translation_worker(builder),
            job_id,
            job_dir,
            worker_id="worker-cancel-race",
        )

        final = self._status(job_dir)
        self.assertEqual(final["status"], "cancelled")
        self.assertEqual(final["error_code"], "cancelled")
        self.assertNotEqual(final.get("error"), "builder failed after cancellation")

    def test_cancel_marker_wins_invalid_payload_failure_cas(self) -> None:
        job_id, job_dir = self._enqueue_translation()
        payload = self._status(job_dir)
        payload["request"]["source_relpath"] = ["invalid"]
        (job_dir / "status.json").write_text(json.dumps(payload), encoding="utf-8")
        (job_dir / "cancel.requested").write_text("cancel\n", encoding="utf-8")
        builder = Mock(return_value=b"pdf")

        service.execute_quality_translation_queued_job(
            self._translation_worker(builder),
            job_id,
            job_dir,
            worker_id="worker-invalid-race",
        )

        final = self._status(job_dir)
        self.assertEqual(final["status"], "cancelled")
        self.assertEqual(final["error_code"], "cancelled")
        builder.assert_not_called()

    def test_corrupt_active_status_is_preserved_by_worker_scan(self) -> None:
        _job_id, job_dir = self._enqueue_translation()
        corrupt = b'{"status":"queued"'
        (job_dir / "status.json").write_bytes(corrupt)
        runtime = service.QualityJobWorkerRuntime(
            translation=self._translation_worker(Mock(return_value=b"pdf")),
            checklist=self._checklist_worker(Mock()),
        )

        claimed = service.run_quality_job_worker_once(runtime, worker_id="worker-a")

        self.assertEqual(claimed, 0)
        self.assertEqual((job_dir / "status.json").read_bytes(), corrupt)

    def test_two_processes_claim_same_job_only_once(self) -> None:
        job_id, job_dir = self._enqueue_translation()
        claim_log = self.root / "claims.log"
        code = r'''
import sys, time
from pathlib import Path
from portal_tools.quality import service
job_dir = Path(sys.argv[1])
claim_log = Path(sys.argv[2])
deps = service.QualityTranslationWorkerDeps(
    job_deps=service.QualityTranslationJobDeps(job_dir.parent),
    assistant_api_key=lambda: "key",
    assistant_base_url=lambda: "https://example.invalid",
    assistant_model=lambda: "model",
    build_translation_pdf_bytes=lambda *_args, **_kwargs: (claim_log.open("a", encoding="utf-8").write("claim\n"), time.sleep(0.25), b"pdf")[2],
)
service.execute_quality_translation_queued_job(deps, job_dir.name, job_dir, worker_id=sys.argv[3])
'''
        processes = [
            subprocess.Popen([sys.executable, "-c", code, str(job_dir), str(claim_log), f"worker-{index}"])
            for index in range(2)
        ]
        return_codes = [process.wait(timeout=10) for process in processes]

        self.assertEqual(return_codes, [0, 0])
        self.assertEqual(claim_log.read_text(encoding="utf-8").splitlines(), ["claim"])
        self.assertEqual(self._status(job_dir)["status"], "completed")

    def test_route_only_enqueues_and_wakes_worker(self) -> None:
        job_id, job_dir = service.create_quality_translation_job(self.translation_deps)
        enqueue = Mock()
        wake = Mock()

        def save_pdf(upload, target_dir, _label):
            path = target_dir / "source.pdf"
            upload.save(path)
            return path

        deps = SimpleNamespace(
            set_audit_context=lambda **_kwargs: None,
            record_tool_run_event=lambda **_kwargs: None,
            current_user_id=lambda: 17,
            assistant_ready_status=lambda: (True, ""),
            create_translation_job=lambda: (job_id, job_dir),
            save_uploaded_pdf=save_pdf,
            translation_output_name=lambda _name: "translated.pdf",
            sanitize_folder_name=lambda value: value,
            enqueue_translation_job=enqueue,
            wake_quality_job_worker=wake,
        )
        app = Flask(__name__)
        app.add_url_rule(
            "/api/quality-translation/jobs/<job_id>",
            endpoint="quality_translation_job_status",
            view_func=lambda job_id: job_id,
        )
        app.add_url_rule(
            "/api/quality-translation/jobs/<job_id>/download",
            endpoint="download_quality_translation_job",
            view_func=lambda job_id: job_id,
        )
        app.add_url_rule(
            "/api/quality-translation/jobs/<job_id>/cancel",
            endpoint="cancel_quality_translation_job",
            view_func=lambda job_id: job_id,
            methods=["POST"],
        )
        upload = FileStorage(stream=io.BytesIO(b"pdf"), filename="source.pdf")

        with app.test_request_context(
            "/api/quality-translation/jobs",
            method="POST",
            data={"source_file": upload, "translation_purpose": "review"},
        ):
            response = routes.start_quality_translation_job(deps)

        self.assertTrue(response.get_json()["ok"])
        self.assertIn("/cancel", response.get_json()["cancel_url"])
        enqueue.assert_called_once()
        self.assertEqual(enqueue.call_args.kwargs["created_by_user_id"], 17)
        wake.assert_called_once_with()

    def test_translation_status_and_cancel_require_matching_owner(self) -> None:
        job_id, job_dir = self._enqueue_translation(owner=101)
        cancel = Mock()
        wake = Mock()
        deps = SimpleNamespace(
            translation_job_path=lambda _job_id: job_dir,
            load_translation_job_status=service.load_quality_translation_job_status,
            cancel_translation_job=cancel,
            wake_quality_job_worker=wake,
            current_user_id=lambda: 202,
        )
        app = Flask(__name__)

        with app.test_request_context(f"/api/quality-translation/jobs/{job_id}"):
            _response, status = routes.quality_translation_job_status(deps, job_id)
        with app.test_request_context(
            f"/api/quality-translation/jobs/{job_id}/cancel",
            method="POST",
        ):
            _response, cancel_status = routes.cancel_quality_translation_job(deps, job_id)

        self.assertEqual(status, 404)
        self.assertEqual(cancel_status, 404)
        cancel.assert_not_called()
        wake.assert_not_called()
        self.assertEqual(self._status(job_dir)["status"], "queued")

    def test_checklist_status_and_cancel_require_matching_owner(self) -> None:
        job_id, job_dir = self._enqueue_checklist(owner=101)
        cancel = Mock()
        wake = Mock()
        deps = SimpleNamespace(
            checklist_spec_job_path=lambda _job_id: job_dir,
            load_checklist_spec_job_status=service.load_quality_checklist_spec_job_status,
            cancel_checklist_spec_job=cancel,
            wake_quality_job_worker=wake,
            current_user_id=lambda: 202,
        )
        app = Flask(__name__)

        with app.test_request_context(f"/api/quality-checklist-spec/jobs/{job_id}"):
            _response, status = routes.quality_checklist_spec_job_status(deps, job_id)
        with app.test_request_context(
            f"/api/quality-checklist-spec/jobs/{job_id}/cancel",
            method="POST",
        ):
            _response, cancel_status = routes.cancel_quality_checklist_spec_job(deps, job_id)

        self.assertEqual(status, 404)
        self.assertEqual(cancel_status, 404)
        cancel.assert_not_called()
        wake.assert_not_called()
        self.assertEqual(self._status(job_dir)["status"], "queued")

    def test_worker_health_treats_lock_contention_as_normal(self) -> None:
        _job_id, job_dir = self._enqueue_translation()
        lock_file = (job_dir / "worker.lock").open("a+b")
        service.fcntl.flock(lock_file.fileno(), service.fcntl.LOCK_EX | service.fcntl.LOCK_NB)
        runtime = service.QualityJobWorkerRuntime(
            translation=self._translation_worker(Mock(return_value=b"pdf")),
            checklist=self._checklist_worker(Mock()),
            poll_seconds=0.05,
        )
        try:
            self.assertTrue(service.start_quality_job_worker_services(runtime))
            deadline = time.time() + 2
            while service.quality_job_worker_health()["last_poll_at"] == 0 and time.time() < deadline:
                time.sleep(0.01)
            health = service.quality_job_worker_health()
        finally:
            service.fcntl.flock(lock_file.fileno(), service.fcntl.LOCK_UN)
            lock_file.close()

        self.assertTrue(health["healthy"])
        self.assertTrue(health["alive"])
        self.assertEqual(health["last_error"], "")

    def test_short_stop_then_immediate_start_uses_fresh_worker_generation(self) -> None:
        runtime = service.QualityJobWorkerRuntime(
            translation=self._translation_worker(Mock(return_value=b"pdf")),
            checklist=self._checklist_worker(Mock()),
            poll_seconds=0.05,
        )
        first_entered = threading.Event()
        successor_entered = threading.Event()
        release_first = threading.Event()
        release_successor = threading.Event()
        call_lock = threading.Lock()
        call_count = 0

        def controlled_poll(*_args, **_kwargs) -> int:
            nonlocal call_count
            with call_lock:
                call_count += 1
                current_call = call_count
            if current_call == 1:
                first_entered.set()
                release_first.wait(timeout=2)
            elif current_call == 2:
                successor_entered.set()
                release_successor.wait(timeout=2)
            return 0

        old_thread = None
        try:
            with patch.object(service, "run_quality_job_worker_once", side_effect=controlled_poll):
                self.assertTrue(service.start_quality_job_worker_services(runtime))
                self.assertTrue(first_entered.wait(timeout=2))
                old_thread = service._QUALITY_WORKER_THREAD
                old_generation = int(service.quality_job_worker_health()["generation"])

                service.stop_quality_job_worker_for_tests(timeout=0.01)
                self.assertIsNotNone(old_thread)
                self.assertTrue(old_thread.is_alive())
                self.assertTrue(service.start_quality_job_worker_services(runtime))
                self.assertTrue(successor_entered.wait(timeout=2))

                before_poll = service.quality_job_worker_health()
                self.assertEqual(before_poll["generation"], old_generation + 1)
                self.assertTrue(before_poll["alive"])
                self.assertFalse(before_poll["healthy"])
                self.assertEqual(before_poll["last_poll_at"], 0.0)

                release_successor.set()
                deadline = time.time() + 2
                while not service.quality_job_worker_health()["healthy"] and time.time() < deadline:
                    time.sleep(0.01)
                after_poll = service.quality_job_worker_health()
                self.assertTrue(after_poll["healthy"])
                self.assertEqual(after_poll["generation"], old_generation + 1)

                release_first.set()
                old_thread.join(timeout=2)
                self.assertFalse(old_thread.is_alive())
                self.assertTrue(service.quality_job_worker_health()["healthy"])
        finally:
            release_first.set()
            release_successor.set()
            service.stop_quality_job_worker_for_tests()
            if old_thread is not None:
                old_thread.join(timeout=2)

    def test_worker_health_is_not_ready_before_worker_start(self) -> None:
        with (
            patch.object(service, "_QUALITY_WORKER_PID", 0),
            patch.object(service, "_QUALITY_WORKER_THREAD", None),
            patch.object(service, "_QUALITY_WORKER_STATE", {}),
        ):
            health = service.quality_job_worker_health()

        self.assertFalse(health["started"])
        self.assertFalse(health["alive"])
        self.assertFalse(health["healthy"])
        self.assertEqual(health["last_poll_at"], 0.0)

    def test_worker_health_is_not_ready_before_first_successful_poll(self) -> None:
        thread = Mock()
        thread.is_alive.return_value = True
        with (
            patch.object(service, "_QUALITY_WORKER_PID", service.os.getpid()),
            patch.object(service, "_QUALITY_WORKER_THREAD", thread),
            patch.object(service, "_QUALITY_WORKER_STOP", threading.Event()),
            patch.object(
                service,
                "_QUALITY_WORKER_STATE",
                {"started": True, "last_poll_at": 0.0, "last_error": "", "last_error_at": 0.0},
            ),
        ):
            health = service.quality_job_worker_health()

        self.assertTrue(health["started"])
        self.assertTrue(health["alive"])
        self.assertFalse(health["healthy"])

    def test_worker_health_is_not_ready_with_poll_error(self) -> None:
        thread = Mock()
        thread.is_alive.return_value = True
        with (
            patch.object(service, "_QUALITY_WORKER_PID", service.os.getpid()),
            patch.object(service, "_QUALITY_WORKER_THREAD", thread),
            patch.object(
                service,
                "_QUALITY_WORKER_STATE",
                {
                    "started": True,
                    "last_poll_at": 100.0,
                    "last_error": "queue read failed",
                    "last_error_at": 101.0,
                },
            ),
        ):
            health = service.quality_job_worker_health()

        self.assertTrue(health["started"])
        self.assertTrue(health["alive"])
        self.assertFalse(health["healthy"])
        self.assertEqual(health["last_error"], "queue read failed")

    def test_worker_health_is_not_ready_after_stop_is_requested(self) -> None:
        thread = Mock()
        thread.is_alive.return_value = True
        stop_event = threading.Event()
        stop_event.set()
        with (
            patch.object(service, "_QUALITY_WORKER_PID", service.os.getpid()),
            patch.object(service, "_QUALITY_WORKER_THREAD", thread),
            patch.object(service, "_QUALITY_WORKER_STOP", stop_event),
            patch.object(
                service,
                "_QUALITY_WORKER_STATE",
                {
                    "started": True,
                    "last_poll_at": 100.0,
                    "last_error": "",
                    "last_error_at": 0.0,
                },
            ),
        ):
            health = service.quality_job_worker_health()

        self.assertTrue(health["alive"])
        self.assertTrue(health["stopping"])
        self.assertFalse(health["healthy"])

    def test_worker_health_recovers_after_successful_poll_clears_error(self) -> None:
        thread = Mock()
        thread.is_alive.return_value = True
        with (
            patch.object(service, "_QUALITY_WORKER_PID", service.os.getpid()),
            patch.object(service, "_QUALITY_WORKER_THREAD", thread),
            patch.object(service, "_QUALITY_WORKER_STOP", threading.Event()),
            patch.object(
                service,
                "_QUALITY_WORKER_STATE",
                {
                    "started": True,
                    "last_poll_at": 102.0,
                    "last_error": "",
                    "last_error_at": 101.0,
                },
            ),
        ):
            health = service.quality_job_worker_health()

        self.assertTrue(health["started"])
        self.assertTrue(health["alive"])
        self.assertTrue(health["healthy"])
        self.assertEqual(health["last_error"], "")

    def test_unexpected_worker_poll_error_is_reported_until_recovery(self) -> None:
        runtime = service.QualityJobWorkerRuntime(
            translation=self._translation_worker(Mock(return_value=b"pdf")),
            checklist=self._checklist_worker(Mock()),
            poll_seconds=0.05,
        )
        with patch.object(service, "run_quality_job_worker_once", side_effect=RuntimeError("poll failed")):
            service.start_quality_job_worker_services(runtime)
            deadline = time.time() + 2
            while not service.quality_job_worker_health()["last_error"] and time.time() < deadline:
                time.sleep(0.01)
            health = service.quality_job_worker_health()

        self.assertFalse(health["healthy"])
        self.assertTrue(health["alive"])
        self.assertIn("poll failed", str(health["last_error"]))

    def test_download_boundary_requires_completed_current_attempt(self) -> None:
        _job_id, job_dir = self._enqueue_translation()
        result_name = "translation-a1-" + "d" * 24 + ".pdf"
        result_path = job_dir / "outputs" / result_name
        result_path.parent.mkdir(parents=True, exist_ok=True)
        result_path.write_bytes(b"pdf")
        base_payload = {
            "job_type": "translation",
            "created_by_user_id": 0,
            "attempt": 1,
            "result_attempt": 1,
            "result_relpath": f"outputs/{result_name}",
        }

        for status in ("queued", "running", "failed", "cancelled"):
            with self.subTest(status=status):
                self.assertIsNone(
                    routes._completed_quality_job_result(job_dir, {**base_payload, "status": status})
                )
        self.assertIsNone(
            routes._completed_quality_job_result(
                job_dir,
                {**base_payload, "status": "completed", "result_attempt": 2},
            )
        )
        self.assertEqual(
            routes._completed_quality_job_result(job_dir, {**base_payload, "status": "completed"}),
            result_path.resolve(),
        )
        self.assertIsNone(
            routes._completed_quality_job_result(
                job_dir,
                {**base_payload, "status": "completed"},
                created_by_user_id=7,
            )
        )

    def test_failed_status_cannot_expose_stale_legacy_translation_result(self) -> None:
        job_id, job_dir = self._enqueue_translation()
        (job_dir / "translated.pdf").write_bytes(b"stale")

        def fail_builder(*_args, **_kwargs):
            raise RuntimeError("injected failure")

        service.execute_quality_translation_queued_job(
            self._translation_worker(fail_builder),
            job_id,
            job_dir,
            worker_id="worker-a",
        )

        payload = self._status(job_dir)
        self.assertEqual(payload["status"], "failed")
        self.assertEqual(payload["result_relpath"], "")
        self.assertFalse((job_dir / "translated.pdf").exists())
        self.assertIsNone(routes._completed_quality_job_result(job_dir, payload))

    def test_translation_download_route_never_serves_stale_result(self) -> None:
        job_id, job_dir = self._enqueue_translation()
        stale_path = job_dir / "translated.pdf"
        stale_path.write_bytes(b"stale")
        send_file = Mock(return_value="sent")
        deps = SimpleNamespace(
            set_audit_context=lambda **_kwargs: None,
            current_user_id=lambda: 9,
            translation_job_path=lambda _job_id: job_dir,
            load_translation_job_status=lambda _job_dir: self._status(job_dir),
            send_archived_file=send_file,
        )
        app = Flask(__name__)
        app.secret_key = "test"
        app.add_url_rule("/tools/<tool_id>", endpoint="tool_page", view_func=lambda tool_id: tool_id)

        with app.test_request_context(f"/api/quality-translation/jobs/{job_id}/download"):
            response = routes.download_quality_translation_job(deps, job_id)

        self.assertEqual(response.status_code, 302)
        self.assertEqual(response.headers.get("Location"), "/tools/quality_translation_agent")
        send_file.assert_not_called()

        result_name = "translation-a1-" + "e" * 24 + ".pdf"
        result_path = job_dir / "outputs" / result_name
        result_path.parent.mkdir(parents=True, exist_ok=True)
        result_path.write_bytes(b"current")
        service.save_quality_translation_job_status(
            job_dir,
            {
                "status": "completed",
                "attempt": 1,
                "result_attempt": 1,
                "result_relpath": f"outputs/{result_name}",
                "output_name": "translated.pdf",
                "created_by_user_id": 9,
            },
        )
        deps.current_user_id = lambda: 8
        with app.test_request_context(f"/api/quality-translation/jobs/{job_id}/download"):
            response = routes.download_quality_translation_job(deps, job_id)
        self.assertEqual(response.status_code, 302)
        send_file.assert_not_called()

        deps.current_user_id = lambda: 9
        with app.test_request_context(f"/api/quality-translation/jobs/{job_id}/download"):
            response = routes.download_quality_translation_job(deps, job_id)

        self.assertEqual(response, "sent")
        send_file.assert_called_once_with(
            result_path.resolve(),
            download_name="translated.pdf",
            mimetype="application/pdf",
        )

    def test_invalid_payload_fails_closed_and_does_not_starve_later_job(self) -> None:
        _bad_id, bad_dir = self._enqueue_translation()
        _good_id, good_dir = self._enqueue_translation()
        bad_payload = self._status(bad_dir)
        bad_payload["request"]["source_relpath"] = ["not", "a", "path"]
        (bad_dir / "status.json").write_text(json.dumps(bad_payload), encoding="utf-8")
        runtime = service.QualityJobWorkerRuntime(
            translation=self._translation_worker(Mock(return_value=b"pdf")),
            checklist=self._checklist_worker(Mock()),
        )

        claimed = service.run_quality_job_worker_once(runtime, worker_id="worker-a")

        self.assertEqual(claimed, 1)
        self.assertEqual(self._status(bad_dir)["status"], "failed")
        self.assertEqual(self._status(bad_dir)["error_code"], "job_payload_invalid")
        self.assertEqual(self._status(good_dir)["status"], "completed")

    def test_translation_payload_rejects_wrong_root_suffix_and_symlink_inputs(self) -> None:
        scenarios = ("wrong_root", "wrong_suffix", "symlink")
        for scenario in scenarios:
            with self.subTest(scenario=scenario):
                job_id, job_dir = self._enqueue_translation()
                payload = self._status(job_dir)
                if scenario == "wrong_root":
                    poisoned = job_dir / "uploads" / "source.pdf"
                    poisoned.parent.mkdir(parents=True, exist_ok=True)
                    poisoned.write_bytes(b"pdf")
                    payload["request"]["source_relpath"] = "uploads/source.pdf"
                elif scenario == "wrong_suffix":
                    poisoned = job_dir / "source.txt"
                    poisoned.write_bytes(b"text")
                    payload["request"]["source_relpath"] = "source.txt"
                else:
                    poisoned = job_dir / "linked.pdf"
                    poisoned.symlink_to(job_dir / "source.pdf")
                    payload["request"]["source_relpath"] = "linked.pdf"
                (job_dir / "status.json").write_text(json.dumps(payload), encoding="utf-8")
                builder = Mock(return_value=b"pdf")

                service.execute_quality_translation_queued_job(
                    self._translation_worker(builder),
                    job_id,
                    job_dir,
                    worker_id="worker-a",
                )

                self.assertEqual(self._status(job_dir)["status"], "failed")
                self.assertEqual(self._status(job_dir)["error_code"], "job_payload_invalid")
                builder.assert_not_called()

    def test_checklist_payload_rejects_source_and_image_role_confusion(self) -> None:
        job_id, job_dir = self._enqueue_checklist()
        payload = self._status(job_dir)
        payload["request"]["image_relpaths"] = ["uploads/source.xlsx"]
        (job_dir / "status.json").write_text(json.dumps(payload), encoding="utf-8")
        builder = Mock()

        service.execute_quality_checklist_spec_queued_job(
            self._checklist_worker(builder),
            job_id,
            job_dir,
            worker_id="worker-a",
        )

        self.assertEqual(self._status(job_dir)["status"], "failed")
        self.assertEqual(self._status(job_dir)["error_code"], "job_payload_invalid")
        builder.assert_not_called()

    def test_worker_scanner_isolates_unexpected_per_job_exception(self) -> None:
        _first_id, first_dir = self._enqueue_translation()
        time.sleep(0.01)
        self._enqueue_translation()
        runtime = service.QualityJobWorkerRuntime(
            translation=self._translation_worker(Mock(return_value=b"pdf")),
            checklist=self._checklist_worker(Mock()),
        )

        with patch.object(
            service,
            "execute_quality_translation_queued_job",
            side_effect=[RuntimeError("bad job"), True],
        ) as execute:
            claimed = service.run_quality_job_worker_once(runtime, worker_id="worker-a")

        self.assertEqual(claimed, 1)
        self.assertEqual(execute.call_count, 2)
        self.assertEqual(self._status(first_dir)["status"], "failed")
        self.assertEqual(self._status(first_dir)["error_code"], "worker_failed")

    def test_cancel_marker_wins_scanner_isolation_failure_cas(self) -> None:
        _job_id, job_dir = self._enqueue_translation()
        runtime = service.QualityJobWorkerRuntime(
            translation=self._translation_worker(Mock(return_value=b"pdf")),
            checklist=self._checklist_worker(Mock()),
        )

        def crash_after_cancel(*_args, **_kwargs):
            (job_dir / "cancel.requested").write_text("cancel\n", encoding="utf-8")
            raise RuntimeError("scanner crash after cancellation")

        with patch.object(service, "execute_quality_translation_queued_job", side_effect=crash_after_cancel):
            claimed = service.run_quality_job_worker_once(runtime, worker_id="worker-scanner-race")

        self.assertEqual(claimed, 0)
        final = self._status(job_dir)
        self.assertEqual(final["status"], "cancelled")
        self.assertEqual(final["error_code"], "cancelled")

    def test_scanner_lookup_and_cleanup_ignore_symlink_job_directory(self) -> None:
        state_dir = service.quality_translation_job_state_dir(self.translation_deps)
        outside = self.root / "outside-job"
        outside.mkdir()
        sentinel = outside / "sentinel.txt"
        sentinel.write_text("keep", encoding="utf-8")
        job_id = "d" * 24
        (state_dir / job_id).symlink_to(outside, target_is_directory=True)
        runtime = service.QualityJobWorkerRuntime(
            translation=self._translation_worker(Mock(return_value=b"pdf")),
            checklist=self._checklist_worker(Mock()),
        )

        self.assertIsNone(service.quality_translation_job_path(self.translation_deps, job_id))
        self.assertEqual(service.run_quality_job_worker_once(runtime, worker_id="worker-symlink-job"), 0)
        service.cleanup_quality_translation_jobs(self.translation_deps, max_age_seconds=-1)

        self.assertEqual(sentinel.read_text(encoding="utf-8"), "keep")
        self.assertTrue((state_dir / job_id).is_symlink())

    def test_worker_and_state_lock_symlinks_are_rejected_without_touching_target(self) -> None:
        for lock_name, lock_context in (
            (service.QUALITY_JOB_WORKER_LOCK_NAME, service._quality_job_worker_lock),
            (service.QUALITY_JOB_STATE_LOCK_NAME, service._quality_job_state_lock),
        ):
            with self.subTest(lock_name=lock_name):
                _job_id, job_dir = self._enqueue_translation()
                outside = self.root / f"outside-{lock_name}"
                outside.write_bytes(b"sentinel")
                lock_path = job_dir / lock_name
                lock_path.unlink()
                lock_path.symlink_to(outside)

                with lock_context(job_dir) as acquired:
                    self.assertFalse(acquired)

                self.assertEqual(outside.read_bytes(), b"sentinel")
                self.assertTrue(lock_path.is_symlink())

    def test_outputs_and_work_symlinks_fail_before_any_external_write(self) -> None:
        for dirname in ("outputs", "work"):
            with self.subTest(dirname=dirname):
                _job_id, job_dir = self._enqueue_translation()
                outside = self.root / f"outside-{dirname}"
                outside.mkdir()
                shutil.rmtree(job_dir / dirname)
                (job_dir / dirname).symlink_to(outside, target_is_directory=True)
                builder = Mock(return_value=b"pdf")
                runtime = service.QualityJobWorkerRuntime(
                    translation=self._translation_worker(builder),
                    checklist=self._checklist_worker(Mock()),
                )

                claimed = service.run_quality_job_worker_once(
                    runtime,
                    worker_id=f"worker-{dirname}-symlink",
                )

                self.assertEqual(claimed, 0)
                self.assertEqual(list(outside.iterdir()), [])
                self.assertEqual(self._status(job_dir)["status"], "failed")
                self.assertEqual(self._status(job_dir)["error_code"], "worker_failed")
                builder.assert_not_called()

    def test_precreated_attempt_symlink_is_rejected_without_external_write(self) -> None:
        job_id, job_dir = self._enqueue_translation()
        lease_token = "a" * 24
        outside = self.root / "outside-attempt"
        outside.mkdir()
        (job_dir / "work" / lease_token).symlink_to(outside, target_is_directory=True)
        builder = Mock(return_value=b"pdf")

        with patch.object(service.secrets, "token_hex", return_value=lease_token):
            service.execute_quality_translation_queued_job(
                self._translation_worker(builder),
                job_id,
                job_dir,
                worker_id="worker-attempt-symlink",
            )

        self.assertEqual(list(outside.iterdir()), [])
        self.assertEqual(self._status(job_dir)["status"], "failed")
        builder.assert_not_called()

    def test_precreated_attempt_inputs_symlink_is_rejected_without_external_write(self) -> None:
        job_id, job_dir = self._enqueue_translation()
        outside = self.root / "outside-inputs"
        outside.mkdir()
        original_prepare = service._quality_job_prepare_attempt_tree

        def poison_inputs(current_job_dir: Path, lease_token: str, *, checklist: bool):
            attempt_dir = original_prepare(current_job_dir, lease_token, checklist=checklist)
            shutil.rmtree(attempt_dir / "inputs")
            (attempt_dir / "inputs").symlink_to(outside, target_is_directory=True)
            return attempt_dir

        builder = Mock(return_value=b"pdf")
        with patch.object(service, "_quality_job_prepare_attempt_tree", side_effect=poison_inputs):
            service.execute_quality_translation_queued_job(
                self._translation_worker(builder),
                job_id,
                job_dir,
                worker_id="worker-inputs-symlink",
            )

        self.assertEqual(list(outside.iterdir()), [])
        self.assertEqual(self._status(job_dir)["status"], "failed")
        builder.assert_not_called()

    def test_completion_status_failure_removes_unpublished_result(self) -> None:
        job_id, job_dir = self._enqueue_translation()

        with patch.object(service, "_quality_job_finish_claimed", side_effect=OSError("status fsync failed")):
            service.execute_quality_translation_queued_job(
                self._translation_worker(Mock(return_value=b"pdf")),
                job_id,
                job_dir,
                worker_id="worker-a",
            )

        payload = self._status(job_dir)
        self.assertEqual(payload["status"], "failed")
        self.assertEqual(list((job_dir / "outputs").glob("*")), [])
        self.assertIsNone(routes._completed_quality_job_result(job_dir, payload))

    def test_status_route_returns_404_if_cleanup_wins_race(self) -> None:
        _job_id, job_dir = self._enqueue_translation()

        def load_and_delete(_job_dir):
            import shutil

            shutil.rmtree(job_dir)
            raise ValueError("gone")

        deps = SimpleNamespace(
            translation_job_path=lambda _job_id: job_dir,
            load_translation_job_status=load_and_delete,
        )
        app = Flask(__name__)
        with app.test_request_context("/api/quality-translation/jobs/deleted"):
            _response, status = routes.quality_translation_job_status(deps, "deleted")

        self.assertEqual(status, 404)

    def test_cancel_route_returns_404_without_recreating_deleted_job(self) -> None:
        _job_id, job_dir = self._enqueue_translation()

        def cancel_after_cleanup(_job_dir):
            import shutil

            shutil.rmtree(job_dir)
            service.request_quality_job_cancellation(
                job_dir,
                service.quality_translation_job_status_path(job_dir),
            )

        deps = SimpleNamespace(
            translation_job_path=lambda _job_id: job_dir,
            cancel_translation_job=cancel_after_cleanup,
            wake_quality_job_worker=Mock(),
        )
        app = Flask(__name__)
        with app.test_request_context("/api/quality-translation/jobs/deleted/cancel", method="POST"):
            _response, status = routes.cancel_quality_translation_job(deps, "deleted")

        self.assertEqual(status, 404)
        self.assertFalse(job_dir.exists())
        deps.wake_quality_job_worker.assert_not_called()

    def test_cancel_contract_is_present_in_both_frontends(self) -> None:
        root = Path(__file__).resolve().parents[1]
        translation_template = (root / "templates" / "translation_agent.html").read_text(encoding="utf-8")
        checklist_template = (root / "templates" / "checklist_spec_agent.html").read_text(encoding="utf-8")
        javascript = (root / "static" / "app.js").read_text(encoding="utf-8")

        self.assertIn("data-translation-cancel", translation_template)
        self.assertIn("data-checklist-spec-cancel", checklist_template)
        self.assertIn('payload.status === "cancelled"', javascript)
        self.assertGreaterEqual(javascript.count("currentCancelUrl = payload.cancel_url"), 2)

    def test_legacy_translation_form_route_uses_durable_enqueue_boundary(self) -> None:
        sentinel = object()
        with patch.object(routes, "start_quality_translation_job", return_value=sentinel) as start:
            result = routes.run_quality_translation_agent(SimpleNamespace())

        self.assertIs(result, sentinel)
        start.assert_called_once()

    def test_large_result_copy_streams_and_fsyncs(self) -> None:
        source = self.root / "large.bin"
        target = self.root / "published" / "large.bin"
        source.write_bytes(b"a" * (3 * 1024 * 1024 + 17))

        with patch.object(service.os, "fsync", wraps=service.os.fsync) as fsync:
            service._atomic_copy_file(source, target)

        self.assertEqual(target.stat().st_size, source.stat().st_size)
        self.assertEqual(target.read_bytes()[:17], b"a" * 17)
        self.assertGreaterEqual(fsync.call_count, 2)


if __name__ == "__main__":
    unittest.main()
