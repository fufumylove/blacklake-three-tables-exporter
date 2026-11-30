from __future__ import annotations

import hashlib
import json
import math
import mimetypes
import re
import shutil
import threading
import time
import uuid
from pathlib import Path
from typing import Any, BinaryIO, Iterable, Mapping

from .ai import (
    CANDIDATE_PROFILE_PROMPT_VERSION,
    PRODUCT_PROFILE_PROMPT_VERSION,
    ProductMatcherAI,
    has_substantive_trend_signals,
    normalize_trend_signals,
)
from .documents import SUPPORTED_EXTENSIONS, TrendDocumentError, prepare_trend_document
from .store import (
    claim_case,
    claim_candidate_for_index,
    claim_product_for_index,
    create_case,
    entity_index_version,
    fail_case,
    get_candidate_item,
    get_case,
    list_matches,
    list_ready_candidates,
    list_ready_products,
    mark_candidate_index_failed,
    mark_product_index_failed,
    matcher_stats,
    queue_outdated_entity_profiles,
    recover_stale_claims,
    save_case_analysis,
    save_candidate_profile,
    save_matches,
    save_product_profile,
    search_candidate_fts,
    search_product_fts,
    upsert_category_suggestion,
)


TOKEN_PATTERN = re.compile(r"[\w\u3400-\u9fff]+", re.UNICODE)
DEFAULT_AI_CONFIGURATION_ERROR = (
    "产品匹配 AI 尚未配置。必须单独配置视觉模型和向量模型，系统不会静默降级。"
)


class ProductMatcherServiceError(RuntimeError):
    pass


def _safe_child(root: Path, relative: object) -> Path | None:
    root = root.resolve()
    candidate = (root / str(relative or "")).resolve()
    try:
        candidate.relative_to(root)
    except ValueError:
        return None
    return candidate


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for block in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()


def _product_source_hash(product: Mapping[str, object], image_paths: Iterable[Path]) -> str:
    digest = hashlib.sha256()
    source = {
        key: product.get(key)
        for key in (
            "keycode",
            "barcode",
            "name_zh",
            "name_en",
            "material",
            "price",
            "category_id",
            "category_name",
            "category_aliases",
        )
    }
    digest.update(json.dumps(source, ensure_ascii=False, sort_keys=True).encode("utf-8"))
    for path in image_paths:
        digest.update(path.name.encode("utf-8", errors="ignore"))
        digest.update(_sha256_file(path).encode("ascii"))
    return digest.hexdigest()


def _flatten_strings(value: object) -> list[str]:
    if isinstance(value, Mapping):
        result: list[str] = []
        for nested in value.values():
            result.extend(_flatten_strings(nested))
        return result
    if isinstance(value, (list, tuple, set)):
        result = []
        for nested in value:
            result.extend(_flatten_strings(nested))
        return result
    text = str(value or "").strip()
    return [text] if text else []


def _profile_search_text(product: Mapping[str, object], structured: Mapping[str, object]) -> str:
    values = [
        product.get("keycode"),
        product.get("barcode"),
        product.get("name_zh"),
        product.get("name_en"),
        product.get("material"),
        product.get("price"),
        product.get("category_name"),
        *_flatten_strings(product.get("category_aliases")),
        *_flatten_strings(structured),
    ]
    return "\n".join(str(item).strip() for item in values if str(item or "").strip())


def _candidate_search_text(
    candidate: Mapping[str, object],
    structured: Mapping[str, object],
) -> str:
    """Build retrieval text without treating source or file names as visual facts."""

    tag_values: list[object] = []
    for tag in candidate.get("tags") or []:
        if not isinstance(tag, Mapping):
            continue
        tag_values.extend((tag.get("tag_type"), tag.get("tag_value")))
    values = [
        candidate.get("category_name"),
        *_flatten_strings(candidate.get("category_aliases")),
        *tag_values,
        *_flatten_strings(structured),
    ]
    return "\n".join(str(item).strip() for item in values if str(item or "").strip())


def _tokens(value: object) -> set[str]:
    return {match.group(0).casefold() for match in TOKEN_PATTERN.finditer(str(value or ""))}


def _phrase_matches(needle: str, haystack: str) -> bool:
    needle = needle.strip().casefold()
    haystack = haystack.casefold()
    if not needle:
        return False
    if needle in haystack:
        return True
    needle_tokens = _tokens(needle)
    return bool(needle_tokens) and needle_tokens.issubset(_tokens(haystack))


def _cosine(left: Iterable[object], right: Iterable[object]) -> float:
    try:
        left_values = [float(value) for value in left]
        right_values = [float(value) for value in right]
    except (TypeError, ValueError):
        return 0.0
    if not left_values or len(left_values) != len(right_values):
        return 0.0
    numerator = sum(a * b for a, b in zip(left_values, right_values))
    left_norm = math.sqrt(sum(value * value for value in left_values))
    right_norm = math.sqrt(sum(value * value for value in right_values))
    if not left_norm or not right_norm:
        return 0.0
    return min(max(numerator / (left_norm * right_norm), 0.0), 1.0)


def _signal_text(signals: Mapping[str, object]) -> str:
    # Query embeddings must describe what the user wants.  Feeding exclusions
    # into the same embedding makes explicitly rejected attributes look more
    # semantically relevant, which can pull them into the result set.
    summary = str(signals.get("summary") or "")
    for constraint in signals.get("negative_constraints", []) or []:
        phrase = str(constraint or "").strip()
        if phrase:
            summary = re.sub(re.escape(phrase), "", summary, flags=re.IGNORECASE)
    values: list[object] = [summary]
    for field in (
        "target_categories",
        "colors",
        "materials",
        "forms",
        "patterns",
        "style_moods",
        "functional_features",
        "use_scenarios",
        "target_audiences",
    ):
        values.extend(_flatten_strings(signals.get(field)))
    return "\n".join(str(value).strip() for value in values if str(value or "").strip())


ATTRIBUTE_MAP = {
    "colors": "colors",
    "materials": "materials",
    "forms": "shapes",
    "patterns": "patterns",
    "style_moods": "styles",
    "functional_features": "features",
    "use_scenarios": "use_scenarios",
    "target_audiences": "audiences",
}


def _attribute_score(
    signals: Mapping[str, object],
    profile: Mapping[str, object],
) -> tuple[float, list[str], list[str]]:
    requested = 0
    matched = 0
    reasons: list[str] = []
    missing: list[str] = []
    for signal_field, profile_field in ATTRIBUTE_MAP.items():
        signal_values = [str(item).strip() for item in signals.get(signal_field, []) if str(item).strip()]
        profile_text = " ".join(_flatten_strings(profile.get(profile_field)))
        if not signal_values:
            continue
        requested += len(signal_values)
        hits = [value for value in signal_values if _phrase_matches(value, profile_text)]
        matched += len(hits)
        if hits:
            reasons.append(f"{signal_field} 命中：{'、'.join(hits[:3])}")
        misses = [value for value in signal_values if value not in hits]
        if misses:
            missing.append(f"未确认 {signal_field}：{'、'.join(misses[:3])}")
    return (matched / requested if requested else 0.0), reasons, missing


def _category_score(signals: Mapping[str, object], product: Mapping[str, object]) -> tuple[float, str]:
    target = [str(item).strip() for item in signals.get("target_categories", []) if str(item).strip()]
    if not target:
        return 0.0, ""
    category_text = " ".join(
        _flatten_strings(
            [
                product.get("category_name"),
                product.get("category_aliases"),
                product.get("structured", {}).get("product_type")
                if isinstance(product.get("structured"), Mapping)
                else "",
                product.get("structured", {}).get("category_suggestion")
                if isinstance(product.get("structured"), Mapping)
                else "",
            ]
        )
    )
    hits = [item for item in target if _phrase_matches(item, category_text)]
    score = len(hits) / len(target)
    return score, f"品类接近：{'、'.join(hits[:3])}" if hits else ""


def _lexical_score(signals: Mapping[str, object], search_text: str) -> tuple[float, list[str]]:
    keywords = []
    for field in ("materials", "colors", "forms", "patterns", "functional_features"):
        keywords.extend(str(item).strip() for item in signals.get(field, []) if str(item).strip())
    if not keywords:
        return 0.0, []
    hits = [item for item in keywords if _phrase_matches(item, search_text)]
    return len(hits) / len(keywords), hits[:5]


def _fts_terms(signals: Mapping[str, object]) -> list[str]:
    values: list[str] = []
    summary = str(signals.get("summary") or "").strip()
    if summary:
        values.append(summary)
    for field in (
        "target_categories",
        "colors",
        "materials",
        "forms",
        "patterns",
        "style_moods",
        "functional_features",
        "use_scenarios",
        "target_audiences",
    ):
        values.extend(
            str(item).strip()
            for item in signals.get(field, [])
            if str(item).strip()
        )
    return values


def _entity_fts_score(
    scores: Mapping[object, float],
    *,
    entity_kind: str,
    entity_id: str,
) -> float:
    candidates: list[object] = [(entity_kind, entity_id), entity_id]
    if entity_kind == "product":
        try:
            candidates.append(int(entity_id))
        except ValueError:
            pass
    for key in candidates:
        if key in scores:
            return min(max(float(scores[key]), 0.0), 1.0)
    return 0.0


def _public_product_snapshot(product: Mapping[str, object]) -> dict[str, Any]:
    return {
        "id": int(product["id"]),
        "keycode": product.get("keycode") or "",
        "name_zh": product.get("name_zh") or "",
        "name_en": product.get("name_en") or "",
        "material": product.get("material") or "",
        "price": product.get("price") or "",
        "category_id": product.get("category_id"),
        "category_name": product.get("category_name") or "待分类",
        "lifecycle_status": product.get("lifecycle_status") or "sampling",
        "image_asset_id": product.get("image_asset_id"),
        "product_url": f"/product-library?q={product.get('keycode') or ''}",
        "thumbnail_url": (
            f"/api/product-matcher/assets/{int(product['image_asset_id'])}/thumbnail"
            if product.get("image_asset_id")
            else ""
        ),
    }


def _public_candidate_snapshot(candidate: Mapping[str, object]) -> dict[str, Any]:
    candidate_id = str(candidate["id"])
    assets: list[dict[str, Any]] = []
    for asset in candidate.get("assets") or []:
        if not isinstance(asset, Mapping) or asset.get("id") is None:
            continue
        asset_id = int(asset["id"])
        assets.append(
            {
                "id": asset_id,
                "asset_role": str(asset.get("asset_role") or "image"),
                "sort_order": int(asset.get("sort_order") or 0),
                "mimetype": str(asset.get("mimetype") or ""),
                "width": int(asset.get("width") or 0),
                "height": int(asset.get("height") or 0),
                "thumbnail_url": (
                    f"/api/product-matcher/candidates/{candidate_id}/assets/{asset_id}/thumbnail"
                ),
            }
        )
    tags = [
        {
            "tag_type": str(tag.get("tag_type") or ""),
            "tag_value": str(tag.get("tag_value") or ""),
            "source": str(tag.get("source") or ""),
            "confidence": tag.get("confidence"),
            "evidence": list(tag.get("evidence") or []),
        }
        for tag in candidate.get("tags") or []
        if isinstance(tag, Mapping)
    ]
    sources = [
        {
            "source_type": str(source.get("source_type") or ""),
            "source_ref": str(source.get("source_ref") or ""),
            "original_name": str(source.get("original_name") or ""),
            "metadata": (
                dict(source.get("metadata"))
                if isinstance(source.get("metadata"), Mapping)
                else {}
            ),
        }
        for source in candidate.get("sources") or []
        if isinstance(source, Mapping)
    ]
    return {
        "id": candidate_id,
        "grouping_kind": str(candidate.get("grouping_kind") or "single"),
        "category_id": candidate.get("category_id"),
        "category_name": candidate.get("category_name") or "待分类",
        "category_aliases": list(candidate.get("category_aliases") or []),
        "category_source": str(candidate.get("category_source") or ""),
        "category_confidence": candidate.get("category_confidence"),
        "category_evidence": list(candidate.get("category_evidence") or []),
        "tags": tags,
        "sources": sources,
        "assets": assets,
        "candidate_url": f"/product-library/candidates/{candidate_id}",
        "detail_url": f"/api/product-matcher/candidates/{candidate_id}",
        "thumbnail_url": assets[0]["thumbnail_url"] if assets else "",
    }


def rank_entities(
    *,
    signals: Mapping[str, object],
    query_embedding: Iterable[object],
    entities: Iterable[Mapping[str, object]],
    fts_scores: Mapping[object, float] | None = None,
    max_results: int = 200,
) -> list[dict[str, Any]]:
    results: list[dict[str, Any]] = []
    fts_scores = fts_scores or {}
    negative_constraints = [
        str(item).strip()
        for item in signals.get("negative_constraints", [])
        if str(item).strip()
    ]
    for entity in entities:
        entity_kind = str(entity.get("entity_kind") or "product").strip().lower()
        if entity_kind == "candidate":
            entity_kind = "candidate_item"
        if entity_kind not in {"product", "candidate_item"}:
            continue
        entity_id = str(entity.get("entity_id") or entity.get("id") or "").strip()
        if not entity_id:
            continue
        search_text = str(entity.get("search_text") or "")
        conflicts = [
            item for item in negative_constraints if _phrase_matches(item, search_text)
        ]
        if conflicts:
            # Confirmed negative constraints are exclusions, not soft notes.
            # Exact/whole-token matching keeps this fail-closed without trying
            # to infer unsupported visual facts from file names.
            continue
        structured = entity.get("structured") if isinstance(entity.get("structured"), Mapping) else {}
        semantic_score = _cosine(query_embedding, entity.get("embedding") or [])
        attribute_score, attribute_reasons, differences = _attribute_score(signals, structured)
        category_score, category_reason = _category_score(signals, entity)
        direct_lexical_score, lexical_hits = _lexical_score(
            signals,
            search_text,
        )
        fts_score = _entity_fts_score(
            fts_scores,
            entity_kind=entity_kind,
            entity_id=entity_id,
        )
        lexical_score = max(direct_lexical_score, fts_score)
        score = (
            semantic_score * 0.50
            + attribute_score * 0.25
            + category_score * 0.15
            + lexical_score * 0.10
        )
        reasons: list[str] = []
        if semantic_score > 0:
            reasons.append(f"整体语义相似度 {semantic_score * 100:.0f}%")
        reasons.extend(attribute_reasons)
        if category_reason:
            reasons.append(category_reason)
        if lexical_hits:
            reasons.append(f"关键词命中：{'、'.join(lexical_hits[:4])}")
        elif fts_score > 0:
            reasons.append("名称、材质或检索关键词与趋势信号相符")
        if len(reasons) < 2:
            reasons.append("产品资料与趋势信号存在整体关联，但可核实属性较少")
        has_image = bool(entity.get("image_asset_id")) if entity_kind == "product" else bool(entity.get("assets"))
        if not has_image:
            differences.append("产品没有图片，视觉相似性仅由文字资料推断")
        result: dict[str, Any] = {
            "entity_kind": entity_kind,
            "entity_id": entity_id,
            "score": round(score, 6),
            "semantic_score": round(semantic_score, 6),
            "attribute_score": round(attribute_score, 6),
            "category_score": round(category_score, 6),
            "lexical_score": round(lexical_score, 6),
            "reasons": reasons[:4],
            "differences": differences[:5],
        }
        if entity_kind == "product":
            result["product_id"] = int(entity_id)
            result["product"] = _public_product_snapshot(entity)
        else:
            result["candidate_item"] = _public_candidate_snapshot(entity)
        results.append(result)
    # Entity kind and lifecycle/stage are intentionally absent from the score.
    results.sort(
        key=lambda item: (
            -float(item["score"]),
            str(item["entity_id"]),
            str(item["entity_kind"]),
        )
    )
    return results[: min(max(int(max_results), 1), 200)]


def rank_products(
    *,
    signals: Mapping[str, object],
    query_embedding: Iterable[object],
    products: Iterable[Mapping[str, object]],
    fts_scores: Mapping[int, float] | None = None,
    max_results: int = 200,
) -> list[dict[str, Any]]:
    """Backward-compatible product-only wrapper around the entity ranker."""

    entities = [
        {**dict(product), "entity_kind": "product", "entity_id": str(product["id"])}
        for product in products
    ]
    return rank_entities(
        signals=signals,
        query_embedding=query_embedding,
        entities=entities,
        fts_scores=fts_scores,
        max_results=max_results,
    )


class ProductMatcherService:
    def __init__(
        self,
        *,
        product_db_path: Path,
        matcher_db_path: Path,
        product_asset_dir: Path,
        matcher_state_dir: Path,
        ai: ProductMatcherAI | None,
        configuration_error: str = "",
        max_bytes: int = 100 * 1024 * 1024,
        max_pages: int = 80,
    ) -> None:
        self.product_db_path = product_db_path
        self.matcher_db_path = matcher_db_path
        self.product_asset_dir = product_asset_dir
        self.matcher_state_dir = matcher_state_dir
        self.ai = ai
        self.configuration_error = str(configuration_error or "")
        self.max_bytes = max(int(max_bytes), 1)
        self.max_pages = min(max(int(max_pages), 1), 80)
        self._next_index_kind = "product"

    def _require_ai(self) -> ProductMatcherAI:
        if self.ai is None:
            raise ProductMatcherServiceError(
                self.configuration_error
                or DEFAULT_AI_CONFIGURATION_ERROR
            )
        return self.ai

    def _current_model_version(self) -> str:
        ai = self._require_ai()
        return f"{ai.vision_model}|{ai.embedding_model}"

    def _queue_outdated_profiles(self) -> dict[str, int]:
        return queue_outdated_entity_profiles(
            self.product_db_path,
            model_version=self._current_model_version(),
            product_prompt_version=PRODUCT_PROFILE_PROMPT_VERSION,
            candidate_prompt_version=CANDIDATE_PROFILE_PROMPT_VERSION,
        )

    def create_case_from_upload(
        self,
        *,
        filename: str,
        stream: BinaryIO,
        mimetype: str = "",
    ) -> dict[str, Any]:
        ai = self._require_ai()
        raw_name = str(filename or "trend-file").replace("\\", "/").rsplit("/", 1)[-1].strip()
        raw_name = raw_name or "trend-file"
        suffix = Path(raw_name).suffix.lower()
        if suffix not in SUPPORTED_EXTENSIONS:
            raise TrendDocumentError("仅支持 PDF、常见图片、PPT/PPTX、Word 和 Excel 文件。")
        case_id = uuid.uuid4().hex
        case_dir = self.matcher_state_dir / "cases" / case_id
        case_dir.mkdir(parents=True, exist_ok=False)
        destination = case_dir / f"original{suffix}"
        digest = hashlib.sha256()
        size = 0
        try:
            with destination.open("xb") as handle:
                while True:
                    block = stream.read(1024 * 1024)
                    if not block:
                        break
                    size += len(block)
                    if size > self.max_bytes:
                        raise TrendDocumentError(
                            f"趋势文件超过 {self.max_bytes // (1024 * 1024)}MB 限制。"
                        )
                    digest.update(block)
                    handle.write(block)
            if size < 1:
                raise TrendDocumentError("趋势文件为空。")
            return create_case(
                self.matcher_db_path,
                case_id=case_id,
                original_name=raw_name,
                stored_relpath=str(destination.relative_to(self.matcher_state_dir)),
                sha256=digest.hexdigest(),
                size_bytes=size,
                mimetype=mimetype or mimetypes.guess_type(raw_name)[0] or "",
                vision_model=ai.vision_model,
                embedding_model=ai.embedding_model,
            )
        except Exception:
            shutil.rmtree(case_dir, ignore_errors=True)
            raise

    def _product_image_paths(self, product: Mapping[str, object]) -> list[Path]:
        result: list[Path] = []
        for asset in product.get("assets") or []:
            if not isinstance(asset, Mapping):
                continue
            path = _safe_child(self.product_asset_dir, asset.get("stored_relpath"))
            if path is not None and path.is_file():
                result.append(path)
        return result[:4]

    def _candidate_image_paths(self, candidate: Mapping[str, object]) -> list[Path]:
        result: list[Path] = []
        for asset in candidate.get("assets") or []:
            if not isinstance(asset, Mapping):
                continue
            path = _safe_child(self.product_asset_dir, asset.get("stored_relpath"))
            if path is None or not path.is_file():
                continue
            expected_sha256 = str(asset.get("blob_sha256") or "").strip().lower()
            if expected_sha256 and _sha256_file(path) != expected_sha256:
                raise ProductMatcherServiceError("候选素材图片内容与资料库哈希不一致。")
            result.append(path)
        return result[:4]

    def process_product_index(self, product: Mapping[str, object]) -> None:
        ai = self._require_ai()
        product_id = int(product["id"])
        try:
            image_paths = self._product_image_paths(product)
            source_hash = _product_source_hash(product, image_paths)
            current_model_version = self._current_model_version()
            if (
                source_hash == str(product.get("existing_source_hash") or "")
                and current_model_version == str(product.get("existing_model_version") or "")
                and PRODUCT_PROFILE_PROMPT_VERSION == str(product.get("existing_prompt_version") or "")
                and isinstance(product.get("existing_structured"), Mapping)
                and isinstance(product.get("existing_embedding"), list)
                and product.get("existing_embedding")
            ):
                saved = save_product_profile(
                    self.product_db_path,
                    product_id=product_id,
                    source_hash=source_hash,
                    structured=product["existing_structured"],
                    search_text=str(product.get("existing_search_text") or ""),
                    embedding=product["existing_embedding"],
                    image_count=int(product.get("existing_image_count") or 0),
                    model_version=current_model_version,
                    prompt_version=PRODUCT_PROFILE_PROMPT_VERSION,
                    claim_token=product.get("claim_token"),
                    claim_source_hash=product.get("claim_source_hash"),
                )
                if saved.get("stale"):
                    return
                return
            structured = ai.profile_product(product, image_paths)
            search_text = _profile_search_text(product, structured)
            embedding = ai.embed_text(search_text)
            saved = save_product_profile(
                self.product_db_path,
                product_id=product_id,
                source_hash=source_hash,
                structured=structured,
                search_text=search_text,
                embedding=embedding,
                image_count=len(image_paths),
                model_version=current_model_version,
                prompt_version=PRODUCT_PROFILE_PROMPT_VERSION,
                claim_token=product.get("claim_token"),
                claim_source_hash=product.get("claim_source_hash"),
            )
            if saved.get("stale"):
                return
            suggestion = str(structured.get("category_suggestion") or "").strip()
            if suggestion:
                upsert_category_suggestion(
                    self.product_db_path,
                    product_id=product_id,
                    name=suggestion,
                    confidence=float(structured.get("category_confidence") or 0),
                    evidence=structured.get("category_evidence") or [],
                )
        except Exception as exc:
            mark_product_index_failed(
                self.product_db_path,
                product_id,
                exc,
                claim_token=product.get("claim_token"),
                claim_source_hash=product.get("claim_source_hash"),
            )

    def process_candidate_index(self, candidate: Mapping[str, object]) -> None:
        ai = self._require_ai()
        candidate_id = str(candidate["id"])
        try:
            image_paths = self._candidate_image_paths(candidate)
            if not image_paths:
                raise ProductMatcherServiceError("候选素材没有可读取图片，无法建立视觉索引。")
            claim_source_hash = str(candidate.get("claim_source_hash") or "").strip()
            claim_token = str(candidate.get("claim_token") or "").strip()
            if not claim_source_hash or not claim_token:
                raise ProductMatcherServiceError("候选素材索引认领信息不完整。")
            current_model_version = self._current_model_version()
            existing = candidate.get("search_profile")
            if (
                isinstance(existing, Mapping)
                and claim_source_hash == str(existing.get("source_hash") or "")
                and current_model_version == str(existing.get("model_version") or "")
                and CANDIDATE_PROFILE_PROMPT_VERSION
                == str(existing.get("prompt_version") or "")
                and isinstance(existing.get("structured"), Mapping)
                and isinstance(existing.get("embedding"), list)
                and existing.get("embedding")
            ):
                save_candidate_profile(
                    self.product_db_path,
                    candidate_id=candidate_id,
                    source_hash=claim_source_hash,
                    structured=existing["structured"],
                    search_text=str(existing.get("search_text") or ""),
                    embedding=existing["embedding"],
                    image_count=int(existing.get("indexed_image_count") or 0),
                    model_version=current_model_version,
                    prompt_version=CANDIDATE_PROFILE_PROMPT_VERSION,
                    claim_token=claim_token,
                    claim_source_hash=claim_source_hash,
                )
                return
            structured = ai.profile_candidate(image_paths)
            search_text = _candidate_search_text(candidate, structured)
            embedding = ai.embed_text(search_text)
            save_candidate_profile(
                self.product_db_path,
                candidate_id=candidate_id,
                source_hash=claim_source_hash,
                structured=structured,
                search_text=search_text,
                embedding=embedding,
                image_count=len(image_paths),
                model_version=current_model_version,
                prompt_version=CANDIDATE_PROFILE_PROMPT_VERSION,
                claim_token=claim_token,
                claim_source_hash=claim_source_hash,
            )
        except Exception as exc:
            mark_candidate_index_failed(
                self.product_db_path,
                candidate_id,
                exc,
                claim_token=candidate.get("claim_token"),
                claim_source_hash=candidate.get("claim_source_hash"),
            )

    def process_case_analysis(self, case: Mapping[str, object]) -> None:
        ai = self._require_ai()
        case_id = str(case["id"])
        try:
            source = _safe_child(self.matcher_state_dir, case.get("stored_relpath"))
            if source is None or not source.is_file():
                raise TrendDocumentError("趋势任务原始附件不存在。")
            work_dir = self.matcher_state_dir / "cases" / case_id / "prepared"
            document = prepare_trend_document(
                source,
                work_dir,
                max_bytes=self.max_bytes,
                max_pages=self.max_pages,
            )
            signals = ai.analyze_trend(
                page_paths=document.page_paths,
                page_texts=document.page_texts,
            )
            save_case_analysis(
                self.matcher_db_path,
                case_id=case_id,
                page_count=document.page_count,
                extracted_text=document.combined_text,
                signals=normalize_trend_signals(signals),
                warnings=document.warnings,
                claim_token=case.get("claim_token"),
            )
        except Exception as exc:
            fail_case(
                self.matcher_db_path,
                case_id,
                exc,
                claim_token=case.get("claim_token"),
                expected_status="analyzing",
            )

    def process_case_matching(self, case: Mapping[str, object]) -> None:
        ai = self._require_ai()
        case_id = str(case["id"])
        try:
            signals = case.get("confirmed_signals")
            if not isinstance(signals, Mapping) or not has_substantive_trend_signals(signals):
                raise ProductMatcherServiceError("趋势信号尚未由用户确认。")
            contract = self._queue_outdated_profiles()
            if contract["product_backlog"] or contract["candidate_backlog"]:
                raise ProductMatcherServiceError(
                    "检索模型或提示词版本已变化，产品与候选素材索引尚未重建完成。"
                )
            current_model_version = self._current_model_version()
            query_embedding = ai.embed_text(_signal_text(signals))
            terms = _fts_terms(signals)
            for _attempt in range(3):
                version_before = entity_index_version(self.product_db_path)
                products = list_ready_products(
                    self.product_db_path,
                    model_version=current_model_version,
                    prompt_version=PRODUCT_PROFILE_PROMPT_VERSION,
                )
                candidates = list_ready_candidates(
                    self.product_db_path,
                    model_version=current_model_version,
                    prompt_version=CANDIDATE_PROFILE_PROMPT_VERSION,
                )
                if not products and not candidates:
                    raise ProductMatcherServiceError(
                        "产品资料库和候选素材池尚无已完成索引的内容。"
                    )
                entities = [
                    {**product, "entity_kind": "product", "entity_id": str(product["id"])}
                    for product in products
                ]
                entities.extend(
                    {
                        **candidate,
                        "entity_kind": "candidate_item",
                        "entity_id": str(candidate["id"]),
                    }
                    for candidate in candidates
                )
                product_fts_scores = search_product_fts(
                    self.product_db_path,
                    terms,
                    limit=1000,
                )
                candidate_fts_scores = search_candidate_fts(
                    self.product_db_path,
                    terms,
                    limit=1000,
                )
                fts_scores: dict[object, float] = {
                    ("product", str(entity_id)): score
                    for entity_id, score in product_fts_scores.items()
                }
                fts_scores.update(
                    {
                        ("candidate_item", str(entity_id)): score
                        for entity_id, score in candidate_fts_scores.items()
                    }
                )
                matches = rank_entities(
                    signals=signals,
                    query_embedding=query_embedding,
                    entities=entities,
                    fts_scores=fts_scores,
                    max_results=200,
                )
                version_after = entity_index_version(self.product_db_path)
                if version_after != version_before:
                    continue
                saved = save_matches(
                    self.matcher_db_path,
                    case_id=case_id,
                    matches=matches,
                    index_version=version_after,
                    claim_token=case.get("claim_token"),
                )
                if saved.get("stale"):
                    return
                return
            raise ProductMatcherServiceError(
                "匹配期间检索索引持续变化，未保存可能错标版本的结果；请稍后重试。"
            )
        except Exception as exc:
            fail_case(
                self.matcher_db_path,
                case_id,
                exc,
                claim_token=case.get("claim_token"),
                expected_status="matching",
            )

    def process_once(self) -> bool:
        if self.ai is None:
            return False
        self._queue_outdated_profiles()
        case = claim_case(self.matcher_db_path, status="queued")
        if case is not None:
            self.process_case_analysis(case)
            return True
        claim_order = (
            ("product", "candidate")
            if self._next_index_kind == "product"
            else ("candidate", "product")
        )
        for entity_kind in claim_order:
            if entity_kind == "product":
                product = claim_product_for_index(self.product_db_path)
                if product is None:
                    continue
                self._next_index_kind = "candidate"
                self.process_product_index(product)
                return True
            candidate = claim_candidate_for_index(self.product_db_path)
            if candidate is None:
                continue
            self._next_index_kind = "product"
            self.process_candidate_index(candidate)
            return True
        case = claim_case(self.matcher_db_path, status="queued_matching")
        if case is not None:
            self.process_case_matching(case)
            return True
        return False

    def status(self) -> dict[str, Any]:
        return {
            "configured": self.ai is not None,
            "configuration_error": (
                self.configuration_error or DEFAULT_AI_CONFIGURATION_ERROR
                if self.ai is None
                else ""
            ),
            "vision_model": self.ai.vision_model if self.ai is not None else "",
            "embedding_model": self.ai.embedding_model if self.ai is not None else "",
            "limits": {"max_bytes": self.max_bytes, "max_pages": self.max_pages},
            "stats": matcher_stats(self.product_db_path, self.matcher_db_path),
        }

    def get_case(self, case_id: str) -> dict[str, Any] | None:
        return get_case(self.matcher_db_path, case_id)

    def get_matches(self, case_id: str, *, limit: int, offset: int) -> tuple[list[dict[str, Any]], int]:
        return list_matches(self.matcher_db_path, case_id=case_id, limit=limit, offset=offset)


class ProductMatcherWorker:
    def __init__(
        self,
        service: ProductMatcherService,
        *,
        enabled: bool = False,
        poll_seconds: float = 2.0,
    ) -> None:
        if not isinstance(enabled, bool):
            raise TypeError("enabled must be a boolean")
        self.service = service
        self.enabled = enabled
        self.poll_seconds = max(float(poll_seconds), 0.2)
        self._wake = threading.Event()
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self.last_error = ""
        self.last_activity_at = 0.0

    def start(self) -> None:
        if not self.enabled:
            return
        if self._thread is not None and self._thread.is_alive():
            return
        recover_stale_claims(
            self.service.product_db_path,
            self.service.matcher_db_path,
            older_than=1800,
        )
        self._stop.clear()
        self._thread = threading.Thread(
            target=self._run,
            name="product-matcher-worker",
            daemon=True,
        )
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        self._wake.set()
        if self._thread is not None:
            self._thread.join(timeout=5)

    def wake(self) -> None:
        if not self.enabled:
            return
        self._wake.set()

    def _run(self) -> None:
        while not self._stop.is_set():
            try:
                processed = self.service.process_once()
                if processed:
                    self.last_activity_at = time.time()
                    self.last_error = ""
                    continue
            except Exception as exc:
                self.last_error = str(exc)[:1000]
            self._wake.wait(self.poll_seconds)
            self._wake.clear()

    def health(self) -> dict[str, Any]:
        alive = bool(self._thread is not None and self._thread.is_alive())
        configured = self.service.ai is not None
        return {
            "healthy": True if not self.enabled else (alive if configured else True),
            "enabled": self.enabled,
            "configured": configured,
            "worker_alive": alive,
            "last_error": self.last_error,
            "last_activity_at": self.last_activity_at,
        }
