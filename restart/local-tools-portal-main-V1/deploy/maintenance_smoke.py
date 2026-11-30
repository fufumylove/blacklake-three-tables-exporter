#!/usr/bin/env python3
"""Verify the public portal is serving the planned-maintenance response."""

from __future__ import annotations

import argparse
import re
import sys
import urllib.error
import urllib.parse
import urllib.request
from email.message import Message
from typing import BinaryIO


MAX_RESPONSE_BYTES = 1024 * 1024
REQUEST_TIMEOUT_SECONDS = 8.0
REQUIRED_BODY_TEXT = ("系统更新中", "数据不会受到影响")


class MaintenanceSmokeError(RuntimeError):
    """A value-free maintenance acceptance failure."""


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):  # noqa: ANN001
        return None


def _root_url(base_url: str) -> str:
    try:
        parsed = urllib.parse.urlsplit(str(base_url or "").strip())
        hostname = parsed.hostname
        port = parsed.port
    except ValueError:
        raise MaintenanceSmokeError("invalid_base_url") from None
    if (
        parsed.scheme not in {"http", "https"}
        or not parsed.netloc
        or hostname is None
        or port is not None and not 1 <= port <= 65535
        or parsed.username is not None
        or parsed.password is not None
        or not re.fullmatch(r"(?:/[a-z][a-z0-9_-]*)?/?", parsed.path)
        or parsed.query
        or parsed.fragment
    ):
        raise MaintenanceSmokeError("invalid_base_url")
    return urllib.parse.urlunsplit((parsed.scheme, parsed.netloc, parsed.path.rstrip("/") + "/", "", ""))


def _read_bounded(handle: BinaryIO) -> bytes:
    body = handle.read(MAX_RESPONSE_BYTES + 1)
    if len(body) > MAX_RESPONSE_BYTES:
        raise MaintenanceSmokeError("response_too_large")
    return body


def _headers(message: Message) -> dict[str, tuple[str, ...]]:
    return {
        name: tuple(message.get_all(name, []))
        for name in ("Cache-Control", "Retry-After", "X-Content-Type-Options")
    }


def _request(base_url: str) -> tuple[int, bytes, dict[str, tuple[str, ...]]]:
    opener = urllib.request.build_opener(
        urllib.request.ProxyHandler({}),
        _NoRedirect(),
    )
    request = urllib.request.Request(
        _root_url(base_url),
        headers={
            "Accept": "text/html",
            "Connection": "close",
            "User-Agent": "local-tools-portal-maintenance-smoke/1",
        },
    )
    try:
        with opener.open(request, timeout=REQUEST_TIMEOUT_SECONDS) as response:
            return int(response.status), _read_bounded(response), _headers(response.headers)
    except urllib.error.HTTPError as exc:
        try:
            return int(exc.code), _read_bounded(exc), _headers(exc.headers)
        finally:
            exc.close()
    except (urllib.error.URLError, TimeoutError, OSError):
        raise MaintenanceSmokeError("request_failed") from None


def run_smoke(base_url: str) -> None:
    status, body, headers = _request(base_url)
    if status != 503:
        raise MaintenanceSmokeError(f"unexpected_status_{status}")

    try:
        text = body.decode("utf-8")
    except UnicodeDecodeError:
        raise MaintenanceSmokeError("body_not_utf8") from None
    if REQUIRED_BODY_TEXT[0] not in text:
        raise MaintenanceSmokeError("body_missing_system_update")
    if REQUIRED_BODY_TEXT[1] not in text:
        raise MaintenanceSmokeError("body_missing_data_safety")

    cache_directives = {
        directive.strip().lower()
        for value in headers["Cache-Control"]
        for directive in value.split(",")
    }
    if "no-store" not in cache_directives:
        raise MaintenanceSmokeError("cache_control_missing_no_store")
    if headers["Retry-After"] != ("120",):
        raise MaintenanceSmokeError("retry_after_invalid")
    if headers["X-Content-Type-Options"] != ("nosniff",):
        raise MaintenanceSmokeError("x_content_type_options_invalid")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="验证公网计划维护响应。")
    parser.add_argument("--base-url", required=True)
    args = parser.parse_args(argv)
    try:
        run_smoke(args.base_url)
    except MaintenanceSmokeError as exc:
        print(f"maintenance_smoke=FAIL reason={exc}", file=sys.stderr)
        return 1
    print("maintenance_smoke=OK")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
