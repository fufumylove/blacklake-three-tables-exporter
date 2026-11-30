from __future__ import annotations

import fcntl
import os
import shutil
import stat
import subprocess
import sys
import tempfile
import textwrap
import unittest
from dataclasses import replace
from pathlib import Path

from deploy.maintenance_mode import (
    MAINTENANCE_ALIAS,
    MAINTENANCE_ERROR_PAGE,
    MAINTENANCE_FLAG_PATH,
    MAINTENANCE_INTERNAL_LOCATION,
    MaintenanceConfig,
    MaintenanceController,
    MaintenanceError,
    validate_maintenance_html,
    validate_nginx_configuration_text,
)


ROOT = Path(__file__).resolve().parents[1]
SOURCE_PAGE = ROOT / "deploy" / "maintenance" / "index.html"
MODE_SCRIPT = ROOT / "deploy" / "maintenance_mode.py"
MODE_WRAPPER = ROOT / "deploy" / "maintenance_mode.sh"
SAFE_MOUNT_OPTIONS = frozenset({"rw", "nodev", "nosuid", "noexec"})


def _valid_nginx_config() -> str:
    guarded_locations = "\n".join(
        f"""
        {marker}
            if (-f {MAINTENANCE_FLAG_PATH}) {{
                return 503;
            }}
            proxy_pass http://127.0.0.1:8765;
        }}
        """
        for marker in (
            "location = /api/changxiang_mirror/push {",
            "location = /api/changxiang_mirror/images/push {",
            "location = /api/changxiang_mirror/streaming/push {",
            "location = /api/changxiang_mirror/streaming/assets/push {",
            "location / {",
        )
    )
    return textwrap.dedent(
        f"""
        server {{
            {MAINTENANCE_ERROR_PAGE}
            {MAINTENANCE_INTERNAL_LOCATION}
                internal;
                {MAINTENANCE_ALIAS}
                default_type text/html;
                charset utf-8;
                add_header Cache-Control "no-store" always;
                add_header Retry-After "120" always;
                add_header X-Content-Type-Options "nosniff" always;
            }}
            location ^~ /.well-known/acme-challenge/ {{
                root /tmp/acme;
                try_files $uri =404;
            }}
            {guarded_locations}
        }}
        """
    )


class FakeCommandRunner:
    def __init__(self) -> None:
        self.nginx_text = _valid_nginx_config()
        self.health_returncode = 0
        self.calls: list[list[str]] = []

    def __call__(self, command: list[str], **_: object) -> subprocess.CompletedProcess[str]:
        self.calls.append(command)
        if command[-1] == "-t":
            return subprocess.CompletedProcess(command, 0, "", "syntax is ok")
        if command[-1] == "-T":
            return subprocess.CompletedProcess(command, 0, self.nginx_text, "")
        return subprocess.CompletedProcess(command, self.health_returncode, "", "")


class MaintenanceModeTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tempdir = tempfile.TemporaryDirectory(prefix="portal-maintenance-")
        self.root = Path(self.tempdir.name)
        self.lock_dir = self.root / "run" / "lock"
        self.runtime_root = self.root / "var" / "lib" / "local-tools-portal"
        self.control_dir = self.runtime_root / "maintenance"
        self.static_parent = self.root / "var" / "www"
        self.static_dir = self.static_parent / "local-tools-portal-maintenance"
        self.source_page = self.root / "release" / "deploy" / "maintenance" / "index.html"
        self.nginx_binary = self.root / "usr" / "sbin" / "nginx"
        self.health_python = self.root / "opt" / "local-tools-portal" / ".venv" / "bin" / "python"
        self.health_gate = self.root / "opt" / "local-tools-portal" / "deploy" / "health_gate.py"

        for directory in (
            self.lock_dir,
            self.runtime_root,
            self.control_dir,
            self.static_parent,
            self.source_page.parent,
            self.nginx_binary.parent,
            self.health_python.parent,
            self.health_gate.parent,
        ):
            directory.mkdir(parents=True, exist_ok=True)
            directory.chmod(0o755)
        self.control_dir.chmod(0o750)
        shutil.copyfile(SOURCE_PAGE, self.source_page)
        self.source_page.chmod(0o644)
        for path in (self.nginx_binary, self.health_python, self.health_gate):
            path.write_text("test fixture\n", encoding="utf-8")
            path.chmod(0o755 if path != self.health_gate else 0o644)

        self.runner = FakeCommandRunner()
        uid = os.getuid()
        gid = os.getgid()
        self.config = MaintenanceConfig(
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
        self.controller = MaintenanceController(
            self.config,
            command_runner=self.runner,
            mount_checker=lambda _path: True,
            mount_options_checker=lambda _path: SAFE_MOUNT_OPTIONS,
        )

    def tearDown(self) -> None:
        self.tempdir.cleanup()

    def _install(self) -> None:
        self.controller.install_page()

    def _enable(self) -> None:
        self._install()
        self.assertTrue(self.controller.enable())

    def test_install_page_is_stable_self_contained_and_permissioned(self) -> None:
        self._install()

        self.assertEqual(self.config.static_page.read_bytes(), SOURCE_PAGE.read_bytes())
        self.assertEqual(stat.S_IMODE(self.control_dir.stat().st_mode), 0o750)
        self.assertEqual(stat.S_IMODE(self.static_dir.stat().st_mode), 0o755)
        self.assertEqual(stat.S_IMODE(self.config.static_page.stat().st_mode), 0o644)
        self.assertEqual(self.config.static_page.stat().st_nlink, 1)
        self.assertEqual(list(self.static_dir.glob(".index.html.tmp-*")), [])

    def test_on_is_atomic_and_idempotent(self) -> None:
        self._install()
        self.assertTrue(self.controller.enable())
        first = self.config.flag_file.stat()

        self.assertFalse(self.controller.enable())
        second = self.config.flag_file.stat()

        self.assertEqual((first.st_dev, first.st_ino), (second.st_dev, second.st_ino))
        self.assertEqual(stat.S_IMODE(second.st_mode), 0o640)
        self.assertEqual(self.controller.status(), "enabled")
        self.assertEqual(list(self.control_dir.glob(".enabled.tmp-*")), [])

    def test_off_refuses_failed_health_and_preserves_marker(self) -> None:
        self._enable()
        self.runner.health_returncode = 1

        with self.assertRaisesRegex(MaintenanceError, "maintenance remains enabled"):
            self.controller.disable()

        self.assertTrue(self.config.flag_file.is_file())
        self.assertEqual(self.controller.status(), "enabled")

    def test_off_removes_marker_only_after_health_gate_success(self) -> None:
        self._enable()

        self.assertTrue(self.controller.disable())

        self.assertFalse(self.config.flag_file.exists())
        self.assertEqual(self.controller.status(), "disabled")
        health_calls = [
            call
            for call in self.runner.calls
            if len(call) > 1 and Path(call[1]).resolve() == self.health_gate.resolve()
        ]
        self.assertEqual(len(health_calls), 1)
        self.assertIn("--consecutive-successes", health_calls[0])
        self.assertIn("5", health_calls[0])

    def test_off_accepts_large_pinned_python_but_keeps_script_size_limit(self) -> None:
        self._enable()
        with self.health_python.open("r+b") as interpreter:
            interpreter.truncate(64 * 1024 * 1024)

        self.assertTrue(self.controller.disable())

        self._enable()
        with self.health_gate.open("r+b") as script:
            script.truncate(4 * 1024 * 1024 + 1)
        with self.assertRaisesRegex(MaintenanceError, "file size is unsafe"):
            self.controller.disable()
        self.assertTrue(self.config.flag_file.exists())

    def test_off_rejects_python_above_executable_size_limit(self) -> None:
        self._enable()
        with self.health_python.open("r+b") as interpreter:
            interpreter.truncate(64 * 1024 * 1024 + 1)

        with self.assertRaisesRegex(MaintenanceError, "file size is unsafe"):
            self.controller.disable()

        self.assertTrue(self.config.flag_file.exists())
        self.assertFalse(any(str(self.health_gate) in call for call in self.runner.calls))

    def test_disabled_off_is_idempotent_without_health_probe(self) -> None:
        self._install()

        self.assertFalse(self.controller.disable())

        self.assertFalse(any(str(self.health_gate) in call for call in self.runner.calls))

    def test_page_marker_and_source_symlinks_fail_closed(self) -> None:
        self._install()
        self.config.static_page.unlink()
        self.config.static_page.symlink_to(self.source_page)
        with self.assertRaises(MaintenanceError):
            self.controller.enable()

        self.config.static_page.unlink()
        shutil.copyfile(SOURCE_PAGE, self.config.static_page)
        self.config.flag_file.symlink_to(self.source_page)
        with self.assertRaises(MaintenanceError):
            self.controller.status()

        self.config.flag_file.unlink()
        self.source_page.unlink()
        self.source_page.symlink_to(SOURCE_PAGE)
        with self.assertRaises(MaintenanceError):
            self.controller.install_page()

    def test_hardlinks_and_unsafe_permissions_fail_closed(self) -> None:
        self._install()
        extra = self.static_dir / "extra.html"
        os.link(self.config.static_page, extra)
        with self.assertRaisesRegex(MaintenanceError, "link count"):
            self.controller.enable()
        extra.unlink()

        self.control_dir.chmod(0o770)
        with self.assertRaisesRegex(MaintenanceError, "mode is unsafe"):
            self.controller.status()

    def test_unprotected_or_mismatched_control_mount_fails_closed(self) -> None:
        unmounted = MaintenanceController(
            self.config,
            command_runner=self.runner,
            mount_checker=lambda _path: False,
            mount_options_checker=lambda _path: None,
        )
        with self.assertRaisesRegex(MaintenanceError, "not a protected mount"):
            unmounted.status()

        separate_source = self.root / "var" / "lib" / "separate-control"
        separate_source.mkdir(mode=0o750)
        mismatched_config = replace(
            self.config,
            control_source_dir=separate_source,
        )
        mismatched = MaintenanceController(
            mismatched_config,
            command_runner=self.runner,
            mount_checker=lambda _path: True,
            mount_options_checker=lambda _path: SAFE_MOUNT_OPTIONS,
        )
        with self.assertRaisesRegex(MaintenanceError, "source does not match"):
            mismatched.status()

        unsafe_options = MaintenanceController(
            self.config,
            command_runner=self.runner,
            mount_checker=lambda _path: True,
            mount_options_checker=lambda _path: frozenset({"rw", "nodev"}),
        )
        with self.assertRaisesRegex(MaintenanceError, "mount options are unsafe"):
            unsafe_options.status()

    def test_runtime_root_must_be_traversable_by_nginx(self) -> None:
        self.runtime_root.chmod(0o700)
        isolated_service = replace(
            self.config,
            service_uid=os.getuid() + 10000,
            service_gid=os.getgid() + 10000,
        )
        controller = MaintenanceController(
            isolated_service,
            command_runner=self.runner,
            mount_checker=lambda _path: True,
            mount_options_checker=lambda _path: SAFE_MOUNT_OPTIONS,
        )
        with self.assertRaisesRegex(MaintenanceError, "cannot traverse"):
            controller.status()

    def test_runtime_root_may_be_owned_by_fixed_application_account(self) -> None:
        application_owned = replace(
            self.config,
            service_uid=os.getuid() + 10000,
            service_gid=os.getgid() + 10000,
            runtime_owner_uid=os.getuid(),
            runtime_owner_gid=os.getgid(),
        )
        controller = MaintenanceController(
            application_owned,
            command_runner=self.runner,
            mount_checker=lambda _path: True,
            mount_options_checker=lambda _path: SAFE_MOUNT_OPTIONS,
        )

        controller._validate_runtime_root()

    def test_health_gate_code_must_be_root_controlled_and_not_writable(self) -> None:
        self._enable()
        self.health_gate.chmod(0o664)
        with self.assertRaisesRegex(MaintenanceError, "file permissions are unsafe"):
            self.controller.disable()
        self.assertTrue(self.config.flag_file.exists())

        self.health_gate.chmod(0o644)
        self.health_python.chmod(0o775)
        with self.assertRaisesRegex(MaintenanceError, "file permissions are unsafe"):
            self.controller.disable()
        self.assertTrue(self.config.flag_file.exists())

    def test_lock_rejects_symlink_hardlink_permissions_and_wrong_descriptor(self) -> None:
        lock = self.config.lock_file
        target = self.root / "lock-target"
        target.write_text("", encoding="utf-8")
        lock.symlink_to(target)
        with self.assertRaises(MaintenanceError):
            with self.controller.deploy_lock():
                pass
        lock.unlink()

        lock.write_text("", encoding="utf-8")
        hardlink = self.root / "lock-hardlink"
        os.link(lock, hardlink)
        with self.assertRaisesRegex(MaintenanceError, "type is unsafe"):
            with self.controller.deploy_lock():
                pass
        hardlink.unlink()

        lock.chmod(0o660)
        with self.assertRaisesRegex(MaintenanceError, "permissions are unsafe"):
            with self.controller.deploy_lock():
                pass
        lock.chmod(0o640)

        other = self.root / "other.lock"
        other.write_text("", encoding="utf-8")
        other.chmod(0o640)
        descriptor = os.open(other, os.O_RDWR)
        try:
            with self.assertRaisesRegex(MaintenanceError, "does not match"):
                with self.controller.deploy_lock(descriptor):
                    pass
        finally:
            os.close(descriptor)

    def test_inherited_locked_descriptor_is_reused_without_self_deadlock(self) -> None:
        lock = self.config.lock_file
        lock.write_text("", encoding="utf-8")
        lock.chmod(0o640)
        descriptor = os.open(lock, os.O_RDWR)
        try:
            fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
            with self.controller.deploy_lock(descriptor):
                self._install()
                self.assertTrue(self.controller.enable())
        finally:
            fcntl.flock(descriptor, fcntl.LOCK_UN)
            os.close(descriptor)

    def test_concurrent_external_lock_is_refused(self) -> None:
        lock = self.config.lock_file
        lock.write_text("", encoding="utf-8")
        lock.chmod(0o640)
        holder_code = textwrap.dedent(
            """
            import fcntl
            import os
            import sys

            descriptor = os.open(sys.argv[1], os.O_RDWR)
            fcntl.flock(descriptor, fcntl.LOCK_EX)
            print("locked", flush=True)
            sys.stdin.readline()
            """
        )
        holder = subprocess.Popen(
            [sys.executable, "-c", holder_code, str(lock)],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        try:
            assert holder.stdout is not None
            self.assertEqual(holder.stdout.readline().strip(), "locked")
            with self.assertRaisesRegex(MaintenanceError, "transaction is active"):
                with self.controller.deploy_lock():
                    pass
        finally:
            if holder.stdin is not None:
                holder.stdin.write("release\n")
                holder.stdin.flush()
            holder.communicate(timeout=5)

    def test_nginx_validation_covers_routes_acme_headers_and_real_502(self) -> None:
        text = _valid_nginx_config()
        validate_nginx_configuration_text(text)

        with self.assertRaises(MaintenanceError):
            validate_nginx_configuration_text(text.replace("return 503;", "return 504;", 1))
        with self.assertRaises(MaintenanceError):
            validate_nginx_configuration_text(text + "\nproxy_intercept_errors on;\n")
        with self.assertRaises(MaintenanceError):
            validate_nginx_configuration_text(text + "\nerror_page 502 /maintenance.html;\n")
        acme_unsafe = text.replace(
            "root /tmp/acme;",
            f"if (-f {MAINTENANCE_FLAG_PATH}) {{ return 503; }}\nroot /tmp/acme;",
        )
        with self.assertRaises(MaintenanceError):
            validate_nginx_configuration_text(acme_unsafe)

    def test_html_validator_rejects_external_dependencies(self) -> None:
        validate_maintenance_html(SOURCE_PAGE.read_bytes())
        unsafe = SOURCE_PAGE.read_text(encoding="utf-8").replace(
            "</head>", '<script src="https://example.invalid/a.js"></script></head>'
        )
        with self.assertRaisesRegex(MaintenanceError, "external dependency"):
            validate_maintenance_html(unsafe.encode("utf-8"))

    def test_independent_company_static_handlers_are_classified(self) -> None:
        company = '''
            location @orientgrow_company {
                root /var/lib/local-tools-portal/company-site/current;
                try_files $uri /index.html =404;
                charset utf-8;
                add_header Cache-Control "no-cache" always;
                add_header X-Content-Type-Options "nosniff" always;
            }
            location @orientgrow_company_asset {
                root /var/lib/local-tools-portal/company-site/current;
                try_files $uri =404;
                add_header Cache-Control "public, max-age=3600";
                add_header X-Content-Type-Options "nosniff" always;
            }
        '''
        text = _valid_nginx_config().replace("server {", "server {" + company, 1)
        validate_nginx_configuration_text(text)
        invalid = [
            text.replace("root /var/lib/local-tools-portal/company-site/current;", "root /var/lib/local-tools-portal;", 1),
            text.replace("charset utf-8;", "proxy_pass http://127.0.0.1:8765;", 1),
            text.replace("location @orientgrow_company_asset {", "location @unknown {", 1),
            text.replace("server {", "server {\nlocation = /unguarded { proxy_pass http://127.0.0.1:8765; }", 1),
            text.replace("server {", "server {" + company, 1),
            text.replace("return 503;", "return 200;", 1),
        ]
        for index, unsafe in enumerate(invalid):
            with self.subTest(index=index), self.assertRaises(MaintenanceError):
                validate_nginx_configuration_text(unsafe)

    def test_content_preview_static_copy_requires_exact_isolation(self) -> None:
        routes = r'''
            location = /content-preview { return 308 /content-preview/; }
            location ^~ /content-preview/ {
                root /var/lib/local-tools-portal/company-preview/current;
                try_files $uri $uri/ /content-preview/index.html;
                add_header Cache-Control "no-cache" always;
                add_header X-Robots-Tag "noindex, nofollow" always;
                add_header X-Content-Type-Options "nosniff" always;
                location ~* \.(js|css|png|jpg|jpeg|webp|svg|woff2|glb|pdf)$ {
                    try_files $uri =404;
                }
            }
        '''
        text = _valid_nginx_config().replace("server {", "server {" + routes, 1)
        validate_nginx_configuration_text(text)
        for invalid in (
            text.replace("company-preview/current", "company-site/current"),
            text.replace("try_files $uri =404;", "proxy_pass http://127.0.0.1:8765;", 1),
            text.replace("location = /content-preview { return 308 /content-preview/; }", ""),
            text.replace("server {", "server {" + routes, 1),
            text.replace("/content-preview/index.html;", "/index.html;"),
        ):
            with self.subTest(config=invalid):
                with self.assertRaises(MaintenanceError):
                    validate_nginx_configuration_text(invalid)

    def test_independent_selection_and_static_site_require_exact_isolation(self) -> None:
        site = "huajian-" + "a" * 24
        routes = '''
            location = /selection { return 302 /selection/; }
            location ^~ /selection/ {
                client_max_body_size 65m;
                proxy_pass http://127.0.0.1:8776;
                proxy_set_header Host $host;
                proxy_set_header X-Forwarded-For $remote_addr;
                proxy_set_header X-Forwarded-Proto $scheme;
                proxy_read_timeout 120s;
            }
            location = /SITE {
                return 302 /SITE/;
                add_header X-Robots-Tag "noindex, nofollow, noarchive, nosnippet" always;
            }
            location ^~ /SITE/ {
                alias /opt/huajian-h5/current/;
                index index.html;
                autoindex off;
                limit_except GET { deny all; }
                add_header X-Robots-Tag "noindex, nofollow, noarchive, nosnippet" always;
                add_header Referrer-Policy "no-referrer" always;
                add_header X-Content-Type-Options "nosniff" always;
                add_header Cache-Control "no-cache" always;
            }
        '''.replace("SITE", site)
        text = _valid_nginx_config().replace("server {", "server {" + routes, 1)
        validate_nginx_configuration_text(text)
        split_at = routes.index(f"location = /{site}")
        selection, static = routes[:split_at], routes[split_at:]
        include = "include /etc/nginx/snippets/huajian-h5.conf;"
        dumped = _valid_nginx_config().replace("server {", "server {" + selection + include, 1)
        dumped += "\n# configuration file /etc/nginx/snippets/huajian-h5.conf:\n" + static
        dumped += "\nnginx: configuration file test is successful\n"
        validate_nginx_configuration_text(dumped)
        base = _valid_nginx_config()
        acme_start = base.index("location ^~ /.well-known/acme-challenge/ {")
        acme_end = base.index("}", acme_start) + 1
        third_server = base[:acme_start] + base[acme_end:]
        two_includes = dumped.replace(
            "# configuration file /etc/nginx/snippets/huajian-h5.conf:",
            base.replace("server {", "server {\n" + include + "\n", 1) + third_server
            + "# configuration file /etc/nginx/snippets/huajian-h5.conf:",
        )
        validate_nginx_configuration_text(two_includes)
        for unsafe in (
            dumped.replace(include, ""),
            dumped.replace(include, include + "\n" + include),
            dumped.replace(include, "") + "\n" + include,
            dumped.replace("\nnginx:", "\nlocation /unguarded { proxy_pass http://127.0.0.1:8765; }\nnginx:"),
            text.replace("127.0.0.1:8776", "127.0.0.1:8765"),
            text.replace("127.0.0.1:8776", "external.invalid:8776"),
            text.replace("alias /opt/huajian-h5/current/;", "alias /var/lib/local-tools-portal/;"),
            text.replace("limit_except GET { deny all; }", "limit_except GET POST { deny all; }"),
            text.replace("autoindex off;", "autoindex on;"),
            text.replace('add_header Referrer-Policy "no-referrer" always;', ""),
            text.replace(f"location = /{site}", "location = /unknown"),
            text.replace("location = /selection { return 302 /selection/; }", ""),
            text.replace("server {", "server {" + routes, 1),
            text.replace("server {", "server {\nlocation /unguarded { proxy_pass http://127.0.0.1:8765; }", 1),
            text.replace("return 503;", "return 200;", 1),
        ):
            with self.subTest(unsafe=unsafe), self.assertRaises(MaintenanceError):
                validate_nginx_configuration_text(unsafe)

    def test_production_entrypoints_use_fixed_paths_and_no_environment_overrides(self) -> None:
        source = MODE_SCRIPT.read_text(encoding="utf-8")
        wrapper = MODE_WRAPPER.read_text(encoding="utf-8")
        for fixed_path in (
            "/run/lock/local-tools-portal.deploy.lock",
            "/var/lib/local-tools-portal/maintenance/enabled",
            "/var/www/local-tools-portal-maintenance/index.html",
            "/opt/local-tools-portal/.venv/bin/python",
            "/opt/local-tools-portal/deploy/health_gate.py",
        ):
            self.assertIn(fixed_path, source)
        self.assertNotIn("os.environ", source)
        self.assertNotIn("source ", wrapper)
        self.assertNotIn("/usr/bin/env", wrapper)
        self.assertIn('/usr/bin/python3', wrapper)
        self.assertTrue(os.access(MODE_WRAPPER, os.X_OK))


if __name__ == "__main__":
    unittest.main()
