from __future__ import annotations

import datetime as dt
import hashlib
import io
import os
import shutil
import stat
import subprocess
import tempfile
import unittest
from contextlib import redirect_stderr
from pathlib import Path

from deploy.install_maintenance_support import (
    MaintenanceSupportInstaller,
    NginxInstallConfig,
    _build_parser,
)
from deploy.maintenance_mode import (
    MaintenanceConfig,
    MaintenanceController,
    MaintenanceError,
)


ROOT = Path(__file__).resolve().parents[1]
SOURCE_PAGE = ROOT / "deploy" / "maintenance" / "index.html"
RENDER_SCRIPT = ROOT / "deploy" / "render_server_configs.sh"
INSTALL_SCRIPT = ROOT / "deploy" / "install_maintenance_support.py"
INSTALL_WRAPPER = ROOT / "deploy" / "install_maintenance_support.sh"
SAFE_MOUNT_OPTIONS = frozenset({"rw", "nodev", "nosuid", "noexec"})


class InstallerCommandRunner:
    def __init__(self, target: Path) -> None:
        self.target = target
        self.calls: list[list[str]] = []
        self.syntax_calls = 0
        self.reload_calls = 0
        self.fail_syntax_calls: set[int] = set()
        self.fail_reload_calls: set[int] = set()
        self.raise_syntax_calls: set[int] = set()
        self.raise_reload_calls: set[int] = set()
        self.fail_mount_enable = False
        self.fail_mount_restart = False
        self.fail_mount_restart_calls: set[int] = set()
        self.fail_mount_disable = False
        self.fail_mount_stop = False
        self.fail_mount_start = False
        self.fail_mount_status = False
        self.partial_mount_enable_on_failure = False
        self.mount_restart_calls = 0
        self.mount_enabled = False
        self.mount_active = False
        self.active_override: str | None = None

    def __call__(self, command: list[str], **_: object) -> subprocess.CompletedProcess[str]:
        self.calls.append(command)
        if command[-1] == "-t":
            self.syntax_calls += 1
            if self.syntax_calls in self.raise_syntax_calls:
                raise subprocess.TimeoutExpired(command, 30)
            code = 1 if self.syntax_calls in self.fail_syntax_calls else 0
            return subprocess.CompletedProcess(command, code, "", "")
        if command[-1] == "-T":
            text = self.active_override
            if text is None:
                text = self.target.read_text(encoding="utf-8")
            return subprocess.CompletedProcess(command, 0, text, "")
        if len(command) >= 3 and command[-2:] == ["reload", "nginx"]:
            self.reload_calls += 1
            if self.reload_calls in self.raise_reload_calls:
                raise subprocess.TimeoutExpired(command, 30)
            code = 1 if self.reload_calls in self.fail_reload_calls else 0
            return subprocess.CompletedProcess(command, code, "", "")
        if len(command) >= 3 and command[1] == "is-enabled":
            return subprocess.CompletedProcess(command, 0 if self.mount_enabled else 1, "", "")
        if len(command) >= 3 and command[1] == "is-active":
            return subprocess.CompletedProcess(command, 0 if self.mount_active else 1, "", "")
        if len(command) >= 3 and command[1] == "enable":
            if not self.fail_mount_enable or self.partial_mount_enable_on_failure:
                self.mount_enabled = True
            return subprocess.CompletedProcess(command, 1 if self.fail_mount_enable else 0, "", "")
        if len(command) >= 3 and command[1] == "disable":
            if self.fail_mount_disable:
                return subprocess.CompletedProcess(command, 1, "", "")
            self.mount_enabled = False
            return subprocess.CompletedProcess(command, 0, "", "")
        if len(command) >= 3 and command[1] == "stop":
            if self.fail_mount_stop:
                return subprocess.CompletedProcess(command, 1, "", "")
            self.mount_active = False
            return subprocess.CompletedProcess(command, 0, "", "")
        if len(command) >= 3 and command[1] == "restart":
            self.mount_restart_calls += 1
            failed = (
                self.fail_mount_restart
                or self.mount_restart_calls in self.fail_mount_restart_calls
            )
            self.mount_active = False
            if not failed:
                self.mount_active = True
            return subprocess.CompletedProcess(command, 1 if failed else 0, "", "")
        if len(command) >= 3 and command[1] == "start":
            if self.fail_mount_start:
                return subprocess.CompletedProcess(command, 1, "", "")
            self.mount_active = True
            return subprocess.CompletedProcess(command, 0, "", "")
        if command[-1] == "status" and self.fail_mount_status:
            return subprocess.CompletedProcess(command, 1, "", "")
        return subprocess.CompletedProcess(command, 0, "", "")


class MaintenanceSupportInstallerTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tempdir = tempfile.TemporaryDirectory(prefix="portal-maintenance-install-")
        self.root = Path(self.tempdir.name)
        self.lock_dir = self.root / "run" / "lock"
        self.runtime_root = self.root / "var" / "lib" / "local-tools-portal"
        self.control_dir = self.runtime_root / "maintenance"
        self.static_parent = self.root / "var" / "www"
        self.static_dir = self.static_parent / "local-tools-portal-maintenance"
        self.source_page = self.root / "release" / "deploy" / "maintenance" / "index.html"
        self.nginx_dir = self.root / "etc" / "nginx" / "conf.d"
        self.target = self.nginx_dir / "local-tools-portal.conf"
        self.backup_dir = self.root / "etc" / "nginx" / "local-tools-portal-backups"
        self.systemd_dir = self.root / "etc" / "systemd" / "system"
        self.mount_service_name = "local-tools-portal-maintenance-mount.service"
        self.mount_service_path = self.systemd_dir / self.mount_service_name
        self.nginx_binary = self.root / "usr" / "sbin" / "nginx"
        self.systemctl_binary = self.root / "usr" / "bin" / "systemctl"
        self.system_python = self.root / "usr" / "bin" / "python3"
        self.local_dir = self.root / "usr" / "local"
        self.mount_helper_target = (
            self.local_dir / "libexec" / "local-tools-portal-maintenance-mount.py"
        )
        self.health_python = self.root / "opt" / "local-tools-portal" / ".venv" / "bin" / "python"
        self.health_gate = self.root / "opt" / "local-tools-portal" / "deploy" / "health_gate.py"
        self.candidate = self.root / "candidate.conf"

        for directory in (
            self.lock_dir,
            self.runtime_root,
            self.control_dir,
            self.static_parent,
            self.source_page.parent,
            self.nginx_dir,
            self.systemd_dir,
            self.local_dir,
            self.nginx_binary.parent,
            self.systemctl_binary.parent,
            self.health_python.parent,
            self.health_gate.parent,
        ):
            directory.mkdir(parents=True, exist_ok=True)
            directory.chmod(0o755)
        self.control_dir.chmod(0o750)
        shutil.copyfile(SOURCE_PAGE, self.source_page)
        self.source_page.chmod(0o644)
        for executable in (
            self.nginx_binary,
            self.systemctl_binary,
            self.system_python,
            self.health_python,
        ):
            executable.write_text("fixture\n", encoding="utf-8")
            executable.chmod(0o755)
        self.health_gate.write_text("fixture\n", encoding="utf-8")
        self.health_gate.chmod(0o644)
        self.original = b"server { listen 80; location / { proxy_pass http://127.0.0.1:8765; } }\n"
        self.original_sha256 = hashlib.sha256(self.original).hexdigest()
        self.target.write_bytes(self.original)
        self.target.chmod(0o644)
        self._render_candidate()

        uid = os.getuid()
        gid = os.getgid()
        maintenance_config = MaintenanceConfig(
            lock_file=self.lock_dir / "local-tools-portal.deploy.lock",
            runtime_root=self.runtime_root,
            control_source_dir=self.control_dir,
            control_dir=self.control_dir,
            flag_file=self.control_dir / "enabled",
            static_parent=self.static_parent,
            static_dir=self.static_dir,
            static_page=self.static_dir / "index.html",
            source_page=self.source_page,
            nginx_binary=self.nginx_binary,
            health_python=self.health_python,
            health_gate=self.health_gate,
            trusted_code_root=self.root / "opt",
            root_uid=uid,
            root_gid=gid,
            service_uid=uid,
            service_gid=gid,
        )
        self.runner = InstallerCommandRunner(self.target)
        self.controller = MaintenanceController(
            maintenance_config,
            command_runner=self.runner,
            mount_checker=lambda _path: True,
            mount_options_checker=lambda _path: SAFE_MOUNT_OPTIONS,
        )
        install_config = NginxInstallConfig(
            target_config=self.target,
            backup_dir=self.backup_dir,
            mount_service_path=self.mount_service_path,
            mount_service_name=self.mount_service_name,
            mount_helper_source=ROOT / "deploy" / "maintenance_mount.py",
            mount_helper_target=self.mount_helper_target,
            nginx_binary=self.nginx_binary,
            systemctl_binary=self.systemctl_binary,
            system_python=self.system_python,
            root_uid=uid,
            root_gid=gid,
        )
        self.installer = MaintenanceSupportInstaller(
            self.controller,
            install_config,
            expected_original_sha256=self.original_sha256,
            command_runner=self.runner,
            now=lambda: dt.datetime(2026, 8, 19, 3, 4, 5, tzinfo=dt.timezone.utc),
        )

    def _installer_with_expected_hash(
        self,
        expected_original_sha256: str,
    ) -> MaintenanceSupportInstaller:
        return MaintenanceSupportInstaller(
            self.controller,
            self.installer.config,
            expected_original_sha256=expected_original_sha256,
            command_runner=self.runner,
            now=lambda: dt.datetime(2026, 8, 19, 3, 4, 5, tzinfo=dt.timezone.utc),
        )

    def tearDown(self) -> None:
        self.tempdir.cleanup()

    def _render_candidate(self) -> None:
        output = self.root / "rendered"
        environment = os.environ.copy()
        environment.update(
            {
                "APP_DIR": str(ROOT),
                "SERVICE_NAME": "local-tools-portal",
                "SERVER_NAME": "_",
                "NGINX_ENABLE_HTTPS": "false",
                "ACME_WEBROOT": "/var/www/letsencrypt",
            }
        )
        completed = subprocess.run(
            ["bash", str(RENDER_SCRIPT), str(output)],
            cwd=ROOT,
            env=environment,
            check=False,
            capture_output=True,
            text=True,
        )
        if completed.returncode != 0:
            self.fail(completed.stderr)
        shutil.copyfile(output / "local-tools-portal.nginx.conf", self.candidate)
        self.candidate.chmod(0o644)

    def test_success_backs_up_then_tests_reloads_and_validates_active_config(self) -> None:
        with self.controller.deploy_lock():
            backup = self.installer.install(self.candidate)

        self.assertEqual(self.target.read_bytes(), self.candidate.read_bytes())
        self.assertEqual(backup.read_bytes(), self.original)
        self.assertEqual(stat.S_IMODE(backup.stat().st_mode), 0o600)
        self.assertRegex(
            backup.name,
            r"^local-tools-portal\.conf\.backup-20260819T030405Z-\d+$",
        )
        self.assertTrue(self.controller.config.static_page.is_file())
        self.assertTrue(self.mount_service_path.is_file())
        self.assertEqual(stat.S_IMODE(self.mount_service_path.stat().st_mode), 0o644)
        self.assertTrue(self.mount_helper_target.is_file())
        self.assertEqual(stat.S_IMODE(self.mount_helper_target.stat().st_mode), 0o755)
        mount_text = self.mount_service_path.read_text(encoding="utf-8")
        self.assertIn("ExecStart=", mount_text)
        self.assertIn("maintenance-mount.py ensure", mount_text)
        self.assertIn("RequiredBy=nginx.service local-tools-portal.service", mount_text)
        self.assertEqual(self.runner.reload_calls, 1)
        self.assertGreaterEqual(self.runner.syntax_calls, 2)
        mount_commands = [call[1] for call in self.runner.calls if len(call) >= 3]
        self.assertNotIn("restart", mount_commands)
        self.assertLess(mount_commands.index("start"), mount_commands.index("enable"))

    def test_install_does_not_change_runtime_root_metadata(self) -> None:
        runtime_before = self.runtime_root.lstat()

        with self.controller.deploy_lock():
            self.installer.install(self.candidate)

        runtime_after = self.runtime_root.lstat()
        self.assertEqual(
            (runtime_after.st_uid, runtime_after.st_gid, stat.S_IMODE(runtime_after.st_mode)),
            (runtime_before.st_uid, runtime_before.st_gid, stat.S_IMODE(runtime_before.st_mode)),
        )

    def test_invalid_candidate_never_backs_up_or_changes_active_config(self) -> None:
        self.candidate.write_text("server { listen 80; }\n", encoding="utf-8")

        with self.assertRaises(MaintenanceError):
            self.installer.install(self.candidate)

        self.assertEqual(self.target.read_bytes(), self.original)
        self.assertFalse(self.backup_dir.exists())
        self.assertEqual(self.runner.calls, [])

    def test_original_hash_mismatch_fails_before_any_installation_change(self) -> None:
        installer = self._installer_with_expected_hash("0" * 64)

        with self.assertRaisesRegex(MaintenanceError, "changed after candidate"):
            installer.install(self.candidate)

        self.assertEqual(self.target.read_bytes(), self.original)
        self.assertEqual(self.runner.calls, [])
        self.assertFalse(self.backup_dir.exists())
        self.assertFalse(self.controller.config.static_page.exists())
        self.assertFalse(self.mount_helper_target.exists())
        self.assertFalse(self.mount_service_path.exists())

    def test_expected_original_hash_requires_fixed_lowercase_sha256_format(self) -> None:
        invalid_values = (
            "",
            "0" * 63,
            "0" * 65,
            "g" * 64,
            "A" * 64,
            f" {self.original_sha256}",
            f"{self.original_sha256}\n",
        )
        for value in invalid_values:
            with self.subTest(value_length=len(value)):
                with self.assertRaisesRegex(MaintenanceError, "invalid format"):
                    self._installer_with_expected_hash(value)

        self.assertEqual(self.target.read_bytes(), self.original)
        self.assertEqual(self.runner.calls, [])
        self.assertFalse(self.backup_dir.exists())

    def test_cli_requires_expected_original_sha256(self) -> None:
        with redirect_stderr(io.StringIO()):
            with self.assertRaises(SystemExit):
                _build_parser().parse_args([str(self.candidate)])

        parsed = _build_parser().parse_args(
            [
                str(self.candidate),
                "--expected-original-sha256",
                self.original_sha256,
            ]
        )
        self.assertEqual(parsed.candidate_config, self.candidate)
        self.assertEqual(parsed.expected_original_sha256, self.original_sha256)

    def test_nginx_test_failure_restores_original_and_does_not_reload(self) -> None:
        self.runner.fail_syntax_calls.add(1)

        with self.assertRaisesRegex(MaintenanceError, "failed nginx -t"):
            self.installer.install(self.candidate)

        self.assertEqual(self.target.read_bytes(), self.original)
        self.assertEqual(self.runner.reload_calls, 0)
        self.assertEqual(self.runner.syntax_calls, 2)
        self.assertEqual(len(list(self.backup_dir.iterdir())), 1)

    def test_reload_failure_restores_original_and_reloads_restored_config(self) -> None:
        self.runner.fail_reload_calls.add(1)

        with self.assertRaisesRegex(MaintenanceError, "original config was restored"):
            self.installer.install(self.candidate)

        self.assertEqual(self.target.read_bytes(), self.original)
        self.assertEqual(self.runner.reload_calls, 2)
        self.assertEqual(self.runner.syntax_calls, 2)

    def test_command_exceptions_after_replace_still_restore_original(self) -> None:
        self.runner.raise_syntax_calls.add(1)
        with self.assertRaisesRegex(MaintenanceError, "could not run"):
            self.installer.install(self.candidate)
        self.assertEqual(self.target.read_bytes(), self.original)

        for backup in self.backup_dir.iterdir():
            backup.unlink()
        self.runner.raise_syntax_calls.clear()
        self.runner.syntax_calls = 0
        self.runner.raise_reload_calls.add(1)
        with self.assertRaisesRegex(MaintenanceError, "status was unknown"):
            self.installer.install(self.candidate)
        self.assertEqual(self.target.read_bytes(), self.original)
        self.assertEqual(self.runner.reload_calls, 2)

    def test_original_nginx_mode_is_preserved_on_success_and_rollback(self) -> None:
        self.target.chmod(0o600)

        with self.controller.deploy_lock():
            self.installer.install(self.candidate)

        self.assertEqual(stat.S_IMODE(self.target.stat().st_mode), 0o600)

    def test_post_replace_failure_restores_original_bytes_and_mode(self) -> None:
        self.target.chmod(0o600)
        original_atomic_write = self.installer._atomic_write
        injected = False

        def fail_after_candidate_replace(
            destination: Path,
            payload: bytes,
            *,
            mode: int,
        ) -> None:
            nonlocal injected
            original_atomic_write(destination, payload, mode=mode)
            if destination == self.target and payload == self.candidate.read_bytes() and not injected:
                injected = True
                raise MaintenanceError("injected directory fsync failure")

        self.installer._atomic_write = fail_after_candidate_replace  # type: ignore[method-assign]

        with self.assertRaisesRegex(MaintenanceError, "original was restored"):
            self.installer.install(self.candidate)

        self.assertTrue(injected)
        self.assertEqual(self.target.read_bytes(), self.original)
        self.assertEqual(stat.S_IMODE(self.target.stat().st_mode), 0o600)

    def test_unmanaged_mount_unit_and_mount_enable_failure_stop_before_nginx_change(self) -> None:
        self.mount_service_path.write_text("unmanaged\n", encoding="utf-8")
        self.mount_service_path.chmod(0o644)
        with self.assertRaisesRegex(MaintenanceError, "unmanaged"):
            self.installer.install(self.candidate)
        self.assertEqual(self.target.read_bytes(), self.original)
        self.assertFalse(self.backup_dir.exists())

        self.mount_service_path.unlink()
        self.runner.fail_mount_enable = True
        with self.assertRaisesRegex(MaintenanceError, "could not be enabled"):
            self.installer.install(self.candidate)
        self.assertEqual(self.target.read_bytes(), self.original)
        self.assertFalse(self.backup_dir.exists())
        self.assertFalse(self.mount_helper_target.exists())
        self.assertFalse(self.mount_service_path.exists())
        self.assertFalse(self.runner.mount_enabled)
        self.assertFalse(self.runner.mount_active)

    def test_first_install_start_failure_removes_new_support_and_restores_state(
        self,
    ) -> None:
        self.runner.fail_mount_start = True

        with self.assertRaisesRegex(MaintenanceError, "could not be started"):
            self.installer.install(self.candidate)

        self.assertFalse(self.mount_helper_target.exists())
        self.assertFalse(self.mount_service_path.exists())
        self.assertFalse(self.runner.mount_enabled)
        self.assertFalse(self.runner.mount_active)
        self.assertEqual(self.target.read_bytes(), self.original)
        self.assertFalse(self.backup_dir.exists())

    def test_upgrade_failure_restores_helper_unit_and_systemd_pre_state(self) -> None:
        old_helper = b"#!/usr/bin/python3\n# previous stable helper\n"
        old_service = (
            b"# Managed by local-tools-portal maintenance support v1\n"
            b"[Unit]\nDescription=previous stable service\n"
        )
        self.mount_helper_target.parent.mkdir(parents=True, exist_ok=True)
        self.mount_helper_target.write_bytes(old_helper)
        self.mount_helper_target.chmod(0o755)
        self.mount_service_path.write_bytes(old_service)
        self.mount_service_path.chmod(0o644)
        self.runner.mount_enabled = True
        self.runner.mount_active = True
        self.runner.fail_mount_status = True

        with self.assertRaisesRegex(MaintenanceError, "rejected status"):
            self.installer.install(self.candidate)

        self.assertEqual(self.mount_helper_target.read_bytes(), old_helper)
        self.assertEqual(stat.S_IMODE(self.mount_helper_target.stat().st_mode), 0o755)
        self.assertEqual(self.mount_service_path.read_bytes(), old_service)
        self.assertEqual(stat.S_IMODE(self.mount_service_path.stat().st_mode), 0o644)
        self.assertTrue(self.runner.mount_enabled)
        self.assertTrue(self.runner.mount_active)
        self.assertFalse(
            any(len(call) >= 3 and call[1] == "stop" for call in self.runner.calls)
        )
        self.assertEqual(self.target.read_bytes(), self.original)
        self.assertFalse(self.backup_dir.exists())

    def test_first_install_partial_enable_disable_failure_is_critical(self) -> None:
        self.runner.fail_mount_enable = True
        self.runner.partial_mount_enable_on_failure = True
        self.runner.fail_mount_disable = True

        with self.assertRaisesRegex(
            MaintenanceError,
            r"CRITICAL: maintenance mount support pre-state could not be restored",
        ):
            self.installer.install(self.candidate)

        self.assertTrue(self.runner.mount_enabled)
        self.assertTrue(self.mount_helper_target.is_file())
        self.assertTrue(self.mount_service_path.is_file())
        self.assertEqual(self.target.read_bytes(), self.original)
        self.assertFalse(self.backup_dir.exists())

    def test_active_validation_failure_restores_and_reloads_original(self) -> None:
        self.runner.active_override = "server { listen 80; }"

        with self.assertRaisesRegex(MaintenanceError, "validation failed"):
            self.installer.install(self.candidate)

        self.assertEqual(self.target.read_bytes(), self.original)
        self.assertEqual(self.runner.reload_calls, 2)

    def test_existing_marker_refuses_nginx_change(self) -> None:
        self.controller.install_page()
        self.controller._atomic_write(
            self.controller.config.flag_file,
            b"enabled\n",
            owner_uid=os.getuid(),
            owner_gid=os.getgid(),
            mode=0o640,
        )

        with self.assertRaisesRegex(MaintenanceError, "already enabled"):
            self.installer.install(self.candidate)

        self.assertEqual(self.target.read_bytes(), self.original)
        self.assertFalse(self.backup_dir.exists())

    def test_symlink_and_hardlink_inputs_fail_closed(self) -> None:
        self.target.unlink()
        target_real = self.root / "target-real.conf"
        target_real.write_bytes(self.original)
        self.target.symlink_to(target_real)
        with self.assertRaises(MaintenanceError):
            self.installer.install(self.candidate)

        self.target.unlink()
        self.target.write_bytes(self.original)
        hardlink = self.root / "target-hardlink.conf"
        os.link(self.target, hardlink)
        with self.assertRaisesRegex(MaintenanceError, "link count"):
            self.installer.install(self.candidate)
        hardlink.unlink()

        candidate_real = self.root / "candidate-real.conf"
        self.candidate.replace(candidate_real)
        self.candidate.symlink_to(candidate_real)
        with self.assertRaises(MaintenanceError):
            self.installer.install(self.candidate)

    def test_production_installer_has_fixed_targets_and_no_env_overrides(self) -> None:
        source = INSTALL_SCRIPT.read_text(encoding="utf-8")
        mode_source = (ROOT / "deploy" / "maintenance_mode.py").read_text(
            encoding="utf-8"
        )
        wrapper = INSTALL_WRAPPER.read_text(encoding="utf-8")
        self.assertIn("/etc/nginx/conf.d/local-tools-portal.conf", source)
        self.assertIn("/etc/nginx/local-tools-portal-backups", source)
        self.assertIn("/var/lib/local-tools-portal-maintenance-control", mode_source)
        self.assertIn("local-tools-portal-maintenance-mount.service", source)
        self.assertIn("/usr/local/libexec/local-tools-portal-maintenance-mount.py", source)
        self.assertIn("/usr/sbin/nginx", source)
        self.assertIn("/usr/bin/systemctl", source)
        self.assertNotIn("os.environ", source)
        self.assertTrue(os.access(INSTALL_WRAPPER, os.X_OK))
        self.assertNotIn("source ", wrapper)
        self.assertNotIn("/usr/bin/env", wrapper)
        self.assertIn('/usr/bin/python3', wrapper)


if __name__ == "__main__":
    unittest.main()
