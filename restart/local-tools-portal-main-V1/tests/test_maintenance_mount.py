from __future__ import annotations

import os
import stat
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from deploy import maintenance_mount
from deploy.maintenance_mount import (
    MAINTENANCE_TARGET_NAME,
    MOVE_MOUNT_F_EMPTY_PATH,
    SYS_MOVE_MOUNT,
    LinuxMountOperations,
    MaintenanceMountController,
    MountConfig,
    MountError,
    MountRecord,
)


SAFE_OPTIONS = frozenset({"rw", "nodev", "nosuid", "noexec"})


class FakeMountOperations:
    def __init__(
        self,
        records: list[MountRecord],
        target_path: Path,
        *,
        remount_error: MountError | None = None,
        unrelated_after_attach: MountRecord | None = None,
    ) -> None:
        self.records = records
        self.target_path = target_path
        self.remount_error = remount_error
        self.unrelated_after_attach = unrelated_after_attach
        self.clone_calls = 0
        self.attach_calls: list[tuple[int, tuple[int, int], str]] = []
        self.detach_calls: list[Path] = []
        self.mount_descriptor: int | None = None

    def clone(self, source_descriptor: int) -> int:
        self.clone_calls += 1
        self.mount_descriptor = os.dup(source_descriptor)
        return self.mount_descriptor

    def attach(
        self,
        mount_descriptor: int,
        runtime_descriptor: int,
        target_name: str,
    ) -> None:
        runtime = os.fstat(runtime_descriptor)
        self.attach_calls.append(
            (mount_descriptor, (runtime.st_dev, runtime.st_ino), target_name)
        )
        self.records.append(
            MountRecord(401, os.path.abspath(self.target_path), SAFE_OPTIONS)
        )
        if self.unrelated_after_attach is not None:
            self.records.append(self.unrelated_after_attach)

    def remount(self, _target: Path) -> None:
        if self.remount_error is not None:
            raise self.remount_error

    def detach(self, target: Path) -> None:
        self.detach_calls.append(target)
        self.records[:] = [record for record in self.records if record.mount_id != 401]


class LinuxMountOperationsTests(unittest.TestCase):
    def test_attach_uses_runtime_dirfd_fixed_basename_and_does_not_follow_fd_target(self) -> None:
        calls: list[tuple[object, ...]] = []
        operations = object.__new__(LinuxMountOperations)
        operations.syscall = lambda *args: calls.append(args) or 0

        operations.attach(31, 42, MAINTENANCE_TARGET_NAME)

        self.assertEqual(
            calls,
            [
                (
                    SYS_MOVE_MOUNT,
                    31,
                    b"",
                    42,
                    b"maintenance",
                    MOVE_MOUNT_F_EMPTY_PATH,
                )
            ],
        )

    def test_attach_rejects_any_nonfixed_basename_before_syscall(self) -> None:
        calls: list[tuple[object, ...]] = []
        operations = object.__new__(LinuxMountOperations)
        operations.syscall = lambda *args: calls.append(args) or 0

        with self.assertRaisesRegex(MountError, "target basename is fixed"):
            operations.attach(31, 42, "../redirect")

        self.assertEqual(calls, [])

    def test_detach_uses_fixed_absolute_target(self) -> None:
        calls: list[tuple[object, ...]] = []
        operations = object.__new__(LinuxMountOperations)
        operations.umount2 = lambda *args: calls.append(args) or 0

        operations.detach(Path("/safe/maintenance"))

        self.assertEqual(
            calls,
            [(b"/safe/maintenance", maintenance_mount.MNT_DETACH)],
        )


class MaintenanceMountControllerTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tempdir = tempfile.TemporaryDirectory(prefix="maintenance-mount-test-")
        self.root = Path(self.tempdir.name)
        self.runtime_root = self.root / "runtime"
        self.source_dir = self.root / "source"
        self.cleanup_dir = self.root / "cleanup"
        self.lock_file = self.root / "run" / "mount.lock"
        self.runtime_root.mkdir(mode=0o755)
        self.source_dir.mkdir(mode=0o750)
        self.lock_file.parent.mkdir(mode=0o755)
        self.target_dir = self.runtime_root / MAINTENANCE_TARGET_NAME
        self.target_dir.mkdir(mode=0o750)
        self.uid = os.getuid()
        self.gid = os.getgid()
        self.records: list[MountRecord] = []

    def tearDown(self) -> None:
        self.tempdir.cleanup()

    def config(self, *, target_name: str = MAINTENANCE_TARGET_NAME) -> MountConfig:
        return MountConfig(
            runtime_root=self.runtime_root,
            source_dir=self.source_dir,
            target_name=target_name,
            cleanup_dir=self.cleanup_dir,
            lock_file=self.lock_file,
            root_uid=self.uid,
            root_gid=self.gid,
            service_uid=self.uid,
            service_gid=self.gid,
        )

    def records_for(self, path: Path) -> list[MountRecord]:
        target = os.path.abspath(path)
        return [record for record in self.records if record.mount_point == target]

    def patches(self, controller: MaintenanceMountController):
        return (
            mock.patch.object(controller, "_prepare_cleanup_dir"),
            mock.patch.object(maintenance_mount, "_validate_selinux_boundary"),
            mock.patch.object(
                maintenance_mount,
                "records_for",
                side_effect=self.records_for,
            ),
            mock.patch.object(
                maintenance_mount,
                "mount_records",
                side_effect=lambda: list(self.records),
            ),
            mock.patch.object(maintenance_mount, "_fd_mount_id", return_value=401),
        )

    def test_fixed_target_basename_is_enforced_before_filesystem_or_mount_work(self) -> None:
        operations = FakeMountOperations(self.records, self.target_dir)
        controller = MaintenanceMountController(
            self.config(target_name="../redirect"),
            operations=operations,
        )

        with self.assertRaisesRegex(MountError, "target basename is fixed"):
            controller.ensure()

        self.assertEqual(operations.clone_calls, 0)
        self.assertEqual(operations.attach_calls, [])

    def test_runtime_root_may_be_owned_by_fixed_application_account(self) -> None:
        config = self.config()
        config = MountConfig(
            runtime_root=config.runtime_root,
            source_dir=config.source_dir,
            target_name=config.target_name,
            cleanup_dir=config.cleanup_dir,
            lock_file=config.lock_file,
            root_uid=config.root_uid,
            root_gid=config.root_gid,
            service_uid=self.uid + 10000,
            service_gid=self.gid + 10000,
            runtime_owner_uid=self.uid,
            runtime_owner_gid=self.gid,
        )
        controller = MaintenanceMountController(config, operations=FakeMountOperations(self.records, self.target_dir))

        controller._validate_runtime_root()

    def test_ensure_attaches_by_runtime_dirfd_and_is_idempotent(self) -> None:
        operations = FakeMountOperations(self.records, self.target_dir)
        controller = MaintenanceMountController(self.config(), operations=operations)
        runtime_info = self.runtime_root.stat()

        def validate_active() -> MountRecord:
            matches = self.records_for(self.target_dir)
            if len(matches) != 1:
                raise MountError("fixture expected one active mount")
            return matches[0]

        cleanup_patch, selinux_patch, records_patch, mounts_patch, fd_patch = self.patches(
            controller
        )
        with (
            cleanup_patch,
            selinux_patch,
            records_patch,
            mounts_patch,
            fd_patch,
            mock.patch.object(controller, "_validate_active", side_effect=validate_active),
        ):
            self.assertTrue(controller.ensure())
            self.assertFalse(controller.ensure())

        self.assertEqual(operations.clone_calls, 1)
        self.assertEqual(len(operations.attach_calls), 1)
        _, attached_runtime, target_name = operations.attach_calls[0]
        self.assertEqual(attached_runtime, (runtime_info.st_dev, runtime_info.st_ino))
        self.assertEqual(target_name, MAINTENANCE_TARGET_NAME)

    def test_invalid_existing_mount_options_are_refused_without_mounting(self) -> None:
        self.records.append(
            MountRecord(
                501,
                os.path.abspath(self.target_dir),
                frozenset({"rw", "nodev", "nosuid"}),
            )
        )
        operations = FakeMountOperations(self.records, self.target_dir)
        controller = MaintenanceMountController(self.config(), operations=operations)
        cleanup_patch, selinux_patch, records_patch, mounts_patch, fd_patch = self.patches(
            controller
        )

        with cleanup_patch, selinux_patch, records_patch, mounts_patch, fd_patch:
            with self.assertRaisesRegex(MountError, "mount options are unsafe"):
                controller.ensure()

        self.assertEqual(operations.clone_calls, 0)

    def test_stacked_existing_mounts_are_refused_without_mounting(self) -> None:
        target = os.path.abspath(self.target_dir)
        self.records.extend(
            [
                MountRecord(501, target, SAFE_OPTIONS),
                MountRecord(502, target, SAFE_OPTIONS),
            ]
        )
        operations = FakeMountOperations(self.records, self.target_dir)
        controller = MaintenanceMountController(self.config(), operations=operations)
        cleanup_patch, selinux_patch, records_patch, mounts_patch, fd_patch = self.patches(
            controller
        )

        with cleanup_patch, selinux_patch, records_patch, mounts_patch, fd_patch:
            with self.assertRaisesRegex(MountError, "exactly one kernel mount entry"):
                controller.ensure()

        self.assertEqual(operations.clone_calls, 0)

    def test_failed_setup_detaches_only_its_own_mount(self) -> None:
        unrelated = MountRecord(777, "/unrelated", SAFE_OPTIONS)
        operations = FakeMountOperations(
            self.records,
            self.target_dir,
            remount_error=MountError("synthetic remount failure"),
            unrelated_after_attach=unrelated,
        )
        controller = MaintenanceMountController(self.config(), operations=operations)
        cleanup_patch, selinux_patch, records_patch, mounts_patch, fd_patch = self.patches(
            controller
        )

        with cleanup_patch, selinux_patch, records_patch, mounts_patch, fd_patch:
            with self.assertRaisesRegex(MountError, "synthetic remount failure"):
                controller.ensure()

        self.assertEqual(len(operations.detach_calls), 1)
        self.assertEqual(operations.detach_calls[0], self.target_dir)
        self.assertEqual(self.records, [unrelated])

    def test_target_symlink_is_refused_without_following_or_mounting(self) -> None:
        self.target_dir.rmdir()
        outside = self.root / "outside"
        outside.mkdir(mode=0o750)
        self.target_dir.symlink_to(outside, target_is_directory=True)
        operations = FakeMountOperations(self.records, self.target_dir)
        controller = MaintenanceMountController(self.config(), operations=operations)
        cleanup_patch, selinux_patch, records_patch, mounts_patch, fd_patch = self.patches(
            controller
        )

        with cleanup_patch, selinux_patch, records_patch, mounts_patch, fd_patch:
            with self.assertRaisesRegex(MountError, "opened safely"):
                controller.ensure()

        self.assertTrue(self.target_dir.is_symlink())
        self.assertEqual(list(outside.iterdir()), [])
        self.assertEqual(operations.clone_calls, 0)

    def test_remove_unmounts_only_verified_mount_and_is_idempotent(self) -> None:
        active = MountRecord(401, os.path.abspath(self.target_dir), SAFE_OPTIONS)
        self.records.append(active)
        operations = FakeMountOperations(self.records, self.target_dir)
        controller = MaintenanceMountController(self.config(), operations=operations)
        with (
            mock.patch.object(maintenance_mount, "_validate_selinux_boundary"),
            mock.patch.object(
                maintenance_mount,
                "records_for",
                side_effect=self.records_for,
            ),
            mock.patch.object(
                maintenance_mount,
                "mount_records",
                side_effect=lambda: list(self.records),
            ),
            mock.patch.object(controller, "_validate_active", return_value=active),
        ):
            self.assertTrue(controller.remove())
            self.assertFalse(controller.remove())

        self.assertEqual(operations.detach_calls, [self.target_dir])
        self.assertEqual(self.records, [])

    def test_remove_refuses_while_maintenance_marker_exists(self) -> None:
        active = MountRecord(401, os.path.abspath(self.target_dir), SAFE_OPTIONS)
        self.records.append(active)
        (self.source_dir / "enabled").write_text("enabled\n", encoding="ascii")
        operations = FakeMountOperations(self.records, self.target_dir)
        controller = MaintenanceMountController(self.config(), operations=operations)
        with (
            mock.patch.object(maintenance_mount, "_validate_selinux_boundary"),
            mock.patch.object(
                maintenance_mount,
                "records_for",
                side_effect=self.records_for,
            ),
            mock.patch.object(controller, "_validate_active", return_value=active),
        ):
            with self.assertRaisesRegex(MountError, "marker prevents"):
                controller.remove()

        self.assertEqual(operations.detach_calls, [])
        self.assertEqual(self.records, [active])


if __name__ == "__main__":
    unittest.main()
