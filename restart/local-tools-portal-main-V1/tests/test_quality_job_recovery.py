from __future__ import annotations

import fcntl
import json
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from portal_tools.quality import service


class QualityJobRecoveryTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp_dir = tempfile.TemporaryDirectory(prefix="quality-job-recovery-")
        self.root = Path(self.temp_dir.name)
        self.translation_deps = service.QualityTranslationJobDeps(self.root / "translation")
        self.checklist_deps = service.QualityChecklistSpecJobDeps(
            state_dir=self.root / "checklist",
            learning_upload_dir=self.root / "learning",
            safe_upload_name=lambda value: value,
            log_saved_upload=lambda *_args, **_kwargs: None,
        )

    def tearDown(self) -> None:
        self.temp_dir.cleanup()

    def _translation_job(self, status: str = "queued") -> tuple[str, Path, dict[str, object]]:
        job_id, job_dir = service.create_quality_translation_job(self.translation_deps)
        payload = service.save_quality_translation_job_status(
            job_dir,
            {
                "job_id": job_id,
                "status": status,
                "progress": 2,
                "step_text": "queued",
                "error": "",
                "download_url": "",
                "output_name": "translated.pdf",
            },
        )
        return job_id, job_dir, payload

    def _checklist_job(self, status: str = "queued") -> tuple[str, Path, dict[str, object]]:
        job_id, job_dir = service.create_quality_checklist_spec_job(self.checklist_deps)
        payload = service.save_quality_checklist_spec_job_status(
            job_dir,
            {
                "job_id": job_id,
                "status": status,
                "progress": 2,
                "step_text": "queued",
                "error": "",
                "download_url": "",
                "download_name": "",
            },
        )
        return job_id, job_dir, payload

    @staticmethod
    def _read_status(job_dir: Path) -> dict[str, object]:
        return json.loads((job_dir / "status.json").read_text(encoding="utf-8"))

    def _translation_worker_deps(self, builder: Mock | object) -> service.QualityTranslationWorkerDeps:
        return service.QualityTranslationWorkerDeps(
            job_deps=self.translation_deps,
            assistant_api_key=lambda: "test-key",
            assistant_base_url=lambda: "https://example.invalid",
            assistant_model=lambda: "test-model",
            build_translation_pdf_bytes=builder,
        )

    def _checklist_worker_deps(self, builder: Mock | object) -> service.QualityChecklistSpecWorkerDeps:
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

    def test_each_created_job_has_a_worker_lock(self) -> None:
        _, translation_dir, _ = self._translation_job()
        _, checklist_dir, _ = self._checklist_job()

        self.assertTrue((translation_dir / "worker.lock").is_file())
        self.assertTrue((checklist_dir / "worker.lock").is_file())
        self.assertTrue((translation_dir / "state.lock").is_file())
        self.assertTrue((checklist_dir / "state.lock").is_file())

    def test_fresh_queued_job_is_not_reconciled(self) -> None:
        _, job_dir, payload = self._translation_job()

        loaded = service.load_quality_translation_job_status(
            job_dir,
            now=float(payload["updated_at"]) + service.QUALITY_JOB_ORPHAN_GRACE_SECONDS,
        )

        self.assertEqual(loaded["status"], "queued")
        self.assertNotIn("error_code", loaded)

    def test_stale_queued_translation_job_remains_recoverable(self) -> None:
        _, job_dir, payload = self._translation_job()

        loaded = service.load_quality_translation_job_status(
            job_dir,
            now=float(payload["updated_at"]) + service.QUALITY_JOB_ORPHAN_GRACE_SECONDS + 0.1,
        )

        self.assertEqual(loaded["status"], "queued")
        self.assertNotIn("error_code", loaded)

    def test_stale_running_checklist_job_remains_recoverable(self) -> None:
        _, job_dir, payload = self._checklist_job(status="running")

        loaded = service.load_quality_checklist_spec_job_status(
            job_dir,
            now=float(payload["updated_at"]) + service.QUALITY_JOB_ORPHAN_GRACE_SECONDS + 1,
        )

        self.assertEqual(loaded["status"], "running")
        self.assertNotEqual(loaded.get("error_code"), "worker_interrupted")

    def test_active_worker_lock_prevents_false_orphan_failure(self) -> None:
        _, job_dir, payload = self._translation_job(status="running")
        lock_file = (job_dir / "worker.lock").open("a+b")
        fcntl.flock(lock_file.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        try:
            loaded = service.load_quality_translation_job_status(
                job_dir,
                now=float(payload["updated_at"]) + 3600,
            )
        finally:
            fcntl.flock(lock_file.fileno(), fcntl.LOCK_UN)
            lock_file.close()

        self.assertEqual(loaded["status"], "running")
        self.assertNotIn("error_code", loaded)

    def test_old_terminal_states_are_never_reclassified(self) -> None:
        for terminal_state in ("completed", "failed", "cancelled"):
            with self.subTest(terminal_state=terminal_state):
                _, job_dir, payload = self._translation_job(status=terminal_state)
                loaded = service.load_quality_translation_job_status(
                    job_dir,
                    now=float(payload["updated_at"]) + 86400,
                )
                self.assertEqual(loaded["status"], terminal_state)
                self.assertNotEqual(loaded.get("error_code"), "worker_interrupted")

    def test_corrupt_status_is_not_reconciled_or_overwritten(self) -> None:
        job_id, job_dir, _ = self._translation_job()
        status_path = job_dir / "status.json"
        corrupt = b'{"status": "queued"'
        status_path.write_bytes(corrupt)
        builder = Mock(return_value=b"pdf")

        with self.assertRaises(ValueError):
            service.load_quality_translation_job_status(job_dir, now=10**12)
        with self.assertRaises(ValueError):
            service.save_quality_translation_job_status(job_dir, {"status": "failed"})
        service.run_quality_translation_job(
            self._translation_worker_deps(builder),
            job_id,
            job_dir,
            source_path=job_dir / "source.pdf",
            target_language="zh-CN",
            translation_purpose="test",
            tone="formal",
            glossary_text="",
            extra_requirements="",
            output_name="translated.pdf",
        )

        builder.assert_not_called()
        self.assertEqual(status_path.read_bytes(), corrupt)

    def test_duplicate_translation_worker_cannot_run_under_active_lock(self) -> None:
        job_id, job_dir, _ = self._translation_job()
        builder = Mock(return_value=b"pdf")
        lock_file = (job_dir / "worker.lock").open("a+b")
        fcntl.flock(lock_file.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        try:
            service.run_quality_translation_job(
                self._translation_worker_deps(builder),
                job_id,
                job_dir,
                source_path=job_dir / "source.pdf",
                target_language="zh-CN",
                translation_purpose="test",
                tone="formal",
                glossary_text="",
                extra_requirements="",
                output_name="translated.pdf",
            )
        finally:
            fcntl.flock(lock_file.fileno(), fcntl.LOCK_UN)
            lock_file.close()

        builder.assert_not_called()
        self.assertEqual(self._read_status(job_dir)["status"], "queued")

    def test_translation_worker_lock_protects_stale_status_poll_and_result_is_atomic(self) -> None:
        job_id, job_dir, _ = self._translation_job()
        (job_dir / "source.pdf").write_bytes(b"source")
        observed_statuses: list[str] = []

        def build_pdf(*_args, **_kwargs) -> bytes:
            observed = service.load_quality_translation_job_status(
                job_dir,
                now=10**12,
                orphan_grace_seconds=0,
            )
            observed_statuses.append(str(observed["status"]))
            return b"%PDF-test"

        service.run_quality_translation_job(
            self._translation_worker_deps(build_pdf),
            job_id,
            job_dir,
            source_path=job_dir / "source.pdf",
            target_language="zh-CN",
            translation_purpose="test",
            tone="formal",
            glossary_text="",
            extra_requirements="",
            output_name="translated.pdf",
        )

        self.assertEqual(observed_statuses, ["running"])
        payload = self._read_status(job_dir)
        self.assertEqual(payload["status"], "completed")
        self.assertEqual(payload["result_attempt"], payload["attempt"])
        self.assertEqual((job_dir / str(payload["result_relpath"])).read_bytes(), b"%PDF-test")
        self.assertFalse((job_dir / "translated.pdf").exists())
        self.assertEqual(list(job_dir.glob(".*.tmp")), [])

    def test_terminal_checklist_job_does_not_restart(self) -> None:
        job_id, job_dir, _ = self._checklist_job(status="failed")
        builder = Mock()

        service.run_quality_checklist_spec_agent_job(
            self._checklist_worker_deps(builder),
            job_id,
            job_dir,
            source_paths=[],
            image_paths=[],
            product_info="test",
            output_mode="both",
            product_category="other",
            extra_requirements="",
        )

        builder.assert_not_called()
        self.assertEqual(self._read_status(job_dir)["status"], "failed")

    def test_checklist_worker_lock_protects_stale_status_poll(self) -> None:
        job_id, job_dir, _ = self._checklist_job()
        observed_statuses: list[str] = []

        def build_package(**kwargs):
            observed = service.load_quality_checklist_spec_job_status(
                job_dir,
                now=10**12,
                orphan_grace_seconds=0,
            )
            observed_statuses.append(str(observed["status"]))
            output_path = Path(kwargs["output_dir"]) / "result.zip"
            output_path.write_bytes(b"zip")
            return SimpleNamespace(
                output_path=output_path,
                download_name="result.zip",
                mimetype="application/zip",
                metadata={},
            )

        service.run_quality_checklist_spec_agent_job(
            self._checklist_worker_deps(build_package),
            job_id,
            job_dir,
            source_paths=[],
            image_paths=[],
            product_info="test",
            output_mode="both",
            product_category="other",
            extra_requirements="",
        )

        self.assertEqual(observed_statuses, ["running"])
        self.assertEqual(self._read_status(job_dir)["status"], "completed")

    def test_atomic_replace_failure_preserves_previous_status(self) -> None:
        _, job_dir, _ = self._translation_job()
        status_path = job_dir / "status.json"
        before = status_path.read_bytes()

        with patch.object(service.os, "replace", side_effect=OSError("injected replace failure")):
            with self.assertRaises(OSError):
                service.save_quality_translation_job_status(job_dir, {"status": "running"})

        self.assertEqual(status_path.read_bytes(), before)
        self.assertEqual(list(job_dir.glob(".status.json.*.tmp")), [])

    def test_status_atomic_write_fsyncs_file_and_directory(self) -> None:
        job_id, job_dir = service.create_quality_translation_job(self.translation_deps)

        with patch.object(service.os, "fsync") as fsync:
            service.save_quality_translation_job_status(
                job_dir,
                {"job_id": job_id, "status": "queued"},
            )

        self.assertGreaterEqual(fsync.call_count, 2)
        self.assertEqual(self._read_status(job_dir)["status"], "queued")

    def test_cleanup_does_not_delete_job_with_active_worker_lock(self) -> None:
        _, job_dir, _ = self._translation_job(status="running")
        lock_file = (job_dir / "worker.lock").open("a+b")
        fcntl.flock(lock_file.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        try:
            with patch.object(service.time, "time", return_value=10**12):
                service.cleanup_quality_translation_jobs(self.translation_deps, max_age_seconds=0)
        finally:
            fcntl.flock(lock_file.fileno(), fcntl.LOCK_UN)
            lock_file.close()

        self.assertTrue(job_dir.is_dir())

    def test_missing_job_lock_does_not_recreate_directory(self) -> None:
        missing_job_dir = self.root / "translation" / ("f" * 24)

        with service._quality_job_worker_lock(missing_job_dir) as acquired:
            self.assertFalse(acquired)

        self.assertFalse(missing_job_dir.exists())

    def test_cleanup_never_deletes_old_queued_job(self) -> None:
        job_id, job_dir, _ = self._translation_job(status="queued")

        service.cleanup_quality_translation_jobs(self.translation_deps, max_age_seconds=-1)

        self.assertTrue(job_dir.is_dir())
        self.assertIsNotNone(service.quality_translation_job_path(self.translation_deps, job_id))

    def test_cleanup_never_deletes_old_running_job(self) -> None:
        job_id, job_dir, _ = self._translation_job(status="running")

        service.cleanup_quality_translation_jobs(self.translation_deps, max_age_seconds=-1)

        self.assertTrue(job_dir.is_dir())
        self.assertIsNotNone(service.quality_translation_job_path(self.translation_deps, job_id))


if __name__ == "__main__":
    unittest.main()
