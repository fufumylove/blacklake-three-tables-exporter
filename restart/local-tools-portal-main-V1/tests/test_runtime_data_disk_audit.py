from __future__ import annotations

import ast
import dataclasses
import tempfile
import unittest
from pathlib import Path

from deploy.audit_runtime_data_disk import (
    CANONICAL_RUNTIME_DIR,
    FORBIDDEN_STAGING_DIR,
    AuditRequest,
    BlockDevice,
    HostFacts,
    audit_current_state,
    canonical_fstab_entry,
)
from portal_tools.q8_data.storage_guard import (
    GIB,
    evaluate_storage_headroom,
)


UUID = "67e1596a-3a6e-4715-8b06-00d45c208d8a"


def _devices(
    *,
    data_mounts: tuple[str, ...] = (str(CANONICAL_RUNTIME_DIR),),
    data_uuid: str = UUID,
    parent_size: int = 100 * GIB,
    partition_size: int = int(97.9 * GIB),
) -> tuple[BlockDevice, ...]:
    return (
        BlockDevice(
            path="/dev/vda",
            name="vda",
            device_type="disk",
            parent_path="",
            major_minor="252:0",
            size_bytes=60 * GIB,
            read_only=False,
            filesystem="",
            uuid="",
            label="",
            mount_points=(),
            child_paths=("/dev/vda3",),
        ),
        BlockDevice(
            path="/dev/vda3",
            name="vda3",
            device_type="part",
            parent_path="/dev/vda",
            major_minor="252:3",
            size_bytes=59 * GIB,
            read_only=False,
            filesystem="ext4",
            uuid="system-uuid",
            label="",
            mount_points=("/",),
            child_paths=(),
        ),
        BlockDevice(
            path="/dev/vdb",
            name="vdb",
            device_type="disk",
            parent_path="",
            major_minor="252:16",
            size_bytes=parent_size,
            read_only=False,
            filesystem="",
            uuid="",
            label="",
            mount_points=(),
            child_paths=("/dev/vdb1",),
        ),
        BlockDevice(
            path="/dev/vdb1",
            name="vdb1",
            device_type="part",
            parent_path="/dev/vdb",
            major_minor="252:17",
            size_bytes=partition_size,
            read_only=False,
            filesystem="ext4",
            uuid=data_uuid,
            label="local-tools-data",
            mount_points=data_mounts,
            child_paths=(),
        ),
    )


def _request(**overrides: object) -> AuditRequest:
    values: dict[str, object] = {
        "device": "/dev/vdb1",
        "confirm_device": "/dev/vdb1",
        "expected_uuid": UUID,
        "expected_label": "local-tools-data",
        "expected_filesystem": "ext4",
        "runtime_dir": CANONICAL_RUNTIME_DIR,
        "forbidden_staging_dir": FORBIDDEN_STAGING_DIR,
        "code_dir": Path("/opt/local-tools-portal"),
        "env_file": Path("/etc/local-tools-portal.env"),
        "fstab_file": Path("/etc/fstab"),
        "service_name": "local-tools-portal",
    }
    values.update(overrides)
    return AuditRequest(**values)


def _facts(**overrides: object) -> HostFacts:
    storage = evaluate_storage_headroom(
        total_bytes=int(97.8 * GIB),
        used_bytes=20 * GIB,
        free_bytes=77 * GIB,
    )
    values: dict[str, object] = {
        "devices": _devices(),
        "root_major_minor": "252:3",
        "process_rows": (),
        "service_state": "active",
        "storage": storage,
        "code_mount_source": "/dev/vda3",
        "configured_runtime": str(CANONICAL_RUNTIME_DIR),
        "fstab_text": (
            f"UUID={UUID} {CANONICAL_RUNTIME_DIR} ext4 "
            "defaults,nofail,nodev,nosuid 0 2\n"
        ),
        "runtime_entry_count": 12,
        "changxiang_is_dir": True,
        "changxiang_entry_count": 9,
        "forbidden_entry_count": 0,
    }
    values.update(overrides)
    return HostFacts(**values)


def _blocked_names(
    request: AuditRequest,
    facts: HostFacts,
) -> set[str]:
    _, _, checks, _ = audit_current_state(request, facts)
    return {check.name for check in checks if check.status == "block"}


class RuntimeDataDiskAuditTests(unittest.TestCase):
    def test_current_97_9_gib_disk_can_start_when_headroom_is_safe(self) -> None:
        self.assertEqual(_blocked_names(_request(), _facts()), set())

    def test_storage_guard_blocks_at_ninety_percent(self) -> None:
        storage = evaluate_storage_headroom(
            total_bytes=100 * GIB,
            used_bytes=90 * GIB,
            free_bytes=10 * GIB,
        )
        blocked = _blocked_names(_request(), _facts(storage=storage))
        self.assertIn("full_history_storage_headroom", blocked)

    def test_storage_guard_blocks_below_ten_gib_free(self) -> None:
        storage = evaluate_storage_headroom(
            total_bytes=200 * GIB,
            used_bytes=50 * GIB,
            free_bytes=10 * GIB - 1,
        )
        blocked = _blocked_names(_request(), _facts(storage=storage))
        self.assertIn("full_history_storage_headroom", blocked)

    def test_old_staging_mount_or_data_blocks_import(self) -> None:
        devices = _devices() + (
            dataclasses.replace(
                _devices()[0],
                path="/dev/loop0",
                name="loop0",
                device_type="loop",
                major_minor="7:0",
                child_paths=(),
                mount_points=(str(FORBIDDEN_STAGING_DIR),),
            ),
        )
        blocked = _blocked_names(
            _request(),
            _facts(devices=devices, forbidden_entry_count=3),
        )
        self.assertIn("staging_path_not_mounted", blocked)
        self.assertIn("staging_path_has_no_duplicate_data", blocked)

    def test_wrong_uuid_and_duplicate_fstab_mount_block_import(self) -> None:
        fstab = (
            f"UUID={UUID} {CANONICAL_RUNTIME_DIR} ext4 defaults 0 2\n"
            f"UUID={UUID} {FORBIDDEN_STAGING_DIR} ext4 defaults 0 2\n"
        )
        blocked = _blocked_names(
            _request(),
            _facts(
                devices=_devices(data_uuid="wrong"),
                fstab_text=fstab,
            ),
        )
        self.assertIn("device_uuid", blocked)
        self.assertIn("no_staging_or_duplicate_fstab_mount", blocked)

    def test_active_copy_process_blocks_second_import_copy(self) -> None:
        process = (
            "4321 rsync rsync -a "
            f"{CANONICAL_RUNTIME_DIR}/ {FORBIDDEN_STAGING_DIR}/",
        )
        blocked = _blocked_names(
            _request(),
            _facts(process_rows=process),
        )
        self.assertIn("no_active_copy", blocked)

    def test_code_mount_must_not_be_the_data_partition(self) -> None:
        blocked = _blocked_names(
            _request(),
            _facts(code_mount_source="/dev/vdb1"),
        )
        self.assertIn("code_on_system_disk", blocked)

    def test_controlled_release_symlink_checks_resolved_runtime_boundary(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            release = root / "releases" / "release-1"
            release.mkdir(parents=True)
            current = root / "current"
            current.symlink_to(release, target_is_directory=True)
            blocked = _blocked_names(
                _request(code_dir=current),
                _facts(),
            )
        self.assertNotIn("code_dir_safety", blocked)
        # Server test fixtures are intentionally on the data disk. A safe link
        # must still be rejected as a code location when its target is there.
        self.assertEqual(
            "code_outside_data_disk" in blocked,
            release.resolve().is_relative_to(CANONICAL_RUNTIME_DIR),
        )

    def test_canonical_fstab_review_entry_is_uuid_direct_mount(self) -> None:
        entry = canonical_fstab_entry(filesystem_uuid=UUID)
        self.assertTrue(entry.startswith(f"UUID={UUID} "))
        self.assertIn(f" {CANONICAL_RUNTIME_DIR} ext4 ", entry)
        self.assertNotIn(" bind", entry)

    def test_command_runner_has_only_read_only_inspection_executables(self) -> None:
        source = Path(
            "deploy/audit_runtime_data_disk.py"
        ).read_text(encoding="utf-8")
        tree = ast.parse(source)
        observed: set[str] = set()
        for node in ast.walk(tree):
            if not isinstance(node, ast.Call) or not node.args:
                continue
            if not isinstance(node.func, ast.Attribute) or node.func.attr != "run":
                continue
            argument = node.args[0]
            if (
                isinstance(argument, ast.List)
                and argument.elts
                and isinstance(argument.elts[0], ast.Constant)
                and isinstance(argument.elts[0].value, str)
            ):
                observed.add(argument.elts[0].value)
        self.assertEqual(
            observed,
            {"findmnt", "lsblk", "ps", "systemctl"},
        )


if __name__ == "__main__":
    unittest.main()
