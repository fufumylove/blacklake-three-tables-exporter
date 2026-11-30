"""Structured run diagnostics without parsing historical error prose."""
from __future__ import annotations

import re
from pathlib import Path

ERROR_CATEGORIES = {
    "input_validation": "输入需调整",
    "no_result": "业务无结果",
    "external_service": "外部服务异常",
    "internal_error": "程序异常",
    "unknown": "历史或未分类",
}


class NoBusinessResult(ValueError):
    """Valid input produced no business rows or outputs."""


def source_release_id() -> str:
    root = Path(__file__).resolve().parents[1]
    return root.name if root.parent.name == "local-tools-portal.releases" else "local"


RELEASE_ID = source_release_id()


def classify_error(exception: BaseException | None) -> tuple[str, str]:
    if isinstance(exception, NoBusinessResult):
        return "no_business_result", "no_result"
    module = type(exception).__module__ if exception else ""
    if isinstance(exception, (TimeoutError, ConnectionError)) or module.split(".")[0] in {"openai", "httpx", "httpcore", "urllib"}:
        return "external_service_failure", "external_service"
    if isinstance(exception, ValueError):
        return "invalid_input", "input_validation"
    if exception is not None:
        return "unexpected_error", "internal_error"
    return "unclassified_failure", "unknown"


def safe_error_text(value: object) -> str:
    text = str(value or "")[:4000]
    text = re.sub(
        r'''(?i)(\b(?:api[_-]?key|password|passwd|token|secret|authorization)\b["']?\s*[:=]\s*)'''
        r'''(?:"(?:\\.|[^"\\])*(?:"|$)|'(?:\\.|[^'\\])*(?:'|$)|(?:bearer|basic)\s+[^\s,;]+|[^\s,;]+)''',
        r"\1[redacted]", text,
    )
    text = re.sub(r"(?i)\b((?:bearer|basic)\s+)[^\s,;]+", r"\1[redacted]", text)
    return text
