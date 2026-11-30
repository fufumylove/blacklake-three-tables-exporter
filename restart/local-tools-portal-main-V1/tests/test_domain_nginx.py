from __future__ import annotations

import unittest

from deploy.configure_domain_nginx import configure_domain, configure_subdomain
from deploy.maintenance_mode import validate_nginx_configuration_text
from tests.test_nginx_changxiang_limits import _render, _server_blocks


class DomainGatewayTests(unittest.TestCase):
    def setUp(self) -> None:
        self.source, _, _ = _render(
            https=True,
            http_server_names="121.43.152.194 orientgrow.com www.orientgrow.com",
            tls_server_name="121.43.152.194",
        )

    def test_domain_certificate_preserves_ip_and_maintenance_boundaries(self) -> None:
        result = configure_domain(self.source, domain="orientgrow.com", ip="121.43.152.194")
        http, domain_tls, ip_tls = _server_blocks(result)
        self.assertEqual(ip_tls, _server_blocks(self.source)[-1])
        self.assertIn("default orientgrow.com;", result)
        self.assertIn("121.43.152.194 121.43.152.194;", result)
        self.assertIn("return 308 https://$portal_https_redirect_host$request_uri;", http)
        self.assertNotIn("proxy_pass", http)
        self.assertIn("server_name orientgrow.com www.orientgrow.com;", domain_tls)
        self.assertIn('/live/orientgrow.com/fullchain.pem";', domain_tls)
        self.assertIn('/live/orientgrow.com/privkey.pem";', domain_tls)
        self.assertNotIn("default_server", domain_tls)
        self.assertIn("client_max_body_size 512m;", domain_tls)
        self.assertIn("client_max_body_size 32m;", domain_tls)
        self.assertIn("proxy_read_timeout 7200s;", domain_tls)
        self.assertEqual(result.count("location ^~ /.well-known/acme-challenge/"), 2)
        validate_nginx_configuration_text(result)

    def test_rejects_unsafe_domain_and_unexpected_baseline(self) -> None:
        for name in ("orientgrow.com;", "$host", "orientgrow.com www.orientgrow.com", "../orientgrow.com"):
            with self.subTest(name=name), self.assertRaises(ValueError):
                configure_domain(self.source, domain=name, ip="121.43.152.194")
        with self.assertRaises(ValueError):
            configure_domain(self.source, domain="orientgrow.com", ip="127.0.0.1")
        result = configure_domain(self.source, domain="orientgrow.com", ip="121.43.152.194")
        with self.assertRaises(ValueError):
            configure_domain(result, domain="orientgrow.com", ip="121.43.152.194")

    def test_renderer_uses_domain_for_public_links(self) -> None:
        text, env_text, _ = _render(
            https=True,
            tls_server_name="121.43.152.194",
            https_domain="orientgrow.com",
        )
        self.assertIn("PORTAL_PUBLIC_BASE_URL=https://orientgrow.com\n", env_text)
        self.assertIn("server_name orientgrow.com www.orientgrow.com;", text)
        self.assertIn('/live/121.43.152.194/fullchain.pem";', text)
        validate_nginx_configuration_text(text)

    def test_subdomain_keeps_company_urls_out_of_the_workstation(self) -> None:
        gateway = configure_domain(self.source, domain="orientgrow.com", ip="121.43.152.194")
        result = configure_subdomain(gateway, company_domain="orientgrow.com", subdomain="tools.orientgrow.com", ip="121.43.152.194")
        http, tools_tls, ip_tls, company_tls = _server_blocks(result)
        self.assertIn("tools.orientgrow.com tools.orientgrow.com;", result)
        self.assertIn("tools.orientgrow.com;", http)
        self.assertIn("server_name tools.orientgrow.com;", tools_tls)
        self.assertNotIn("www.tools.orientgrow.com", result)
        self.assertIn('/live/tools.orientgrow.com/fullchain.pem";', tools_tls)
        self.assertEqual(ip_tls, _server_blocks(self.source)[-1])
        self.assertIn("server_name orientgrow.com www.orientgrow.com;", company_tls)
        self.assertIn("公司官网筹备中", company_tls)
        self.assertNotIn("proxy_pass", company_tls)
        self.assertNotIn("location", company_tls)
        validate_nginx_configuration_text(result)

    def test_subdomain_renderer_and_public_url(self) -> None:
        text, env_text, _ = _render(
            https=True, tls_server_name="121.43.152.194",
            https_domain="tools.orientgrow.com", company_domain="orientgrow.com",
        )
        self.assertIn("PORTAL_PUBLIC_BASE_URL=https://tools.orientgrow.com\n", env_text)
        self.assertEqual(len(_server_blocks(text)), 4)
        validate_nginx_configuration_text(text)

    def test_subdomain_rejects_company_alias_and_unrelated_host(self) -> None:
        gateway = configure_domain(self.source, domain="orientgrow.com", ip="121.43.152.194")
        for domain in ("www.orientgrow.com", "orientgrow.com", "tools.example.com"):
            with self.subTest(domain=domain), self.assertRaises(ValueError):
                configure_subdomain(gateway, company_domain="orientgrow.com", subdomain=domain, ip="121.43.152.194")


if __name__ == "__main__":
    unittest.main()
