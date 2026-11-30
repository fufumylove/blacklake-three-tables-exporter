from __future__ import annotations

import threading
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from portal_tools.app_bootstrap import (
    ApplicationBootstrap,
    ApplicationBootstrapError,
    BootstrapStep,
)


class ApplicationBootstrapTests(unittest.TestCase):
    def test_storage_steps_run_once_when_calls_race(self) -> None:
        calls: list[str] = []
        call_lock = threading.Lock()

        def initialize_store() -> None:
            with call_lock:
                calls.append("store")

        bootstrap = ApplicationBootstrap(
            storage_steps=(BootstrapStep("auth", initialize_store),),
        )

        with ThreadPoolExecutor(max_workers=8) as executor:
            results = list(executor.map(lambda _: bootstrap.initialize_storage(), range(32)))

        self.assertEqual(calls, ["store"])
        self.assertEqual(results.count(True), 1)
        self.assertTrue(bootstrap.storage_ready)

    def test_worker_startup_initializes_storage_and_runs_once(self) -> None:
        calls: list[str] = []
        bootstrap = ApplicationBootstrap(
            storage_steps=(BootstrapStep("stores", lambda: calls.append("stores")),),
            worker_steps=(BootstrapStep("reminders", lambda: calls.append("reminders")),),
        )

        self.assertTrue(bootstrap.start_worker_services())
        self.assertFalse(bootstrap.start_worker_services())

        self.assertEqual(calls, ["stores", "reminders"])
        self.assertTrue(bootstrap.storage_ready)
        self.assertTrue(bootstrap.workers_started)

    def test_storage_initialization_uses_configured_process_lock(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            lock_path = Path(temp_dir) / "locks" / "bootstrap.lock"
            bootstrap = ApplicationBootstrap(
                storage_steps=(BootstrapStep("stores", lambda: None),),
                storage_lock_path=lock_path,
            )

            self.assertTrue(bootstrap.initialize_storage())

            self.assertTrue(lock_path.is_file())

    def test_failed_storage_step_is_named_and_can_be_retried(self) -> None:
        attempts = 0

        def flaky_store() -> None:
            nonlocal attempts
            attempts += 1
            if attempts == 1:
                raise OSError("database unavailable")

        bootstrap = ApplicationBootstrap(
            storage_steps=(BootstrapStep("analytics", flaky_store),),
        )

        with self.assertRaises(ApplicationBootstrapError) as raised:
            bootstrap.initialize_storage()

        self.assertEqual(raised.exception.phase, "storage")
        self.assertEqual(raised.exception.step, "analytics")
        self.assertFalse(bootstrap.storage_ready)
        self.assertTrue(bootstrap.initialize_storage())
        self.assertEqual(attempts, 2)

    def test_failed_worker_step_does_not_mark_workers_started(self) -> None:
        attempts = 0

        def flaky_worker() -> None:
            nonlocal attempts
            attempts += 1
            if attempts == 1:
                raise RuntimeError("worker unavailable")

        bootstrap = ApplicationBootstrap(
            worker_steps=(BootstrapStep("scheduler", flaky_worker),),
        )

        with self.assertRaises(ApplicationBootstrapError) as raised:
            bootstrap.start_worker_services()

        self.assertEqual(raised.exception.phase, "workers")
        self.assertFalse(bootstrap.workers_started)
        self.assertTrue(bootstrap.start_worker_services())
        self.assertEqual(attempts, 2)


if __name__ == "__main__":
    unittest.main()
