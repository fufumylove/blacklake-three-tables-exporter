import unittest

from deploy.configure_path_nginx import configure_path
from deploy.maintenance_mode import validate_nginx_configuration_text
from tests.test_nginx_changxiang_limits import _render, _server_blocks


class PathGatewayTests(unittest.TestCase):
    def test_renderer_routes_company_and_mounted_workstation(self):
        text, env, _ = _render(https=True, tls_server_name="121.43.152.194",
                               https_domain="orientgrow.com", path_prefix="/tools")
        http, domain, ip = _server_blocks(text)
        self.assertIn("公司官网筹备中", domain)
        self.assertIn("rewrite ^/tools(/.*)$ $1 break;", domain)
        self.assertIn("return 308 /tools/$is_args$args;", domain)
        self.assertEqual(domain.count('X-Portal-Path-Prefix "/tools";'), domain.count('proxy_pass '))
        self.assertEqual(ip.count('X-Portal-Path-Prefix "";'), ip.count('proxy_pass '))
        self.assertNotIn("rewrite ^/tools", ip)
        self.assertNotIn("proxy_pass", http)
        for block in (domain, ip):
            self.assertIn("client_max_body_size 32m;", block)
            self.assertIn("proxy_read_timeout 7200s;", block)
            self.assertIn("location = /api/changxiang_mirror/push", block)
        self.assertIn("PORTAL_PUBLIC_BASE_URL=https://orientgrow.com/tools\n", env)
        self.assertIn("PORTAL_PATH_PREFIX=/tools\n", env)
        validate_nginx_configuration_text(text)

    def test_bad_or_duplicate_mount_is_rejected(self):
        text, _, _ = _render(https=True, tls_server_name="121.43.152.194", https_domain="orientgrow.com")
        for prefix in ("tools", "/tools/../x", "/tools;", "/tools/x"):
            with self.assertRaises(ValueError):
                configure_path(text, domain="orientgrow.com", prefix=prefix)
        mounted = configure_path(text, domain="orientgrow.com")
        with self.assertRaises(ValueError):
            configure_path(mounted, domain="orientgrow.com")
