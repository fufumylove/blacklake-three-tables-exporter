from __future__ import annotations

import os
import sqlite3
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from pathlib import Path
from threading import Barrier, Lock
from unittest.mock import patch

import packaging_approval_store as store


class PackagingApprovalStoreInitializationTests(unittest.TestCase):
    def test_repeated_initialization_runs_schema_pass_once(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            db_path = Path(temp_dir) / "packaging" / "approval.db"
            initializer = store._initialize_store_schema

            with patch.object(store, "_initialize_store_schema", wraps=initializer) as initialize:
                self.assertEqual(store.ensure_store(db_path), db_path)
                self.assertEqual(store.ensure_store(db_path), db_path)

            self.assertEqual(initialize.call_count, 1)

    def test_concurrent_first_use_runs_schema_pass_once(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            db_path = Path(temp_dir) / "packaging" / "approval.db"
            worker_count = 16
            barrier = Barrier(worker_count)
            initializer = store._initialize_store_schema

            def initialize_once() -> Path:
                barrier.wait()
                return store.ensure_store(db_path)

            with (
                patch.object(store, "_initialize_store_schema", wraps=initializer) as initialize,
                ThreadPoolExecutor(max_workers=worker_count) as executor,
            ):
                results = list(executor.map(lambda _index: initialize_once(), range(worker_count)))

            self.assertEqual(results, [db_path] * worker_count)
            self.assertEqual(initialize.call_count, 1)

    def test_failed_initialization_is_not_cached_and_can_retry(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            db_path = Path(temp_dir) / "packaging" / "approval.db"
            initializer = store._initialize_store_schema
            attempts = 0
            attempts_lock = Lock()

            def fail_once(path: Path) -> Path:
                nonlocal attempts
                with attempts_lock:
                    attempts += 1
                    current_attempt = attempts
                if current_attempt == 1:
                    raise RuntimeError("temporary initialization failure")
                return initializer(path)

            with patch.object(store, "_initialize_store_schema", side_effect=fail_once):
                with self.assertRaisesRegex(RuntimeError, "temporary initialization failure"):
                    store.ensure_store(db_path)
                self.assertEqual(store.ensure_store(db_path), db_path)

            self.assertEqual(attempts, 2)
            self.assertTrue(db_path.exists())

    def test_atomic_replacement_invalidates_cached_identity(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            db_path = Path(temp_dir) / "packaging" / "approval.db"
            store.ensure_store(db_path)
            replacement_path = db_path.with_name("replacement.db")
            sqlite3.connect(replacement_path).close()
            os.replace(replacement_path, db_path)
            initializer = store._initialize_store_schema

            with patch.object(store, "_initialize_store_schema", wraps=initializer) as initialize:
                store.ensure_store(db_path)

            self.assertEqual(initialize.call_count, 1)
            with closing(sqlite3.connect(db_path)) as connection:
                tables = {
                    str(row[0])
                    for row in connection.execute(
                        "SELECT name FROM sqlite_master WHERE type = 'table'"
                    ).fetchall()
                }
            self.assertIn("packaging_projects", tables)
            self.assertIn("packaging_versions", tables)

    def test_warm_reader_skips_schema_initialization(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            db_path = Path(temp_dir) / "packaging" / "approval.db"
            store.ensure_store(db_path)

            with patch.object(
                store,
                "_initialize_store_schema",
                side_effect=AssertionError("warm read attempted a schema pass"),
            ):
                self.assertEqual(store.list_projects(db_path), [])

    def test_store_connections_close_after_context_exit(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            db_path = Path(temp_dir) / "packaging" / "approval.db"
            store.ensure_store(db_path)

            with store._connect(db_path) as connection:
                self.assertEqual(connection.execute("SELECT 1").fetchone()[0], 1)

            with self.assertRaises(sqlite3.ProgrammingError):
                connection.execute("SELECT 1")

    def test_tilde_path_initializes_and_reads_the_same_database(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            requested_path = Path("~/packaging/approval.db")
            expanded_path = Path(temp_dir) / "packaging" / "approval.db"
            real_expanduser = store.os.path.expanduser

            def expand_temp_home(path: str) -> str:
                if path == os.fspath(requested_path):
                    return os.fspath(expanded_path)
                return real_expanduser(path)

            with patch.object(store.os.path, "expanduser", side_effect=expand_temp_home):
                self.assertEqual(store.ensure_store(requested_path), requested_path)
                self.assertEqual(store.list_projects(requested_path), [])

            self.assertTrue(expanded_path.exists())


if __name__ == "__main__":
    unittest.main()
