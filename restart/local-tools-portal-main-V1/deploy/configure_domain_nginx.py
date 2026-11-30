"""Add a domain certificate while preserving the existing IP HTTPS gateway.

Accepts the managed three-server HTTPS configuration, either freshly rendered
from nginx.site.conf.template or captured from the active server. Does not
install files, reload Nginx, or change application settings.
"""

from __future__ import annotations

import argparse
import ipaddress
import re
from pathlib import Path

try:
    from deploy.maintenance_mode import validate_nginx_configuration_text
    from deploy.prepare_maintenance_nginx import _block_spans
except ModuleNotFoundError:
    from maintenance_mode import validate_nginx_configuration_text
    from prepare_maintenance_nginx import _block_spans


COMPANY_PLACEHOLDER_HTML = (
    '<!doctype html><html lang="zh-CN"><meta charset="utf-8">'
    '<meta name="viewport" content="width=device-width,initial-scale=1">'
    '<title>ORIENTGROW</title><body style="margin:0;min-height:100vh;display:grid;'
    'place-items:center;background:#f5f7fa;color:#234e70;font-family:Arial,sans-serif;'
    'text-align:center"><main><h1 style="letter-spacing:.08em">ORIENTGROW</h1>'
    '<p>公司官网筹备中</p></main></body></html>'
)


def _validate_domain(domain: str) -> None:
    if not re.fullmatch(r"[a-z0-9](?:[a-z0-9-]*[a-z0-9])?(?:\.[a-z0-9](?:[a-z0-9-]*[a-z0-9])?)+", domain):
        raise ValueError("domain must be a plain lower-case DNS name")


def configure_domain(text: str, *, domain: str, ip: str) -> str:
    _validate_domain(domain)
    ipaddress.IPv4Address(ip)
    if "portal_https_redirect_host" in text:
        raise ValueError("domain gateway is already configured")
    validate_nginx_configuration_text(text)
    spans = _block_spans(text, "server {")
    if len(spans) != 3:
        raise ValueError("expected the managed three-server HTTPS configuration")
    compatibility, redirect, tls = [text[a:b] for a, b in spans]
    if (
        "listen 80 default_server;" not in compatibility
        or "listen 80;" not in redirect
        or "listen 443 ssl default_server;" not in tls
        or f"server_name {ip};" not in redirect
        or f"server_name {ip};" not in tls
    ):
        raise ValueError("unexpected existing IP gateway")

    http = redirect.replace("listen 80;", "listen 80 default_server;")
    http = http.replace("listen [::]:80;", "listen [::]:80 default_server;")
    http = http.replace(f"server_name {ip};", f"server_name {ip} {domain} www.{domain};")
    http = http.replace(f"https://{ip}$request_uri", "https://$portal_https_redirect_host$request_uri")

    domain_tls = tls.replace("443 ssl default_server;", "443 ssl;")
    domain_tls = domain_tls.replace(f"server_name {ip};", f"server_name {domain} www.{domain};")
    for directive, filename in (("ssl_certificate", "fullchain.pem"), ("ssl_certificate_key", "privkey.pem")):
        domain_tls, count = re.subn(
            rf"(?m)^([ \t]*){directive}\s+[^;\n]+;",
            rf'\g<1>{directive} "/etc/letsencrypt/live/{domain}/{filename}";',
            domain_tls,
        )
        if count != 1:
            raise ValueError("unexpected certificate configuration")

    # Keep the existing maintenance validator's three-server/two-ACME contract.
    # HTTP-01 validation uses the shared HTTP gateway; the domain TLS gateway
    # also serves the same ACME path without authentication or maintenance.
    acme = _block_spans(redirect, "location ^~ /.well-known/acme-challenge/ {")
    if len(acme) != 1:
        raise ValueError("expected a single ACME webroot")
    a, b = acme[0]
    acme_block = "    " + redirect[a:b] + "\n\n"
    insertion = domain_tls.index("    location = /api/changxiang_mirror/push {")
    domain_tls = domain_tls[:insertion] + acme_block + domain_tls[insertion:]
    host_map = (
        "# Domain HTTPS gateway; unknown HTTP hosts use the fixed domain.\n"
        "map $host $portal_https_redirect_host {\n"
        f"    default {domain};\n"
        f"    {ip} {ip};\n"
        "}\n\n"
    )
    # The original IP TLS block is retained byte for byte, including any
    # separately managed includes, upload limits, and proxy timeouts.
    result = text[:spans[0][0]] + host_map + http + "\n\n" + domain_tls + "\n\n" + tls + text[spans[-1][1]:]
    validate_nginx_configuration_text(result)
    return result


def configure_subdomain(text: str, *, company_domain: str, subdomain: str, ip: str) -> str:
    """Move the domain gateway to a subdomain and reserve the company hosts.

    The company reservation is deliberately a server-level static response:
    no company URL, including /login or /api, reaches the workstation upstream.
    The three workstation blocks retain the existing maintenance contract.
    """
    _validate_domain(company_domain)
    _validate_domain(subdomain)
    ipaddress.IPv4Address(ip)
    if not subdomain.endswith("." + company_domain) or subdomain == "www." + company_domain:
        raise ValueError("workstation needs a distinct company subdomain")
    validate_nginx_configuration_text(text)
    spans = _block_spans(text, "server {")
    if len(spans) != 3:
        raise ValueError("expected an existing three-server domain gateway")
    http, domain_tls, ip_tls = [text[a:b] for a, b in spans]
    old_names = f"server_name {company_domain} www.{company_domain};"
    if old_names not in domain_tls or f"server_name {ip};" not in ip_tls:
        raise ValueError("existing domain gateway does not match")
    if re.search(r"(?m)^    return\s", domain_tls):
        raise ValueError("use the captured gateway before a temporary reservation")
    http = http.replace(
        f"server_name {ip} {company_domain} www.{company_domain};",
        f"server_name {ip} {company_domain} www.{company_domain} {subdomain};",
    )
    if f" {subdomain};" not in http:
        raise ValueError("unexpected shared HTTP gateway")
    tools_tls = domain_tls.replace(old_names, f"server_name {subdomain};")
    tools_tls = tools_tls.replace(
        f"/etc/letsencrypt/live/{company_domain}/",
        f"/etc/letsencrypt/live/{subdomain}/",
    )
    company_tls = (
        "# Reserved company website; isolated from the workstation upstream.\n"
        "server {\n"
        "    listen 443 ssl;\n"
        "    listen [::]:443 ssl;\n"
        f"    server_name {company_domain} www.{company_domain};\n"
        f'    ssl_certificate "/etc/letsencrypt/live/{company_domain}/fullchain.pem";\n'
        f'    ssl_certificate_key "/etc/letsencrypt/live/{company_domain}/privkey.pem";\n'
        "    ssl_protocols TLSv1.2 TLSv1.3;\n"
        "    ssl_session_tickets off;\n"
        "    default_type text/html;\n"
        '    add_header Cache-Control "no-store" always;\n'
        f"    return 200 '{COMPANY_PLACEHOLDER_HTML}';\n"
        "}\n"
    )
    preamble = text[:spans[0][0]]
    map_entry = f"    {ip} {ip};"
    if preamble.count(map_entry) != 1:
        raise ValueError("unexpected redirect host map")
    preamble = preamble.replace(map_entry, map_entry + f"\n    {subdomain} {subdomain};")
    result = preamble + http + "\n\n" + tools_tls + "\n\n" + ip_tls + "\n\n" + company_tls
    validate_nginx_configuration_text(result)
    return result


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--source", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--domain", required=True)
    parser.add_argument("--ip", required=True)
    parser.add_argument("--company-domain")
    args = parser.parse_args()
    rendered = configure_domain(args.source.read_text(), domain=args.company_domain or args.domain, ip=args.ip)
    if args.company_domain:
        rendered = configure_subdomain(rendered, company_domain=args.company_domain, subdomain=args.domain, ip=args.ip)
    with args.output.open("x") as output:
        output.write(rendered)


if __name__ == "__main__":
    main()
