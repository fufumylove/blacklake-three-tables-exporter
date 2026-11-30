from __future__ import annotations

import fcntl
import os
import stat
import tempfile
import threading
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import patch

from portal_tools.packaging_approval import workflow


class PackagingApprovalLockSafetyTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp_dir = tempfile.TemporaryDirectory(prefix="packaging-locks-")
        self.addCleanup(self.temp_dir.cleanup)
        self.lock_dir = Path(self.temp_dir.name) / "state" / "decision_locks"

    def test_safe_lock_creates_private_regular_single_link_file(self) -> None:
        with workflow._safe_process_lock(self.lock_dir, "normal.lock"):
            lock_path = self.lock_dir / "normal.lock"
            opened = lock_path.stat()
            self.assertTrue(lock_path.is_file())
            self.assertEqual(opened.st_nlink, 1)

    def test_lock_entry_creation_uses_exclusive_winner_then_safe_existing_open(self) -> None:
        real_open = os.open
        lock_name = "exclusive-create.lock"
        observed_flags: list[int] = []

        def guarded_open(path, flags, mode=0o777, *, dir_fd=None):
            if path == lock_name:
                observed_flags.append(flags)
                if flags & os.O_CREAT and not flags & os.O_EXCL:
                    raise AssertionError("lock first-use must use O_CREAT with O_EXCL")
            if dir_fd is None:
                return real_open(path, flags, mode)
            return real_open(path, flags, mode, dir_fd=dir_fd)

        with patch.object(workflow.os, "open", side_effect=guarded_open):
            with workflow._safe_process_lock(self.lock_dir, lock_name):
                pass
            with workflow._safe_process_lock(self.lock_dir, lock_name):
                pass

        self.assertTrue(observed_flags[0] & os.O_CREAT)
        self.assertTrue(observed_flags[0] & os.O_EXCL)
        self.assertTrue(any(not flags & os.O_CREAT for flags in observed_flags[1:]))

    def test_lock_symlink_hardlink_and_fifo_fail_closed(self) -> None:
        self.lock_dir.mkdir(parents=True)
        target = Path(self.temp_dir.name) / "external.lock"
        target.write_text("keep", encoding="utf-8")
        lock_path = self.lock_dir / "unsafe.lock"

        lock_path.symlink_to(target)
        with self.assertRaises(OSError):
            with workflow._safe_process_lock(self.lock_dir, lock_path.name):
                pass
        lock_path.unlink()

        os.link(target, lock_path)
        with self.assertRaises(RuntimeError):
            with workflow._safe_process_lock(self.lock_dir, lock_path.name):
                pass
        lock_path.unlink()

        os.mkfifo(lock_path)
        with self.assertRaises(RuntimeError):
            with workflow._safe_process_lock(self.lock_dir, lock_path.name):
                pass
        self.assertEqual(target.read_text(encoding="utf-8"), "keep")

    def test_symlinked_directory_component_fails_closed(self) -> None:
        external = Path(self.temp_dir.name) / "external-state"
        external.mkdir()
        linked = Path(self.temp_dir.name) / "linked-state"
        linked.symlink_to(external, target_is_directory=True)
        with self.assertRaises(OSError):
            with workflow._safe_process_lock(linked / "locks", "unsafe.lock"):
                pass
        self.assertEqual(list(external.iterdir()), [])

    def test_lock_entry_replacement_after_flock_is_detected(self) -> None:
        original_flock = fcntl.flock
        lock_path = self.lock_dir / "replace.lock"
        replaced = False
        exclusive_count = 0

        def replace_after_lock(file_fd: int, operation: int) -> None:
            nonlocal exclusive_count, replaced
            original_flock(file_fd, operation)
            if (
                operation & fcntl.LOCK_EX
                and stat.S_ISREG(os.fstat(file_fd).st_mode)
            ):
                exclusive_count += 1
            if exclusive_count == 2 and not replaced:
                replaced = True
                lock_path.unlink()
                lock_path.write_text("replacement", encoding="utf-8")

        with patch.object(workflow.fcntl, "flock", side_effect=replace_after_lock):
            with self.assertRaisesRegex(RuntimeError, "替换"):
                with workflow._safe_process_lock(self.lock_dir, lock_path.name):
                    pass

    def test_lock_entry_replacement_inside_critical_section_is_detected(self) -> None:
        lock_path = self.lock_dir / "replace-inside.lock"
        with self.assertRaisesRegex(RuntimeError, "替换"):
            with workflow._safe_process_lock(self.lock_dir, lock_path.name):
                lock_path.unlink()
                lock_path.write_text("replacement", encoding="utf-8")

    def test_lock_directory_replacement_after_flock_is_detected(self) -> None:
        original_flock = fcntl.flock
        moved_dir = self.lock_dir.with_name("decision_locks-old")
        replaced = False
        exclusive_count = 0

        def replace_after_lock(file_fd: int, operation: int) -> None:
            nonlocal exclusive_count, replaced
            original_flock(file_fd, operation)
            if operation & fcntl.LOCK_EX:
                exclusive_count += 1
            if exclusive_count == 2 and not replaced:
                replaced = True
                self.lock_dir.rename(moved_dir)
                self.lock_dir.mkdir()

        with patch.object(workflow.fcntl, "flock", side_effect=replace_after_lock):
            with self.assertRaisesRegex(RuntimeError, "目录"):
                with workflow._safe_process_lock(self.lock_dir, "directory.lock"):
                    pass

    def test_concurrent_first_use_serializes_critical_section(self) -> None:
        state = {"active": 0, "peak": 0, "calls": 0}

        def run_once(_index: int) -> None:
            with workflow._safe_process_lock(self.lock_dir, "concurrent.lock"):
                state["active"] += 1
                state["peak"] = max(state["peak"], state["active"])
                time.sleep(0.002)
                state["calls"] += 1
                state["active"] -= 1

        with ThreadPoolExecutor(max_workers=8) as executor:
            list(executor.map(run_once, range(64)))

        self.assertEqual(state["calls"], 64)
        self.assertEqual(state["peak"], 1)

    def test_exclusive_waits_for_live_shared_holder(self) -> None:
        exclusive_entered = threading.Event()
        exclusive_finished = threading.Event()

        def exclusive_peer() -> None:
            with workflow._safe_process_lock(self.lock_dir, "shared-exclusive.lock"):
                exclusive_entered.set()
            exclusive_finished.set()

        peer_thread: threading.Thread | None = None
        with workflow._safe_process_lock(self.lock_dir, "shared-exclusive.lock", shared=True):
            peer_thread = threading.Thread(target=exclusive_peer, daemon=True)
            peer_thread.start()
            self.assertFalse(exclusive_entered.wait(timeout=0.15))

        self.assertIsNotNone(peer_thread)
        self.assertTrue(exclusive_finished.wait(timeout=2))
        peer_thread.join(timeout=2)

    def test_lock_file_aba_cannot_create_two_live_critical_sections(self) -> None:
        lock_path = self.lock_dir / "aba.lock"
        displaced = Path(self.temp_dir.name) / "displaced.lock"
        peer_entered = threading.Event()
        peer_finished = threading.Event()

        def peer() -> None:
            with workflow._safe_process_lock(self.lock_dir, lock_path.name):
                peer_entered.set()
            peer_finished.set()

        peer_thread: threading.Thread | None = None
        with self.assertRaisesRegex(RuntimeError, "替换或改写"):
            with workflow._safe_process_lock(self.lock_dir, lock_path.name):
                lock_path.rename(displaced)
                lock_path.write_text("replacement", encoding="utf-8")
                peer_thread = threading.Thread(target=peer, daemon=True)
                peer_thread.start()
                self.assertFalse(peer_entered.wait(timeout=0.15))
                lock_path.unlink()
                os.utime(displaced, None)
                displaced.rename(lock_path)

        self.assertIsNotNone(peer_thread)
        self.assertTrue(peer_finished.wait(timeout=2))
        peer_thread.join(timeout=2)

    def test_lock_directory_aba_cannot_create_two_live_critical_sections(self) -> None:
        moved_dir = self.lock_dir.with_name("decision_locks-displaced")
        peer_entered = threading.Event()
        peer_finished = threading.Event()

        def peer() -> None:
            with workflow._safe_process_lock(self.lock_dir, "directory-aba.lock"):
                peer_entered.set()
            peer_finished.set()

        peer_thread: threading.Thread | None = None
        with workflow._safe_process_lock(self.lock_dir, "directory-aba.lock"):
            self.lock_dir.rename(moved_dir)
            self.lock_dir.mkdir()
            peer_thread = threading.Thread(target=peer, daemon=True)
            peer_thread.start()
            self.assertFalse(peer_entered.wait(timeout=0.15))
            self.lock_dir.rmdir()
            moved_dir.rename(self.lock_dir)

        self.assertIsNotNone(peer_thread)
        self.assertTrue(peer_finished.wait(timeout=2))
        peer_thread.join(timeout=2)

    def test_mutable_state_parent_aba_still_uses_runtime_root_anchor(self) -> None:
        state_dir = self.lock_dir.parent
        moved_state = state_dir.with_name("state-displaced")
        peer_entered = threading.Event()
        peer_finished = threading.Event()

        def peer() -> None:
            with workflow._safe_process_lock(self.lock_dir, "parent-aba.lock"):
                peer_entered.set()
            peer_finished.set()

        peer_thread: threading.Thread | None = None
        with workflow._safe_process_lock(self.lock_dir, "parent-aba.lock"):
            state_dir.rename(moved_state)
            state_dir.mkdir()
            peer_thread = threading.Thread(target=peer, daemon=True)
            peer_thread.start()
            self.assertFalse(peer_entered.wait(timeout=0.15))
            state_dir.rmdir()
            moved_state.rename(state_dir)

        self.assertIsNotNone(peer_thread)
        self.assertTrue(peer_finished.wait(timeout=2))
        peer_thread.join(timeout=2)

    def test_different_logical_locks_do_not_share_one_global_mutex(self) -> None:
        barrier = threading.Barrier(2)
        state = {"active": 0, "peak": 0}
        guard = threading.Lock()

        def run(lock_name: str) -> None:
            barrier.wait(timeout=2)
            with workflow._safe_process_lock(self.lock_dir, lock_name):
                with guard:
                    state["active"] += 1
                    state["peak"] = max(state["peak"], state["active"])
                time.sleep(0.08)
                with guard:
                    state["active"] -= 1

        with ThreadPoolExecutor(max_workers=2) as executor:
            list(executor.map(run, ("project-a.lock", "project-b.lock")))

        self.assertEqual(state["peak"], 2)


if __name__ == "__main__":
    unittest.main()
