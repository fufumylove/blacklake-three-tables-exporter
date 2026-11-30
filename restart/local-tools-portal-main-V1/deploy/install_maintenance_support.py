#!/usr/bin/env python3
"""Install the stable maintenance page and managed Nginx config safely."""

from __future__ import annotations

import argparse
import datetime as dt
import hashlib
import hmac
import os
import re
import stat
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Optional, Sequence

try:
    from deploy.maintenance_mode import (
        MaintenanceController,
        MaintenanceError,
        _default_config,
        _read_regular_file,
        _validate_directory,
        _validate_regular_file,
        validate_nginx_configuration_text,
    )
except ModuleNotFoundError:  # Direct execution from the deploy directory.
    from maintenance_mode import (  # type: ignore[no-redef]
        MaintenanceController,
        MaintenanceError,
        _default_config,
        _read_regular_file,
        _validate_directory,
        _validate_regular_file,
        validate_nginx_configuration_text,
    )


SHA256_HEX_PATTERN = re.compile(r"\A[0-9a-f]{64}\Z")


def _validated_sha256(value: str) -> str:
    if not SHA256_HEX_PATTERN.fullmatch(value):
        raise MaintenanceError("expected active Nginx SHA-256 has an invalid format")
    return value


@dataclass(frozen=True)
class NginxInstallConfig:
    target_config: Path
    backup_dir: Path
    mount_service_path: Path
    mount_service_name: str
    mount_helper_source: Path
    mount_helper_target: Path
    nginx_binary: Path
    systemctl_binary: Path
    system_python: Path
    root_uid: int = 0
    root_gid: int = 0


@dataclass(frozen=True)
class _ManagedFileSnapshot:
    payload: Optional[bytes]
    mode: Optional[int]


@dataclass(frozen=True)
class _MountSupportSnapshot:
    helper: _ManagedFileSnapshot
    service: _ManagedFileSnapshot
    enabled: bool
    active: bool


def _default_install_config() -> NginxInstallConfig:
    script_dir = Path(__file__).resolve().parent
    return NginxInstallConfig(
        target_config=Path("/etc/nginx/conf.d/local-tools-portal.conf"),
        backup_dir=Path("/etc/nginx/local-tools-portal-backups"),
        mount_service_path=Path(
            "/etc/systemd/system/local-tools-portal-maintenance-mount.service"
        ),
        mount_service_name="local-tools-portal-maintenance-mount.service",
        mount_helper_source=script_dir / "maintenance_mount.py",
        mount_helper_target=Path(
            "/usr/local/libexec/local-tools-portal-maintenance-mount.py"
        ),
        nginx_binary=Path("/usr/sbin/nginx"),
        systemctl_binary=Path("/usr/bin/systemctl"),
        system_python=Path("/usr/bin/python3"),
    )


class MaintenanceSupportInstaller:
    def __init__(
        self,
        controller: MaintenanceController,
        config: NginxInstallConfig,
        *,
        expected_original_sha256: str,
        command_runner: Callable[..., subprocess.CompletedProcess[str]] = subprocess.run,
        now: Callable[[], dt.datetime] = lambda: dt.datetime.now(dt.timezone.utc),
    ) -> None:
        self.controller = controller
        self.config = config
        self.expected_original_sha256 = _validated_sha256(
            expected_original_sha256
        )
        self.command_runner = command_runner
        self.now = now

    def _run_quiet(self, command: Sequence[str]) -> subprocess.CompletedProcess[str]:
        try:
            return self.command_runner(
                list(command),
                check=False,
                capture_output=True,
                text=True,
                timeout=30,
            )
        except (OSError, subprocess.SubprocessError) as exc:
            raise MaintenanceError("Nginx installation command could not run") from exc

    def _ensure_backup_dir(self) -> None:
        try:
            self.config.backup_dir.mkdir(mode=0o700)
            created = self.config.backup_dir.lstat()
            if (created.st_uid, created.st_gid) != (
                self.config.root_uid,
                self.config.root_gid,
            ):
                os.chown(
                    self.config.backup_dir,
                    self.config.root_uid,
                    self.config.root_gid,
                )
            os.chmod(self.config.backup_dir, 0o700)
        except FileExistsError:
            pass
        except OSError as exc:
            raise MaintenanceError("Nginx backup directory could not be created safely") from exc
        _validate_directory(
            self.config.backup_dir,
            owner_uid=self.config.root_uid,
            owner_gid=self.config.root_gid,
            exact_mode=0o700,
        )

    def _backup_path(self) -> Path:
        timestamp = self.now().astimezone(dt.timezone.utc).strftime("%Y%m%dT%H%M%SZ")
        return self.config.backup_dir / (
            f"local-tools-portal.conf.backup-{timestamp}-{os.getpid()}"
        )

    def _atomic_write(self, destination: Path, payload: bytes, *, mode: int) -> None:
        parent = destination.parent
        temp = parent / f".{destination.name}.tmp-{os.getpid()}-{os.urandom(8).hex()}"
        descriptor = -1
        flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL
        if hasattr(os, "O_NOFOLLOW"):
            flags |= os.O_NOFOLLOW
        try:
            descriptor = os.open(temp, flags, mode)
            os.fchmod(descriptor, mode)
            created = os.fstat(descriptor)
            if (created.st_uid, created.st_gid) != (
                self.config.root_uid,
                self.config.root_gid,
            ):
                os.fchown(descriptor, self.config.root_uid, self.config.root_gid)
            view = memoryview(payload)
            while view:
                written = os.write(descriptor, view)
                if written <= 0:
                    raise MaintenanceError("Nginx config write did not complete")
                view = view[written:]
            os.fsync(descriptor)
            os.close(descriptor)
            descriptor = -1
            os.replace(temp, destination)
            self.controller._fsync_directory(parent)
        except OSError as exc:
            raise MaintenanceError("Nginx config could not be installed atomically") from exc
        finally:
            if descriptor >= 0:
                os.close(descriptor)
            try:
                temp.unlink()
            except FileNotFoundError:
                pass

    def _write_backup(self, payload: bytes) -> Path:
        self._ensure_backup_dir()
        backup = self._backup_path()
        if backup.exists() or backup.is_symlink():
            raise MaintenanceError("Nginx backup path already exists")
        self._atomic_write(backup, payload, mode=0o600)
        _validate_regular_file(
            backup,
            owner_uid=self.config.root_uid,
            owner_gid=self.config.root_gid,
            exact_mode=0o600,
            max_size=2 * 1024 * 1024,
        )
        return backup

    def _mount_service_payload(self) -> bytes:
        return (
            "# Managed by local-tools-portal maintenance support v1\n"
            "[Unit]\n"
            "Description=Protected local-tools-portal maintenance marker mount\n"
            "After=local-fs.target\n"
            "Before=nginx.service local-tools-portal.service\n"
            "RequiresMountsFor=/var/lib/local-tools-portal\n"
            "\n"
            "[Service]\n"
            "Type=oneshot\n"
            f"ExecStart={self.config.system_python} "
            f"{self.config.mount_helper_target} ensure\n"
            "RemainAfterExit=yes\n"
            "\n"
            "[Install]\n"
            "WantedBy=multi-user.target\n"
            "RequiredBy=nginx.service local-tools-portal.service\n"
        ).encode("utf-8")

    def _mount_helper_payload(self) -> bytes:
        helper = _read_regular_file(
            self.config.mount_helper_source,
            max_size=512 * 1024,
        )
        required = (
            b"/var/lib/local-tools-portal-maintenance-control",
            b"runtime_root=Path(\"/var/lib/local-tools-portal\")",
            b"target_name=\"maintenance\"",
            b"SYS_OPEN_TREE = 428",
            b"SYS_MOVE_MOUNT = 429",
        )
        environment_token = b"os." + b"environ"
        if any(item not in helper for item in required) or environment_token in helper:
            raise MaintenanceError("maintenance mount helper source is unsafe")
        return helper

    def _ensure_root_directory(self, path: Path, *, mode: int) -> None:
        parent_info = _validate_directory(
            path.parent,
            owner_uid=self.config.root_uid,
        )
        if parent_info.st_mode & (stat.S_IWGRP | stat.S_IWOTH):
            raise MaintenanceError("maintenance support parent permissions are unsafe")
        try:
            path.mkdir(mode=mode)
            os.chown(path, self.config.root_uid, self.config.root_gid)
            os.chmod(path, mode)
        except FileExistsError:
            pass
        except OSError as exc:
            raise MaintenanceError("maintenance support directory could not be created") from exc
        _validate_directory(
            path,
            owner_uid=self.config.root_uid,
            owner_gid=self.config.root_gid,
            exact_mode=mode,
        )

    def _install_mount_helper(self, helper: bytes) -> None:
        self._ensure_root_directory(
            self.config.mount_helper_target.parent,
            mode=0o755,
        )
        if (
            self.config.mount_helper_target.exists()
            or self.config.mount_helper_target.is_symlink()
        ):
            _validate_regular_file(
                self.config.mount_helper_target,
                owner_uid=self.config.root_uid,
                owner_gid=self.config.root_gid,
                exact_mode=0o755,
                max_size=512 * 1024,
            )
            if _read_regular_file(
                self.config.mount_helper_target,
                max_size=512 * 1024,
            ) == helper:
                return
        self._atomic_write(self.config.mount_helper_target, helper, mode=0o755)
        _validate_regular_file(
            self.config.mount_helper_target,
            owner_uid=self.config.root_uid,
            owner_gid=self.config.root_gid,
            exact_mode=0o755,
            max_size=512 * 1024,
        )

    def _install_mount_service(self, payload: bytes) -> None:
        if (
            self.config.mount_service_path.exists()
            or self.config.mount_service_path.is_symlink()
        ):
            _validate_regular_file(
                self.config.mount_service_path,
                owner_uid=self.config.root_uid,
                owner_gid=self.config.root_gid,
                exact_mode=0o644,
                max_size=64 * 1024,
            )
            current = _read_regular_file(
                self.config.mount_service_path,
                max_size=64 * 1024,
            )
            if current == payload:
                return
            if not current.startswith(
                b"# Managed by local-tools-portal maintenance support v1\n"
            ):
                raise MaintenanceError("existing maintenance mount service is unmanaged")
        self._atomic_write(self.config.mount_service_path, payload, mode=0o644)

    def _snapshot_managed_file(
        self,
        path: Path,
        *,
        mode: int,
        max_size: int,
    ) -> _ManagedFileSnapshot:
        if not path.exists() and not path.is_symlink():
            return _ManagedFileSnapshot(payload=None, mode=None)
        info = _validate_regular_file(
            path,
            owner_uid=self.config.root_uid,
            owner_gid=self.config.root_gid,
            exact_mode=mode,
            max_size=max_size,
        )
        payload = _read_regular_file(path, max_size=max_size)
        try:
            after = path.lstat()
        except OSError as exc:
            raise MaintenanceError(
                "maintenance support file changed while being snapshotted"
            ) from exc
        if (after.st_dev, after.st_ino) != (info.st_dev, info.st_ino):
            raise MaintenanceError(
                "maintenance support file changed while being snapshotted"
            )
        return _ManagedFileSnapshot(
            payload=payload,
            mode=stat.S_IMODE(info.st_mode),
        )

    def _snapshot_mount_support(self) -> _MountSupportSnapshot:
        helper = self._snapshot_managed_file(
            self.config.mount_helper_target,
            mode=0o755,
            max_size=512 * 1024,
        )
        service = self._snapshot_managed_file(
            self.config.mount_service_path,
            mode=0o644,
            max_size=64 * 1024,
        )
        if service.payload is not None and not service.payload.startswith(
            b"# Managed by local-tools-portal maintenance support v1\n"
        ):
            raise MaintenanceError("existing maintenance mount service is unmanaged")
        enabled = self._run_quiet(
            (
                str(self.config.systemctl_binary),
                "is-enabled",
                "--quiet",
                self.config.mount_service_name,
            )
        ).returncode == 0
        active = self._run_quiet(
            (
                str(self.config.systemctl_binary),
                "is-active",
                "--quiet",
                self.config.mount_service_name,
            )
        ).returncode == 0
        if service.payload is None and (enabled or active):
            raise MaintenanceError(
                "maintenance mount systemd state has no safe service file"
            )
        return _MountSupportSnapshot(
            helper=helper,
            service=service,
            enabled=enabled,
            active=active,
        )

    def _restore_managed_file(
        self,
        path: Path,
        snapshot: _ManagedFileSnapshot,
        *,
        installed_payload: bytes,
        installed_mode: int,
        max_size: int,
    ) -> None:
        if snapshot.payload is not None:
            if snapshot.mode is None:
                raise MaintenanceError("maintenance support snapshot mode is unavailable")
            self._atomic_write(path, snapshot.payload, mode=snapshot.mode)
            _validate_regular_file(
                path,
                owner_uid=self.config.root_uid,
                owner_gid=self.config.root_gid,
                exact_mode=snapshot.mode,
                max_size=max_size,
            )
            if _read_regular_file(path, max_size=max_size) != snapshot.payload:
                raise MaintenanceError("maintenance support file restoration was incomplete")
            return

        if not path.exists() and not path.is_symlink():
            return
        info = _validate_regular_file(
            path,
            owner_uid=self.config.root_uid,
            owner_gid=self.config.root_gid,
            exact_mode=installed_mode,
            max_size=max_size,
        )
        if _read_regular_file(path, max_size=max_size) != installed_payload:
            raise MaintenanceError(
                "new maintenance support file changed before rollback"
            )
        try:
            after = path.lstat()
            if (after.st_dev, after.st_ino) != (info.st_dev, info.st_ino):
                raise MaintenanceError(
                    "new maintenance support file changed before rollback"
                )
            path.unlink()
            self.controller._fsync_directory(path.parent)
        except OSError as exc:
            raise MaintenanceError(
                "new maintenance support file could not be removed"
            ) from exc

    def _require_command(self, command: Sequence[str], message: str) -> None:
        try:
            result = self._run_quiet(command)
        except MaintenanceError as exc:
            raise MaintenanceError(message) from exc
        if result.returncode != 0:
            raise MaintenanceError(message)

    def _restore_mount_support(
        self,
        snapshot: _MountSupportSnapshot,
        *,
        helper_payload: bytes,
        service_payload: bytes,
    ) -> None:
        systemctl = str(self.config.systemctl_binary)
        service = self.config.mount_service_name
        current_enabled = self._run_quiet(
            (systemctl, "is-enabled", "--quiet", service)
        ).returncode == 0
        current_active = self._run_quiet(
            (systemctl, "is-active", "--quiet", service)
        ).returncode == 0
        if current_enabled and not snapshot.enabled:
            self._require_command(
                (systemctl, "disable", service),
                "failed maintenance mount service could not be disabled",
            )
        if current_active and not snapshot.active:
            self._require_command(
                (
                    str(self.config.system_python),
                    str(self.config.mount_helper_target),
                    "remove",
                ),
                "failed maintenance mount could not be removed",
            )
            self._require_command(
                (systemctl, "stop", service),
                "failed maintenance mount service could not be stopped",
            )

        self._restore_managed_file(
            self.config.mount_helper_target,
            snapshot.helper,
            installed_payload=helper_payload,
            installed_mode=0o755,
            max_size=512 * 1024,
        )
        self._restore_managed_file(
            self.config.mount_service_path,
            snapshot.service,
            installed_payload=service_payload,
            installed_mode=0o644,
            max_size=64 * 1024,
        )
        self._require_command(
            (systemctl, "daemon-reload"),
            "systemd could not reload the restored maintenance mount service",
        )
        if snapshot.enabled:
            self._require_command(
                (systemctl, "enable", service),
                "restored maintenance mount service could not be enabled",
            )
        if snapshot.active:
            active_now = self._run_quiet(
                (systemctl, "is-active", "--quiet", service)
            ).returncode == 0
            if not active_now:
                self._require_command(
                    (systemctl, "start", service),
                    "restored maintenance mount service could not be started",
                )

        enabled = self._run_quiet(
            (systemctl, "is-enabled", "--quiet", service)
        ).returncode == 0
        active = self._run_quiet(
            (systemctl, "is-active", "--quiet", service)
        ).returncode == 0
        if enabled != snapshot.enabled or active != snapshot.active:
            raise MaintenanceError(
                "restored maintenance mount systemd state did not match its snapshot"
            )

    def _ensure_control_mount(self) -> None:
        unit_parent = self.config.mount_service_path.parent
        parent_info = _validate_directory(
            unit_parent,
            owner_uid=self.config.root_uid,
            owner_gid=self.config.root_gid,
        )
        if parent_info.st_mode & (stat.S_IWGRP | stat.S_IWOTH):
            raise MaintenanceError("systemd unit directory permissions are unsafe")
        helper_payload = self._mount_helper_payload()
        service_payload = self._mount_service_payload()
        snapshot = self._snapshot_mount_support()
        self.controller.prepare_control_directories()
        try:
            self._install_mount_helper(helper_payload)
            self._install_mount_service(service_payload)
            daemon_reload = self._run_quiet(
                (str(self.config.systemctl_binary), "daemon-reload")
            )
            if daemon_reload.returncode != 0:
                raise MaintenanceError(
                    "systemd could not load the maintenance mount service"
                )
            active_before = self._run_quiet(
                (
                    str(self.config.systemctl_binary),
                    "is-active",
                    "--quiet",
                    self.config.mount_service_name,
                )
            ).returncode == 0
            if not active_before:
                start_mount = self._run_quiet(
                    (
                        str(self.config.systemctl_binary),
                        "start",
                        self.config.mount_service_name,
                    )
                )
                if start_mount.returncode != 0:
                    raise MaintenanceError(
                        "protected maintenance mount could not be started"
                    )
            active_state = self._run_quiet(
                (
                    str(self.config.systemctl_binary),
                    "is-active",
                    "--quiet",
                    self.config.mount_service_name,
                )
            )
            if active_state.returncode != 0:
                raise MaintenanceError("protected maintenance mount is not active")
            helper_status = self._run_quiet(
                (
                    str(self.config.system_python),
                    str(self.config.mount_helper_target),
                    "status",
                )
            )
            if helper_status.returncode != 0:
                raise MaintenanceError("stable maintenance mount helper rejected status")
            self.controller._validate_control_dir()
            enable_mount = self._run_quiet(
                (
                    str(self.config.systemctl_binary),
                    "enable",
                    self.config.mount_service_name,
                )
            )
            if enable_mount.returncode != 0:
                raise MaintenanceError(
                    "protected maintenance mount could not be enabled"
                )
            enabled_state = self._run_quiet(
                (
                    str(self.config.systemctl_binary),
                    "is-enabled",
                    "--quiet",
                    self.config.mount_service_name,
                )
            )
            if enabled_state.returncode != 0:
                raise MaintenanceError(
                    "protected maintenance mount is not persistent"
                )
        except BaseException:
            try:
                self._restore_mount_support(
                    snapshot,
                    helper_payload=helper_payload,
                    service_payload=service_payload,
                )
            except BaseException as restore_error:
                raise MaintenanceError(
                    "CRITICAL: maintenance mount support pre-state could not be restored"
                ) from restore_error
            raise

    def _restore(self, original: bytes, *, mode: int) -> None:
        self._atomic_write(self.config.target_config, original, mode=mode)
        syntax = self._run_quiet((str(self.config.nginx_binary), "-t"))
        if syntax.returncode != 0:
            raise MaintenanceError("CRITICAL: original Nginx config could not be restored")

    def _restore_after_candidate(
        self,
        original: bytes,
        *,
        mode: int,
        reload_required: bool,
    ) -> None:
        try:
            self._restore(original, mode=mode)
        except MaintenanceError as exc:
            raise MaintenanceError(
                "CRITICAL: original Nginx config could not be restored"
            ) from exc
        if not reload_required:
            return
        try:
            restored_reload = self._run_quiet(
                (str(self.config.systemctl_binary), "reload", "nginx")
            )
        except MaintenanceError as exc:
            raise MaintenanceError(
                "CRITICAL: original Nginx config was restored but reload status is unknown"
            ) from exc
        if restored_reload.returncode != 0:
            raise MaintenanceError(
                "CRITICAL: original Nginx config was restored but could not be reloaded"
            )

    def install(self, candidate_config: Path) -> Path:
        if not candidate_config.is_absolute():
            raise MaintenanceError("candidate Nginx config path must be absolute")
        candidate = _read_regular_file(candidate_config, max_size=2 * 1024 * 1024)
        try:
            candidate_text = candidate.decode("utf-8")
        except UnicodeDecodeError as exc:
            raise MaintenanceError("candidate Nginx config must be UTF-8") from exc
        validate_nginx_configuration_text(candidate_text)

        target_parent = self.config.target_config.parent
        _validate_directory(
            target_parent,
            owner_uid=self.config.root_uid,
        )
        _validate_regular_file(
            self.config.target_config,
            owner_uid=self.config.root_uid,
            owner_gid=self.config.root_gid,
            max_size=2 * 1024 * 1024,
        )
        target_info = self.config.target_config.lstat()
        if target_info.st_mode & (stat.S_IWGRP | stat.S_IWOTH):
            raise MaintenanceError("active Nginx config permissions are unsafe")
        original_mode = stat.S_IMODE(target_info.st_mode)
        original = _read_regular_file(
            self.config.target_config,
            max_size=2 * 1024 * 1024,
        )
        observed_original_sha256 = hashlib.sha256(original).hexdigest()
        if not hmac.compare_digest(
            observed_original_sha256,
            self.expected_original_sha256,
        ):
            raise MaintenanceError(
                "active Nginx config changed after candidate preparation"
            )

        self._ensure_control_mount()
        if self.controller._flag_exists():
            self.controller._validate_flag()
            raise MaintenanceError("maintenance mode is already enabled")

        self.controller.install_page()
        backup = self._write_backup(original)
        try:
            self._atomic_write(
                self.config.target_config,
                candidate,
                mode=original_mode,
            )
        except MaintenanceError as install_error:
            try:
                self._restore(original, mode=original_mode)
            except MaintenanceError as restore_error:
                raise MaintenanceError(
                    "CRITICAL: candidate config write failed and original could not be restored"
                ) from restore_error
            raise MaintenanceError(
                "candidate Nginx config could not be installed; original was restored"
            ) from install_error

        try:
            syntax = self._run_quiet((str(self.config.nginx_binary), "-t"))
        except MaintenanceError as syntax_error:
            self._restore_after_candidate(
                original,
                mode=original_mode,
                reload_required=False,
            )
            raise MaintenanceError(
                "candidate nginx -t could not run; original config was restored"
            ) from syntax_error
        if syntax.returncode != 0:
            self._restore_after_candidate(
                original,
                mode=original_mode,
                reload_required=False,
            )
            raise MaintenanceError("candidate Nginx config failed nginx -t and was restored")

        try:
            reload_result = self._run_quiet(
                (str(self.config.systemctl_binary), "reload", "nginx")
            )
        except MaintenanceError as reload_error:
            self._restore_after_candidate(
                original,
                mode=original_mode,
                reload_required=True,
            )
            raise MaintenanceError(
                "Nginx reload status was unknown; original config was restored and reloaded"
            ) from reload_error
        if reload_result.returncode != 0:
            self._restore_after_candidate(
                original,
                mode=original_mode,
                reload_required=True,
            )
            raise MaintenanceError("Nginx reload failed; original config was restored")

        try:
            self.controller.validate_active_nginx()
        except MaintenanceError as validation_error:
            self._restore_after_candidate(
                original,
                mode=original_mode,
                reload_required=True,
            )
            raise MaintenanceError(
                "active Nginx maintenance config validation failed; original was restored"
            ) from validation_error
        return backup


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="备份并安装工具站维护模式 Nginx 配置。"
    )
    parser.add_argument("candidate_config", type=Path)
    parser.add_argument(
        "--expected-original-sha256",
        required=True,
        help="候选配置生成时现行 Nginx 原文的 64 位小写 SHA-256。",
    )
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    args = _build_parser().parse_args(argv)
    try:
        if os.geteuid() != 0:
            raise MaintenanceError("maintenance support installation must run as root")
        maintenance_config = _default_config()
        controller = MaintenanceController(maintenance_config)
        installer = MaintenanceSupportInstaller(
            controller,
            _default_install_config(),
            expected_original_sha256=args.expected_original_sha256,
        )
        with controller.deploy_lock():
            backup = installer.install(args.candidate_config)
        print(f"nginx_backup={backup}")
        print("maintenance_support=installed")
        return 0
    except MaintenanceError as exc:
        print(f"maintenance support installation refused: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
