#!/usr/bin/env python3
"""Build a deterministic, read-only inventory for historical product material.

The scanner never extracts archive members and never executes or follows content
from a source document.  Its four outputs are deliberately product-agnostic: they
describe source files, PowerPoint media relationships, exact duplicates, and the
overall inventory only.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import mimetypes
import os
import posixpath
import re
import sys
import tempfile
import warnings
import zipfile
from collections import Counter, defaultdict
from pathlib import Path, PurePosixPath
from typing import Any, Iterable
from xml.etree import ElementTree

try:
    from PIL import Image
except ImportError:  # pragma: no cover - production dependency guard
    Image = None  # type: ignore[assignment]


SCHEMA_VERSION = 1
PPTX_MAX_MEMBERS = 5_000
PPTX_MAX_UNCOMPRESSED_BYTES = 512 * 1024 * 1024
PPTX_MAX_MEMBER_BYTES = 128 * 1024 * 1024
PPTX_MAX_XML_BYTES = 16 * 1024 * 1024
PPTX_MAX_COMPRESSION_RATIO = 1_000
HASH_CHUNK_BYTES = 1024 * 1024
LARGE_IMAGE_PIXEL_THRESHOLD = 40_000_000

PRESENTATION_NS = "http://schemas.openxmlformats.org/presentationml/2006/main"
DRAWING_NS = "http://schemas.openxmlformats.org/drawingml/2006/main"
REL_DOC_NS = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"
REL_PACKAGE_NS = "http://schemas.openxmlformats.org/package/2006/relationships"

_SLIDE_RE = re.compile(r"^ppt/slides/slide([1-9][0-9]*)\.xml$")
_HEX_ADDRESS_RE = re.compile(r"0x[0-9a-fA-F]+")
_IGNORED_BASENAMES = {".DS_Store"}
_OUTPUT_FILENAMES = (
    "source_files.jsonl",
    "ppt_media.jsonl",
    "duplicate_groups.jsonl",
    "inventory_summary.json",
)


class InventoryError(ValueError):
    """A deterministic validation error for the requested inventory."""


def _stable_id(prefix: str, *parts: str) -> str:
    digest = hashlib.sha256("\0".join(parts).encode("utf-8")).hexdigest()[:24]
    return f"{prefix}_{digest}"


def _json_line(value: Any) -> str:
    return json.dumps(
        value,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    )


def _error(exc: BaseException, *, code: str | None = None) -> dict[str, str]:
    message = " ".join(str(exc).split())
    message = _HEX_ADDRESS_RE.sub("0xADDR", message)
    return {
        "code": code or type(exc).__name__,
        "message": message[:1_000],
    }


def _sha256_path(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        while chunk := handle.read(HASH_CHUNK_BYTES):
            digest.update(chunk)
    return digest.hexdigest()


def _sha256_bytes(content: bytes) -> str:
    return hashlib.sha256(content).hexdigest()


def _mime_for(name: str) -> str:
    guessed, _ = mimetypes.guess_type(name)
    return guessed or "application/octet-stream"


def _source_levels(relative_path: PurePosixPath) -> tuple[str | None, str | None]:
    directories = relative_path.parts[:-1]
    return (
        directories[0] if directories else None,
        directories[1] if len(directories) > 1 else None,
    )


def _should_ignore(relative_path: PurePosixPath) -> bool:
    return (
        relative_path.name in _IGNORED_BASENAMES
        or relative_path.name.startswith("._")
        or "__MACOSX" in relative_path.parts
    )


def _iter_source_files(source_root: Path) -> tuple[list[tuple[Path, PurePosixPath]], int]:
    rows: list[tuple[Path, PurePosixPath]] = []
    ignored = 0
    for directory, dirnames, filenames in os.walk(source_root, followlinks=False):
        directory_path = Path(directory)
        kept_dirs: list[str] = []
        for dirname in sorted(dirnames):
            absolute = directory_path / dirname
            relative = PurePosixPath(absolute.relative_to(source_root).as_posix())
            if _should_ignore(relative) or absolute.is_symlink():
                ignored += 1
            else:
                kept_dirs.append(dirname)
        dirnames[:] = kept_dirs

        for filename in sorted(filenames):
            absolute = directory_path / filename
            relative = PurePosixPath(absolute.relative_to(source_root).as_posix())
            if _should_ignore(relative):
                ignored += 1
                continue
            rows.append((absolute, relative))
    rows.sort(key=lambda item: item[1].as_posix())
    return rows, ignored


def _image_metadata_from_image(image: Any) -> dict[str, Any]:
    width, height = image.size
    pixel_count = int(width) * int(height)
    return {
        "format": str(image.format or "").upper() or None,
        "frame_count": int(getattr(image, "n_frames", 1) or 1),
        "height": int(height),
        "large_image_candidate": pixel_count > LARGE_IMAGE_PIXEL_THRESHOLD,
        "width": int(width),
    }


def _image_metadata_path(path: Path) -> dict[str, Any]:
    if Image is None:
        raise RuntimeError("Pillow is required for image metadata")
    with warnings.catch_warnings():
        warnings.simplefilter("ignore", Image.DecompressionBombWarning)
        with Image.open(path) as image:
            return _image_metadata_from_image(image)


def _image_metadata_bytes(content: bytes) -> dict[str, Any]:
    if Image is None:
        raise RuntimeError("Pillow is required for image metadata")
    from io import BytesIO

    with warnings.catch_warnings():
        warnings.simplefilter("ignore", Image.DecompressionBombWarning)
        with Image.open(BytesIO(content)) as image:
            return _image_metadata_from_image(image)


def _pdf_metadata(path: Path) -> dict[str, Any]:
    try:
        from pypdf import PdfReader
    except ImportError as exc:  # pragma: no cover - production dependency guard
        raise RuntimeError("pypdf is required for PDF metadata") from exc

    reader = PdfReader(str(path), strict=False)
    encrypted = bool(reader.is_encrypted)
    page_count: int | None
    try:
        page_count = len(reader.pages)
    except Exception:
        page_count = None
    return {"encrypted": encrypted, "page_count": page_count}


def _validated_zip_members(archive: zipfile.ZipFile) -> dict[str, zipfile.ZipInfo]:
    infos = archive.infolist()
    if len(infos) > PPTX_MAX_MEMBERS:
        raise InventoryError(
            f"pptx_member_limit_exceeded:{len(infos)}>{PPTX_MAX_MEMBERS}"
        )

    members: dict[str, zipfile.ZipInfo] = {}
    total_size = 0
    for info in infos:
        name = info.filename
        path = PurePosixPath(name)
        if (
            not name
            or "\\" in name
            or name.startswith("/")
            or any(part in {"", ".", ".."} for part in path.parts)
        ):
            raise InventoryError(f"unsafe_pptx_member:{name!r}")
        if name in members:
            raise InventoryError(f"duplicate_pptx_member:{name}")
        if info.flag_bits & 0x1:
            raise InventoryError(f"encrypted_pptx_member:{name}")
        if info.file_size > PPTX_MAX_MEMBER_BYTES:
            raise InventoryError(
                f"pptx_member_size_limit_exceeded:{name}:{info.file_size}"
            )
        total_size += info.file_size
        if total_size > PPTX_MAX_UNCOMPRESSED_BYTES:
            raise InventoryError(
                "pptx_uncompressed_size_limit_exceeded:"
                f"{total_size}>{PPTX_MAX_UNCOMPRESSED_BYTES}"
            )
        if (
            info.file_size > 0
            and info.compress_size == 0
            or info.compress_size > 0
            and info.file_size / info.compress_size > PPTX_MAX_COMPRESSION_RATIO
        ):
            raise InventoryError(f"pptx_compression_ratio_limit_exceeded:{name}")
        members[name] = info
    return members


def _read_member(
    archive: zipfile.ZipFile,
    members: dict[str, zipfile.ZipInfo],
    name: str,
    *,
    xml: bool = False,
) -> bytes:
    info = members.get(name)
    if info is None:
        raise InventoryError(f"missing_pptx_member:{name}")
    if xml and info.file_size > PPTX_MAX_XML_BYTES:
        raise InventoryError(f"pptx_xml_size_limit_exceeded:{name}")
    content = archive.read(info)
    if len(content) != info.file_size:
        raise InventoryError(f"pptx_member_size_mismatch:{name}")
    return content


def _parse_xml(content: bytes, source_rel: str) -> ElementTree.Element:
    lowered = content[:2_048].lower()
    if b"<!doctype" in lowered or b"<!entity" in lowered:
        raise InventoryError(f"unsafe_pptx_xml_declaration:{source_rel}")
    try:
        return ElementTree.fromstring(content)
    except ElementTree.ParseError as exc:
        raise InventoryError(f"invalid_pptx_xml:{source_rel}:{exc}") from exc


def _relationships(
    archive: zipfile.ZipFile,
    members: dict[str, zipfile.ZipInfo],
    relationship_part: str,
) -> list[dict[str, str]]:
    if relationship_part not in members:
        return []
    root = _parse_xml(
        _read_member(archive, members, relationship_part, xml=True),
        relationship_part,
    )
    rows: list[dict[str, str]] = []
    for relationship in root.findall(f"{{{REL_PACKAGE_NS}}}Relationship"):
        rows.append(
            {
                "id": relationship.attrib.get("Id", ""),
                "target": relationship.attrib.get("Target", ""),
                "target_mode": relationship.attrib.get("TargetMode", "Internal"),
                "type": relationship.attrib.get("Type", ""),
            }
        )
    rows.sort(key=lambda row: (row["id"], row["target"], row["type"]))
    return rows


def _safe_relationship_target(source_part: str, target: str) -> str | None:
    if not target or "\\" in target or target.startswith("/") or "\0" in target:
        return None
    normalized = posixpath.normpath(posixpath.join(posixpath.dirname(source_part), target))
    if normalized == ".." or normalized.startswith("../") or normalized.startswith("/"):
        return None
    return normalized


def _natural_slide_sort(name: str) -> tuple[int, str]:
    match = _SLIDE_RE.match(name)
    return (int(match.group(1)) if match else sys.maxsize, name)


def _pptx_slide_order(
    archive: zipfile.ZipFile, members: dict[str, zipfile.ZipInfo]
) -> list[str]:
    fallback = sorted(
        (name for name in members if _SLIDE_RE.match(name)),
        key=_natural_slide_sort,
    )
    presentation_part = "ppt/presentation.xml"
    relationship_part = "ppt/_rels/presentation.xml.rels"
    if presentation_part not in members or relationship_part not in members:
        return fallback

    root = _parse_xml(
        _read_member(archive, members, presentation_part, xml=True),
        presentation_part,
    )
    relationship_map = {
        row["id"]: row
        for row in _relationships(archive, members, relationship_part)
        if row["target_mode"].lower() != "external"
    }
    ordered: list[str] = []
    for slide_id in root.findall(f".//{{{PRESENTATION_NS}}}sldId"):
        relationship_id = slide_id.attrib.get(f"{{{REL_DOC_NS}}}id", "")
        relationship = relationship_map.get(relationship_id)
        if not relationship:
            continue
        target = _safe_relationship_target(presentation_part, relationship["target"])
        if target in members and _SLIDE_RE.match(target):
            ordered.append(target)
    for part in fallback:
        if part not in ordered:
            ordered.append(part)
    return ordered


def _slide_relationship_part(slide_part: str) -> str:
    return posixpath.join(
        posixpath.dirname(slide_part),
        "_rels",
        f"{posixpath.basename(slide_part)}.rels",
    )


def _decorative_flags(
    *, content_size: int, image: dict[str, Any] | None
) -> tuple[bool, bool, list[str]]:
    reasons: list[str] = []
    tiny = False
    if image:
        width = int(image["width"])
        height = int(image["height"])
        tiny = width < 160 or height < 160 or width * height < 40_000
        if tiny:
            reasons.append("tiny_dimensions")
        shortest = max(1, min(width, height))
        if max(width, height) / shortest > 8:
            reasons.append("extreme_aspect_ratio")
    if content_size < 4_096:
        reasons.append("small_file")
    return tiny, bool(reasons), reasons


def _inspect_pptx(
    path: Path,
    *,
    deck_rel_path: str,
    deck_source_file_id: str,
) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    media_rows: list[dict[str, Any]] = []
    with zipfile.ZipFile(path, "r") as archive:
        members = _validated_zip_members(archive)
        slide_parts = _pptx_slide_order(archive, members)
        referenced_members: set[str] = set()
        external_relationship_count = 0
        slides: list[dict[str, Any]] = []

        for slide_number, slide_part in enumerate(slide_parts, start=1):
            slide_root = _parse_xml(
                _read_member(archive, members, slide_part, xml=True),
                slide_part,
            )
            text_runs = [
                " ".join((node.text or "").split())
                for node in slide_root.findall(f".//{{{DRAWING_NS}}}t")
                if (node.text or "").strip()
            ]
            slide_text = "\n".join(text_runs)
            relationships = _relationships(
                archive, members, _slide_relationship_part(slide_part)
            )
            slide_media: list[dict[str, str]] = []
            for relationship in relationships:
                if relationship["target_mode"].lower() == "external":
                    external_relationship_count += 1
                    continue
                target = _safe_relationship_target(slide_part, relationship["target"])
                if not target or not target.startswith("ppt/media/"):
                    continue
                if target not in members:
                    continue
                referenced_members.add(target)
                slide_media.append(
                    {
                        "relationship_id": relationship["id"],
                        "source_rel": target,
                    }
                )
                content = _read_member(archive, members, target)
                image: dict[str, Any] | None = None
                image_error: dict[str, str] | None = None
                if _mime_for(target).startswith("image/"):
                    try:
                        image = _image_metadata_bytes(content)
                    except Exception as exc:
                        image_error = _error(exc, code="invalid_embedded_image")
                tiny, decorative, reasons = _decorative_flags(
                    content_size=len(content), image=image
                )
                media_rows.append(
                    {
                        "deck_rel_path": deck_rel_path,
                        "deck_source_file_id": deck_source_file_id,
                        "decorative_candidate": decorative,
                        "decorative_reasons": reasons,
                        "extension": PurePosixPath(target).suffix.lower(),
                        "image": image,
                        "image_error": image_error,
                        "media_id": _stable_id(
                            "pm",
                            deck_rel_path,
                            str(slide_number),
                            relationship["id"],
                            target,
                        ),
                        "mime_type": _mime_for(target),
                        "relationship_id": relationship["id"],
                        "sha256": _sha256_bytes(content),
                        "size_bytes": len(content),
                        "slide_number": slide_number,
                        "slide_rel": slide_part,
                        "slide_text": slide_text,
                        "source_rel": target,
                        "tiny": tiny,
                    }
                )
            slide_media.sort(key=lambda row: (row["relationship_id"], row["source_rel"]))
            slides.append(
                {
                    "media_relationships": slide_media,
                    "slide_number": slide_number,
                    "slide_rel": slide_part,
                    "text": slide_text,
                }
            )

        # Preserve unreferenced ppt/media files in the inventory without assigning
        # them to a slide. They may be leftovers, masters, or intentionally hidden.
        for target in sorted(
            name
            for name, info in members.items()
            if name.startswith("ppt/media/") and not info.is_dir() and name not in referenced_members
        ):
            content = _read_member(archive, members, target)
            image = None
            image_error = None
            if _mime_for(target).startswith("image/"):
                try:
                    image = _image_metadata_bytes(content)
                except Exception as exc:
                    image_error = _error(exc, code="invalid_embedded_image")
            tiny, decorative, reasons = _decorative_flags(
                content_size=len(content), image=image
            )
            media_rows.append(
                {
                    "deck_rel_path": deck_rel_path,
                    "deck_source_file_id": deck_source_file_id,
                    "decorative_candidate": decorative,
                    "decorative_reasons": reasons,
                    "extension": PurePosixPath(target).suffix.lower(),
                    "image": image,
                    "image_error": image_error,
                    "media_id": _stable_id("pm", deck_rel_path, "orphan", target),
                    "mime_type": _mime_for(target),
                    "relationship_id": None,
                    "sha256": _sha256_bytes(content),
                    "size_bytes": len(content),
                    "slide_number": None,
                    "slide_rel": None,
                    "slide_text": None,
                    "source_rel": target,
                    "tiny": tiny,
                }
            )

        media_rows.sort(
            key=lambda row: (
                row["deck_rel_path"],
                row["slide_number"] is None,
                row["slide_number"] or 0,
                row["relationship_id"] or "",
                row["source_rel"],
            )
        )
        return (
            {
                "external_relationship_count": external_relationship_count,
                "media_record_count": len(media_rows),
                "slide_count": len(slides),
                "slides": slides,
                "unique_media_member_count": len(
                    {row["source_rel"] for row in media_rows}
                ),
            },
            media_rows,
        )


def _base_source_record(path: Path, relative: PurePosixPath) -> dict[str, Any]:
    first, second = _source_levels(relative)
    relative_text = relative.as_posix()
    return {
        "error": None,
        "extension": relative.suffix.lower(),
        "mime_type": _mime_for(relative.name),
        "relative_path": relative_text,
        "sha256": None,
        "size_bytes": None,
        "source_file_id": _stable_id("sf", relative_text),
        "source_level_1": first,
        "source_level_2": second,
        "type": "file",
    }


def _inspect_source_file(
    path: Path, relative: PurePosixPath
) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    row = _base_source_record(path, relative)
    media_rows: list[dict[str, Any]] = []
    try:
        if path.is_symlink():
            raise InventoryError("source_symlink_not_allowed")
        stat = path.stat()
        if not path.is_file():
            raise InventoryError("source_entry_is_not_a_regular_file")
        row["size_bytes"] = int(stat.st_size)
        row["sha256"] = _sha256_path(path)

        extension = row["extension"]
        if row["mime_type"].startswith("image/"):
            row["type"] = "image"
            row["image"] = _image_metadata_path(path)
        elif extension == ".pptx":
            row["type"] = "pptx"
            row["pptx"], media_rows = _inspect_pptx(
                path,
                deck_rel_path=row["relative_path"],
                deck_source_file_id=row["source_file_id"],
            )
        elif extension == ".pdf":
            row["type"] = "pdf"
            row["pdf"] = _pdf_metadata(path)
    except Exception as exc:
        row["error"] = _error(exc)
    return row, media_rows


def _duplicate_groups(
    source_rows: Iterable[dict[str, Any]], media_rows: Iterable[dict[str, Any]]
) -> list[dict[str, Any]]:
    by_sha: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for row in source_rows:
        if row.get("type") != "image" or not row.get("sha256"):
            continue
        by_sha[row["sha256"]].append(
            {
                "id": row["source_file_id"],
                "kind": "loose",
                "relative_path": row["relative_path"],
            }
        )
    # One embedded media member may be referenced by several slides.  It is one
    # file occurrence for duplicate accounting, with all slide uses retained.
    ppt_members: dict[tuple[str, str, str], dict[str, Any]] = {}
    for row in media_rows:
        if not row.get("mime_type", "").startswith("image/") or not row.get("sha256"):
            continue
        member_key = (row["sha256"], row["deck_rel_path"], row["source_rel"])
        occurrence = ppt_members.setdefault(
            member_key,
            {
                "deck_rel_path": row["deck_rel_path"],
                "id": _stable_id("pf", row["deck_rel_path"], row["source_rel"]),
                "kind": "ppt",
                "slide_references": [],
                "source_rel": row["source_rel"],
            },
        )
        if row["slide_number"] is not None:
            reference = {
                "relationship_id": row["relationship_id"],
                "slide_number": row["slide_number"],
            }
            if reference not in occurrence["slide_references"]:
                occurrence["slide_references"].append(reference)
    for (sha256, _, _), occurrence in sorted(ppt_members.items()):
        occurrence["slide_references"].sort(
            key=lambda row: (row["slide_number"], row["relationship_id"] or "")
        )
        by_sha[sha256].append(occurrence)

    groups: list[dict[str, Any]] = []
    for sha256, occurrences in sorted(by_sha.items()):
        if len(occurrences) < 2:
            continue
        occurrences.sort(
            key=lambda row: (
                row["kind"],
                row.get("relative_path") or row.get("deck_rel_path") or "",
                row.get("source_rel") or "",
                row["id"],
            )
        )
        loose_count = sum(row["kind"] == "loose" for row in occurrences)
        ppt_count = len(occurrences) - loose_count
        duplicate_types: list[str] = []
        if loose_count >= 2:
            duplicate_types.append("loose-loose")
        if ppt_count >= 2:
            duplicate_types.append("ppt-ppt")
        if loose_count and ppt_count:
            duplicate_types.append("cross")
        groups.append(
            {
                "duplicate_group_id": f"dup_{sha256[:24]}",
                "duplicate_types": duplicate_types,
                "loose_count": loose_count,
                "occurrence_count": len(occurrences),
                "occurrences": occurrences,
                "ppt_count": ppt_count,
                "sha256": sha256,
            }
        )
    return groups


def _summary(
    *,
    source_root: Path,
    source_rows: list[dict[str, Any]],
    media_rows: list[dict[str, Any]],
    duplicate_groups: list[dict[str, Any]],
    ignored_entry_count: int,
) -> dict[str, Any]:
    extension_counts = Counter(row["extension"] or "[none]" for row in source_rows)
    type_counts = Counter(row["type"] for row in source_rows)
    duplicate_type_counts = Counter(
        duplicate_type
        for group in duplicate_groups
        for duplicate_type in group["duplicate_types"]
    )
    return {
        "duplicate_group_count": len(duplicate_groups),
        "duplicate_group_counts": dict(sorted(duplicate_type_counts.items())),
        "ignored_entry_count": ignored_entry_count,
        "ppt_media": {
            "decorative_candidate_count": sum(
                bool(row["decorative_candidate"]) for row in media_rows
            ),
            "record_count": len(media_rows),
            "tiny_count": sum(bool(row["tiny"]) for row in media_rows),
            "unique_content_count": len({row["sha256"] for row in media_rows}),
            "unique_member_count": len(
                {(row["deck_rel_path"], row["source_rel"]) for row in media_rows}
            ),
        },
        "schema_version": SCHEMA_VERSION,
        "source_files": {
            "error_count": sum(row["error"] is not None for row in source_rows),
            "extension_counts": dict(sorted(extension_counts.items())),
            "large_image_count": sum(
                bool((row.get("image") or {}).get("large_image_candidate"))
                for row in source_rows
            ),
            "total_count": len(source_rows),
            "type_counts": dict(sorted(type_counts.items())),
        },
        "source_root": str(source_root),
    }


def _atomic_write(path: Path, content: str) -> None:
    descriptor, temporary_name = tempfile.mkstemp(
        dir=path.parent,
        prefix=f".{path.name}.",
        suffix=".tmp",
        text=True,
    )
    temporary = Path(temporary_name)
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8", newline="\n") as handle:
            handle.write(content)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, path)
    except Exception:
        try:
            temporary.unlink()
        except FileNotFoundError:
            pass
        raise


def _jsonl_content(rows: Iterable[dict[str, Any]]) -> str:
    materialized = [_json_line(row) for row in rows]
    return "\n".join(materialized) + ("\n" if materialized else "")


def _validate_roots(source_root: Path, output_dir: Path) -> tuple[Path, Path]:
    source = source_root.expanduser().resolve(strict=True)
    if not source.is_dir():
        raise InventoryError(f"source_root_is_not_directory:{source}")
    output = output_dir.expanduser().resolve(strict=False)
    if output == source or source in output.parents:
        raise InventoryError("output_dir_must_not_be_inside_source_root")
    if output.exists() and not output.is_dir():
        raise InventoryError(f"output_path_is_not_directory:{output}")
    return source, output


def build_manifest(source_root: str | Path, output_dir: str | Path) -> dict[str, Any]:
    """Inventory ``source_root`` into four deterministic files in ``output_dir``."""

    source, output = _validate_roots(Path(source_root), Path(output_dir))
    output.mkdir(parents=True, exist_ok=True)

    source_paths, ignored_count = _iter_source_files(source)
    source_rows: list[dict[str, Any]] = []
    media_rows: list[dict[str, Any]] = []
    for path, relative in source_paths:
        source_row, source_media = _inspect_source_file(path, relative)
        source_rows.append(source_row)
        media_rows.extend(source_media)
    source_rows.sort(key=lambda row: row["relative_path"])
    media_rows.sort(
        key=lambda row: (
            row["deck_rel_path"],
            row["slide_number"] is None,
            row["slide_number"] or 0,
            row["relationship_id"] or "",
            row["source_rel"],
            row["media_id"],
        )
    )

    duplicate_groups = _duplicate_groups(source_rows, media_rows)
    summary = _summary(
        source_root=source,
        source_rows=source_rows,
        media_rows=media_rows,
        duplicate_groups=duplicate_groups,
        ignored_entry_count=ignored_count,
    )
    contents = {
        "source_files.jsonl": _jsonl_content(source_rows),
        "ppt_media.jsonl": _jsonl_content(media_rows),
        "duplicate_groups.jsonl": _jsonl_content(duplicate_groups),
        "inventory_summary.json": _json_line(summary) + "\n",
    }
    for filename in _OUTPUT_FILENAMES:
        _atomic_write(output / filename, contents[filename])
    return summary


def _build_argument_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Build a deterministic, read-only product material inventory."
    )
    parser.add_argument("source_root", type=Path)
    parser.add_argument("output_dir", type=Path)
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = _build_argument_parser()
    arguments = parser.parse_args(argv)
    try:
        summary = build_manifest(arguments.source_root, arguments.output_dir)
    except (InventoryError, FileNotFoundError, PermissionError) as exc:
        parser.error(str(exc))
    print(_json_line(summary))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
