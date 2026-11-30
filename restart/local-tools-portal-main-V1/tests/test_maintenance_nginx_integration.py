from __future__ import annotations

import http.server
import os
import shutil
import signal
import socket
import subprocess
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
RENDER_SCRIPT = ROOT / "deploy" / "render_server_configs.sh"
SERVICE_NAME = "local-tools-portal-nginx-integration"
INTERNAL_MAINTENANCE_URI = "/__local_tools_portal_maintenance.html"
FIXED_MARKER = "/var/lib/local-tools-portal/maintenance/enabled"
FIXED_PAGE = "/var/www/local-tools-portal-maintenance/index.html"
FIXED_ACME_ROOT = "/var/www/letsencrypt"


def _find_nginx() -> str | None:
    system_nginx = Path("/usr/sbin/nginx")
    if system_nginx.is_file() and os.access(system_nginx, os.X_OK):
        return os.fspath(system_nginx)
    return shutil.which("nginx")


NGINX_BINARY = _find_nginx()


class _BackendServer(http.server.ThreadingHTTPServer):
    allow_reuse_address = True
    daemon_threads = True


class _BackendHandler(http.server.BaseHTTPRequestHandler):
    response_body = b"backend-ok\n"

    def do_GET(self) -> None:  # noqa: N802 - stdlib handler API
        self.send_response(200)
        self.send_header("Content-Type", "text/plain; charset=utf-8")
        self.send_header("Content-Length", str(len(self.response_body)))
        self.send_header("Connection", "close")
        self.end_headers()
        self.wfile.write(self.response_body)

    def log_message(self, _format: str, *_args: object) -> None:
        return


class _TemporaryBackend:
    def __init__(self) -> None:
        self.port: int | None = None
        self._server: _BackendServer | None = None
        self._thread: threading.Thread | None = None

    def start(self) -> int:
        if self._server is not None:
            raise RuntimeError("backend is already running")
        bind_port = self.port or 0
        server = _BackendServer(("127.0.0.1", bind_port), _BackendHandler)
        self.port = int(server.server_address[1])
        thread = threading.Thread(
            target=server.serve_forever,
            name="maintenance-nginx-test-backend",
            daemon=True,
        )
        thread.start()
        self._server = server
        self._thread = thread
        return self.port

    def stop(self) -> None:
        server = self._server
        thread = self._thread
        self._server = None
        self._thread = None
        if server is None:
            return
        server.shutdown()
        server.server_close()
        if thread is not None:
            thread.join(timeout=5)
            if thread.is_alive():
                raise RuntimeError("temporary backend did not stop")


def _unused_loopback_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as listener:
        listener.bind(("127.0.0.1", 0))
        return int(listener.getsockname()[1])


def _request(url: str, *, timeout: float = 1.0) -> tuple[int, bytes, dict[str, str]]:
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    request = urllib.request.Request(
        url,
        headers={
            "Connection": "close",
            "User-Agent": "local-tools-portal-maintenance-nginx-test/1",
        },
    )
    try:
        with opener.open(request, timeout=timeout) as response:
            return (
                int(response.status),
                response.read(64 * 1024),
                {key.lower(): value for key, value in response.headers.items()},
            )
    except urllib.error.HTTPError as exc:
        return (
            int(exc.code),
            exc.read(64 * 1024),
            {key.lower(): value for key, value in exc.headers.items()},
        )


def _wait_for_status(
    url: str,
    expected_status: int,
    *,
    nginx_process: subprocess.Popen[str],
    timeout: float = 8.0,
) -> tuple[int, bytes, dict[str, str]]:
    deadline = time.monotonic() + timeout
    last_observation = "not requested"
    while time.monotonic() < deadline:
        if nginx_process.poll() is not None:
            stdout, stderr = nginx_process.communicate(timeout=1)
            raise AssertionError(
                "nginx exited before the expected response\n"
                f"stdout:\n{stdout[-4000:]}\nstderr:\n{stderr[-4000:]}"
            )
        try:
            response = _request(url, timeout=0.5)
            last_observation = f"HTTP {response[0]}"
            if response[0] == expected_status:
                return response
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            last_observation = type(exc).__name__
        time.sleep(0.05)
    raise AssertionError(
        f"timed out waiting for HTTP {expected_status} from {url}; "
        f"last observation: {last_observation}"
    )


def _replace_exact(text: str, source: str, target: str, *, expected_count: int) -> str:
    actual_count = text.count(source)
    if actual_count != expected_count:
        raise AssertionError(
            f"rendered Nginx replacement count mismatch for {source!r}: "
            f"expected {expected_count}, found {actual_count}"
        )
    return text.replace(source, target)


def _render_http_only_site(output_dir: Path, *, backend_port: int) -> str:
    environment = os.environ.copy()
    for key in (
        "HTTP_SERVER_NAMES",
        "TLS_SERVER_NAME",
        "HTTPS_REDIRECT_SERVER_NAME",
        "PORTAL_PUBLIC_BASE_URL",
        "NGINX_ENABLE_HTTPS",
        "ACME_WEBROOT",
        "TLS_CERTIFICATE_PATH",
        "TLS_CERTIFICATE_KEY_PATH",
        "UPSTREAM_HOST",
        "UPSTREAM_PORT",
        "GUNICORN_BIND",
        "PORTAL_PORT",
    ):
        environment.pop(key, None)
    environment.update(
        {
            "APP_DIR": os.fspath(ROOT),
            "SERVICE_NAME": SERVICE_NAME,
            "SERVER_NAME": "_",
            "HTTP_SERVER_NAMES": "_",
            "NGINX_ENABLE_HTTPS": "false",
            "ACME_WEBROOT": FIXED_ACME_ROOT,
            "UPSTREAM_HOST": "127.0.0.1",
            "UPSTREAM_PORT": str(backend_port),
            "GUNICORN_BIND": f"127.0.0.1:{backend_port}",
            "PORTAL_PORT": str(backend_port),
            "PORTAL_RUNTIME_DIR": "/var/lib/local-tools-portal",
        }
    )
    completed = subprocess.run(
        ["bash", os.fspath(RENDER_SCRIPT), os.fspath(output_dir)],
        cwd=ROOT,
        env=environment,
        text=True,
        capture_output=True,
        check=False,
        timeout=20,
    )
    if completed.returncode != 0:
        raise AssertionError(
            f"render_server_configs.sh failed ({completed.returncode})\n"
            f"stdout:\n{completed.stdout}\nstderr:\n{completed.stderr}"
        )
    return (output_dir / f"{SERVICE_NAME}.nginx.conf").read_text(encoding="utf-8")


def _enable_marker(marker: Path) -> None:
    temporary = marker.parent / f".enabled.{os.getpid()}.tmp"
    temporary.write_text("enabled\n", encoding="utf-8")
    temporary.chmod(0o644)
    os.replace(temporary, marker)


def _stop_nginx(process: subprocess.Popen[str] | None) -> None:
    if process is None:
        return
    if process.poll() is None:
        try:
            os.killpg(process.pid, signal.SIGTERM)
        except ProcessLookupError:
            pass
    try:
        process.communicate(timeout=5)
    except subprocess.TimeoutExpired:
        try:
            os.killpg(process.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
        process.communicate(timeout=5)


@unittest.skipUnless(
    NGINX_BINARY is not None,
    "nginx integration skipped: /usr/sbin/nginx is unavailable and nginx is not on PATH",
)
class MaintenanceNginxIntegrationTests(unittest.TestCase):
    def test_real_nginx_preserves_planned_maintenance_and_unplanned_502(self) -> None:
        nginx_binary = NGINX_BINARY
        assert nginx_binary is not None

        backend = _TemporaryBackend()
        nginx_process: subprocess.Popen[str] | None = None
        with tempfile.TemporaryDirectory(prefix="portal-maintenance-nginx-") as temp_dir:
            root = Path(temp_dir)
            root.chmod(0o755)
            marker = root / "marker" / "enabled"
            page = root / "maintenance" / "index.html"
            acme_root = root / "acme"
            acme_token = acme_root / ".well-known" / "acme-challenge" / "probe-token"
            generated_dir = root / "generated"
            nginx_prefix = root / "nginx-prefix"
            site_config = root / "maintenance-test.site.conf"
            main_config = root / "nginx.conf"

            for directory in (
                marker.parent,
                page.parent,
                acme_token.parent,
                nginx_prefix,
                nginx_prefix / "client-body-temp",
                nginx_prefix / "proxy-temp",
                nginx_prefix / "fastcgi-temp",
                nginx_prefix / "uwsgi-temp",
                nginx_prefix / "scgi-temp",
            ):
                directory.mkdir(parents=True, exist_ok=True)
                directory.chmod(0o755)
            page.write_text(
                "<!doctype html><html lang=\"zh-CN\"><meta charset=\"utf-8\">"
                "<title>系统更新中</title><h1>系统更新中</h1>"
                "<p>系统更新中，请稍后再试，数据不会受到影响。</p></html>\n",
                encoding="utf-8",
            )
            page.chmod(0o644)
            acme_token.write_text("acme-ok\n", encoding="utf-8")
            acme_token.chmod(0o644)

            try:
                backend_port = backend.start()
                nginx_port = _unused_loopback_port()
                rendered = _render_http_only_site(
                    generated_dir,
                    backend_port=backend_port,
                )
                rendered = _replace_exact(
                    rendered,
                    "listen 80 default_server;",
                    f"listen 127.0.0.1:{nginx_port} default_server;",
                    expected_count=1,
                )
                rendered = _replace_exact(
                    rendered,
                    "listen [::]:80 default_server;",
                    "# IPv6 listener omitted by the isolated integration test.",
                    expected_count=1,
                )
                rendered = _replace_exact(
                    rendered,
                    FIXED_MARKER,
                    marker.as_posix(),
                    expected_count=5,
                )
                rendered = _replace_exact(
                    rendered,
                    FIXED_PAGE,
                    page.as_posix(),
                    expected_count=1,
                )
                rendered = _replace_exact(
                    rendered,
                    f'root "{FIXED_ACME_ROOT}";',
                    f'root "{acme_root.as_posix()}";',
                    expected_count=1,
                )
                site_config.write_text(rendered, encoding="utf-8")

                main_config.write_text(
                    "\n".join(
                        (
                            "worker_processes 1;",
                            f'error_log "{(root / "nginx-error.log").as_posix()}" notice;',
                            f'pid "{(root / "nginx.pid").as_posix()}";',
                            "events { worker_connections 64; }",
                            "http {",
                            "    access_log off;",
                            "    server_tokens off;",
                            f'    client_body_temp_path "{(nginx_prefix / "client-body-temp").as_posix()}";',
                            f'    proxy_temp_path "{(nginx_prefix / "proxy-temp").as_posix()}";',
                            f'    fastcgi_temp_path "{(nginx_prefix / "fastcgi-temp").as_posix()}";',
                            f'    uwsgi_temp_path "{(nginx_prefix / "uwsgi-temp").as_posix()}";',
                            f'    scgi_temp_path "{(nginx_prefix / "scgi-temp").as_posix()}";',
                            f'    include "{site_config.as_posix()}";',
                            "}",
                            "",
                        )
                    ),
                    encoding="utf-8",
                )

                nginx_command = [
                    nginx_binary,
                    "-p",
                    f"{nginx_prefix.as_posix()}/",
                    "-c",
                    main_config.as_posix(),
                ]
                syntax_check = subprocess.run(
                    [*nginx_command, "-t"],
                    text=True,
                    capture_output=True,
                    check=False,
                    timeout=10,
                )
                self.assertEqual(
                    syntax_check.returncode,
                    0,
                    f"nginx -t failed\nstdout:\n{syntax_check.stdout}"
                    f"stderr:\n{syntax_check.stderr}",
                )

                nginx_process = subprocess.Popen(
                    [*nginx_command, "-g", "daemon off;"],
                    text=True,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                    start_new_session=True,
                )
                base_url = f"http://127.0.0.1:{nginx_port}"

                status, body, _ = _wait_for_status(
                    f"{base_url}/health",
                    200,
                    nginx_process=nginx_process,
                )
                self.assertEqual(status, 200)
                self.assertEqual(body, _BackendHandler.response_body)

                _enable_marker(marker)
                status, body, headers = _request(f"{base_url}/health")
                self.assertEqual(status, 503)
                self.assertIn("系统更新中", body.decode("utf-8"))
                self.assertEqual(headers.get("cache-control"), "no-store")
                self.assertEqual(headers.get("retry-after"), "120")
                self.assertEqual(headers.get("x-content-type-options"), "nosniff")
                self.assertEqual(
                    headers.get("content-type", "").lower().replace(" ", ""),
                    "text/html;charset=utf-8",
                )

                backend.stop()
                status, body, headers = _request(f"{base_url}/health")
                self.assertEqual(status, 503)
                self.assertIn("系统更新中", body.decode("utf-8"))
                self.assertEqual(headers.get("cache-control"), "no-store")

                marker.unlink()
                status, _, _ = _wait_for_status(
                    f"{base_url}/health",
                    502,
                    nginx_process=nginx_process,
                )
                self.assertEqual(status, 502)

                backend.start()
                status, body, _ = _wait_for_status(
                    f"{base_url}/health",
                    200,
                    nginx_process=nginx_process,
                )
                self.assertEqual(status, 200)
                self.assertEqual(body, _BackendHandler.response_body)

                status, body, _ = _request(f"{base_url}{INTERNAL_MAINTENANCE_URI}")
                self.assertEqual(status, 404)
                self.assertNotIn("系统更新中", body.decode("utf-8", errors="replace"))

                _enable_marker(marker)
                status, body, _ = _request(
                    f"{base_url}/.well-known/acme-challenge/probe-token"
                )
                self.assertEqual(status, 200)
                self.assertEqual(body, b"acme-ok\n")
            finally:
                _stop_nginx(nginx_process)
                backend.stop()


if __name__ == "__main__":
    unittest.main()
