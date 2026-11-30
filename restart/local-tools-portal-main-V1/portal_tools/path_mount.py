"""Present the legacy portal under a trusted proxy path without changing APIs.

Nginx strips the configured prefix before selecting the existing guarded routes.
The application keeps canonical route names and machine payloads unchanged. Only
browser URL attributes, redirects and the mounted session cookie are adapted.
"""

from __future__ import annotations

import html
import json
import re
from html.parser import HTMLParser
from urllib.parse import urlsplit, urlunsplit

from flask import abort, request
from flask.sessions import SecureCookieSessionInterface


URL_ATTRIBUTES = frozenset({"href", "src", "action", "formaction", "poster"})
_ATTRIBUTE = re.compile(r'''(?P<name>[^\s=<>/]+)(?P<equals>\s*=\s*)(?P<quote>["'])(?P<value>.*?)(?P=quote)''', re.S)


def mounted_url(value: str, prefix: str, origin: str = "", canonical_paths: frozenset[str] = frozenset()) -> str:
    """Prefix a local URL once; external, protocol-relative and anchor URLs stay intact."""
    if not prefix or not value or value.startswith(("//", "#")):
        return value
    try:
        parsed = urlsplit(value)
    except ValueError:
        return value
    if parsed.scheme or parsed.netloc:
        if not origin or parsed.scheme + "://" + parsed.netloc != origin:
            return value
    elif not value.startswith("/"):
        return value
    path = parsed.path or "/"
    if path not in canonical_paths and (path == prefix or path.startswith(prefix + "/")):
        return value
    return urlunsplit((parsed.scheme, parsed.netloc, prefix + path, parsed.query, parsed.fragment))


class _MountedHTML(HTMLParser):
    """Rewrite only URL-bearing start-tag attributes; preserve text and scripts."""

    def __init__(self, source: str, prefix: str, origin: str, canonical_paths: frozenset[str] = frozenset()):
        super().__init__(convert_charrefs=False)
        self.prefix, self.origin = prefix, origin
        self.canonical_paths = canonical_paths
        self.output: list[str] = []
        self.injected = False
        self.feed(source)
        self.close()

    def _start(self, tag: str) -> None:
        def replace(match: re.Match[str]) -> str:
            if match["name"].lower() not in URL_ATTRIBUTES:
                return match[0]
            original = html.unescape(match["value"])
            rewritten = mounted_url(original, self.prefix, self.origin, self.canonical_paths)
            if original == rewritten:
                return match[0]
            return match["name"] + match["equals"] + match["quote"] + html.escape(rewritten, quote=True) + match["quote"]

        self.output.append(_ATTRIBUTE.sub(replace, self.get_starttag_text()))
        if tag == "head" and not self.injected:
            self.injected = True
            self.output.append(
                f'<meta name="portal-path-prefix" content="{self.prefix}">'
                f'<meta name="portal-canonical-tool-paths" content="{html.escape(json.dumps(sorted(self.canonical_paths)), quote=True)}">'
                f'<script src="{self.prefix}/static/path_mount.js?v=20261103-1"></script>'
            )

    def handle_starttag(self, tag, attrs):
        self._start(tag)

    def handle_startendtag(self, tag, attrs):
        self._start(tag)

    def handle_endtag(self, tag):
        self.output.append(f"</{tag}>")

    def handle_data(self, data):
        self.output.append(data)

    def handle_entityref(self, name):
        self.output.append(f"&{name};")

    def handle_charref(self, name):
        self.output.append(f"&#{name};")

    def handle_comment(self, data):
        self.output.append(f"<!--{data}-->")

    def handle_decl(self, decl):
        self.output.append(f"<!{decl}>")

    def handle_pi(self, data):
        self.output.append(f"<?{data}>")


def install_path_mount(app, *, prefix: str, trust_proxy: bool, canonical_paths=()) -> None:
    # Legacy tool entrypoints already begin with /tools. They need a second
    # segment when /tools is also the external mount; other mounted URLs stay
    # idempotent. Derive this finite set from the application tool catalog.
    canonical_paths = frozenset(canonical_paths)
    if prefix and not re.fullmatch(r"/[a-z][a-z0-9_-]*", prefix):
        raise ValueError("PORTAL_PATH_PREFIX must be empty or one lower-case path segment")
    if prefix and not trust_proxy:
        raise ValueError("PORTAL_PATH_PREFIX requires the trusted loopback proxy")

    def active_prefix() -> str:
        supplied = request.headers.get("X-Portal-Path-Prefix", "")
        return prefix if prefix and trust_proxy and supplied == prefix else ""

    class MountedSessionInterface(SecureCookieSessionInterface):
        def get_cookie_name(self, application):
            name = super().get_cookie_name(application)
            return name + "_" + prefix[1:] if active_prefix() else name

        def get_cookie_path(self, application):
            return active_prefix() or super().get_cookie_path(application)

    app.session_interface = MountedSessionInterface()

    @app.context_processor
    def browser_url_helpers():
        return {"portal_mount_url": lambda value: mounted_url(value, active_prefix(), request.host_url.rstrip("/"), canonical_paths)}

    @app.before_request
    def validate_mount_header():
        supplied = request.headers.get("X-Portal-Path-Prefix", "")
        if supplied and not active_prefix():
            abort(400)

    @app.after_request
    def adapt_browser_response(response):
        mount = active_prefix()
        if not mount:
            return response
        response.vary.add("X-Portal-Path-Prefix")
        origin = request.host_url.rstrip("/")
        if response.headers.get("Location"):
            response.headers["Location"] = mounted_url(response.headers["Location"], mount, origin, canonical_paths)
        if (
            response.mimetype == "text/html"
            and not response.direct_passthrough
            and not response.is_streamed
            and not response.headers.get("Content-Disposition", "").lower().startswith("attachment")
            and not response.headers.get("Content-Encoding")
        ):
            rewritten = _MountedHTML(response.get_data(as_text=True), mount, origin, canonical_paths)
            response.set_data("".join(rewritten.output))
            response.headers.pop("ETag", None)
        return response
