#!/usr/bin/python3
"""Build a maintenance-enabled Nginx candidate from the active site file.

The one-time installer must preserve every live host, certificate path, timeout,
and upstream setting.  This helper therefore inserts only the reviewed
maintenance directives and proves that removing those exact insertions returns
the original bytes.
"""

from __future__ import annotations

import argparse
import os
import stat
import sys
from pathlib import Path
from typing import Sequence

try:
    from deploy.maintenance_mode import (
        MAINTENANCE_FLAG_PREDICATE,
        MAINTENANCE_INTERNAL_LOCATION,
        MaintenanceError,
        PORTAL_OPTIONAL_LOCATION_MARKERS,
        PORTAL_LOCATION_MARKERS,
        _read_regular_file,
        validate_nginx_configuration_text,
    )
except ModuleNotFoundError:  # Direct execution from the deploy directory.
    from maintenance_mode import (  # type: ignore[no-redef]
        MAINTENANCE_FLAG_PREDICATE,
        MAINTENANCE_INTERNAL_LOCATION,
        MaintenanceError,
        PORTAL_OPTIONAL_LOCATION_MARKERS,
        PORTAL_LOCATION_MARKERS,
        _read_regular_file,
        validate_nginx_configuration_text,
    )


SERVER_INSERTION = (
    "    error_page 503 =503 /__local_tools_portal_maintenance.html;\n"
    "\n"
    "    location = /__local_tools_portal_maintenance.html {\n"
    "        internal;\n"
    "        alias /var/www/local-tools-portal-maintenance/index.html;\n"
    "        default_type text/html;\n"
    "        charset utf-8;\n"
    "        add_header Cache-Control \"no-store\" always;\n"
    "        add_header Retry-After \"120\" always;\n"
    "        add_header X-Content-Type-Options \"nosniff\" always;\n"
    "    }\n"
    "\n"
)
LOCATION_INSERTION = (
    "\n"
    f"        {MAINTENANCE_FLAG_PREDICATE}\n"
    "            return 503;\n"
    "        }"
)


def _block_spans(text: str, marker: str) -> list[tuple[int, int]]:
    spans: list[tuple[int, int]] = []
    offset = 0
    while True:
        start = text.find(marker, offset)
        if start < 0:
            return spans
        depth = 0
        quote: str | None = None
        escaped = False
        comment = False
        for index in range(start, len(text)):
            character = text[index]
            if comment:
                if character == "\n":
                    comment = False
                continue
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
            if character == "#":
                comment = True
                continue
            if character == "{":
                depth += 1
            elif character == "}":
                depth -= 1
                if depth == 0:
                    spans.append((start, index + 1))
                    offset = index + 1
                    break
        else:
            raise MaintenanceError("active Nginx configuration has an unterminated block")


def _transform_server(server: str) -> str:
    if (
        MAINTENANCE_FLAG_PREDICATE in server
        or MAINTENANCE_INTERNAL_LOCATION in server
        or "error_page 503 =503 /__local_tools_portal_maintenance.html;" in server
    ):
        raise MaintenanceError("active Nginx config already contains maintenance directives")

    transformed = server
    for marker in PORTAL_LOCATION_MARKERS:
        if transformed.count(marker) != 1:
            raise MaintenanceError("active Nginx portal route coverage is unexpected")
        transformed = transformed.replace(marker, marker + LOCATION_INSERTION, 1)
    for marker in PORTAL_OPTIONAL_LOCATION_MARKERS:
        count = transformed.count(marker)
        if count not in {0, 1}:
            raise MaintenanceError("active Nginx optional route coverage is unexpected")
        if count:
            transformed = transformed.replace(marker, marker + LOCATION_INSERTION, 1)

    first_location = transformed.find("\n    location ")
    if first_location < 0:
        raise MaintenanceError("active Nginx server has no fixed insertion point")
    insertion_point = first_location + 1
    return transformed[:insertion_point] + SERVER_INSERTION + transformed[insertion_point:]


def transform_active_config(text: str) -> str:
    if "proxy_intercept_errors on;" in text or "error_page 502" in text:
        raise MaintenanceError("active Nginx config would hide an unplanned upstream failure")
    spans = _block_spans(text, "server {")
    if len(spans) not in {1, 3}:
        raise MaintenanceError("active Nginx portal server count is unexpected")

    transformed = text
    for start, end in reversed(spans):
        server = transformed[start:end]
        transformed = transformed[:start] + _transform_server(server) + transformed[end:]

    validate_nginx_configuration_text(transformed)
    restored = transformed
    for _ in spans:
        restored = restored.replace(SERVER_INSERTION, "", 1)
    expected_location_insertions = transformed.count(MAINTENANCE_FLAG_PREDICATE)
    for _ in range(expected_location_insertions):
        restored = restored.replace(LOCATION_INSERTION, "", 1)
    if restored != text:
        raise MaintenanceError("maintenance candidate changed unrelated Nginx bytes")
    return transformed


def _write_new_file(path: Path, payload: bytes) -> None:
    if not path.is_absolute():
        raise MaintenanceError("maintenance candidate output must be an absolute path")
    parent_info = path.parent.lstat()
    if stat.S_ISLNK(parent_info.st_mode) or not stat.S_ISDIR(parent_info.st_mode):
        raise MaintenanceError("maintenance candidate parent is unsafe")
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL
    if hasattr(os, "O_NOFOLLOW"):
        flags |= os.O_NOFOLLOW
    if hasattr(os, "O_CLOEXEC"):
        flags |= os.O_CLOEXEC
    descriptor = -1
    try:
        descriptor = os.open(path, flags, 0o600)
        os.fchmod(descriptor, 0o600)
        view = memoryview(payload)
        while view:
            written = os.write(descriptor, view)
            if written <= 0:
                raise MaintenanceError("maintenance candidate write did not complete")
            view = view[written:]
        os.fsync(descriptor)
    except OSError as exc:
        raise MaintenanceError("maintenance candidate could not be written safely") from exc
    finally:
        if descriptor >= 0:
            os.close(descriptor)


def prepare_candidate(source: Path, output: Path) -> None:
    if not source.is_absolute() or not output.is_absolute():
        raise MaintenanceError("maintenance candidate paths must be absolute")
    payload = _read_regular_file(source, max_size=2 * 1024 * 1024)
    try:
        text = payload.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise MaintenanceError("active Nginx config must be UTF-8") from exc
    candidate = transform_active_config(text).encode("utf-8")
    _write_new_file(output, candidate)


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="从现行站点配置生成只增加维护指令的 Nginx 候选配置。"
    )
    parser.add_argument("source", type=Path)
    parser.add_argument("output", type=Path)
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    args = _build_parser().parse_args(argv)
    try:
        prepare_candidate(args.source, args.output)
        print(f"maintenance_nginx_candidate={args.output}")
        return 0
    except (MaintenanceError, OSError) as exc:
        print(f"maintenance Nginx candidate refused: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
