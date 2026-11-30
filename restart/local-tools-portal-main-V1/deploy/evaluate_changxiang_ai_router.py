#!/usr/bin/env python3
"""Run the launch business-question benchmark against a read-only mirror."""

from __future__ import annotations

import argparse
import json
import os
import statistics
import sys
import time
from dataclasses import asdict, dataclass
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from portal_tools.changxiang_ai_query.general_agent import (
    DEFAULT_FLASH_MODEL,
    DEFAULT_PRO_MODEL,
    DeepSeekGeneralQueryAgent,
)
from portal_tools.changxiang_ai_query.service import (
    ChangxiangAIQueryError,
    ChangxiangAIQueryService,
    DeepSeekIntentParser,
)


@dataclass(frozen=True)
class CaseResult:
    case_id: str
    question: str
    expected_intent: str
    actual_intent: str
    expected_route: str
    actual_route: str
    correct: bool
    first_token_ms: int
    total_ms: int
    query_failures: int
    error_code: str
    answer_preview: str


def _load_cases(path: Path) -> list[dict[str, object]]:
    raw = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(raw, list) or not raw:
        raise ValueError("业务题集必须是非空数组。")
    return [dict(item) for item in raw]


def _matches_route(expected: str, actual: str) -> bool:
    lowered = actual.casefold()
    if expected == "flash":
        return "flash" in lowered and "pro" not in lowered
    if expected == "flash_or_pro":
        return "flash" in lowered
    if expected in {"pro", "pro_on_query_failure"}:
        return "pro" in lowered
    return False


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--state-dir", required=True, type=Path)
    parser.add_argument("--questions", required=True, type=Path)
    parser.add_argument("--output", type=Path)
    args = parser.parse_args()
    api_key = str(os.environ.get("OPENAI_API_KEY") or "").strip()
    base_url = str(os.environ.get("OPENAI_BASE_URL") or "").strip()
    if not api_key:
        raise SystemExit("缺少 OPENAI_API_KEY。")

    results: list[CaseResult] = []
    for case in _load_cases(args.questions):
        started = time.monotonic()
        question = str(case["question"])
        expected_intent = str(case["expected_intent"])
        expected_route = str(case["expected_route"])
        required_terms = [str(item) for item in case.get("required_answer_terms", [])]
        intent_parser = DeepSeekIntentParser(
            api_key=api_key,
            base_url=base_url,
            model=DEFAULT_FLASH_MODEL,
        )
        actual_intent = ""
        actual_route = ""
        error_code = ""
        answer_text = ""
        query_failures = 0
        first_token_ms = 0
        try:
            try:
                intent = intent_parser.parse(question)
            except ChangxiangAIQueryError as exc:
                if exc.code != "unsupported_intent":
                    raise
                intent = None
            first_token_ms = intent_parser.last_first_token_ms
            if intent is None:
                actual_intent = "general_database_agent"
                answer = DeepSeekGeneralQueryAgent(
                    args.state_dir,
                    api_key=api_key,
                    base_url=base_url,
                    model=DEFAULT_PRO_MODEL,
                ).answer(question, now=datetime.now(ZoneInfo("Asia/Shanghai")))
            else:
                actual_intent = intent.intent
                try:
                    answer = ChangxiangAIQueryService(args.state_dir).answer(
                        intent, now=datetime.now(ZoneInfo("Asia/Shanghai"))
                    )
                    actual_route = f"Flash（{DEFAULT_FLASH_MODEL}，非思考）→ 数据库固定口径"
                except ChangxiangAIQueryError as fixed_error:
                    answer = DeepSeekGeneralQueryAgent(
                        args.state_dir,
                        api_key=api_key,
                        base_url=base_url,
                        model=DEFAULT_PRO_MODEL,
                        initial_escalation_reason=(
                            "数据库固定口径首次查询失败：" + fixed_error.code
                        ),
                    ).answer(question, now=datetime.now(ZoneInfo("Asia/Shanghai")))
            actual_route = actual_route or answer.model_route
            answer_text = answer.answer
            query_failures = answer.query_failure_count
            first_token_ms = first_token_ms or answer.first_token_ms
            correct = (
                actual_intent == expected_intent
                and _matches_route(expected_route, actual_route)
                and all(term.casefold() in answer_text.casefold() for term in required_terms)
            )
        except ChangxiangAIQueryError as exc:
            error_code = exc.code
            correct = False
        total_ms = int((time.monotonic() - started) * 1_000)
        results.append(
            CaseResult(
                case_id=str(case["id"]),
                question=question,
                expected_intent=expected_intent,
                actual_intent=actual_intent,
                expected_route=expected_route,
                actual_route=actual_route,
                correct=correct,
                first_token_ms=first_token_ms,
                total_ms=total_ms,
                query_failures=query_failures,
                error_code=error_code,
                answer_preview=answer_text[:500],
            )
        )
        print(json.dumps(asdict(results[-1]), ensure_ascii=False), flush=True)

    count = len(results)
    pro_count = sum("pro" in item.actual_route.casefold() for item in results)
    failed_count = sum(bool(item.error_code) for item in results)
    query_failure_count = sum(bool(item.query_failures) for item in results)
    summary = {
        "evaluated_at": datetime.now(ZoneInfo("Asia/Shanghai")).isoformat(),
        "case_count": count,
        "correct_count": sum(item.correct for item in results),
        "accuracy": round(sum(item.correct for item in results) / count, 4),
        "median_first_token_ms": int(
            statistics.median(item.first_token_ms for item in results)
        ),
        "median_total_ms": int(statistics.median(item.total_ms for item in results)),
        "pro_escalation_ratio": round(pro_count / count, 4),
        "query_failure_rate": round(query_failure_count / count, 4),
        "answer_failure_rate": round(failed_count / count, 4),
        "cases": [asdict(item) for item in results],
    }
    payload = json.dumps(summary, ensure_ascii=False, indent=2)
    print(payload)
    if args.output:
        args.output.parent.mkdir(parents=True, exist_ok=True)
        args.output.write_text(payload + "\n", encoding="utf-8")
    return 0 if summary["accuracy"] == 1 and not failed_count else 1


if __name__ == "__main__":
    raise SystemExit(main())
