from __future__ import annotations

import os
import subprocess
import tempfile
import unittest
from pathlib import Path

from deploy.maintenance_mode import MaintenanceError, validate_nginx_configuration_text
from deploy.prepare_maintenance_nginx import (
    LOCATION_INSERTION,
    SERVER_INSERTION,
    _block_spans,
    prepare_candidate,
    transform_active_config,
)


ROOT = Path(__file__).resolve().parents[1]
RENDER_SCRIPT = ROOT / "deploy" / "render_server_configs.sh"


def _render(root: Path, *, https: bool) -> str:
    output = root / ("https" if https else "http")
    environment = os.environ.copy()
    environment.update(
        {
            "APP_DIR": str(ROOT),
            "SERVICE_NAME": "local-tools-portal",
            "SERVER_NAME": "portal.example.invalid" if https else "_",
            "HTTP_SERVER_NAMES": "_ portal.example.invalid" if https else "_",
            "TLS_SERVER_NAME": "portal.example.invalid" if https else "",
            "HTTPS_REDIRECT_SERVER_NAME": "portal.example.invalid" if https else "",
            "NGINX_ENABLE_HTTPS": "true" if https else "false",
            "TLS_CERTIFICATE_PATH": "/etc/cert.pem" if https else "",
            "TLS_CERTIFICATE_KEY_PATH": "/etc/key.pem" if https else "",
        }
    )
    completed = subprocess.run(
        ["/bin/bash", str(RENDER_SCRIPT), str(output)],
        cwd=ROOT,
        env=environment,
        check=False,
        capture_output=True,
        text=True,
    )
    if completed.returncode != 0:
        raise AssertionError(completed.stderr)
    return (output / "local-tools-portal.nginx.conf").read_text(encoding="utf-8")


def _strip_maintenance(
    candidate: str,
    *,
    servers: int,
    guarded_locations_per_server: int = 5,
) -> str:
    stripped = candidate
    for _ in range(servers):
        stripped = stripped.replace(SERVER_INSERTION, "", 1)
    for _ in range(servers * guarded_locations_per_server):
        stripped = stripped.replace(LOCATION_INSERTION, "", 1)
    return stripped


class PrepareMaintenanceNginxTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tempdir = tempfile.TemporaryDirectory(prefix="prepare-maintenance-nginx-")
        self.root = Path(self.tempdir.name)

    def tearDown(self) -> None:
        self.tempdir.cleanup()

    def test_preserves_exact_live_bytes_around_http_and_https_insertions(self) -> None:
        for https, servers in ((False, 1), (True, 3)):
            with self.subTest(https=https):
                expected = _render(self.root, https=https)
                live = _strip_maintenance(expected, servers=servers)
                actual = transform_active_config(live)
                validate_nginx_configuration_text(actual)
                self.assertEqual(_strip_maintenance(actual, servers=servers), live)

    def test_regular_source_writes_new_private_candidate(self) -> None:
        expected = _render(self.root, https=True)
        source = self.root / "live.conf"
        output = self.root / "candidate.conf"
        source.write_text(_strip_maintenance(expected, servers=3), encoding="utf-8")

        prepare_candidate(source.resolve(), output.resolve())

        actual = output.read_text(encoding="utf-8")
        validate_nginx_configuration_text(actual)
        self.assertEqual(_strip_maintenance(actual, servers=3), source.read_text(encoding="utf-8"))
        self.assertEqual(output.stat().st_mode & 0o777, 0o600)
        with self.assertRaises(MaintenanceError):
            prepare_candidate(source.resolve(), output.resolve())

    def test_live_config_without_optional_image_route_is_preserved(self) -> None:
        expected = _render(self.root, https=True)
        live = _strip_maintenance(expected, servers=3)
        marker = "location = /api/changxiang_mirror/images/push {"
        spans = _block_spans(live, marker)
        self.assertEqual(len(spans), 3)
        for start, end in reversed(spans):
            live = live[:start] + live[end:]

        candidate = transform_active_config(live)

        validate_nginx_configuration_text(candidate)
        self.assertNotIn(marker, candidate)
        self.assertEqual(candidate.count("/maintenance/enabled"), 12)
        self.assertEqual(
            _strip_maintenance(
                candidate,
                servers=3,
                guarded_locations_per_server=4,
            ),
            live,
        )

    def test_partial_existing_or_upstream_error_masking_fails_closed(self) -> None:
        expected = _render(self.root, https=False)
        live = _strip_maintenance(expected, servers=1)
        with self.assertRaises(MaintenanceError):
            transform_active_config(live.replace("server {", "server {\n    error_page 502 /oops;", 1))
        with self.assertRaises(MaintenanceError):
            transform_active_config(
                live.replace(
                    "location / {",
                    "location / {" + LOCATION_INSERTION,
                    1,
                )
            )

    def test_symlink_and_hardlink_source_fail_closed(self) -> None:
        expected = _render(self.root, https=False)
        real = self.root / "real.conf"
        real.write_text(_strip_maintenance(expected, servers=1), encoding="utf-8")
        symlink = self.root / "link.conf"
        symlink.symlink_to(real)
        with self.assertRaises(MaintenanceError):
            prepare_candidate(symlink, (self.root / "one.conf").resolve())

        hardlink = self.root / "hard.conf"
        os.link(real, hardlink)
        with self.assertRaises(MaintenanceError):
            prepare_candidate(hardlink.resolve(), (self.root / "two.conf").resolve())


if __name__ == "__main__":
    unittest.main()
