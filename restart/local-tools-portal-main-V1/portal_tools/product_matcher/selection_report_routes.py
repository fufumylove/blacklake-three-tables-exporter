from __future__ import annotations

"""Logged-in browser routes for curated trend selection reports."""

from dataclasses import dataclass
from pathlib import Path
from typing import Callable

from flask import Flask, abort, make_response, render_template

from .selection_report_store import (
    SelectionReportError,
    load_selection_report_reference,
)
from .selection_report_view_model import (
    SelectionReportViewModelDeps,
    build_selection_report_detail_view_model,
    build_selection_report_list_view_model,
)


@dataclass(frozen=True)
class SelectionReportRouteDeps:
    report_root: Callable[[], Path]
    product_db_path: Callable[[], Path]
    page_context: Callable[[], dict[str, object]]


def register_selection_report_routes(app: Flask, deps: SelectionReportRouteDeps) -> None:
    app.add_url_rule(
        "/product-library/trend-reports",
        endpoint="product_matcher_selection_reports",
        view_func=lambda: selection_report_list(deps),
        methods=["GET"],
    )
    app.add_url_rule(
        "/product-library/trend-reports/<report_id>",
        endpoint="product_matcher_selection_report_detail",
        view_func=lambda report_id: selection_report_detail(deps, report_id),
        methods=["GET"],
    )
    app.add_url_rule(
        "/product-library/trend-reports/<report_id>/references/<reference_id>",
        endpoint="product_matcher_selection_report_reference",
        view_func=lambda report_id, reference_id: selection_report_reference(
            deps, report_id, reference_id
        ),
        methods=["GET"],
    )


def _view_deps(deps: SelectionReportRouteDeps) -> SelectionReportViewModelDeps:
    return SelectionReportViewModelDeps(
        report_root=deps.report_root,
        product_db_path=deps.product_db_path,
    )


def _response(deps: SelectionReportRouteDeps, view_model: dict[str, object]):
    context = dict(deps.page_context() or {})
    context["selection_reports"] = view_model
    response = make_response(render_template("product_matcher_selection_reports.html", **context))
    response.headers["Cache-Control"] = "private, no-store"
    response.headers["Pragma"] = "no-cache"
    response.headers["X-Content-Type-Options"] = "nosniff"
    return response


def selection_report_list(deps: SelectionReportRouteDeps):
    return _response(deps, build_selection_report_list_view_model(_view_deps(deps)))


def selection_report_detail(deps: SelectionReportRouteDeps, report_id: str):
    try:
        view_model = build_selection_report_detail_view_model(_view_deps(deps), report_id)
    except SelectionReportError:
        abort(404)
    if view_model is None:
        abort(404)
    return _response(deps, view_model)


def selection_report_reference(
    deps: SelectionReportRouteDeps,
    report_id: str,
    reference_id: str,
):
    try:
        asset = load_selection_report_reference(
            deps.report_root(),
            report_id,
            reference_id,
        )
    except (OSError, SelectionReportError):
        abort(404)
    if asset is None:
        abort(404)
    response = make_response(asset["payload"])
    response.headers["Content-Type"] = "image/png"
    response.headers["Cache-Control"] = "private, no-store"
    response.headers["Pragma"] = "no-cache"
    response.headers["X-Content-Type-Options"] = "nosniff"
    response.headers["Content-Security-Policy"] = "sandbox"
    response.headers["Cross-Origin-Resource-Policy"] = "same-origin"
    return response
