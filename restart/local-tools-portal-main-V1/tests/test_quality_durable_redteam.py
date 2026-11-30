from __future__ import annotations

import io
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import threading
import time
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from flask import Flask

from portal_tools.quality import routes, service


class QualityDurableIndependentRedTeamTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp_dir = tempfile.TemporaryDirectory(prefix="quality-durable-redteam-")
        self.root = Path(self.temp_dir.name)
        self.translation_jobs = service.QualityTranslationJobDeps(self.root / "translation")
        self.checklist_jobs = service.QualityChecklistSpecJobDeps(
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
            job_deps=self.translation_jobs,
            assistant_api_key=lambda: "test-key",
            assistant_base_url=lambda: "https://example.invalid",
            assistant_model=lambda: "test-model",
            build_translation_pdf_bytes=builder,
        )

    def _enqueue_translation(self) -> tuple[str, Path]:
        job_id, job_dir = service.create_quality_translation_job(self.translation_jobs)
        source_path = job_dir / "source.pdf"
        source_path.write_bytes(b"source-pdf")
        service.enqueue_quality_translation_job(
            job_dir,
            job_id=job_id,
            source_path=source_path,
            target_language="zh-CN",
            translation_purpose="review",
            tone="formal",
            glossary_text="",
            extra_requirements="",
            output_name="translated.pdf",
        )
        return job_id, job_dir

    @staticmethod
    def _status(job_dir: Path) -> dict[str, object]:
        return json.loads((job_dir / "status.json").read_text(encoding="utf-8"))

    def test_download_rejects_old_attempt_filename_even_when_status_is_forged_current(self) -> None:
        _job_id, job_dir = self._enqueue_translation()
        old_result = job_dir / "outputs" / ("translation-a1-" + "a" * 24 + ".pdf")
        old_result.parent.mkdir(parents=True, exist_ok=True)
        old_result.write_bytes(b"old-attempt")
        poisoned = {
            "status": "completed",
            "attempt": 2,
            "result_attempt": 2,
            "result_relpath": old_result.relative_to(job_dir).as_posix(),
        }

        self.assertIsNone(routes._completed_quality_job_result(job_dir, poisoned))

    def test_download_rejects_non_output_file_even_when_completed_fields_match(self) -> None:
        _job_id, job_dir = self._enqueue_translation()
        poisoned = {
            "status": "completed",
            "attempt": 1,
            "result_attempt": 1,
            "result_relpath": "source.pdf",
        }

        self.assertIsNone(routes._completed_quality_job_result(job_dir, poisoned))

    def test_download_rejects_symlinked_result_to_uploaded_input(self) -> None:
        _job_id, job_dir = self._enqueue_translation()
        result_path = job_dir / "outputs" / ("translation-a1-" + "b" * 24 + ".pdf")
        result_path.parent.mkdir(parents=True, exist_ok=True)
        result_path.symlink_to(job_dir / "source.pdf")
        poisoned = {
            "status": "completed",
            "attempt": 1,
            "result_attempt": 1,
            "result_relpath": result_path.relative_to(job_dir).as_posix(),
        }

        self.assertIsNone(routes._completed_quality_job_result(job_dir, poisoned))

    def test_payload_cannot_redirect_translation_input_to_status_file(self) -> None:
        job_id, job_dir = self._enqueue_translation()
        payload = self._status(job_dir)
        payload["request"]["source_relpath"] = "status.json"
        (job_dir / "status.json").write_text(json.dumps(payload), encoding="utf-8")
        builder = Mock(return_value=b"pdf")

        service.execute_quality_translation_queued_job(
            self._translation_worker(builder),
            job_id,
            job_dir,
            worker_id="redteam",
        )

        final = self._status(job_dir)
        self.assertEqual(final["status"], "failed")
        self.assertEqual(final["error_code"], "job_payload_invalid")
        builder.assert_not_called()

    def test_worker_lock_replacement_after_flock_never_enters_critical_section(self) -> None:
        _job_id, job_dir = self._enqueue_translation()
        lock_path = job_dir / service.QUALITY_JOB_WORKER_LOCK_NAME
        displaced_path = job_dir / "worker.lock.displaced"
        original_flock = service.fcntl.flock
        contender_fd = -1
        replaced = False

        def flock_then_replace(file_descriptor: int, operation: int):
            nonlocal contender_fd, replaced
            result = original_flock(file_descriptor, operation)
            if not replaced and operation & service.fcntl.LOCK_EX and not operation & service.fcntl.LOCK_UN:
                replaced = True
                lock_path.replace(displaced_path)
                lock_path.write_bytes(b"replacement-lock")
                contender_fd = os.open(lock_path, os.O_RDWR)
                original_flock(contender_fd, service.fcntl.LOCK_EX | service.fcntl.LOCK_NB)
            return result

        try:
            with patch.object(service.fcntl, "flock", side_effect=flock_then_replace):
                with service._quality_job_worker_lock(job_dir) as acquired:
                    self.assertFalse(acquired)
        finally:
            if contender_fd >= 0:
                original_flock(contender_fd, service.fcntl.LOCK_UN)
                os.close(contender_fd)

        self.assertTrue(replaced)
        with service._quality_job_worker_lock(job_dir) as acquired:
            self.assertTrue(acquired)

    def test_worker_lock_replacement_inside_critical_section_fails_closed(self) -> None:
        _job_id, job_dir = self._enqueue_translation()
        lock_path = job_dir / service.QUALITY_JOB_WORKER_LOCK_NAME
        displaced_path = job_dir / "worker.lock.displaced"

        with self.assertRaisesRegex(ValueError, "临界区内被替换"):
            with service._quality_job_worker_lock(job_dir) as acquired:
                self.assertTrue(acquired)
                lock_path.replace(displaced_path)
                lock_path.write_bytes(b"replacement-lock")
                with service._quality_job_worker_lock(job_dir) as contender_acquired:
                    self.assertTrue(contender_acquired)

    def test_fifo_status_and_input_are_rejected_without_blocking(self) -> None:
        job_id, job_dir = self._enqueue_translation()
        status_path = job_dir / service.QUALITY_JOB_STATUS_NAME
        status_path.unlink()
        os.mkfifo(status_path)

        started_at = time.monotonic()
        with self.assertRaises(ValueError):
            service.load_quality_translation_job_status(job_dir)
        self.assertLess(time.monotonic() - started_at, 0.5)

        status_path.unlink()
        _job_id, job_dir = self._enqueue_translation()
        source_path = job_dir / "source.pdf"
        source_path.unlink()
        os.mkfifo(source_path)
        builder = Mock(return_value=b"should-not-run")

        started_at = time.monotonic()
        service.execute_quality_translation_queued_job(
            self._translation_worker(builder),
            job_id=_job_id,
            job_dir=job_dir,
            worker_id="fifo-redteam",
        )
        self.assertLess(time.monotonic() - started_at, 0.5)
        builder.assert_not_called()
        self.assertEqual(self._status(job_dir)["status"], "failed")

    def test_fifo_publish_sources_are_rejected_without_blocking(self) -> None:
        _job_id, job_dir = self._enqueue_translation()
        fifo_source = job_dir / "work" / "result.pdf"
        os.mkfifo(fifo_source)

        started_at = time.monotonic()
        with self.assertRaises(ValueError):
            service._quality_job_publish_file(job_dir, fifo_source, "result.pdf")
        self.assertLess(time.monotonic() - started_at, 0.5)

        generic_target = self.root / "published" / "result.pdf"
        started_at = time.monotonic()
        with self.assertRaises(ValueError):
            service._atomic_copy_file(fifo_source, generic_target)
        self.assertLess(time.monotonic() - started_at, 0.5)

    def test_numeric_string_lease_is_rejected_instead_of_trusted(self) -> None:
        job_id, job_dir = self._enqueue_translation()
        service.save_quality_translation_job_status(
            job_dir,
            {
                "status": "running",
                "lease_owner": "poisoned",
                "lease_token": "poisoned",
                "lease_expires_at": "999999999999999999999999",
            },
        )
        builder = Mock(return_value=b"pdf")

        service.execute_quality_translation_queued_job(
            self._translation_worker(builder),
            job_id,
            job_dir,
            worker_id="redteam",
            now=100.0,
        )

        final = self._status(job_dir)
        self.assertEqual(final["status"], "failed")
        self.assertEqual(final["error_code"], "job_payload_invalid")
        builder.assert_not_called()

    def test_implausible_future_lease_cannot_starve_recovery(self) -> None:
        job_id, job_dir = self._enqueue_translation()
        service.save_quality_translation_job_status(
            job_dir,
            {
                "status": "running",
                "lease_owner": "dead-worker",
                "lease_token": "dead-token",
                "lease_expires_at": 1000000.0,
            },
        )
        builder = Mock(return_value=b"recovered")

        service.execute_quality_translation_queued_job(
            self._translation_worker(builder),
            job_id,
            job_dir,
            worker_id="redteam",
            lease_seconds=60.0,
            now=100.0,
        )

        final = self._status(job_dir)
        self.assertIn(final["status"], {"completed", "failed"})
        self.assertNotEqual(final["status"], "running")

    def test_cancel_marker_wins_if_written_before_completed_status_commit(self) -> None:
        job_id, job_dir = self._enqueue_translation()
        completion_entered = threading.Event()
        allow_completion = threading.Event()
        original_save = service._save_job_status

        def delayed_save(status_path, payload, *, now=None):
            if payload.get("status") == "completed":
                completion_entered.set()
                self.assertTrue(allow_completion.wait(timeout=5))
            return original_save(status_path, payload, now=now)

        with patch.object(service, "_save_job_status", side_effect=delayed_save):
            worker = threading.Thread(
                target=service.execute_quality_translation_queued_job,
                args=(self._translation_worker(Mock(return_value=b"pdf")), job_id, job_dir),
                kwargs={"worker_id": "redteam"},
            )
            worker.start()
            self.assertTrue(completion_entered.wait(timeout=5))
            cancel_result = service.request_quality_job_cancellation(
                job_dir,
                service.quality_translation_job_status_path(job_dir),
            )
            self.assertEqual(cancel_result["status"], "cancellation_requested")
            allow_completion.set()
            worker.join(timeout=5)
            self.assertFalse(worker.is_alive())

        final = self._status(job_dir)
        self.assertEqual(final["status"], "cancelled")
        self.assertEqual(final["result_relpath"], "")

    def test_completed_status_write_error_after_replace_never_deletes_its_result(self) -> None:
        job_id, job_dir = self._enqueue_translation()
        original_save = service._save_job_status

        def save_then_report_directory_fsync_error(status_path, payload, *, now=None):
            saved = original_save(status_path, payload, now=now)
            if payload.get("status") == "completed":
                raise OSError("directory fsync failed after replace")
            return saved

        with patch.object(service, "_save_job_status", side_effect=save_then_report_directory_fsync_error):
            service.execute_quality_translation_queued_job(
                self._translation_worker(Mock(return_value=b"pdf")),
                job_id,
                job_dir,
                worker_id="redteam",
            )

        final = self._status(job_dir)
        result_path = job_dir / str(final.get("result_relpath") or "missing")
        self.assertFalse(final["status"] == "completed" and not result_path.is_file())

    def test_translation_processor_does_not_swallow_cancel_signal(self) -> None:
        from processors import translation

        source = self.root / "source.pdf"
        source.write_bytes(b"%PDF-placeholder")

        def cancelled(*_args):
            raise service.QualityJobCancelled("cancelled")

        with patch.object(
            translation,
            "_extract_pdf_text_pages",
            side_effect=RuntimeError("processor continued after cancellation"),
        ):
            with self.assertRaises(service.QualityJobCancelled):
                translation.build_translation_pdf_bytes(
                    source,
                    api_key="key",
                    base_url="https://example.invalid",
                    model="model",
                    target_language="zh-CN",
                    translation_purpose="",
                    tone="",
                    glossary_text="",
                    extra_requirements="",
                    progress_callback=cancelled,
                )

    def test_download_remains_available_if_age_cleanup_runs_at_send_boundary(self) -> None:
        job_id, job_dir = self._enqueue_translation()
        result_path = job_dir / "outputs" / ("translation-a1-" + "c" * 24 + ".pdf")
        result_path.parent.mkdir(parents=True, exist_ok=True)
        result_path.write_bytes(b"current")
        service.save_quality_translation_job_status(
            job_dir,
            {
                "status": "completed",
                "attempt": 1,
                "result_attempt": 1,
                "result_relpath": result_path.relative_to(job_dir).as_posix(),
                "output_name": "translated.pdf",
            },
        )
        old = time.time() - 3600
        os.utime(job_dir, (old, old))

        def send_after_cleanup(file_path, **_kwargs):
            service.cleanup_quality_translation_jobs(self.translation_jobs, max_age_seconds=0)
            return Path(file_path).read_bytes()

        deps = SimpleNamespace(
            set_audit_context=lambda **_kwargs: None,
            translation_job_path=lambda _job_id: job_dir,
            load_translation_job_status=lambda _job_dir: self._status(job_dir),
            send_archived_file=send_after_cleanup,
        )
        app = Flask(__name__)
        app.secret_key = "test"
        app.add_url_rule("/tools/<tool_id>", endpoint="tool_page", view_func=lambda tool_id: tool_id)

        with app.test_request_context(f"/api/quality-translation/jobs/{job_id}/download"):
            response = routes.download_quality_translation_job(deps, job_id)

        self.assertEqual(response, b"current")

    def test_eight_processes_still_execute_one_claim(self) -> None:
        _job_id, job_dir = self._enqueue_translation()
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
    build_translation_pdf_bytes=lambda *_args, **_kwargs: (claim_log.open("a", encoding="utf-8").write("claim\n"), time.sleep(0.15), b"pdf")[2],
)
service.execute_quality_translation_queued_job(deps, job_dir.name, job_dir, worker_id=sys.argv[3])
'''
        processes = [
            subprocess.Popen([sys.executable, "-c", code, str(job_dir), str(claim_log), f"worker-{i}"])
            for i in range(8)
        ]
        self.assertEqual([process.wait(timeout=10) for process in processes], [0] * 8)
        self.assertEqual(claim_log.read_text(encoding="utf-8").splitlines(), ["claim"])
        self.assertEqual(self._status(job_dir)["status"], "completed")

    def test_copy_uses_one_mib_chunks_and_fsyncs_file_then_directory(self) -> None:
        source = self.root / "large.bin"
        target = self.root / "out" / "large.bin"
        source.write_bytes(b"x" * (2 * 1024 * 1024 + 7))

        with patch.object(service.shutil, "copyfileobj", wraps=service.shutil.copyfileobj) as copy_file, patch.object(
            service.os, "fsync", wraps=service.os.fsync
        ) as fsync:
            service._atomic_copy_file(source, target)

        self.assertEqual(copy_file.call_args.kwargs["length"], 1024 * 1024)
        self.assertGreaterEqual(fsync.call_count, 2)
        self.assertEqual(target.read_bytes(), source.read_bytes())

    def test_legacy_checklist_form_route_uses_durable_enqueue_boundary(self) -> None:
        sentinel = object()
        with patch.object(routes, "start_quality_checklist_spec_job", return_value=sentinel) as start:
            result = routes.run_quality_checklist_spec_agent(SimpleNamespace())

        self.assertIs(result, sentinel)
        start.assert_called_once()


if __name__ == "__main__":
    unittest.main()
