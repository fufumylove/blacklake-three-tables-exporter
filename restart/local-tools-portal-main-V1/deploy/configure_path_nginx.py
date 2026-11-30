"""Mount the existing domain gateway at /tools while retaining IP routes."""
from __future__ import annotations

import argparse
import re
from pathlib import Path

try:
    from deploy.configure_domain_nginx import COMPANY_PLACEHOLDER_HTML, _validate_domain
    from deploy.maintenance_mode import validate_nginx_configuration_text
    from deploy.prepare_maintenance_nginx import _block_spans
except ModuleNotFoundError:
    from configure_domain_nginx import COMPANY_PLACEHOLDER_HTML, _validate_domain
    from maintenance_mode import validate_nginx_configuration_text
    from prepare_maintenance_nginx import _block_spans


def configure_path(text: str, *, domain: str, prefix: str = "/tools") -> str:
    _validate_domain(domain)
    if not re.fullmatch(r"/[a-z][a-z0-9_-]*", prefix):
        raise ValueError("expected one lower-case path segment")
    validate_nginx_configuration_text(text)
    spans = _block_spans(text, "server {")
    if len(spans) != 3:
        raise ValueError("expected captured HTTP/domain/IP gateway")
    start, end = spans[1]
    block = text[start:end]
    if f"server_name {domain} www.{domain};" not in block or "X-Portal-Path-Prefix" in text:
        raise ValueError("unexpected domain gateway")
    if re.search(r"(?m)^    return\s", block):
        raise ValueError("use the gateway captured before the temporary reservation")
    # Server rewrite runs before location selection, so exact machine upload
    # limits and the existing maintenance guards still apply to stripped paths.
    # request_uri stays unchanged across the internal maintenance error redirect.
    routing = (
        "    # Company root is static; only this prefix enters the workstation.\n"
        "    default_type text/html;\n"
        f'    if ($request_uri !~ "^({prefix}(/|\\?|$)|/\\.well-known/acme-challenge/)") {{\n'
        f"        return 200 '{COMPANY_PLACEHOLDER_HTML}';\n"
        "    }\n"
        f"    if ($uri = {prefix}) {{\n"
        f"        return 308 {prefix}/$is_args$args;\n"
        "    }\n"
        f"    rewrite ^{prefix}(/.*)$ $1 break;\n\n"
    )
    insertion = block.index("    ssl_certificate ")
    block = block[:insertion] + routing + block[insertion:]
    block = block.replace("        proxy_set_header Host $host;", f'        proxy_set_header X-Portal-Path-Prefix "{prefix}";\n        proxy_set_header Host $host;')
    ip_start, ip_end = spans[2]
    ip_block = text[ip_start:ip_end].replace("        proxy_set_header Host $host;", '        proxy_set_header X-Portal-Path-Prefix "";\n        proxy_set_header Host $host;')
    result = text[:start] + block + text[end:ip_start] + ip_block + text[ip_end:]
    validate_nginx_configuration_text(result)
    return result


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--source", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--domain", required=True)
    parser.add_argument("--prefix", default="/tools")
    args = parser.parse_args()
    with args.output.open("x") as target:
        target.write(configure_path(args.source.read_text(), domain=args.domain, prefix=args.prefix))
