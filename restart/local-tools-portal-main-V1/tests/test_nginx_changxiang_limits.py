from __future__ import annotations

import os
import subprocess
import tempfile
import unittest
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
TEMPLATE_PATH = ROOT / "deploy" / "nginx.site.conf.template"
RENDER_SCRIPT = ROOT / "deploy" / "render_server_configs.sh"
LEGACY_STATIC_CONFIG = ROOT / "deploy" / "alaxiu-tools-portal.nginx.conf"
SERVER_ENV_EXAMPLE = ROOT / "deploy" / "server.env.example"
MAINTENANCE_INTERNAL_URI = "/__local_tools_portal_maintenance.html"
MAINTENANCE_MARKER = "/var/lib/local-tools-portal/maintenance/enabled"
MAINTENANCE_PAGE = "/var/www/local-tools-portal-maintenance/index.html"
MAINTENANCE_LOCATION_MARKERS = (
    "location = /api/changxiang_mirror/push {",
    "location = /api/changxiang_mirror/images/push {",
    "location = /api/changxiang_mirror/streaming/push {",
    "location = /api/changxiang_mirror/streaming/assets/push {",
    "location / {",
)


def _braced_blocks(text: str, marker: str) -> list[str]:
    blocks: list[str] = []
    search_from = 0
    while True:
        start = text.find(marker, search_from)
        if start < 0:
            return blocks
        depth = 0
        for index in range(start, len(text)):
            if text[index] == "{":
                depth += 1
            elif text[index] == "}":
                depth -= 1
                if depth == 0:
                    blocks.append(text[start : index + 1])
                    search_from = index + 1
                    break
        else:
            raise AssertionError(f"unterminated block: {marker}")


def _exact_push_locations(text: str) -> list[str]:
    return _braced_blocks(text, "location = /api/changxiang_mirror/push {")


def _exact_image_push_locations(text: str) -> list[str]:
    return _braced_blocks(text, "location = /api/changxiang_mirror/images/push {")


def _exact_streaming_control_locations(text: str) -> list[str]:
    return _braced_blocks(text, "location = /api/changxiang_mirror/streaming/push {")


def _exact_streaming_asset_locations(text: str) -> list[str]:
    return _braced_blocks(
        text,
        "location = /api/changxiang_mirror/streaming/assets/push {",
    )


def _server_blocks(text: str) -> list[str]:
    return _braced_blocks(text, "server {")


def _render(
    *,
    https: bool,
    server_name: str = "_",
    http_server_names: str | None = None,
    tls_server_name: str | None = None,
    redirect_server_name: str | None = None,
    public_base_url: str | None = None,
    https_domain: str | None = None,
    company_domain: str | None = None,
    path_prefix: str | None = None,
    expect_success: bool = True,
) -> tuple[str, str, subprocess.CompletedProcess[str]]:
    with tempfile.TemporaryDirectory(prefix="portal-nginx-render-") as temp_dir:
        output_dir = Path(temp_dir) / "generated"
        environment = os.environ.copy()
        for key in (
            "HTTP_SERVER_NAMES",
            "TLS_SERVER_NAME",
            "HTTPS_REDIRECT_SERVER_NAME",
            "PORTAL_PUBLIC_BASE_URL",
            "PORTAL_HTTPS_DOMAIN",
            "PORTAL_HTTPS_COMPANY_DOMAIN",
            "PORTAL_HTTPS_PATH_PREFIX",
        ):
            environment.pop(key, None)
        environment.update(
            {
                "APP_DIR": str(ROOT),
                "SERVICE_NAME": "local-tools-portal-test",
                "SERVER_NAME": server_name,
                "NGINX_ENABLE_HTTPS": "true" if https else "false",
                "ACME_WEBROOT": "/var/www/letsencrypt",
                "TLS_CERTIFICATE_PATH": "/etc/letsencrypt/live/121.43.152.194/fullchain.pem"
                if https
                else "",
                "TLS_CERTIFICATE_KEY_PATH": "/etc/letsencrypt/live/121.43.152.194/privkey.pem"
                if https
                else "",
            }
        )
        optional = {
            "HTTP_SERVER_NAMES": http_server_names,
            "TLS_SERVER_NAME": tls_server_name,
            "HTTPS_REDIRECT_SERVER_NAME": redirect_server_name,
            "PORTAL_PUBLIC_BASE_URL": public_base_url,
            "PORTAL_HTTPS_DOMAIN": https_domain,
            "PORTAL_HTTPS_COMPANY_DOMAIN": company_domain,
            "PORTAL_HTTPS_PATH_PREFIX": path_prefix,
        }
        environment.update({key: value for key, value in optional.items() if value is not None})
        completed = subprocess.run(
            ["bash", str(RENDER_SCRIPT), str(output_dir)],
            cwd=ROOT,
            env=environment,
            check=False,
            capture_output=True,
            text=True,
            timeout=20,
        )
        if expect_success and completed.returncode != 0:
            raise AssertionError(
                f"nginx render failed ({completed.returncode})\n"
                f"stdout:\n{completed.stdout}\nstderr:\n{completed.stderr}"
            )
        if not expect_success:
            return "", "", completed
        nginx_text = (output_dir / "local-tools-portal-test.nginx.conf").read_text(
            encoding="utf-8"
        )
        env_text = (output_dir / "local-tools-portal-test.env.example").read_text(
            encoding="utf-8"
        )
        return nginx_text, env_text, completed


class ChangxiangNginxLimitTests(unittest.TestCase):
    required_push_directives = (
        "client_max_body_size 512m;",
        "client_body_timeout 120s;",
        "limit_req zone=changxiang_push_rate burst=4 nodelay;",
        "limit_conn changxiang_push_conn 2;",
        "limit_req_status 429;",
        "limit_conn_status 429;",
        "proxy_request_buffering on;",
    )
    required_image_push_directives = (
        "client_max_body_size 32m;",
        "client_body_timeout 120s;",
        "limit_req zone=changxiang_image_push_rate burst=60 nodelay;",
        "limit_conn changxiang_image_push_conn 8;",
        "limit_req_status 429;",
        "limit_conn_status 429;",
        "proxy_request_buffering on;",
    )

    def _assert_maintenance_contract(
        self,
        text: str,
        *,
        expected_server_count: int,
        expected_acme_count: int,
    ) -> None:
        servers = _server_blocks(text)
        self.assertEqual(len(servers), expected_server_count)
        self.assertNotIn("proxy_intercept_errors", text)
        self.assertNotRegex(text, r"(?m)^\s*error_page\s+502(?:\s|;)")

        error_page = f"error_page 503 =503 {MAINTENANCE_INTERNAL_URI};"
        internal_marker = f"location = {MAINTENANCE_INTERNAL_URI} {{"
        expected_internal_lines = [
            internal_marker,
            "internal;",
            f"alias {MAINTENANCE_PAGE};",
            "default_type text/html;",
            "charset utf-8;",
            'add_header Cache-Control "no-store" always;',
            'add_header Retry-After "120" always;',
            'add_header X-Content-Type-Options "nosniff" always;',
            "}",
        ]
        observed_acme_count = 0

        for server in servers:
            self.assertEqual(server.count(error_page), 1)
            internal_locations = _braced_blocks(server, internal_marker)
            self.assertEqual(len(internal_locations), 1)
            self.assertEqual(
                [line.strip() for line in internal_locations[0].splitlines()],
                expected_internal_lines,
            )

            self.assertEqual(
                server.count(f"if (-f {MAINTENANCE_MARKER})"),
                len(MAINTENANCE_LOCATION_MARKERS),
            )
            for location_marker in MAINTENANCE_LOCATION_MARKERS:
                locations = _braced_blocks(server, location_marker)
                self.assertEqual(len(locations), 1, location_marker)
                self.assertIn(f"if (-f {MAINTENANCE_MARKER})", locations[0])
                self.assertIn("return 503;", locations[0])

            acme_locations = _braced_blocks(
                server,
                "location ^~ /.well-known/acme-challenge/ {",
            )
            observed_acme_count += len(acme_locations)
            for location in acme_locations:
                self.assertNotIn(MAINTENANCE_MARKER, location)
                self.assertNotIn("return 503;", location)

        self.assertEqual(observed_acme_count, expected_acme_count)
        self.assertEqual(text.count(error_page), expected_server_count)
        self.assertEqual(text.count(f"alias {MAINTENANCE_PAGE};"), expected_server_count)

    def _assert_shared_limits(self, text: str, *, push_location_count: int) -> list[str]:
        self.assertEqual(
            text.count(
                "limit_req_zone $binary_remote_addr zone=changxiang_push_rate:10m rate=12r/m;"
            ),
            1,
        )
        self.assertEqual(
            text.count("limit_conn_zone $binary_remote_addr zone=changxiang_push_conn:10m;"),
            1,
        )
        self.assertEqual(
            text.count(
                "limit_req_zone $binary_remote_addr zone=changxiang_image_push_rate:10m rate=30r/s;"
            ),
            1,
        )
        self.assertEqual(
            text.count(
                "limit_conn_zone $binary_remote_addr zone=changxiang_image_push_conn:10m;"
            ),
            1,
        )
        locations = _exact_push_locations(text)
        self.assertEqual(len(locations), push_location_count)
        for location in locations:
            for directive in self.required_push_directives:
                self.assertIn(directive, location)
        image_locations = _exact_image_push_locations(text)
        self.assertEqual(len(image_locations), push_location_count)
        for location in image_locations:
            for directive in self.required_image_push_directives:
                self.assertIn(directive, location)
        streaming_controls = _exact_streaming_control_locations(text)
        streaming_assets = _exact_streaming_asset_locations(text)
        self.assertEqual(len(streaming_controls), push_location_count)
        self.assertEqual(len(streaming_assets), push_location_count)
        for locations in (streaming_controls, streaming_assets):
            proxied = [location for location in locations if "proxy_pass" in location]
            redirected = [location for location in locations if "return 308" in location]
            self.assertEqual(len(proxied), 1 if push_location_count == 1 else 2)
            self.assertEqual(len(redirected), 0 if push_location_count == 1 else 1)
            for location in proxied:
                self.assertIn("proxy_read_timeout 7200s;", location)
                self.assertIn("proxy_request_buffering on;", location)
            for location in redirected:
                self.assertNotIn("proxy_pass", location)
        self.assertNotRegex(text, r"__[A-Z0-9_]+__")
        return locations

    def test_single_managed_template_replaces_drifting_static_copy(self) -> None:
        self.assertTrue(TEMPLATE_PATH.is_file())
        self.assertFalse(
            LEGACY_STATIC_CONFIG.exists(),
            "legacy static Nginx copy must stay removed; render from nginx.site.conf.template",
        )
        renderer = RENDER_SCRIPT.read_text(encoding="utf-8")
        self.assertEqual(renderer.count('"$SCRIPT_DIR/nginx.site.conf.template"'), 1)

    def test_server_env_disables_year_filter_for_all_history(self) -> None:
        text = SERVER_ENV_EXAMPLE.read_text(encoding="utf-8")
        self.assertIn("# 全部模块同步完整历史", text)
        self.assertIn("\nCHANGXIANG_SYNC_YEAR=\n", text)

    def test_default_http_render_remains_backward_compatible(self) -> None:
        text, env_text, _ = _render(https=False)
        locations = self._assert_shared_limits(text, push_location_count=1)
        self._assert_maintenance_contract(
            text,
            expected_server_count=1,
            expected_acme_count=1,
        )
        self.assertEqual(text.count("listen 80 default_server;"), 1)
        self.assertEqual(text.count("listen [::]:80 default_server;"), 1)
        self.assertNotIn("listen 443", text)
        self.assertEqual(text.count("location ^~ /.well-known/acme-challenge/"), 1)
        self.assertIn('root "/var/www/letsencrypt";', text)
        self.assertIn("proxy_pass http://127.0.0.1:8765;", locations[0])
        self.assertNotIn("return 308", locations[0])
        self.assertIn("client_max_body_size 2048m;", text)
        self.assertIn("PORTAL_PUBLIC_BASE_URL=\n", env_text)

    def test_https_render_preserves_ip_tls_defaults_acme_and_all_push_limits(self) -> None:
        text, env_text, _ = _render(
            https=True,
            http_server_names="121.43.152.194 orientgrow.com www.orientgrow.com",
            tls_server_name="121.43.152.194",
            redirect_server_name="121.43.152.194",
        )
        locations = self._assert_shared_limits(text, push_location_count=3)
        self._assert_maintenance_contract(
            text,
            expected_server_count=3,
            expected_acme_count=2,
        )
        self.assertEqual(text.count("listen 80 default_server;"), 1)
        self.assertEqual(text.count("listen [::]:80 default_server;"), 1)
        self.assertEqual(text.count("listen 443 ssl default_server;"), 1)
        self.assertEqual(text.count("listen [::]:443 ssl default_server;"), 1)
        self.assertEqual(text.count("location ^~ /.well-known/acme-challenge/"), 2)
        self.assertIn("ssl_session_tickets off;", text)
        self.assertIn(
            'ssl_certificate "/etc/letsencrypt/live/121.43.152.194/fullchain.pem";',
            text,
        )
        self.assertIn(
            'ssl_certificate_key "/etc/letsencrypt/live/121.43.152.194/privkey.pem";',
            text,
        )
        self.assertIn("proxy_pass http://127.0.0.1:8765;", locations[0])
        self.assertIn("return 308 https://121.43.152.194$request_uri;", locations[1])
        self.assertIn("proxy_pass http://127.0.0.1:8765;", locations[2])
        self.assertEqual(text.count("client_max_body_size 512m;"), 3)
        self.assertEqual(text.count("client_max_body_size 32m;"), 3)
        self.assertIn("PORTAL_PUBLIC_BASE_URL=https://121.43.152.194\n", env_text)

    def test_multi_name_legacy_input_derives_one_tls_name_and_safe_public_url(self) -> None:
        text, env_text, _ = _render(
            https=True,
            server_name="121.43.152.194 orientgrow.com www.orientgrow.com",
        )
        servers = _server_blocks(text)
        compatibility = next(block for block in servers if "listen 80 default_server;" in block)
        redirect = next(
            block
            for block in servers
            if "listen 80;" in block and "listen 443" not in block
        )
        tls = next(block for block in servers if "listen 443 ssl default_server;" in block)

        self.assertIn("server_name orientgrow.com www.orientgrow.com;", compatibility)
        self.assertNotIn("return 308", compatibility)
        self.assertIn("server_name 121.43.152.194;", redirect)
        self.assertIn("return 308 https://121.43.152.194$request_uri;", redirect)
        self.assertNotIn("orientgrow.com", redirect)
        self.assertIn("server_name 121.43.152.194;", tls)
        self.assertNotIn("orientgrow.com", tls)
        self.assertIn("PORTAL_PUBLIC_BASE_URL=https://121.43.152.194\n", env_text)
        self.assertNotIn("PORTAL_PUBLIC_BASE_URL=https://121.43.152.194 orientgrow.com", env_text)

    def test_http_multi_name_public_url_uses_first_non_catchall_name(self) -> None:
        text, env_text, _ = _render(
            https=False,
            server_name="_ orientgrow.com www.orientgrow.com",
        )
        self.assertIn("server_name _ orientgrow.com www.orientgrow.com;", text)
        self.assertIn("PORTAL_PUBLIC_BASE_URL=http://orientgrow.com\n", env_text)

    def test_tls_server_name_rejects_a_list(self) -> None:
        _, _, completed = _render(
            https=True,
            http_server_names="121.43.152.194 orientgrow.com",
            tls_server_name="121.43.152.194 orientgrow.com",
            expect_success=False,
        )
        self.assertNotEqual(completed.returncode, 0)
        self.assertIn("TLS_SERVER_NAME", completed.stderr)

    def test_redirect_name_must_match_certificate_name(self) -> None:
        _, _, completed = _render(
            https=True,
            http_server_names="121.43.152.194 orientgrow.com",
            tls_server_name="121.43.152.194",
            redirect_server_name="orientgrow.com",
            expect_success=False,
        )
        self.assertNotEqual(completed.returncode, 0)
        self.assertIn("TLS_SERVER_NAME", completed.stderr)

    def test_explicit_public_base_url_rejects_server_name_lists(self) -> None:
        _, _, completed = _render(
            https=False,
            server_name="orientgrow.com www.orientgrow.com",
            public_base_url="http://orientgrow.com http://www.orientgrow.com",
            expect_success=False,
        )
        self.assertNotEqual(completed.returncode, 0)
        self.assertIn("PORTAL_PUBLIC_BASE_URL", completed.stderr)


if __name__ == "__main__":
    unittest.main()
