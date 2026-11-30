#!/usr/bin/env python3
"""Fail-closed maintenance-mode control for the production portal.

The public shell entrypoint is ``maintenance_mode.sh``.  Production paths are
deliberately fixed here: maintenance control must not be redirected by an
environment variable inherited from a deploy shell.
"""

from __future__ import annotations

import argparse
import errno
import fcntl
import grp
import os
import pwd
import re
import stat
import subprocess
import sys
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Iterator, Sequence


MAINTENANCE_FLAG_PATH = "/var/lib/local-tools-portal/maintenance/enabled"
MAINTENANCE_FLAG_PREDICATE = f"if (-f {MAINTENANCE_FLAG_PATH}) {{"
MAINTENANCE_ERROR_PAGE = (
    "error_page 503 =503 /__local_tools_portal_maintenance.html;"
)
MAINTENANCE_INTERNAL_LOCATION = (
    "location = /__local_tools_portal_maintenance.html {"
)
MAINTENANCE_ALIAS = "alias /var/www/local-tools-portal-maintenance/index.html;"
MAINTENANCE_REQUIRED_HTML = (
    "系统更新中",
    "我们正在升级工具站和产品资料库，暂时无法使用。",
    "您的数据不会受到影响，请稍后刷新页面。",
)
PORTAL_LOCATION_MARKERS = (
    "location = /api/changxiang_mirror/push {",
    "location = /api/changxiang_mirror/streaming/push {",
    "location = /api/changxiang_mirror/streaming/assets/push {",
    "location / {",
)
PORTAL_OPTIONAL_LOCATION_MARKERS = (
    "location = /api/changxiang_mirror/images/push {",
)


class MaintenanceError(RuntimeError):
    """A safe, user-facing maintenance control failure."""


@dataclass(frozen=True)
class MaintenanceConfig:
    lock_file: Path
    runtime_root: Path
    control_source_dir: Path
    control_dir: Path
    flag_file: Path
    static_parent: Path
    static_dir: Path
    static_page: Path
    source_page: Path
    nginx_binary: Path
    health_python: Path
    health_gate: Path
    trusted_code_root: Path
    internal_health_url: str = "http://127.0.0.1:8765/health"
    root_uid: int = 0
    root_gid: int = 0
    service_uid: int | None = None
    service_gid: int | None = None
    runtime_owner_uid: int | None = None
    runtime_owner_gid: int | None = None


def _default_config() -> MaintenanceConfig:
    script_dir = Path(__file__).resolve().parent
    try:
        service_uid = pwd.getpwnam("nginx").pw_uid
        service_gid = grp.getgrnam("nginx").gr_gid
    except KeyError as exc:
        raise MaintenanceError("nginx service account is unavailable") from exc
    try:
        runtime_account = pwd.getpwnam("localtoolsportal")
        runtime_owner_uid = runtime_account.pw_uid
        runtime_owner_gid = runtime_account.pw_gid
    except KeyError:
        # Older installations ran the application as nginx, so retain that
        # fixed-account layout as the compatibility fallback.
        runtime_owner_uid = service_uid
        runtime_owner_gid = service_gid
    return MaintenanceConfig(
        lock_file=Path("/run/lock/local-tools-portal.deploy.lock"),
        runtime_root=Path("/var/lib/local-tools-portal"),
        control_source_dir=Path("/var/lib/local-tools-portal-maintenance-control"),
        control_dir=Path("/var/lib/local-tools-portal/maintenance"),
        flag_file=Path("/var/lib/local-tools-portal/maintenance/enabled"),
        static_parent=Path("/var/www"),
        static_dir=Path("/var/www/local-tools-portal-maintenance"),
        static_page=Path("/var/www/local-tools-portal-maintenance/index.html"),
        source_page=script_dir / "maintenance" / "index.html",
        nginx_binary=Path("/usr/sbin/nginx"),
        health_python=Path("/opt/local-tools-portal/.venv/bin/python"),
        health_gate=Path("/opt/local-tools-portal/deploy/health_gate.py"),
        trusted_code_root=Path("/opt"),
        service_uid=service_uid,
        service_gid=service_gid,
        runtime_owner_uid=runtime_owner_uid,
        runtime_owner_gid=runtime_owner_gid,
    )


def _format_mode(mode: int) -> str:
    return f"{stat.S_IMODE(mode):04o}"


def _lstat(path: Path) -> os.stat_result:
    try:
        return path.lstat()
    except FileNotFoundError as exc:
        raise MaintenanceError("required maintenance path is missing") from exc
    except OSError as exc:
        raise MaintenanceError("maintenance path cannot be inspected safely") from exc


def _validate_directory(
    path: Path,
    *,
    owner_uid: int | None = None,
    owner_gid: int | None = None,
    exact_mode: int | None = None,
    forbid_world_write: bool = True,
) -> os.stat_result:
    info = _lstat(path)
    if stat.S_ISLNK(info.st_mode) or not stat.S_ISDIR(info.st_mode):
        raise MaintenanceError("maintenance directory type is unsafe")
    if owner_uid is not None and info.st_uid != owner_uid:
        raise MaintenanceError("maintenance directory owner is unsafe")
    if owner_gid is not None and info.st_gid != owner_gid:
        raise MaintenanceError("maintenance directory group is unsafe")
    if exact_mode is not None and stat.S_IMODE(info.st_mode) != exact_mode:
        raise MaintenanceError(
            f"maintenance directory mode is unsafe (expected {_format_mode(exact_mode)})"
        )
    if forbid_world_write and info.st_mode & stat.S_IWOTH:
        raise MaintenanceError("maintenance directory is world-writable")
    return info


def _validate_regular_file(
    path: Path,
    *,
    owner_uid: int | None = None,
    owner_gid: int | None = None,
    exact_mode: int | None = None,
    max_size: int | None = None,
) -> os.stat_result:
    info = _lstat(path)
    if stat.S_ISLNK(info.st_mode) or not stat.S_ISREG(info.st_mode):
        raise MaintenanceError("maintenance file type is unsafe")
    if info.st_nlink != 1:
        raise MaintenanceError("maintenance file has an unsafe link count")
    if owner_uid is not None and info.st_uid != owner_uid:
        raise MaintenanceError("maintenance file owner is unsafe")
    if owner_gid is not None and info.st_gid != owner_gid:
        raise MaintenanceError("maintenance file group is unsafe")
    if exact_mode is not None and stat.S_IMODE(info.st_mode) != exact_mode:
        raise MaintenanceError(
            f"maintenance file mode is unsafe (expected {_format_mode(exact_mode)})"
        )
    if max_size is not None and (info.st_size <= 0 or info.st_size > max_size):
        raise MaintenanceError("maintenance file size is unsafe")
    return info


def _read_regular_file(path: Path, *, max_size: int) -> bytes:
    before = _validate_regular_file(path, max_size=max_size)
    flags = os.O_RDONLY
    if hasattr(os, "O_NOFOLLOW"):
        flags |= os.O_NOFOLLOW
    if hasattr(os, "O_CLOEXEC"):
        flags |= os.O_CLOEXEC
    try:
        descriptor = os.open(path, flags)
    except OSError as exc:
        raise MaintenanceError("maintenance file cannot be opened safely") from exc
    try:
        opened = os.fstat(descriptor)
        if (opened.st_dev, opened.st_ino) != (before.st_dev, before.st_ino):
            raise MaintenanceError("maintenance file changed during validation")
        payload = b""
        while len(payload) <= max_size:
            chunk = os.read(descriptor, min(64 * 1024, max_size + 1 - len(payload)))
            if not chunk:
                break
            payload += chunk
    finally:
        os.close(descriptor)
    if not payload or len(payload) > max_size:
        raise MaintenanceError("maintenance file size is unsafe")
    return payload


def _mountinfo_unescape(value: str) -> str:
    return re.sub(
        r"\\([0-7]{3})",
        lambda match: chr(int(match.group(1), 8)),
        value,
    )


def _is_exact_mountpoint(path: Path) -> bool:
    """Use Linux mountinfo because os.path.ismount misses same-device bind mounts."""

    return _mountinfo_options(path) is not None


def _mountinfo_options(path: Path) -> frozenset[str] | None:
    """Return VFS mount options for an exact mount point, if present."""

    target = os.path.abspath(os.fspath(path))
    try:
        with open("/proc/self/mountinfo", encoding="utf-8") as mountinfo:
            for line in mountinfo:
                fields = line.split()
                if len(fields) > 5 and _mountinfo_unescape(fields[4]) == target:
                    return frozenset(fields[5].split(","))
    except OSError as exc:
        raise MaintenanceError("kernel mount table cannot be inspected") from exc
    return None


def validate_maintenance_html(payload: bytes) -> None:
    try:
        text = payload.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise MaintenanceError("maintenance page must be UTF-8") from exc
    for phrase in MAINTENANCE_REQUIRED_HTML:
        if phrase not in text:
            raise MaintenanceError("maintenance page is missing required copy")
    external_reference = re.compile(
        r"(?:<(?:script|img|iframe|source|video|audio|link)\b[^>]*"
        r"(?:src|href|poster)\s*=\s*['\"]\s*(?:https?:)?//|"
        r"url\(\s*['\"]?\s*(?:https?:)?//)",
        re.IGNORECASE,
    )
    if external_reference.search(text):
        raise MaintenanceError("maintenance page contains an external dependency")


def _braced_blocks(text: str, marker: str) -> list[str]:
    blocks: list[str] = []
    offset = 0
    while True:
        start = text.find(marker, offset)
        if start < 0:
            return blocks
        depth = 0
        quote: str | None = None
        escaped = False
        for index in range(start, len(text)):
            character = text[index]
            if escaped:
                escaped = False
                continue
            if character == "\\" and quote is not None:
                escaped = True
                continue
            if character in {'"', "'"}:
                quote = None if quote == character else character if quote is None else quote
                continue
            if quote is not None:
                continue
            if character == "{":
                depth += 1
            elif character == "}":
                depth -= 1
                if depth == 0:
                    blocks.append(text[start : index + 1])
                    offset = index + 1
                    break
        else:
            raise MaintenanceError("active nginx configuration has an unterminated block")


def _server_level_location_count(text: str) -> int:
    """Count location directives directly inside unwrapped server blocks."""

    depth = 0
    count = 0
    quote: str | None = None
    escaped = False
    for line in text.splitlines(keepends=True):
        stripped = line.lstrip()
        if depth == 1 and stripped.startswith("location "):
            count += 1
        for character in line:
            if escaped:
                escaped = False
                continue
            if character == "\\" and quote is not None:
                escaped = True
                continue
            if character in {'"', "'"}:
                quote = (
                    None
                    if quote == character
                    else character
                    if quote is None
                    else quote
                )
                continue
            if quote is not None:
                continue
            if character == "#":
                break
            if character == "{":
                depth += 1
            elif character == "}":
                depth -= 1
                if depth < 0:
                    raise MaintenanceError(
                        "active nginx configuration braces are unsafe"
                    )
    if depth != 0:
        raise MaintenanceError("active nginx configuration braces are unsafe")
    return count


def validate_nginx_configuration_text(text: str) -> None:
    """Validate the active config without printing any of its contents."""

    # nginx -T prints included files separately. Inline this fixed snippet at
    # its actual include site so location counting checks its server scope.
    snippet = "/etc/nginx/snippets/huajian-h5.conf"
    include = f"include {snippet};"
    section = re.compile(
        rf"(?m)^# configuration file {re.escape(snippet)}:\n"
        r"(?P<body>[\s\S]*?)(?=^# configuration file |^nginx:|\Z)"
    )
    sections = list(section.finditer(text))
    static_include_count = text.count(include)
    if sections or include in text:
        if len(sections) != 1 or static_include_count not in {1, 2}:
            raise MaintenanceError("nginx independent static include is incomplete")
        include_servers = [block for block in _braced_blocks(text, "server {") if include in block]
        if len(include_servers) != static_include_count or any(
            block.count(include) != 1 or MAINTENANCE_INTERNAL_LOCATION not in block
            for block in include_servers
        ):
            raise MaintenanceError("nginx independent static include scope is unsafe")
        body = sections[0].group("body")
        markers = re.findall(
            r"(?m)^\s*(location (?:= /huajian-[0-9a-f]{24}|\^~ /huajian-[0-9a-f]{24}/) \{)",
            body,
        )
        remainder = body
        if len(markers) != 2:
            raise MaintenanceError("nginx independent static include is not isolated")
        for marker in markers:
            blocks = _braced_blocks(body, marker)
            if len(blocks) != 1:
                raise MaintenanceError("nginx independent static include is duplicated")
            remainder = remainder.replace(blocks[0], "", 1)
        if re.sub(r"(?m)^\s*#[^\n]*", "", remainder).strip():
            raise MaintenanceError("nginx independent static include has extra directives")
        text = section.sub("", text).replace(include, body)

    if "proxy_intercept_errors on;" in text or re.search(r"error_page\s+502\b", text):
        raise MaintenanceError("nginx would hide an unplanned upstream failure")

    internal_blocks = _braced_blocks(text, MAINTENANCE_INTERNAL_LOCATION)
    server_count = len(internal_blocks)
    if server_count not in {1, 3}:
        raise MaintenanceError("nginx maintenance server coverage is incomplete")
    if text.count(MAINTENANCE_ERROR_PAGE) != server_count:
        raise MaintenanceError("nginx maintenance error-page coverage is incomplete")

    required_internal_directives = (
        "internal;",
        MAINTENANCE_ALIAS,
        "default_type text/html;",
        "charset utf-8;",
        'add_header Cache-Control "no-store" always;',
        'add_header Retry-After "120" always;',
        'add_header X-Content-Type-Options "nosniff" always;',
    )
    for block in internal_blocks:
        for directive in required_internal_directives:
            if directive not in block:
                raise MaintenanceError("nginx maintenance response is missing a safeguard")
        if "root " in block or "$" in block:
            raise MaintenanceError("nginx maintenance file mapping is not fixed")

    guarded_location_count = 0
    for location_marker in PORTAL_LOCATION_MARKERS:
        blocks = _braced_blocks(text, location_marker)
        if len(blocks) != server_count:
            raise MaintenanceError("nginx maintenance route coverage is incomplete")
        if any(
            MAINTENANCE_FLAG_PREDICATE not in block or "return 503;" not in block
            for block in blocks
        ):
            raise MaintenanceError("nginx maintenance marker check is missing")
        guarded_location_count += len(blocks)

    for location_marker in PORTAL_OPTIONAL_LOCATION_MARKERS:
        blocks = _braced_blocks(text, location_marker)
        if len(blocks) not in {0, server_count}:
            raise MaintenanceError("nginx optional route coverage is inconsistent")
        if any(
            MAINTENANCE_FLAG_PREDICATE not in block or "return 503;" not in block
            for block in blocks
        ):
            raise MaintenanceError("nginx optional route marker check is missing")
        guarded_location_count += len(blocks)

    if text.count(MAINTENANCE_FLAG_PREDICATE) != guarded_location_count:
        raise MaintenanceError("nginx maintenance marker check count is unsafe")

    acme_blocks = _braced_blocks(text, "location ^~ /.well-known/acme-challenge/ {")
    expected_acme_blocks = 1 if server_count == 1 else 2
    if len(acme_blocks) != expected_acme_blocks:
        raise MaintenanceError("nginx ACME coverage is incomplete")
    if any("local-tools-portal/maintenance/enabled" in block for block in acme_blocks):
        raise MaintenanceError("nginx maintenance mode would block ACME")

    # The independent company site remains available during workstation updates.
    # Admit only its two exact static handlers, never arbitrary named locations,
    # upstreams, aliases, roots, or additional directives under those names.
    company_location_count = 0
    for name, directives in (
        ("orientgrow_company", (
            "root /var/lib/local-tools-portal/company-site/current;",
            "try_files $uri /index.html =404;",
            "charset utf-8;",
            'add_header Cache-Control "no-cache" always;',
            'add_header X-Content-Type-Options "nosniff" always;',
        )),
        ("orientgrow_company_asset", (
            "root /var/lib/local-tools-portal/company-site/current;",
            "try_files $uri =404;",
            'add_header Cache-Control "public, max-age=3600";',
            'add_header X-Content-Type-Options "nosniff" always;',
        )),
    ):
        marker = f"location @{name} {{"
        blocks = _braced_blocks(text, marker)
        if len(blocks) > 1:
            raise MaintenanceError("nginx company static route is duplicated")
        expected = marker + " " + " ".join(directives) + " }"
        if any(re.sub(r"\s+", " ", block) != expected for block in blocks):
            raise MaintenanceError("nginx company static route is not isolated")
        company_location_count += len(blocks)
    if company_location_count not in {0, 2}:
        raise MaintenanceError("nginx company static route coverage is incomplete")

    # These separately deployed sites do not use the portal upstream. Accept
    # their exact paired handlers only; arbitrary proxies and aliases remain
    # unclassified and must not bypass the portal's maintenance protection.
    independent_location_count = 0

    def exact_location_pair(handlers: Sequence[tuple[str, str]], *, copies: int = 1) -> None:
        nonlocal independent_location_count
        counts = []
        for marker, body in handlers:
            blocks = _braced_blocks(text, marker)
            counts.append(len(blocks))
            expected = marker + " " + body + " }"
            if any(re.sub(r"\s+", " ", block) != expected for block in blocks):
                raise MaintenanceError("nginx independent route is not isolated")
        if counts not in ([0, 0], [copies, copies]):
            raise MaintenanceError("nginx independent route coverage is incomplete")
        independent_location_count += sum(counts)

    # The content editor publishes only to this separately mounted static copy.
    exact_location_pair((
        ("location = /content-preview {", "return 308 /content-preview/;"),
        ("location ^~ /content-preview/ {", " ".join((
            "root /var/lib/local-tools-portal/company-preview/current;",
            "try_files $uri $uri/ /content-preview/index.html;",
            'add_header Cache-Control "no-cache" always;',
            'add_header X-Robots-Tag "noindex, nofollow" always;',
            'add_header X-Content-Type-Options "nosniff" always;',
            r"location ~* \.(js|css|png|jpg|jpeg|webp|svg|woff2|glb|pdf)$ {",
            "try_files $uri =404;",
            "}",
        ))),
    ))
    exact_location_pair((
        ("location = /selection {", "return 302 /selection/;"),
        ("location ^~ /selection/ {", " ".join((
            "client_max_body_size 65m;",
            "proxy_pass http://127.0.0.1:8776;",
            "proxy_set_header Host $host;",
            "proxy_set_header X-Forwarded-For $remote_addr;",
            "proxy_set_header X-Forwarded-Proto $scheme;",
            "proxy_read_timeout 120s;",
        ))),
    ))
    static_sites = set(re.findall(
        r"(?m)^\s*location = /(huajian-[0-9a-f]{24}) \{", text
    ))
    if len(static_sites) > 1:
        raise MaintenanceError("nginx independent static site is duplicated")
    for site in static_sites:
        robots = 'add_header X-Robots-Tag "noindex, nofollow, noarchive, nosnippet" always;'
        exact_location_pair((
            (f"location = /{site} {{", f"return 302 /{site}/; {robots}"),
            (f"location ^~ /{site}/ {{", " ".join((
                "alias /opt/huajian-h5/current/;",
                "index index.html;",
                "autoindex off;",
                "limit_except GET { deny all; }",
                robots,
                'add_header Referrer-Policy "no-referrer" always;',
                'add_header X-Content-Type-Options "nosniff" always;',
                'add_header Cache-Control "no-cache" always;',
            ))),
        ), copies=static_include_count or 1)

    # Other top-level locations must remain guarded, internal, or ACME.
    # Unknown exact-match and named routes still fail closed.
    top_level_locations = _server_level_location_count(text)
    expected_top_level_locations = (
        guarded_location_count + len(internal_blocks) + len(acme_blocks)
        + company_location_count + independent_location_count
    )
    if top_level_locations != expected_top_level_locations:
        raise MaintenanceError("nginx contains an unclassified top-level location")


class MaintenanceController:
    def __init__(
        self,
        config: MaintenanceConfig,
        *,
        command_runner: Callable[..., subprocess.CompletedProcess[str]] = subprocess.run,
        mount_checker: Callable[[Path], bool] = _is_exact_mountpoint,
        mount_options_checker: Callable[
            [Path], frozenset[str] | None
        ] = _mountinfo_options,
    ) -> None:
        self.config = config
        self.command_runner = command_runner
        self.mount_checker = mount_checker
        self.mount_options_checker = mount_options_checker

    def _validate_runtime_root(self) -> None:
        info = _validate_directory(self.config.runtime_root)
        allowed_uids = {self.config.root_uid}
        if self.config.service_uid is not None:
            allowed_uids.add(self.config.service_uid)
        if self.config.runtime_owner_uid is not None:
            allowed_uids.add(self.config.runtime_owner_uid)
        if info.st_uid not in allowed_uids:
            raise MaintenanceError("runtime root owner is unsafe")
        allowed_gids = {self.config.root_gid}
        if self.config.service_gid is not None:
            allowed_gids.add(self.config.service_gid)
        if self.config.runtime_owner_gid is not None:
            allowed_gids.add(self.config.runtime_owner_gid)
        if info.st_gid not in allowed_gids:
            raise MaintenanceError("runtime root group is unsafe")
        service_can_traverse = bool(info.st_mode & stat.S_IXOTH)
        if self.config.service_uid is not None and info.st_uid == self.config.service_uid:
            service_can_traverse = bool(info.st_mode & stat.S_IXUSR)
        elif self.config.service_gid is not None and info.st_gid == self.config.service_gid:
            service_can_traverse = bool(info.st_mode & stat.S_IXGRP)
        if not service_can_traverse:
            raise MaintenanceError("nginx cannot traverse the maintenance marker path")

    def _validate_control_dir(self) -> None:
        source_parent = self.config.control_source_dir.parent
        source_parent_info = _validate_directory(
            source_parent,
            owner_uid=self.config.root_uid,
        )
        if source_parent_info.st_mode & stat.S_IWGRP:
            raise MaintenanceError("maintenance control parent permissions are unsafe")
        source_info = _validate_directory(
            self.config.control_source_dir,
            owner_uid=self.config.root_uid,
            owner_gid=self.config.service_gid,
            exact_mode=0o750,
        )
        target_info = _validate_directory(
            self.config.control_dir,
            owner_uid=self.config.root_uid,
            owner_gid=self.config.service_gid,
            exact_mode=0o750,
        )
        if not self.mount_checker(self.config.control_dir):
            raise MaintenanceError("maintenance control directory is not a protected mount")
        mount_options = self.mount_options_checker(self.config.control_dir)
        if mount_options is None or not {"nodev", "nosuid", "noexec"}.issubset(
            mount_options
        ):
            raise MaintenanceError("maintenance control mount options are unsafe")
        if (source_info.st_dev, source_info.st_ino) != (
            target_info.st_dev,
            target_info.st_ino,
        ):
            raise MaintenanceError("maintenance control mount source does not match")

    def prepare_control_directories(self) -> None:
        """Create the protected source; the stable mount helper owns the target."""

        self._validate_runtime_root()
        source_parent_info = _validate_directory(
            self.config.control_source_dir.parent,
            owner_uid=self.config.root_uid,
        )
        if source_parent_info.st_mode & stat.S_IWGRP:
            raise MaintenanceError("maintenance control parent permissions are unsafe")
        self._ensure_dir(
            self.config.control_source_dir,
            owner_uid=self.config.root_uid,
            owner_gid=self.config.service_gid,
            mode=0o750,
        )

    def _validate_static_layout(self) -> None:
        _validate_directory(
            self.config.static_parent,
            owner_uid=self.config.root_uid,
        )
        _validate_directory(
            self.config.static_dir,
            owner_uid=self.config.root_uid,
            owner_gid=self.config.root_gid,
            exact_mode=0o755,
        )
        _validate_regular_file(
            self.config.static_page,
            owner_uid=self.config.root_uid,
            owner_gid=self.config.root_gid,
            exact_mode=0o644,
            max_size=256 * 1024,
        )
        validate_maintenance_html(
            _read_regular_file(self.config.static_page, max_size=256 * 1024)
        )

    def _validate_flag(self) -> None:
        _validate_regular_file(
            self.config.flag_file,
            owner_uid=self.config.root_uid,
            owner_gid=self.config.service_gid,
            exact_mode=0o640,
            max_size=1024,
        )

    def _flag_exists(self) -> bool:
        try:
            self.config.flag_file.lstat()
        except FileNotFoundError:
            return False
        except OSError as exc:
            raise MaintenanceError("maintenance marker cannot be inspected safely") from exc
        return True

    def _run_quiet(self, command: Sequence[str]) -> subprocess.CompletedProcess[str]:
        try:
            return self.command_runner(
                list(command),
                check=False,
                capture_output=True,
                text=True,
                timeout=30,
            )
        except (OSError, subprocess.SubprocessError) as exc:
            raise MaintenanceError("required maintenance command could not run") from exc

    def validate_active_nginx(self) -> None:
        if not self.config.nginx_binary.is_absolute():
            raise MaintenanceError("nginx binary path is unsafe")
        syntax = self._run_quiet((str(self.config.nginx_binary), "-t"))
        if syntax.returncode != 0:
            raise MaintenanceError("nginx configuration test failed")
        rendered = self._run_quiet((str(self.config.nginx_binary), "-T"))
        if rendered.returncode != 0:
            raise MaintenanceError("active nginx configuration cannot be verified")
        validate_nginx_configuration_text(f"{rendered.stdout}\n{rendered.stderr}")

    def _ensure_dir(
        self,
        path: Path,
        *,
        owner_uid: int,
        owner_gid: int | None,
        mode: int,
    ) -> None:
        try:
            path.mkdir(mode=mode)
            created = path.lstat()
            target_gid = created.st_gid if owner_gid is None else owner_gid
            if (created.st_uid, created.st_gid) != (owner_uid, target_gid):
                os.chown(path, owner_uid, target_gid)
            os.chmod(path, mode)
        except FileExistsError:
            pass
        except OSError as exc:
            raise MaintenanceError("maintenance directory could not be created safely") from exc
        _validate_directory(
            path,
            owner_uid=owner_uid,
            owner_gid=owner_gid,
            exact_mode=mode,
        )

    @staticmethod
    def _fsync_directory(path: Path) -> None:
        flags = os.O_RDONLY
        if hasattr(os, "O_DIRECTORY"):
            flags |= os.O_DIRECTORY
        descriptor = os.open(path, flags)
        try:
            os.fsync(descriptor)
        finally:
            os.close(descriptor)

    def _atomic_write(
        self,
        destination: Path,
        payload: bytes,
        *,
        owner_uid: int,
        owner_gid: int | None,
        mode: int,
    ) -> None:
        parent = destination.parent
        temp_name = f".{destination.name}.tmp-{os.getpid()}-{os.urandom(8).hex()}"
        temp_path = parent / temp_name
        flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL
        if hasattr(os, "O_NOFOLLOW"):
            flags |= os.O_NOFOLLOW
        descriptor = -1
        try:
            descriptor = os.open(temp_path, flags, mode)
            os.fchmod(descriptor, mode)
            created = os.fstat(descriptor)
            target_gid = created.st_gid if owner_gid is None else owner_gid
            if (created.st_uid, created.st_gid) != (owner_uid, target_gid):
                os.fchown(descriptor, owner_uid, target_gid)
            view = memoryview(payload)
            while view:
                written = os.write(descriptor, view)
                if written <= 0:
                    raise MaintenanceError("maintenance file write did not complete")
                view = view[written:]
            os.fsync(descriptor)
            os.close(descriptor)
            descriptor = -1
            os.replace(temp_path, destination)
            self._fsync_directory(parent)
        except OSError as exc:
            raise MaintenanceError("maintenance file could not be installed atomically") from exc
        finally:
            if descriptor >= 0:
                os.close(descriptor)
            try:
                temp_path.unlink()
            except FileNotFoundError:
                pass

    def install_page(self) -> None:
        self._validate_runtime_root()
        _validate_directory(
            self.config.static_parent,
            owner_uid=self.config.root_uid,
        )
        self._validate_control_dir()
        self._ensure_dir(
            self.config.static_dir,
            owner_uid=self.config.root_uid,
            owner_gid=self.config.root_gid,
            mode=0o755,
        )
        payload = _read_regular_file(self.config.source_page, max_size=256 * 1024)
        validate_maintenance_html(payload)
        if self.config.static_page.exists() or self.config.static_page.is_symlink():
            _validate_regular_file(
                self.config.static_page,
                owner_uid=self.config.root_uid,
                owner_gid=self.config.root_gid,
                exact_mode=0o644,
                max_size=256 * 1024,
            )
        self._atomic_write(
            self.config.static_page,
            payload,
            owner_uid=self.config.root_uid,
            owner_gid=self.config.root_gid,
            mode=0o644,
        )
        self._validate_control_dir()
        self._validate_static_layout()

    def status(self) -> str:
        self._validate_runtime_root()
        self._validate_control_dir()
        if not self._flag_exists():
            return "disabled"
        self._validate_flag()
        return "enabled"

    def enable(self) -> bool:
        self._validate_runtime_root()
        self._validate_control_dir()
        self._validate_static_layout()
        self.validate_active_nginx()
        if self._flag_exists():
            self._validate_flag()
            return False
        self._atomic_write(
            self.config.flag_file,
            b"enabled\n",
            owner_uid=self.config.root_uid,
            owner_gid=self.config.service_gid,
            mode=0o640,
        )
        self._validate_flag()
        return True

    def _run_health_gate(self) -> None:
        health_python = self._validate_trusted_code_file(
            self.config.health_python,
            require_executable=True,
        )
        health_gate = self._validate_trusted_code_file(self.config.health_gate)
        command = (
            str(health_python),
            str(health_gate),
            "--url",
            self.config.internal_health_url,
            "--timeout",
            "60",
            "--interval",
            "1",
            "--request-timeout",
            "3",
            "--consecutive-successes",
            "5",
        )
        try:
            completed = self.command_runner(list(command), check=False)
        except (OSError, subprocess.SubprocessError) as exc:
            raise MaintenanceError("health check could not run; maintenance remains enabled") from exc
        if completed.returncode != 0:
            raise MaintenanceError("health check failed; maintenance remains enabled")

    def _validate_trusted_code_file(
        self,
        path: Path,
        *,
        require_executable: bool = False,
    ) -> Path:
        try:
            trusted_root = self.config.trusted_code_root.resolve(strict=True)
            resolved = path.resolve(strict=True)
            relative = resolved.relative_to(trusted_root)
        except (OSError, RuntimeError, ValueError) as exc:
            raise MaintenanceError("health check path escapes the trusted code root") from exc

        current = trusted_root
        directories = relative.parts[:-1]
        for component in directories:
            info = _validate_directory(current, owner_uid=self.config.root_uid)
            if info.st_mode & stat.S_IWGRP:
                raise MaintenanceError("health check directory permissions are unsafe")
            current = current / component
        parent_info = _validate_directory(current, owner_uid=self.config.root_uid)
        if parent_info.st_mode & stat.S_IWGRP:
            raise MaintenanceError("health check directory permissions are unsafe")

        max_size = 64 * 1024 * 1024 if require_executable else 4 * 1024 * 1024
        info = _validate_regular_file(
            resolved,
            owner_uid=self.config.root_uid,
            max_size=max_size,
        )
        if info.st_mode & (stat.S_IWGRP | stat.S_IWOTH):
            raise MaintenanceError("health check file permissions are unsafe")
        if require_executable and not info.st_mode & (
            stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH
        ):
            raise MaintenanceError("health check interpreter is not executable")
        return resolved

    def disable(self) -> bool:
        self._validate_runtime_root()
        self._validate_control_dir()
        if not self._flag_exists():
            return False
        self._validate_flag()
        self._validate_static_layout()
        self.validate_active_nginx()
        self._run_health_gate()
        self._validate_flag()
        try:
            os.unlink(self.config.flag_file)
            self._fsync_directory(self.config.control_dir)
        except OSError as exc:
            raise MaintenanceError("maintenance marker could not be removed safely") from exc
        return True

    def _validate_lock_parent(self) -> None:
        parent = self.config.lock_file.parent
        info = _validate_directory(parent, owner_uid=self.config.root_uid)
        if info.st_mode & stat.S_IWOTH:
            raise MaintenanceError("deployment lock directory is world-writable")
        if info.st_mode & stat.S_IWGRP and info.st_gid != self.config.root_gid:
            raise MaintenanceError("deployment lock directory group is unsafe")

    def _validate_lock_stat(self, info: os.stat_result) -> None:
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
            raise MaintenanceError("deployment lock file type is unsafe")
        if info.st_uid != self.config.root_uid:
            raise MaintenanceError("deployment lock owner is unsafe")
        if info.st_mode & (stat.S_IWGRP | stat.S_IWOTH):
            raise MaintenanceError("deployment lock permissions are unsafe")

    @contextmanager
    def deploy_lock(self, inherited_fd: int | None = None) -> Iterator[None]:
        self._validate_lock_parent()
        descriptor = inherited_fd
        close_descriptor = False
        if descriptor is None:
            flags = os.O_RDWR
            if hasattr(os, "O_NOFOLLOW"):
                flags |= os.O_NOFOLLOW
            if hasattr(os, "O_CLOEXEC"):
                flags |= os.O_CLOEXEC
            created = False
            try:
                descriptor = os.open(
                    self.config.lock_file,
                    flags | os.O_CREAT | os.O_EXCL,
                    0o640,
                )
                created = True
            except FileExistsError:
                try:
                    descriptor = os.open(self.config.lock_file, flags)
                except OSError as exc:
                    raise MaintenanceError(
                        "deployment lock could not be opened safely"
                    ) from exc
            except OSError as exc:
                raise MaintenanceError("deployment lock could not be opened safely") from exc
            close_descriptor = True
            try:
                opened = os.fstat(descriptor)
                if created:
                    os.fchmod(descriptor, 0o640)
            except OSError as exc:
                os.close(descriptor)
                raise MaintenanceError("deployment lock could not be validated") from exc
        assert descriptor is not None
        try:
            opened = os.fstat(descriptor)
            self._validate_lock_stat(opened)
            path_info = _lstat(self.config.lock_file)
            if (opened.st_dev, opened.st_ino) != (path_info.st_dev, path_info.st_ino):
                raise MaintenanceError("deployment lock descriptor does not match the fixed path")
            try:
                fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except OSError as exc:
                if exc.errno in {errno.EACCES, errno.EAGAIN}:
                    raise MaintenanceError("another deployment transaction is active") from exc
                raise MaintenanceError("deployment lock could not be acquired") from exc
            yield
        finally:
            if close_descriptor:
                try:
                    fcntl.flock(descriptor, fcntl.LOCK_UN)
                finally:
                    os.close(descriptor)


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="控制工具站计划维护模式。")
    parser.add_argument("action", choices=("on", "status", "off", "install-page"))
    parser.add_argument("--lock-fd", type=int, default=None, help=argparse.SUPPRESS)
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    args = _build_parser().parse_args(argv)
    try:
        if os.geteuid() != 0:
            raise MaintenanceError("maintenance control must run as root")
        controller = MaintenanceController(_default_config())
        if args.action == "status":
            if args.lock_fd is not None:
                raise MaintenanceError("status does not accept a deployment lock descriptor")
            print(controller.status())
            return 0
        with controller.deploy_lock(args.lock_fd):
            if args.action == "install-page":
                controller.install_page()
                print("maintenance_page=installed")
            elif args.action == "on":
                changed = controller.enable()
                print(f"maintenance=enabled changed={'true' if changed else 'false'}")
            elif args.action == "off":
                changed = controller.disable()
                print(f"maintenance=disabled changed={'true' if changed else 'false'}")
        return 0
    except MaintenanceError as exc:
        print(f"maintenance control refused: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
