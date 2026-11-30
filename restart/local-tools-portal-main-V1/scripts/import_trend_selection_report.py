from __future__ import annotations

import argparse
import json
import sys
from contextlib import contextmanager
from pathlib import Path
from typing import Iterator, Mapping

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from portal_tools.product_matcher.selection_report_store import (
    SELECTION_REPORT_MANUAL_SCHEMA_VERSION,
    SELECTION_REPORT_MATCHER_SCHEMA_VERSION,
    SelectionReportError,
    load_selection_report_document,
    write_selection_report,
)
from scripts.build_manual_visual_selection_report import (
    ManualVisualReportBuildError,
    hold_verified_manual_report_provenance,
    load_manual_review_evidence_document,
)
from scripts.build_matcher_case_selection_report import (
    MatcherCaseReportBuildError,
    hold_verified_report_provenance,
    load_database_freeze_proof,
)


def import_selection_report(
    *,
    report_json: Path,
    report_root: Path,
    replace: bool = False,
    expected_current_sha256: str | None = None,
    reference_source_root: Path | None = None,
    matcher_db_path: Path | None = None,
    product_db_path: Path | None = None,
    freeze_proof_path: Path | None = None,
    manual_evidence_path: Path | None = None,
    product_asset_root: Path | None = None,
) -> dict[str, object]:
    """Validate an import source before performing a private runtime write."""

    report = load_selection_report_document(report_json)
    provenance_guard = None
    manual_evidence_payload = None
    if int(report["schema_version"]) == SELECTION_REPORT_MATCHER_SCHEMA_VERSION:
        if matcher_db_path is None or product_db_path is None:
            raise SelectionReportError(
                "schema v3 导入必须同时提供 matcher_db_path 和 product_db_path。"
            )
        if freeze_proof_path is None:
            raise SelectionReportError(
                "schema v3 导入必须提供外部维护冻结生成的 freeze_proof_path。"
            )
        try:
            freeze_proof = load_database_freeze_proof(freeze_proof_path)
        except MatcherCaseReportBuildError as exc:
            raise SelectionReportError(f"freeze proof 校验失败：{exc}") from exc

        @contextmanager
        def provenance_guard(
            candidate_report: Mapping[str, object],
        ) -> Iterator[dict[str, object]]:
            try:
                with hold_verified_report_provenance(
                    candidate_report,
                    matcher_db_path=matcher_db_path,
                    product_db_path=product_db_path,
                    freeze_proof=freeze_proof,
                ) as verification:
                    yield verification
            except MatcherCaseReportBuildError as exc:
                raise SelectionReportError(
                    f"schema v3 provenance 再验证失败：{exc}"
                ) from exc
    elif int(report["schema_version"]) == SELECTION_REPORT_MANUAL_SCHEMA_VERSION:
        if product_db_path is None or product_asset_root is None:
            raise SelectionReportError(
                "schema v4 导入必须同时提供 product_db_path 和 product_asset_root。"
            )
        if manual_evidence_path is None:
            raise SelectionReportError("schema v4 导入必须提供 manual_evidence_path。")
        try:
            manual_evidence, manual_evidence_payload = (
                load_manual_review_evidence_document(manual_evidence_path)
            )
        except ManualVisualReportBuildError as exc:
            raise SelectionReportError(f"schema v4 证据包校验失败：{exc}") from exc

        @contextmanager
        def provenance_guard(
            candidate_report: Mapping[str, object],
        ) -> Iterator[dict[str, object]]:
            try:
                with hold_verified_manual_report_provenance(
                    candidate_report,
                    manual_evidence,
                    product_db_path=product_db_path,
                    asset_root=product_asset_root,
                ) as verification:
                    yield verification
            except ManualVisualReportBuildError as exc:
                raise SelectionReportError(
                    f"schema v4 provenance 再验证失败：{exc}"
                ) from exc
    result = write_selection_report(
        report_root,
        report,
        replace=replace,
        expected_current_sha256=expected_current_sha256,
        reference_source_root=reference_source_root,
        manual_evidence_payload=manual_evidence_payload,
        pre_write_guard=provenance_guard,
    )
    if "pre_write_validation" in result:
        result["provenance_verification"] = result.pop("pre_write_validation")
    return result


def main() -> int:
    parser = argparse.ArgumentParser(description="导入私有趋势选品报告到工具站 runtime。")
    parser.add_argument("report_json", type=Path)
    parser.add_argument("report_root", type=Path)
    parser.add_argument("--replace", action="store_true")
    parser.add_argument(
        "--expected-current-sha256",
        help="replace 时必须提供的当前在线报告 SHA-256（CAS）。",
    )
    parser.add_argument(
        "--matcher-db",
        type=Path,
        help="schema v3 provenance 再验证使用的 Matcher SQLite（只读）。",
    )
    parser.add_argument(
        "--product-db",
        type=Path,
        help="schema v3 provenance 再验证使用的产品资料库 SQLite（只读）。",
    )
    parser.add_argument(
        "--freeze-proof",
        type=Path,
        help="schema v3 强制要求的双库维护冻结证明 JSON。",
    )
    parser.add_argument(
        "--manual-evidence",
        type=Path,
        help="schema v4 强制要求的 canonical 全库手工审阅证据包 JSON。",
    )
    parser.add_argument(
        "--product-asset-root",
        type=Path,
        help="schema v4 再验证实际图片字节使用的产品资料库资产根目录。",
    )
    parser.add_argument(
        "--reference-source-root",
        type=Path,
        help="报告 comparison_groups 引用的受信本地 PNG 源目录。",
    )
    args = parser.parse_args()
    try:
        result = import_selection_report(
            report_json=args.report_json,
            report_root=args.report_root,
            replace=args.replace,
            expected_current_sha256=args.expected_current_sha256,
            reference_source_root=args.reference_source_root,
            matcher_db_path=args.matcher_db,
            product_db_path=args.product_db,
            freeze_proof_path=args.freeze_proof,
            manual_evidence_path=args.manual_evidence,
            product_asset_root=args.product_asset_root,
        )
    except (OSError, SelectionReportError, ManualVisualReportBuildError) as exc:
        parser.error(str(exc))
    saved = result["report"]
    print(
        json.dumps(
            {
                "status": result["status"],
                "report_id": saved["report_id"],
                "item_total": len(saved["items"]),
                "comparison_total": len(saved.get("comparison_groups") or []),
                "sha256": saved["sha256"],
                "provenance_status": (
                    dict(result.get("provenance_verification") or {}).get("status")
                    or None
                ),
            },
            ensure_ascii=False,
            sort_keys=True,
        )
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
