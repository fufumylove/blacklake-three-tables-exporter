#!/usr/bin/env python3
from __future__ import annotations

import argparse
import hashlib
import json
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):  # noqa: ANN001
        return None


def request(
    url: str,
    *,
    follow_redirects: bool = True,
    timeout: float = 8.0,
) -> tuple[int, bytes, dict[str, str]]:
    handlers: list[urllib.request.BaseHandler] = [urllib.request.ProxyHandler({})]
    if not follow_redirects:
        handlers.append(NoRedirect())
    opener = urllib.request.build_opener(*handlers)
    req = urllib.request.Request(url, headers={"User-Agent": "local-tools-portal-release-smoke/1"})
    try:
        with opener.open(req, timeout=timeout) as response:
            return response.status, response.read(), {
                key.lower(): value for key, value in response.headers.items()
            }
    except urllib.error.HTTPError as exc:
        return exc.code, exc.read(), {key.lower(): value for key, value in exc.headers.items()}


def run_smoke(base_url: str, asset_file: Path, *, allow_setup_admin: bool = False) -> None:
    normalized = base_url.rstrip("/")
    parsed = urllib.parse.urlsplit(normalized)
    if parsed.scheme not in {"http", "https"} or not parsed.netloc:
        raise RuntimeError("公网地址必须是单个 http/https URL")

    health_status, health_body, _ = request(f"{normalized}/health")
    if health_status != 200:
        raise RuntimeError(f"公网 health 返回 HTTP {health_status}")
    try:
        health_payload = json.loads(health_body.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise RuntimeError("公网 health 不是有效 JSON") from exc
    if health_payload.get("ok") is not True:
        raise RuntimeError("公网 health 未返回 ok=true")

    login_status, _, _ = request(f"{normalized}/login")
    if login_status != 200:
        raise RuntimeError(f"公网登录页返回 HTTP {login_status}")

    protected_status, _, protected_headers = request(
        f"{normalized}/tools/purchase_inbound", follow_redirects=False
    )
    location = protected_headers.get("location", "")
    allowed_locations = ("/login", "/setup-admin") if allow_setup_admin else ("/login",)
    if protected_status not in {301, 302, 303, 307, 308} or not any(
        path in location for path in allowed_locations
    ):
        raise RuntimeError("公网受保护路由没有重定向到登录页")

    asset_status, asset_body, _ = request(f"{normalized}/static/vendor/lucide/lucide.min.js")
    if asset_status != 200:
        raise RuntimeError(f"公网关键静态资产返回 HTTP {asset_status}")
    if hashlib.sha256(asset_body).digest() != hashlib.sha256(asset_file.read_bytes()).digest():
        raise RuntimeError("公网关键静态资产与当前 release 不一致")


def main() -> int:
    parser = argparse.ArgumentParser(description="验证 health、登录保护和关键静态资产。")
    parser.add_argument("--base-url", required=True)
    parser.add_argument("--asset-file", required=True, type=Path)
    args = parser.parse_args()
    run_smoke(args.base_url, args.asset_file)
    print("http_smoke=OK health=200 login=200 protected=redirect static=match")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
