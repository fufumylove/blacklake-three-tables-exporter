#!/usr/bin/env python3
"""Build the first deterministic Candidate Manifest v1 from pinned audits.

This builder is intentionally narrower than a generic migration utility.  It
transforms the already-audited, boundary-clear 2026-08-19 product-material
snapshot into image-first candidate items.  It never opens a product database,
never assigns a product keycode or name, and never writes beneath the repository
or a portal runtime directory.

Source filenames are locators only.  Categories and tags come exclusively from
explicit fields in the pinned visual-audit records.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import math
import os
import re
import stat
import tempfile
from collections import Counter
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from typing import Any, Iterable, Mapping, Sequence


SCHEMA_VERSION = 1
ALLOWED_CATEGORIES = frozenset({"包袋", "午餐包", "杯子", "饭盒", "盘碗"})
FORMAL_PRODUCT_FIELDS = frozenset(
    {
        "keycode",
        "name",
        "name_zh",
        "name_en",
        "stage",
        "lifecycle_status",
        "public_token",
        "public_fields",
        "public_fields_json",
        "barcode",
        "price",
    }
)
AUDIT_PATHS = {
    "cross": "cross_xkj_wwz/candidate_merge.jsonl",
    "xkj": "agent_xkj/candidate_groups.jsonl",
    "wwz": "agent_wwz/candidate_groups.jsonl",
    "zde": "agent_zde/candidate_groups.jsonl",
    "xkj_ppt": "agent_xkj_ppt/media_inventory.jsonl",
}
EXPECTED_SOURCE_MANIFEST_SHA256 = (
    "c35a02d2244f71cea90ede0646bfdca37b5fba1048fec2fecff55ee95873bc1e"
)
EXPECTED_AUDIT_SHA256 = {
    "cross_xkj_wwz/candidate_merge.jsonl": (
        "a0e636b53bb38474f53f3264efe3609a9aad93f9f237553586bdb7922472b73b"
    ),
    "agent_xkj/candidate_groups.jsonl": (
        "8ecc1a8a1ad6151131ad1c37f2c708d5e901bf7e1a270e216065a687d2fe5c64"
    ),
    "agent_wwz/candidate_groups.jsonl": (
        "0e8f826b0710bd259194797e5f64889627a57fa3a425a365c9ef9287b56a66ad"
    ),
    "agent_zde/candidate_groups.jsonl": (
        "6b020a90eff1e50e9f9ab704ca461652778655fa6d435bd8dadaf52334afb2d7"
    ),
    "agent_xkj_ppt/media_inventory.jsonl": (
        "9d8f1a3b9320149c63e3834e8bcc971614eafb08f177cb2012be1c16fea2fcc0"
    ),
}
KIKKI_SHA256S = frozenset(
    {
        "8b63099ba31a5e6a8adb731342cee8b889c7e50a5cc42afd0b5c09d290ca4846",
        "10764c5931ca122aea3fdfd0860977768145711604eb1447fbd379bf5bf867a1",
        "160f472aff44b73bdb9e4e7bba67ca8c6512435b0f30cbf67b7f67eb4cc24822",
    }
)
KIKKI_VISUAL_FAMILY_ID = "pfam_xkj_ppt_kikki_multiview"
_SHA256_RE = re.compile(r"^[0-9a-f]{64}$")
_WWZ_ATTRIBUTE_TAG_TYPES = {
    "product_form": "type",
    "visual_shape": "shape",
    "visible_style": "style",
}


class CandidateManifestBuildError(ValueError):
    """Raised when a pinned audit or output safety contract is violated."""


@dataclass(frozen=True)
class SnapshotContract:
    item_count: int
    asset_count: int
    total_asset_bytes: int
    category_counts: Mapping[str, int]
    grouping_counts: Mapping[str, int]
    source_kind_counts: Mapping[str, int]
    tag_count: int
    numeric_category_confidence_count: int
    null_category_confidence_count: int


PRODUCTION_CONTRACT = SnapshotContract(
    item_count=455,
    asset_count=457,
    total_asset_bytes=271_087_924,
    category_counts={"包袋": 76, "午餐包": 157, "杯子": 139, "饭盒": 72, "盘碗": 11},
    grouping_counts={"single": 454, "same_product_multiview": 1},
    source_kind_counts={"loose": 340, "pptx_member": 117},
    tag_count=662,
    numeric_category_confidence_count=215,
    null_category_confidence_count=240,
)


def _fail(message: str) -> None:
    raise CandidateManifestBuildError(message)


def _canonical_bytes(value: object) -> bytes:
    return json.dumps(
        value,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
        allow_nan=False,
    ).encode("utf-8")


def _canonical_sha256(value: object) -> str:
    return hashlib.sha256(_canonical_bytes(value)).hexdigest()


def compute_manifest_id(manifest: Mapping[str, Any]) -> str:
    payload = dict(manifest)
    payload.pop("manifest_id", None)
    return _canonical_sha256(payload)


def _file_sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for block in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()


def _regular_file(path: Path, *, label: str) -> Path:
    if path.is_symlink():
        _fail(f"{label}不能是符号链接：{path}")
    try:
        resolved = path.resolve(strict=True)
        mode = resolved.stat().st_mode
    except OSError as exc:
        raise CandidateManifestBuildError(f"{label}不存在或不可读：{path}") from exc
    if not stat.S_ISREG(mode):
        _fail(f"{label}必须是普通文件：{path}")
    return resolved


def _audit_file(audit_root: Path, relative: str) -> Path:
    if audit_root.is_symlink():
        _fail("audit-root 不能是符号链接。")
    try:
        root = audit_root.resolve(strict=True)
    except OSError as exc:
        raise CandidateManifestBuildError("audit-root 不存在或不可读。") from exc
    if not root.is_dir():
        _fail("audit-root 必须是目录。")
    candidate = _regular_file(root / PurePosixPath(relative), label=f"审计文件 {relative}")
    try:
        candidate.relative_to(root)
    except ValueError:
        _fail(f"审计文件越出 audit-root：{relative}")
    return candidate


def _read_json(path: Path) -> dict[str, Any]:
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, json.JSONDecodeError) as exc:
        raise CandidateManifestBuildError(f"JSON 文件无效：{path}") from exc
    if not isinstance(value, dict):
        _fail(f"JSON 根节点必须是对象：{path}")
    return value


def _read_jsonl(path: Path) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    try:
        with path.open("r", encoding="utf-8") as handle:
            for line_number, line in enumerate(handle, 1):
                if not line.strip():
                    continue
                value = json.loads(line)
                if not isinstance(value, dict):
                    _fail(f"{path}:{line_number} 必须是 JSON 对象。")
                rows.append(value)
    except CandidateManifestBuildError:
        raise
    except (OSError, UnicodeError, json.JSONDecodeError) as exc:
        raise CandidateManifestBuildError(f"JSONL 文件无效：{path}") from exc
    return rows


def _text(value: object, *, label: str, limit: int = 500) -> str:
    if not isinstance(value, str):
        _fail(f"{label}必须是字符串。")
    normalized = " ".join(value.strip().split())
    if not normalized or len(normalized) > limit or "\x00" in normalized:
        _fail(f"{label}为空、过长或包含 NUL。")
    return normalized


def _sha256(value: object, *, label: str) -> str:
    if not isinstance(value, str) or not _SHA256_RE.fullmatch(value):
        _fail(f"{label}必须是小写 SHA-256。")
    return value


def _confidence(value: object, *, label: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        _fail(f"{label}必须是 0 到 1 之间的审计数值。")
    result = float(value)
    if not math.isfinite(result) or not 0 <= result <= 1:
        _fail(f"{label}必须是 0 到 1 之间的审计数值。")
    return result


def _relative_path(value: object, *, label: str) -> str:
    text = _text(value, label=label, limit=2_000)
    path = PurePosixPath(text)
    if path.is_absolute() or "\\" in text or any(part in {"", ".", ".."} for part in path.parts):
        _fail(f"{label}不是安全相对路径。")
    return path.as_posix()


def _record_evidence(relative: str, record_id: str, field: str) -> str:
    return f"audit-record:{relative}#{record_id}:{field}"


def _provenance(
    value: str,
    *,
    confidence: float | None,
    evidence: Iterable[str],
) -> dict[str, Any]:
    normalized_evidence = sorted({_text(item, label="审计证据", limit=500) for item in evidence})
    if not normalized_evidence:
        _fail("AI 建议必须保留至少一条审计证据。")
    return {
        "value": _text(value, label="建议值", limit=240),
        "source": "ai",
        "confidence": confidence,
        "evidence": normalized_evidence,
    }


def _asset(raw: object, *, label: str) -> dict[str, Any]:
    if not isinstance(raw, Mapping):
        _fail(f"{label}必须是对象。")
    allowed = {
        "source_item_id",
        "asset_type",
        "original_name",
        "asset_role",
        "size_bytes",
        "sha256",
        "format",
        "source",
    }
    unknown = sorted(set(raw) - allowed)
    if unknown:
        _fail(f"{label}包含未允许字段：{', '.join(unknown)}")
    if raw.get("asset_type", "image") != "image":
        _fail(f"{label}.asset_type 只能是 image。")
    sha = _sha256(raw.get("sha256"), label=f"{label}.sha256")
    size = raw.get("size_bytes")
    if isinstance(size, bool) or not isinstance(size, int) or size < 1:
        _fail(f"{label}.size_bytes 必须是正整数。")
    source = raw.get("source")
    if not isinstance(source, Mapping):
        _fail(f"{label}.source 必须是对象。")
    kind = _text(source.get("kind"), label=f"{label}.source.kind", limit=30).lower()
    path = _relative_path(source.get("path"), label=f"{label}.source.path")
    normalized_source: dict[str, Any] = {"kind": kind, "path": path}
    if kind == "loose":
        if set(source) != {"kind", "path"}:
            _fail(f"{label}.source 的 loose 定位器字段不正确。")
    elif kind == "pptx_member":
        if set(source) != {"kind", "path", "member"}:
            _fail(f"{label}.source 的 pptx_member 定位器字段不正确。")
        member = _relative_path(source.get("member"), label=f"{label}.source.member")
        if not member.startswith("ppt/media/"):
            _fail(f"{label}.source.member 必须位于 ppt/media。")
        normalized_source["member"] = member
    else:
        _fail(f"{label}.source.kind 只能是 loose 或 pptx_member。")
    result: dict[str, Any] = {
        "source_item_id": f"asset-{sha[:32]}",
        "asset_type": "image",
        "size_bytes": size,
        "sha256": sha,
        "source": normalized_source,
    }
    for optional in ("original_name", "asset_role", "format"):
        if raw.get(optional) not in (None, ""):
            result[optional] = _text(raw[optional], label=f"{label}.{optional}", limit=255)
    return result


def _candidate_id(grouping_kind: str, assets: Sequence[Mapping[str, Any]]) -> str:
    identity = {
        "asset_sha256s": sorted(str(asset["sha256"]) for asset in assets),
        "grouping_kind": grouping_kind,
    }
    return f"candidate-{_canonical_sha256(identity)[:32]}"


def _tag_collector() -> dict[tuple[str, str], dict[str, Any]]:
    return {}


def _add_tag(
    collected: dict[tuple[str, str], dict[str, Any]],
    *,
    tag_type: str,
    value: object,
    confidence: float | None,
    evidence: str,
) -> None:
    display = _text(value, label=f"{tag_type} 标签", limit=240)
    key = (tag_type, " ".join(display.casefold().split()))
    record = collected.setdefault(
        key,
        {"display": display, "confidences": [], "evidence": set()},
    )
    record["confidences"].append(confidence)
    record["evidence"].add(evidence)


def _finish_tags(collected: Mapping[tuple[str, str], Mapping[str, Any]]) -> dict[str, list[dict[str, Any]]]:
    result: dict[str, list[dict[str, Any]]] = {}
    for (tag_type, _normalized), record in sorted(collected.items()):
        confidences = list(record["confidences"])
        numeric = [value for value in confidences if value is not None]
        # A numeric audit value is retained only when every contributing audit
        # supplied that same number.  Missing/discordant evidence stays unknown.
        confidence = (
            float(numeric[0])
            if numeric and len(numeric) == len(confidences) and len(set(numeric)) == 1
            else None
        )
        result.setdefault(tag_type, []).append(
            _provenance(
                str(record["display"]),
                confidence=confidence,
                evidence=record["evidence"],
            )
        )
    return result


def _category_confidence(contributions: Sequence[float | None]) -> float | None:
    numeric = [value for value in contributions if value is not None]
    if not numeric or len(numeric) != len(contributions):
        return None
    # Multiple explicit category confidences are combined conservatively; no
    # qualitative label is ever converted into a number.
    return min(numeric)


def _cross_provenance(
    row: Mapping[str, Any],
    *,
    xkj_by_ref: Mapping[str, Mapping[str, Any]],
    wwz_by_ref: Mapping[str, Mapping[str, Any]],
) -> tuple[dict[str, Any], dict[str, list[dict[str, Any]]]]:
    merge_id = _text(row.get("merge_candidate_id"), label="cross merge_candidate_id")
    category = _text(row.get("suggested_broad_category"), label=f"{merge_id}.category")
    if (
        row.get("status") != "ready"
        or row.get("category_basis") != "visual_audit_suggestion_only"
        or row.get("category_is_human_confirmed") is not False
    ):
        _fail(f"{merge_id}的分类不是未确认视觉审计建议。")
    evidence = [
        _record_evidence(AUDIT_PATHS["cross"], merge_id, "suggested_broad_category")
    ]
    confidence_contributions: list[float | None] = []
    tags = _tag_collector()
    references = row.get("input_candidate_refs")
    if not isinstance(references, list) or not references:
        _fail(f"{merge_id}缺少 input_candidate_refs。")
    for reference in sorted(
        references,
        key=lambda item: (str(item.get("agent")), str(item.get("input_candidate_id"))),
    ):
        if not isinstance(reference, Mapping):
            _fail(f"{merge_id}的 input_candidate_refs 无效。")
        agent = reference.get("agent")
        ref = _text(reference.get("input_candidate_id"), label=f"{merge_id}.input ref")
        if agent == "agent_xkj":
            group = xkj_by_ref.get(ref)
            if group is None:
                _fail(f"{merge_id}引用未知的夏柯杰审计组：{ref}")
            group_id = _text(group.get("candidate_group_id"), label="xkj group id")
            if group.get("manual_confirmation_required") is not False:
                _fail(f"{group_id}仍要求人工确认，不能进入清晰边界批次。")
            confidence = _confidence(group.get("confidence"), label=f"{group_id}.confidence")
            confidence_contributions.append(confidence)
            evidence.append(
                _record_evidence(AUDIT_PATHS["xkj"], group_id, "suggested_category")
            )
            _add_tag(
                tags,
                tag_type="type",
                value=group.get("suggested_category"),
                confidence=confidence,
                evidence=_record_evidence(
                    AUDIT_PATHS["xkj"], group_id, "suggested_category"
                ),
            )
        elif agent == "agent_wwz":
            group = wwz_by_ref.get(ref)
            if group is None:
                _fail(f"{merge_id}引用未知的王文昭审计组：{ref}")
            if group.get("category_confidence") not in {"high", "medium", "low"}:
                _fail(f"{ref}的定性分类置信度无效。")
            if group.get("non_product") is not False or group.get("category_conflict") is not False:
                _fail(f"{ref}不是边界清晰的产品候选。")
            # Deliberately retain unknown numeric confidence.  high/medium/low
            # are audit labels, not probabilities.
            confidence_contributions.append(None)
            evidence.append(
                _record_evidence(AUDIT_PATHS["wwz"], ref, "suggested_category")
            )
            attributes = group.get("reliable_weak_attributes")
            if not isinstance(attributes, Mapping):
                _fail(f"{ref}缺少 reliable_weak_attributes。")
            unknown_attributes = sorted(set(attributes) - set(_WWZ_ATTRIBUTE_TAG_TYPES))
            if unknown_attributes:
                _fail(f"{ref}包含未知弱属性：{', '.join(unknown_attributes)}")
            for field, value in sorted(attributes.items()):
                _add_tag(
                    tags,
                    tag_type=_WWZ_ATTRIBUTE_TAG_TYPES[field],
                    value=value,
                    confidence=None,
                    evidence=_record_evidence(
                        AUDIT_PATHS["wwz"], ref, f"reliable_weak_attributes.{field}"
                    ),
                )
        else:
            _fail(f"{merge_id}引用未知审计 agent：{agent!r}")
    return (
        _provenance(
            category,
            confidence=_category_confidence(confidence_contributions),
            evidence=evidence,
        ),
        _finish_tags(tags),
    )


def _zde_provenance(row: Mapping[str, Any]) -> dict[str, Any]:
    group_id = _text(row.get("candidate_group_id"), label="ZDE candidate_group_id")
    raw_category = _text(row.get("category"), label=f"{group_id}.category")
    category = "杯子" if raw_category == "水瓶" else raw_category
    confidence = _confidence(
        row.get("category_confidence"), label=f"{group_id}.category_confidence"
    )
    review = row.get("visual_review")
    if (
        row.get("candidate_status") != "candidate"
        or row.get("needs_region_split") is not False
        or not isinstance(review, Mapping)
        or review.get("reviewed") is not True
    ):
        _fail(f"{group_id}没有完成视觉审计。")
    return _provenance(
        category,
        confidence=confidence,
        evidence=[_record_evidence(AUDIT_PATHS["zde"], group_id, "category")],
    )


def _ppt_provenance(rows: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
    evidence: list[str] = []
    categories: set[str] = set()
    for row in rows:
        media_id = _text(row.get("ppt_media_id"), label="XJK PPT media id")
        if (
            row.get("visual_classification") != "standalone_product_media"
            or row.get("asset_recommendation")
            != "eligible_after_product_identity_confirmation"
        ):
            _fail(f"{media_id}不是已审计的独立产品媒体。")
        if row.get("category_is_human_confirmed") is not False:
            _fail(f"{media_id}分类不得伪装成人工确认。")
        categories.add(
            _text(row.get("suggested_broad_category"), label=f"{media_id}.category")
        )
        evidence.append(
            _record_evidence(AUDIT_PATHS["xkj_ppt"], media_id, "suggested_broad_category")
        )
    if len(categories) != 1:
        _fail("同一 PPT 候选组的审计分类不一致。")
    return _provenance(next(iter(categories)), confidence=None, evidence=evidence)


def _item(
    *,
    assets: Sequence[Mapping[str, Any]],
    grouping_kind: str,
    category: Mapping[str, Any],
    tags: Mapping[str, Sequence[Mapping[str, Any]]],
) -> dict[str, Any]:
    sorted_assets = sorted(
        (dict(asset) for asset in assets),
        key=lambda asset: (
            str(asset["source"].get("path")),
            str(asset["source"].get("member", "")),
            str(asset["sha256"]),
        ),
    )
    return {
        "source_item_id": _candidate_id(grouping_kind, sorted_assets),
        "category": dict(category),
        "grouping_kind": grouping_kind,
        "tags": {key: [dict(value) for value in values] for key, values in sorted(tags.items())},
        "assets": sorted_assets,
    }


def _assert_contract(manifest: Mapping[str, Any], contract: SnapshotContract) -> None:
    items = manifest.get("items")
    if not isinstance(items, list):
        _fail("候选 Manifest items 无效。")
    assets = [asset for item in items for asset in item["assets"]]
    observed = {
        "item_count": len(items),
        "asset_count": len(assets),
        "total_asset_bytes": sum(int(asset["size_bytes"]) for asset in assets),
        "category_counts": Counter(item["category"]["value"] for item in items),
        "grouping_counts": Counter(item["grouping_kind"] for item in items),
        "source_kind_counts": Counter(asset["source"]["kind"] for asset in assets),
        "tag_count": sum(len(values) for item in items for values in item["tags"].values()),
        "numeric_category_confidence_count": sum(
            item["category"]["confidence"] is not None for item in items
        ),
        "null_category_confidence_count": sum(
            item["category"]["confidence"] is None for item in items
        ),
    }
    expected = {
        "item_count": contract.item_count,
        "asset_count": contract.asset_count,
        "total_asset_bytes": contract.total_asset_bytes,
        "category_counts": Counter(contract.category_counts),
        "grouping_counts": Counter(contract.grouping_counts),
        "source_kind_counts": Counter(contract.source_kind_counts),
        "tag_count": contract.tag_count,
        "numeric_category_confidence_count": contract.numeric_category_confidence_count,
        "null_category_confidence_count": contract.null_category_confidence_count,
    }
    if observed != expected:
        _fail(f"生成结果与快照合同不一致：observed={observed!r}, expected={expected!r}")


def build_candidate_pool_manifest(
    source_manifest_path: str | os.PathLike[str],
    audit_root: str | os.PathLike[str],
    *,
    expected_source_sha256: str | None = EXPECTED_SOURCE_MANIFEST_SHA256,
    expected_audit_sha256: Mapping[str, str] | None = EXPECTED_AUDIT_SHA256,
    contract: SnapshotContract = PRODUCTION_CONTRACT,
    kikki_sha256s: Iterable[str] = KIKKI_SHA256S,
    kikki_visual_family_id: str = KIKKI_VISUAL_FAMILY_ID,
) -> dict[str, Any]:
    """Return a fully validated in-memory Candidate Manifest v1."""

    source_path = _regular_file(Path(source_manifest_path), label="旧审计 Manifest")
    if expected_source_sha256 is not None:
        expected = _sha256(expected_source_sha256, label="expected source manifest sha256")
        actual = _file_sha256(source_path)
        if actual != expected:
            _fail(f"旧审计 Manifest 已变化：expected={expected}, actual={actual}")
    audit_root_path = Path(audit_root)
    audit_files = {
        key: _audit_file(audit_root_path, relative) for key, relative in AUDIT_PATHS.items()
    }
    if expected_audit_sha256 is not None:
        if set(expected_audit_sha256) != set(AUDIT_PATHS.values()):
            _fail("expected_audit_sha256 必须精确覆盖生成器使用的五个审计文件。")
        for relative, expected in sorted(expected_audit_sha256.items()):
            actual = _file_sha256(_audit_file(audit_root_path, relative))
            if actual != _sha256(expected, label=f"{relative} expected sha256"):
                _fail(f"审计文件已变化：{relative}: expected={expected}, actual={actual}")

    source_manifest = _read_json(source_path)
    if source_manifest.get("schema_version") != 1:
        _fail("旧审计 Manifest schema_version 必须是 1。")
    raw_products = source_manifest.get("products")
    if not isinstance(raw_products, list):
        _fail("旧审计 Manifest.products 必须是数组。")

    audit_rows = {key: _read_jsonl(path) for key, path in audit_files.items()}
    cross_by_sha: dict[str, Mapping[str, Any]] = {}
    for row in audit_rows["cross"]:
        shas = row.get("content_sha256s")
        if not isinstance(shas, list):
            _fail("cross 审计缺少 content_sha256s。")
        for raw_sha in shas:
            sha = _sha256(raw_sha, label="cross content sha256")
            if sha in cross_by_sha:
                _fail(f"cross 审计 SHA 重复：{sha}")
            cross_by_sha[sha] = row

    xkj_by_ref: dict[str, Mapping[str, Any]] = {}
    for row in audit_rows["xkj"]:
        group_id = _text(row.get("candidate_group_id"), label="xkj group id")
        refs = [group_id, *(row.get("member_source_candidate_ids") or [])]
        for raw_ref in refs:
            ref = _text(raw_ref, label=f"{group_id} reference")
            if ref in xkj_by_ref and xkj_by_ref[ref] is not row:
                _fail(f"xkj 审计 reference 重复：{ref}")
            xkj_by_ref[ref] = row
    wwz_by_ref: dict[str, Mapping[str, Any]] = {}
    for row in audit_rows["wwz"]:
        ref = _text(row.get("source_candidate_id"), label="wwz source candidate id")
        if ref in wwz_by_ref:
            _fail(f"wwz 审计 reference 重复：{ref}")
        wwz_by_ref[ref] = row
    zde_by_sha: dict[str, Mapping[str, Any]] = {}
    for row in audit_rows["zde"]:
        for source in row.get("source_candidates") or []:
            if not isinstance(source, Mapping):
                _fail("ZDE source_candidates 无效。")
            sha = _sha256(source.get("media_sha256"), label="ZDE media sha256")
            if sha in zde_by_sha:
                _fail(f"ZDE 审计 SHA 重复：{sha}")
            zde_by_sha[sha] = row
    ppt_by_sha: dict[str, Mapping[str, Any]] = {}
    for row in audit_rows["xkj_ppt"]:
        sha = _sha256(row.get("sha256"), label="XJK PPT media sha256")
        if sha in ppt_by_sha:
            _fail(f"XJK PPT 审计 SHA 重复：{sha}")
        ppt_by_sha[sha] = row

    normalized_old: dict[str, tuple[dict[str, Any], Mapping[str, Any]]] = {}
    for product_index, raw_product in enumerate(raw_products):
        if not isinstance(raw_product, Mapping):
            _fail(f"products[{product_index}]必须是对象。")
        raw_assets = raw_product.get("assets")
        if not isinstance(raw_assets, list) or len(raw_assets) != 1:
            _fail("旧审计清晰边界快照必须每条恰好一张图片。")
        asset = _asset(raw_assets[0], label=f"products[{product_index}].assets[0]")
        sha = str(asset["sha256"])
        if sha in normalized_old:
            _fail(f"旧审计 Manifest 出现重复资产 SHA：{sha}")
        normalized_old[sha] = (asset, raw_product)

    kikki_shas = {_sha256(value, label="KIKKI sha256") for value in kikki_sha256s}
    if len(kikki_shas) != 3 or not kikki_shas.issubset(normalized_old):
        _fail("KIKKI 多视图组必须精确包含三个已选资产。")

    items: list[dict[str, Any]] = []
    for sha, (asset, old_product) in sorted(normalized_old.items()):
        if sha in kikki_shas:
            continue
        old_category = _text(old_product.get("category"), label=f"{sha} old category")
        if asset["source"]["kind"] == "loose":
            row = cross_by_sha.get(sha)
            if row is None:
                _fail(f"loose 资产缺少 cross 审计：{sha}")
            category, tags = _cross_provenance(
                row, xkj_by_ref=xkj_by_ref, wwz_by_ref=wwz_by_ref
            )
        elif str(asset["source"]["path"]).startswith("朱栋儿/"):
            row = zde_by_sha.get(sha)
            if row is None:
                _fail(f"朱栋儿 PPT 资产缺少 ZDE 审计：{sha}")
            category = _zde_provenance(row)
            tags = {}
        else:
            row = ppt_by_sha.get(sha)
            if row is None:
                _fail(f"夏柯杰 PPT 资产缺少媒体审计：{sha}")
            category = _ppt_provenance([row])
            tags = {}
        if category["value"] != old_category:
            _fail(f"{sha}的旧清单分类与审计分类不一致。")
        items.append(
            _item(
                assets=[asset],
                grouping_kind="single",
                category=category,
                tags=tags,
            )
        )

    kikki_assets = [normalized_old[sha][0] for sha in sorted(kikki_shas)]
    kikki_rows = [ppt_by_sha.get(sha) for sha in sorted(kikki_shas)]
    if any(row is None for row in kikki_rows):
        _fail("KIKKI 资产缺少 PPT 媒体审计。")
    typed_kikki_rows = [row for row in kikki_rows if row is not None]
    if {
        row.get("visual_family_id") for row in typed_kikki_rows
    } != {kikki_visual_family_id}:
        _fail("KIKKI 三图没有同一个已审计 visual_family_id。")
    if {
        _text(normalized_old[sha][1].get("category"), label="KIKKI old category")
        for sha in kikki_shas
    } != {"午餐包"}:
        _fail("KIKKI 三图的旧清单分类必须都是午餐包。")
    items.append(
        _item(
            assets=kikki_assets,
            grouping_kind="same_product_multiview",
            category=_ppt_provenance(typed_kikki_rows),
            tags={},
        )
    )
    items.sort(key=lambda item: str(item["source_item_id"]))

    source_ids = [str(item["source_item_id"]).casefold() for item in items]
    asset_ids = [
        str(asset["source_item_id"]).casefold()
        for item in items
        for asset in item["assets"]
    ]
    asset_shas = [str(asset["sha256"]) for item in items for asset in item["assets"]]
    if len(source_ids) != len(set(source_ids)):
        _fail("候选 source_item_id 不唯一。")
    if len(asset_ids) != len(set(asset_ids)) or len(asset_shas) != len(set(asset_shas)):
        _fail("候选资产 ID 或 SHA 不唯一。")
    if any(set(item) & FORMAL_PRODUCT_FIELDS for item in items):
        _fail("生成结果意外包含正式产品字段。")
    if any(item["category"]["value"] not in ALLOWED_CATEGORIES for item in items):
        _fail("生成结果包含五类词表以外的品类。")
    for item in items:
        if not isinstance(item["category"], Mapping) or item["category"].get("source") != "ai":
            _fail("每个品类必须保留结构化 AI 审计来源。")
        for values in item["tags"].values():
            if any(not isinstance(value, Mapping) or value.get("source") != "ai" for value in values):
                _fail("每个标签必须保留结构化 AI 审计来源。")

    manifest: dict[str, Any] = {"schema_version": SCHEMA_VERSION, "items": items}
    manifest["manifest_id"] = compute_manifest_id(manifest)
    # Canonical identity must not depend on dict insertion order.
    if compute_manifest_id(manifest) != manifest["manifest_id"]:
        _fail("候选 Manifest canonical ID 自检失败。")
    _assert_contract(manifest, contract)
    return manifest


def _is_within(path: Path, root: Path) -> bool:
    try:
        path.relative_to(root)
    except ValueError:
        return False
    return True


def write_candidate_pool_manifest(
    manifest: Mapping[str, Any],
    output_path: str | os.PathLike[str],
    *,
    repo_root: str | os.PathLike[str],
) -> Path:
    """Atomically write outside repository/runtime paths and return the path."""

    output = Path(output_path)
    if not output.is_absolute():
        _fail("--output 必须是显式绝对路径。")
    if output.exists() and (output.is_symlink() or not output.is_file()):
        _fail("--output 已存在且不是普通文件。")
    if output.is_symlink():
        _fail("--output 不能是符号链接。")
    try:
        parent = output.parent.resolve(strict=True)
        repository = Path(repo_root).resolve(strict=True)
    except OSError as exc:
        raise CandidateManifestBuildError("output 父目录或 repo-root 不存在。") from exc
    if not parent.is_dir() or output.parent.is_symlink():
        _fail("output 父目录必须是非符号链接目录。")
    resolved_output = parent / output.name
    if _is_within(resolved_output, repository):
        _fail("禁止把候选导入 Manifest 写入代码仓库。")
    if ".runtime" in resolved_output.parts:
        _fail("禁止把候选导入 Manifest 写入 .runtime。")
    production_runtime = Path("/var/lib/local-tools-portal")
    if _is_within(resolved_output, production_runtime):
        _fail("禁止由生成器写入正式工具站 runtime。")

    content = json.dumps(
        manifest,
        ensure_ascii=False,
        sort_keys=True,
        indent=2,
        allow_nan=False,
    ) + "\n"
    descriptor, temporary_name = tempfile.mkstemp(
        prefix=f".{output.name}.", suffix=".tmp", dir=parent
    )
    temporary = Path(temporary_name)
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
            handle.write(content)
            handle.flush()
            os.fsync(handle.fileno())
        os.chmod(temporary, 0o600)
        if output.is_symlink():
            _fail("--output 在写入期间变成了符号链接。")
        os.replace(temporary, resolved_output)
        directory_descriptor = os.open(parent, os.O_RDONLY)
        try:
            os.fsync(directory_descriptor)
        finally:
            os.close(directory_descriptor)
    finally:
        if temporary.exists():
            temporary.unlink()
    return resolved_output


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="从固定旧审计生成 image-first Candidate Manifest v1（不导入数据库）。"
    )
    parser.add_argument("--source-manifest", type=Path, required=True)
    parser.add_argument("--audit-root", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument(
        "--repo-root", type=Path, default=Path(__file__).resolve().parents[1]
    )
    args = parser.parse_args(argv)
    try:
        manifest = build_candidate_pool_manifest(args.source_manifest, args.audit_root)
        output = write_candidate_pool_manifest(
            manifest, args.output, repo_root=args.repo_root
        )
    except CandidateManifestBuildError as exc:
        parser.error(str(exc))
    summary = {
        "asset_count": sum(len(item["assets"]) for item in manifest["items"]),
        "item_count": len(manifest["items"]),
        "manifest_id": manifest["manifest_id"],
        "output": str(output),
    }
    print(json.dumps(summary, ensure_ascii=False, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
