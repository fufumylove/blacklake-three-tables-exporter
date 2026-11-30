#!/usr/bin/python3
"""Create the protected maintenance marker bind mount on supported Linux hosts.

The helper is installed into a stable root-owned path and run by a dedicated
systemd oneshot service.  It intentionally uses the file-descriptor mount API
for the attach step so a service-owned parent directory cannot redirect the
mount through a symlink or pathname swap.
"""

from __future__ import annotations

import argparse
import ctypes
import errno
import fcntl
import grp
import os
import platform
import pwd
import stat
import sys
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Iterator, Optional, Sequence


AT_FDCWD = -100
AT_EMPTY_PATH = 0x1000
OPEN_TREE_CLONE = 0x1
OPEN_TREE_CLOEXEC = getattr(os, "O_CLOEXEC", 0x80000)
MOVE_MOUNT_F_EMPTY_PATH = 0x00000004
MS_NOSUID = 0x2
MS_NODEV = 0x4
MS_NOEXEC = 0x8
MS_REMOUNT = 0x20
MS_BIND = 0x1000
MNT_DETACH = 0x2
SYS_OPEN_TREE = 428
SYS_MOVE_MOUNT = 429
REQUIRED_MOUNT_OPTIONS = frozenset({"nodev", "nosuid", "noexec"})
MAINTENANCE_TARGET_NAME = "maintenance"


class MountError(RuntimeError):
    """A secret-safe mount setup failure."""


@dataclass(frozen=True)
class MountConfig:
    runtime_root: Path
    source_dir: Path
    target_name: str
    cleanup_dir: Path
    lock_file: Path
    root_uid: int = 0
    root_gid: int = 0
    service_uid: Optional[int] = None
    service_gid: Optional[int] = None
    runtime_owner_uid: Optional[int] = None
    runtime_owner_gid: Optional[int] = None

    @property
    def target_dir(self) -> Path:
        return self.runtime_root / self.target_name


@dataclass(frozen=True)
class MountRecord:
    mount_id: int
    mount_point: str
    options: frozenset[str]


def default_config() -> MountConfig:
    try:
        service_uid = pwd.getpwnam("nginx").pw_uid
    except KeyError as exc:
        raise MountError("nginx service account is unavailable") from exc
    try:
        service_gid = grp.getgrnam("nginx").gr_gid
    except KeyError as exc:
        raise MountError("nginx service group is unavailable") from exc
    try:
        runtime_account = pwd.getpwnam("localtoolsportal")
        runtime_owner_uid = runtime_account.pw_uid
        runtime_owner_gid = runtime_account.pw_gid
    except KeyError:
        runtime_owner_uid = service_uid
        runtime_owner_gid = service_gid
    return MountConfig(
        runtime_root=Path("/var/lib/local-tools-portal"),
        source_dir=Path("/var/lib/local-tools-portal-maintenance-control"),
        target_name="maintenance",
        cleanup_dir=Path("/var/lib/local-tools-portal-maintenance-detach"),
        lock_file=Path("/run/lock/local-tools-portal-maintenance-mount.lock"),
        service_uid=service_uid,
        service_gid=service_gid,
        runtime_owner_uid=runtime_owner_uid,
        runtime_owner_gid=runtime_owner_gid,
    )


def _mountinfo_unescape(value: str) -> str:
    output = bytearray()
    index = 0
    encoded = value.encode("utf-8")
    while index < len(encoded):
        if (
            encoded[index : index + 1] == b"\\"
            and index + 3 < len(encoded)
            and all(48 <= item <= 55 for item in encoded[index + 1 : index + 4])
        ):
            output.append(int(encoded[index + 1 : index + 4], 8))
            index += 4
        else:
            output.append(encoded[index])
            index += 1
    return output.decode("utf-8")


def mount_records() -> list[MountRecord]:
    records: list[MountRecord] = []
    try:
        with open("/proc/self/mountinfo", encoding="utf-8") as handle:
            for line in handle:
                fields = line.split()
                if len(fields) <= 5:
                    continue
                records.append(
                    MountRecord(
                        mount_id=int(fields[0]),
                        mount_point=_mountinfo_unescape(fields[4]),
                        options=frozenset(fields[5].split(",")),
                    )
                )
    except (OSError, UnicodeError, ValueError) as exc:
        raise MountError("kernel mount table cannot be inspected") from exc
    return records


def records_for(path: Path) -> list[MountRecord]:
    target = os.path.abspath(os.fspath(path))
    return [record for record in mount_records() if record.mount_point == target]


def _fd_mount_id(descriptor: int) -> int:
    try:
        with open(f"/proc/self/fdinfo/{descriptor}", encoding="ascii") as handle:
            for line in handle:
                if line.startswith("mnt_id:"):
                    return int(line.split(":", 1)[1].strip())
    except (OSError, UnicodeError, ValueError) as exc:
        raise MountError("attached maintenance mount ID cannot be inspected") from exc
    raise MountError("attached maintenance mount ID is unavailable")


def _lstat_directory(
    path: Path,
    *,
    owner_uid: Optional[int] = None,
    owner_gid: Optional[int] = None,
    exact_mode: Optional[int] = None,
) -> os.stat_result:
    try:
        info = path.lstat()
    except OSError as exc:
        raise MountError("required maintenance mount directory is unavailable") from exc
    if stat.S_ISLNK(info.st_mode) or not stat.S_ISDIR(info.st_mode):
        raise MountError("maintenance mount directory type is unsafe")
    if owner_uid is not None and info.st_uid != owner_uid:
        raise MountError("maintenance mount directory owner is unsafe")
    if owner_gid is not None and info.st_gid != owner_gid:
        raise MountError("maintenance mount directory group is unsafe")
    if exact_mode is not None and stat.S_IMODE(info.st_mode) != exact_mode:
        raise MountError("maintenance mount directory mode is unsafe")
    if info.st_mode & stat.S_IWOTH:
        raise MountError("maintenance mount directory is world-writable")
    return info


def _open_directory(path: Path) -> int:
    flags = os.O_RDONLY
    if hasattr(os, "O_DIRECTORY"):
        flags |= os.O_DIRECTORY
    if hasattr(os, "O_NOFOLLOW"):
        flags |= os.O_NOFOLLOW
    if hasattr(os, "O_CLOEXEC"):
        flags |= os.O_CLOEXEC
    try:
        descriptor = os.open(path, flags)
    except OSError as exc:
        raise MountError("maintenance mount directory cannot be opened safely") from exc
    try:
        opened = os.fstat(descriptor)
        path_info = path.lstat()
        if (
            not stat.S_ISDIR(opened.st_mode)
            or stat.S_ISLNK(path_info.st_mode)
            or (opened.st_dev, opened.st_ino)
            != (path_info.st_dev, path_info.st_ino)
        ):
            raise MountError("maintenance mount directory changed while opening")
        return descriptor
    except BaseException:
        os.close(descriptor)
        raise


def _ensure_root_directory(path: Path, *, mode: int) -> None:
    parent = _lstat_directory(path.parent, owner_uid=0)
    if parent.st_mode & (stat.S_IWGRP | stat.S_IWOTH):
        raise MountError("maintenance mount parent permissions are unsafe")
    try:
        path.mkdir(mode=mode)
        created = path.lstat()
        os.chown(path, 0, 0)
        os.chmod(path, mode)
        if not stat.S_ISDIR(created.st_mode):
            raise MountError("maintenance mount directory creation was unsafe")
    except FileExistsError:
        pass
    except OSError as exc:
        raise MountError("maintenance mount directory could not be created") from exc
    _lstat_directory(path, owner_uid=0, owner_gid=0, exact_mode=mode)


def _validate_selinux_boundary() -> None:
    enforce = Path("/sys/fs/selinux/enforce")
    try:
        if enforce.is_file() and enforce.read_text(encoding="ascii").strip() == "1":
            raise MountError("SELinux enforcing requires an explicit maintenance policy")
    except OSError as exc:
        raise MountError("SELinux state cannot be inspected safely") from exc


class LinuxMountOperations:
    def __init__(self) -> None:
        if not sys.platform.startswith("linux") or platform.machine() not in {
            "x86_64",
            "aarch64",
        }:
            raise MountError("maintenance mount requires supported Linux mount syscalls")
        self.libc = ctypes.CDLL(None, use_errno=True)
        self.syscall = self.libc.syscall
        self.syscall.restype = ctypes.c_long
        self.mount = self.libc.mount
        self.mount.argtypes = (
            ctypes.c_char_p,
            ctypes.c_char_p,
            ctypes.c_char_p,
            ctypes.c_ulong,
            ctypes.c_void_p,
        )
        self.mount.restype = ctypes.c_int
        self.umount2 = self.libc.umount2
        self.umount2.argtypes = (ctypes.c_char_p, ctypes.c_int)
        self.umount2.restype = ctypes.c_int

    @staticmethod
    def _error(message: str) -> MountError:
        number = ctypes.get_errno()
        return MountError(f"{message}: {os.strerror(number)}")

    def clone(self, source_descriptor: int) -> int:
        result = self.syscall(
            SYS_OPEN_TREE,
            source_descriptor,
            b"",
            AT_EMPTY_PATH | OPEN_TREE_CLONE | OPEN_TREE_CLOEXEC,
        )
        if result < 0:
            raise self._error("detached maintenance bind mount could not be created")
        return int(result)

    def attach(
        self,
        mount_descriptor: int,
        runtime_descriptor: int,
        target_name: str,
    ) -> None:
        if target_name != MAINTENANCE_TARGET_NAME:
            raise MountError("maintenance mount target basename is fixed")
        result = self.syscall(
            SYS_MOVE_MOUNT,
            mount_descriptor,
            b"",
            runtime_descriptor,
            os.fsencode(target_name),
            MOVE_MOUNT_F_EMPTY_PATH,
        )
        if result < 0:
            raise self._error("detached maintenance bind mount could not be attached")

    def remount(self, target: Path) -> None:
        flags = MS_BIND | MS_REMOUNT | MS_NODEV | MS_NOSUID | MS_NOEXEC
        if self.mount(None, os.fsencode(target), None, flags, None) != 0:
            raise self._error("maintenance bind mount options could not be applied")

    def detach(self, target: Path) -> None:
        if target.name != MAINTENANCE_TARGET_NAME or not target.is_absolute():
            raise MountError("maintenance mount detach target is unsafe")
        if self.umount2(os.fsencode(target), MNT_DETACH) != 0:
            raise self._error("invalid maintenance mount could not be detached")


class MaintenanceMountController:
    def __init__(
        self,
        config: MountConfig,
        *,
        operations: Optional[LinuxMountOperations] = None,
    ) -> None:
        self.config = config
        self.operations = operations

    def _validate_target_name(self) -> None:
        if self.config.target_name != MAINTENANCE_TARGET_NAME:
            raise MountError("maintenance mount target basename is fixed")

    def _operations(self) -> LinuxMountOperations:
        if self.operations is None:
            self.operations = LinuxMountOperations()
        return self.operations

    def _validate_runtime_root(self) -> None:
        info = _lstat_directory(self.config.runtime_root)
        allowed_uids = {
            self.config.root_uid,
            self.config.service_uid,
            self.config.runtime_owner_uid,
        }
        allowed_gids = {
            self.config.root_gid,
            self.config.service_gid,
            self.config.runtime_owner_gid,
        }
        if info.st_uid not in allowed_uids or info.st_gid not in allowed_gids:
            raise MountError("runtime root ownership is unsafe")
        if info.st_mode & stat.S_IWOTH:
            raise MountError("runtime root permissions are unsafe")

    def _validate_source(self) -> os.stat_result:
        return _lstat_directory(
            self.config.source_dir,
            owner_uid=self.config.root_uid,
            owner_gid=self.config.service_gid,
            exact_mode=0o750,
        )

    def _prepare_cleanup_dir(self) -> None:
        _ensure_root_directory(self.config.cleanup_dir, mode=0o700)
        if records_for(self.config.cleanup_dir):
            raise MountError("maintenance cleanup directory is unexpectedly mounted")
        try:
            if any(self.config.cleanup_dir.iterdir()):
                raise MountError("maintenance cleanup directory is not empty")
        except OSError as exc:
            raise MountError("maintenance cleanup directory cannot be inspected") from exc

    def _open_target(self) -> tuple[int, int]:
        self._validate_target_name()
        self._validate_runtime_root()
        runtime_descriptor = _open_directory(self.config.runtime_root)
        flags = os.O_RDONLY
        if hasattr(os, "O_DIRECTORY"):
            flags |= os.O_DIRECTORY
        if hasattr(os, "O_NOFOLLOW"):
            flags |= os.O_NOFOLLOW
        if hasattr(os, "O_CLOEXEC"):
            flags |= os.O_CLOEXEC
        created = False
        try:
            try:
                os.mkdir(
                    self.config.target_name,
                    mode=0o700,
                    dir_fd=runtime_descriptor,
                )
                created = True
            except FileExistsError:
                pass
            target_descriptor = os.open(
                self.config.target_name,
                flags,
                dir_fd=runtime_descriptor,
            )
        except OSError as exc:
            os.close(runtime_descriptor)
            raise MountError("maintenance mountpoint could not be opened safely") from exc
        try:
            if created:
                os.fchown(
                    target_descriptor,
                    self.config.root_uid,
                    self.config.service_gid,
                )
                os.fchmod(target_descriptor, 0o750)
            opened = os.fstat(target_descriptor)
            named = os.stat(
                self.config.target_name,
                dir_fd=runtime_descriptor,
                follow_symlinks=False,
            )
            if (
                not stat.S_ISDIR(opened.st_mode)
                or stat.S_ISLNK(named.st_mode)
                or (opened.st_dev, opened.st_ino) != (named.st_dev, named.st_ino)
                or opened.st_uid != self.config.root_uid
                or opened.st_gid != self.config.service_gid
                or stat.S_IMODE(opened.st_mode) != 0o750
            ):
                raise MountError("maintenance mountpoint changed during setup")
            if os.listdir(target_descriptor):
                raise MountError("unmounted maintenance mountpoint is not empty")
            return runtime_descriptor, target_descriptor
        except BaseException:
            os.close(target_descriptor)
            os.close(runtime_descriptor)
            raise

    def _validate_active(self) -> MountRecord:
        self._validate_target_name()
        matches = records_for(self.config.target_dir)
        if len(matches) != 1:
            raise MountError("maintenance mount must have exactly one kernel mount entry")
        record = matches[0]
        if not REQUIRED_MOUNT_OPTIONS.issubset(record.options):
            raise MountError("maintenance mount options are unsafe")
        source = self._validate_source()
        runtime_descriptor = _open_directory(self.config.runtime_root)
        flags = os.O_RDONLY
        if hasattr(os, "O_DIRECTORY"):
            flags |= os.O_DIRECTORY
        if hasattr(os, "O_NOFOLLOW"):
            flags |= os.O_NOFOLLOW
        if hasattr(os, "O_CLOEXEC"):
            flags |= os.O_CLOEXEC
        try:
            target_descriptor = os.open(
                self.config.target_name,
                flags,
                dir_fd=runtime_descriptor,
            )
        except OSError as exc:
            os.close(runtime_descriptor)
            raise MountError("maintenance mount target cannot be inspected") from exc
        try:
            target = os.fstat(target_descriptor)
            named = os.stat(
                self.config.target_name,
                dir_fd=runtime_descriptor,
                follow_symlinks=False,
            )
            if (
                not stat.S_ISDIR(target.st_mode)
                or stat.S_ISLNK(named.st_mode)
                or (target.st_dev, target.st_ino) != (named.st_dev, named.st_ino)
            ):
                raise MountError("maintenance mount target changed during inspection")
            if (source.st_dev, source.st_ino) != (target.st_dev, target.st_ino):
                raise MountError("maintenance mount source does not match target")
            if (
                target.st_uid != self.config.root_uid
                or target.st_gid != self.config.service_gid
                or stat.S_IMODE(target.st_mode) != 0o750
            ):
                raise MountError("maintenance mount target permissions are unsafe")
        except OSError as exc:
            raise MountError("maintenance mount target cannot be inspected") from exc
        finally:
            os.close(target_descriptor)
            os.close(runtime_descriptor)
        return record

    def status(self) -> MountRecord:
        self._validate_target_name()
        self._validate_runtime_root()
        _validate_selinux_boundary()
        return self._validate_active()

    def remove(self) -> bool:
        """Remove only the verified fixed mount while no marker is enabled."""

        self._validate_target_name()
        self._validate_runtime_root()
        _validate_selinux_boundary()
        existing = records_for(self.config.target_dir)
        if not existing:
            return False
        active = self._validate_active()
        marker = self.config.source_dir / "enabled"
        try:
            marker.lstat()
        except FileNotFoundError:
            pass
        except OSError as exc:
            raise MountError("maintenance marker state cannot be inspected") from exc
        else:
            raise MountError("enabled maintenance marker prevents mount removal")
        self._operations().detach(self.config.target_dir)
        if any(record.mount_id == active.mount_id for record in mount_records()):
            raise MountError("removed maintenance mount is still present")
        return True

    def ensure(self) -> bool:
        self._validate_target_name()
        self._validate_runtime_root()
        _validate_selinux_boundary()
        self._validate_source()
        self._prepare_cleanup_dir()
        existing = records_for(self.config.target_dir)
        if existing:
            self._validate_active()
            return False

        runtime_descriptor, target_descriptor = self._open_target()
        source_descriptor = _open_directory(self.config.source_dir)
        mount_descriptor = -1
        attached_mount_id: Optional[int] = None
        attached = False
        operations = self._operations()
        try:
            mount_descriptor = operations.clone(source_descriptor)
            attached_mount_id = _fd_mount_id(mount_descriptor)
            operations.attach(
                mount_descriptor,
                runtime_descriptor,
                self.config.target_name,
            )
            attached = True
            matches = records_for(self.config.target_dir)
            if len(matches) != 1 or matches[0].mount_id != attached_mount_id:
                raise MountError("maintenance mountpoint changed during attach")
            operations.remount(self.config.target_dir)
            active = self._validate_active()
            if active.mount_id != attached_mount_id:
                raise MountError("maintenance mount ID changed during setup")
            return True
        except BaseException as setup_error:
            if attached:
                try:
                    matches = records_for(self.config.target_dir)
                    if (
                        attached_mount_id is None
                        or len(matches) != 1
                        or matches[0].mount_id != attached_mount_id
                    ):
                        raise MountError(
                            "failed maintenance mount ID changed before cleanup"
                        )
                    operations.detach(self.config.target_dir)
                    current_records = mount_records()
                    if attached_mount_id is None or any(
                        record.mount_id == attached_mount_id
                        for record in current_records
                    ):
                        raise MountError("detached maintenance mount is still present")
                except MountError as cleanup_error:
                    raise MountError(
                        "CRITICAL: failed maintenance mount could not be cleaned up"
                    ) from cleanup_error
            raise setup_error
        finally:
            if mount_descriptor >= 0:
                os.close(mount_descriptor)
            os.close(source_descriptor)
            os.close(target_descriptor)
            os.close(runtime_descriptor)

    @contextmanager
    def lock(self) -> Iterator[None]:
        parent = _lstat_directory(
            self.config.lock_file.parent,
            owner_uid=self.config.root_uid,
        )
        if parent.st_mode & (stat.S_IWGRP | stat.S_IWOTH):
            raise MountError("maintenance mount lock parent permissions are unsafe")
        flags = os.O_RDWR | os.O_CREAT | os.O_NONBLOCK
        if hasattr(os, "O_NOFOLLOW"):
            flags |= os.O_NOFOLLOW
        if hasattr(os, "O_CLOEXEC"):
            flags |= os.O_CLOEXEC
        try:
            descriptor = os.open(self.config.lock_file, flags, 0o640)
        except OSError as exc:
            raise MountError("maintenance mount lock cannot be opened safely") from exc
        try:
            opened = os.fstat(descriptor)
            path_info = self.config.lock_file.lstat()
            if (
                not stat.S_ISREG(opened.st_mode)
                or opened.st_nlink != 1
                or stat.S_ISLNK(path_info.st_mode)
                or (opened.st_dev, opened.st_ino)
                != (path_info.st_dev, path_info.st_ino)
                or opened.st_uid != self.config.root_uid
                or opened.st_mode & (stat.S_IWGRP | stat.S_IWOTH)
            ):
                raise MountError("maintenance mount lock is unsafe")
            try:
                fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except OSError as exc:
                if exc.errno in {errno.EACCES, errno.EAGAIN}:
                    raise MountError("another maintenance mount operation is active") from exc
                raise
            yield
        finally:
            try:
                fcntl.flock(descriptor, fcntl.LOCK_UN)
            except OSError:
                pass
            os.close(descriptor)


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="工具站维护标记安全挂载助手。")
    parser.add_argument("command", choices=("ensure", "status", "remove"))
    return parser


def main(argv: Optional[Sequence[str]] = None) -> int:
    args = _build_parser().parse_args(argv)
    try:
        if os.geteuid() != 0:
            raise MountError("maintenance mount helper must run as root")
        controller = MaintenanceMountController(default_config())
        with controller.lock():
            if args.command == "ensure":
                changed = controller.ensure()
                print(f"maintenance_mount={'created' if changed else 'ready'}")
            elif args.command == "status":
                record = controller.status()
                print(f"maintenance_mount=ready mount_id={record.mount_id}")
            else:
                changed = controller.remove()
                print(f"maintenance_mount={'removed' if changed else 'absent'}")
        return 0
    except (MountError, OSError) as exc:
        print(f"maintenance mount refused: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
