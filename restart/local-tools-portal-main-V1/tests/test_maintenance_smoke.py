from __future__ import annotations

import io
import threading
import unittest
from contextlib import contextmanager, redirect_stderr, redirect_stdout
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Iterator

from deploy.maintenance_smoke import MaintenanceSmokeError, main, run_smoke


VALID_BODY = "系统更新中\n您的数据不会受到影响，请稍后刷新页面。"
VALID_HEADERS = {
    "Cache-Control": "private, no-store",
    "Retry-After": "120",
    "X-Content-Type-Options": "nosniff",
}


@contextmanager
def _serve(
    *,
    status: int = 503,
    body: str = VALID_BODY,
    header_overrides: dict[str, str | None] | None = None,
    redirect_root: bool = False,
) -> Iterator[tuple[str, list[str]]]:
    headers = dict(VALID_HEADERS)
    for name, value in (header_overrides or {}).items():
        if value is None:
            headers.pop(name, None)
        else:
            headers[name] = value
    requests: list[str] = []

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:  # noqa: N802
            requests.append(self.path)
            if redirect_root and self.path == "/":
                self.send_response(302)
                self.send_header("Location", "/redirected")
                self.send_header("Content-Length", "0")
                self.end_headers()
                return

            payload = body.encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(payload)))
            for name, value in headers.items():
                self.send_header(name, value)
            self.end_headers()
            self.wfile.write(payload)

        def log_message(self, _format: str, *_args: object) -> None:
            return

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        host, port = server.server_address[:2]
        yield f"http://{host}:{port}", requests
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2)


class MaintenanceSmokeTests(unittest.TestCase):
    def test_success_cli_requests_root_and_prints_only_ok(self) -> None:
        stdout = io.StringIO()
        stderr = io.StringIO()
        with _serve() as (base_url, requests):
            with redirect_stdout(stdout), redirect_stderr(stderr):
                result = main(["--base-url", base_url])

        self.assertEqual(result, 0)
        self.assertEqual(stdout.getvalue(), "maintenance_smoke=OK\n")
        self.assertEqual(stderr.getvalue(), "")
        self.assertEqual(requests, ["/"])

    def test_mount_root_is_checked_instead_of_company_homepage(self) -> None:
        with _serve() as (base_url, requests):
            run_smoke(base_url + "/tools")
            run_smoke(base_url + "/tools/")
        self.assertEqual(requests, ["/tools/", "/tools/"])

    def test_unsafe_base_urls_are_rejected_before_request(self) -> None:
        from deploy.maintenance_smoke import _root_url
        for suffix in ("/tools/../", "/tools/a", "/tools?x=1", "/tools#x", "/%74ools", "//tools"):
            with self.subTest(suffix=suffix), self.assertRaises(MaintenanceSmokeError):
                _root_url("https://company.example" + suffix)

    def test_status_body_and_required_header_failures_are_rejected(self) -> None:
        cases = (
            ("status", {"status": 200}, "unexpected_status_200"),
            (
                "system-update-copy",
                {"body": "您的数据不会受到影响。"},
                "body_missing_system_update",
            ),
            (
                "data-safety-copy",
                {"body": "系统更新中，请稍后再试。"},
                "body_missing_data_safety",
            ),
            (
                "cache-control",
                {"header_overrides": {"Cache-Control": "private"}},
                "cache_control_missing_no_store",
            ),
            (
                "retry-after",
                {"header_overrides": {"Retry-After": "60"}},
                "retry_after_invalid",
            ),
            (
                "nosniff",
                {"header_overrides": {"X-Content-Type-Options": "sniff"}},
                "x_content_type_options_invalid",
            ),
        )
        for name, server_options, expected_reason in cases:
            with self.subTest(name=name):
                with _serve(**server_options) as (base_url, _requests):
                    with self.assertRaisesRegex(
                        MaintenanceSmokeError,
                        f"^{expected_reason}$",
                    ):
                        run_smoke(base_url)

    def test_root_redirect_is_not_followed(self) -> None:
        with _serve(redirect_root=True) as (base_url, requests):
            with self.assertRaisesRegex(
                MaintenanceSmokeError,
                "^unexpected_status_302$",
            ):
                run_smoke(base_url)

        self.assertEqual(requests, ["/"])

    def test_failure_output_never_contains_response_body_or_base_url(self) -> None:
        stdout = io.StringIO()
        stderr = io.StringIO()
        private_body = "DO-NOT-PRINT-THIS-RESPONSE"
        with _serve(body=private_body) as (base_url, _requests):
            with redirect_stdout(stdout), redirect_stderr(stderr):
                result = main(["--base-url", base_url])

        self.assertEqual(result, 1)
        self.assertEqual(stdout.getvalue(), "")
        self.assertEqual(
            stderr.getvalue(),
            "maintenance_smoke=FAIL reason=body_missing_system_update\n",
        )
        self.assertNotIn(private_body, stderr.getvalue())
        self.assertNotIn(base_url, stderr.getvalue())


if __name__ == "__main__":
    unittest.main()
