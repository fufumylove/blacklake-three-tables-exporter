from __future__ import annotations

import io
import unittest

from flask import Flask, Response, jsonify, redirect, request, send_file, session

from portal_tools.path_mount import _MountedHTML, install_path_mount, mounted_url


class PathMountTests(unittest.TestCase):
    def setUp(self):
        self.app = Flask(__name__)
        self.app.secret_key = "path-mount-test-key"
        install_path_mount(self.app, prefix="/tools", trust_proxy=True,
                           canonical_paths=("/tools/purchase_inbound", "/tools/assistant"))

        @self.app.route("/login", methods=["GET", "POST"])
        def login():
            if request.method == "POST":
                session["user"] = "fixture"
                return redirect("/private?x=1")
            return '<html><head></head><body><form action="/login"></form><a href="/private?a=1&amp;b=2">go</a><img src="/static/a.png"></body></html>'

        @self.app.route("/private")
        def private():
            if not session.get("user"):
                return redirect("/login?next=/private")
            return "private"

        @self.app.post("/api/echo")
        def echo():
            return Response(request.get_data(), content_type=request.content_type)

        @self.app.get("/download")
        def download():
            return send_file(io.BytesIO(b"binary\x00/unchanged"), download_name="fixture.bin", as_attachment=True)

        @self.app.get("/json")
        def data():
            return jsonify(command_url="/api/echo", text="/static/business-value")

        self.client = self.app.test_client()
        self.headers = {"X-Portal-Path-Prefix": "/tools"}

    def test_mounted_login_preserves_auth_and_redirects(self):
        r = self.client.get("/private", headers=self.headers)
        self.assertEqual(r.status_code, 302)
        self.assertEqual(r.location, "/tools/login?next=/private")
        r = self.client.post("/login", headers=self.headers)
        self.assertEqual(r.location, "/tools/private?x=1")
        self.assertIn("session_tools=", r.headers["Set-Cookie"])
        self.assertIn("Path=/tools", r.headers["Set-Cookie"])
        # The proxy strips the path, but the browser sends the /tools cookie.
        cookie = self.client.get_cookie("session_tools", path="/tools")
        self.client.set_cookie("session_tools", cookie.value, path="/")
        self.assertEqual(self.client.get("/private", headers=self.headers).data, b"private")
        self.assertEqual(self.client.get("/private").status_code, 302)

    def test_root_mode_preserves_html_and_session(self):
        r = self.client.get("/login")
        self.assertIn(b'action="/login"', r.data)
        self.assertNotIn(b"path_mount.js", r.data)
        r = self.client.post("/login")
        self.assertEqual(r.location, "/private?x=1")
        self.assertIn("session=", r.headers["Set-Cookie"])
        self.assertIn("Path=/", r.headers["Set-Cookie"])

    def test_mounted_html_and_escaped_query(self):
        r = self.client.get("/login", headers=self.headers)
        self.assertIn(b'action="/tools/login"', r.data)
        self.assertIn(b'href="/tools/private?a=1&amp;b=2"', r.data)
        self.assertIn(b'src="/tools/static/a.png"', r.data)
        self.assertEqual(r.data.count(b"path_mount.js"), 1)
        self.assertIn("X-Portal-Path-Prefix", r.vary)

    def test_payloads_streams_and_download_bytes_are_unchanged(self):
        raw = b'{"command_url":"/api/echo","text":"/tools/../business"}'
        response = self.client.post("/api/echo", data=raw, content_type="application/json", headers=self.headers)
        self.assertEqual(response.data, raw)
        self.assertEqual(self.client.get("/json", headers=self.headers).json["command_url"], "/api/echo")
        self.assertEqual(self.client.get("/download", headers=self.headers).data, b"binary\x00/unchanged")

    def test_unknown_or_untrusted_mount_is_rejected(self):
        for value in ("/other", "/tools/../", "//evil.example", "/tools, /other"):
            self.assertEqual(self.client.get("/login", headers={"X-Portal-Path-Prefix": value}).status_code, 400)
        with self.assertRaises(ValueError):
            install_path_mount(Flask("untrusted"), prefix="/tools", trust_proxy=False)

    def test_only_browser_urls_are_rewritten(self):
        original = '<html><head><script>const api="/api/raw";</script></head><body><p>/static/text</p><a data-url="/api/raw" href="/file">x</a></body></html>'
        result = "".join(_MountedHTML(original, "/tools", "https://company.example").output)
        self.assertIn('const api="/api/raw";', result)
        self.assertIn('data-url="/api/raw"', result)
        self.assertIn('<p>/static/text</p>', result)
        self.assertIn('href="/tools/file"', result)

    def test_legacy_tools_prefix_does_not_collide_with_mount(self):
        paths = frozenset({"/tools/purchase_inbound", "/tools/assistant"})
        source = '<head></head><a href="/tools/purchase_inbound">tool</a><form action="/run/purchase_inbound"></form>'
        rewritten = "".join(_MountedHTML(source, "/tools", "https://company.example", paths).output)
        self.assertIn('href="/tools/tools/purchase_inbound"', rewritten)
        self.assertIn('action="/tools/run/purchase_inbound"', rewritten)
        self.assertIn('portal-canonical-tool-paths', rewritten)
        self.assertEqual(mounted_url("/tools/tools/assistant", "/tools", canonical_paths=paths), "/tools/tools/assistant")
        self.assertEqual(mounted_url("/tools/assistant?x=1", "/tools", canonical_paths=paths), "/tools/tools/assistant?x=1")

    def test_external_and_already_mounted_urls_stay_intact(self):
        for value in ("//external.example/x", "https://external.example/x", "#part", "/tools/file", "mailto:a@example.com", "https://["):
            self.assertEqual(mounted_url(value, "/tools", "https://company.example"), value)
        self.assertEqual(mounted_url("https://company.example/a?q=1#b", "/tools", "https://company.example"), "https://company.example/tools/a?q=1#b")


if __name__ == "__main__":
    unittest.main()
