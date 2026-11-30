"""Display published source age separately from business verification.

Only active-catalog publication metadata is used. Age is informational: it
must not disable a historically complete query or change its verification.
Naive application clocks are interpreted as Shanghai business time.
"""

from __future__ import annotations

import math
from collections.abc import Mapping, Sequence
from datetime import datetime
from zoneinfo import ZoneInfo


SHANGHAI = ZoneInfo("Asia/Shanghai")
DEFAULT_SOURCE_TABLES = ("PurchasePlans", "SalesOrders")
SOURCE_BOUNDARY = "Q8 镜像批次，非实时；默认不含工作台本地新增、编辑。"


def shanghai_now(now: datetime | None = None) -> datetime:
    value = now if now is not None else datetime.now(SHANGHAI)
    return value.replace(tzinfo=SHANGHAI) if value.tzinfo is None else value.astimezone(SHANGHAI)


def _published_at(timestamp: object) -> datetime | None:
    try:
        if isinstance(timestamp, bool) or not math.isfinite(float(timestamp)) or float(timestamp) <= 0:
            return None
        return datetime.fromtimestamp(float(timestamp), SHANGHAI)
    except (TypeError, ValueError, OSError, OverflowError):
        return None


def publication_label(timestamp: object) -> str:
    value = _published_at(timestamp)
    return value.strftime("%Y-%m-%d %H:%M:%S") if value else "发布时间未知"


def catalog_sources(modules: Sequence[object]) -> list[dict[str, object]]:
    return [
        {name: getattr(module, name) for name in (
            "table_name", "module_name", "generation_id", "activated_at",
        )}
        for module in modules
    ]


def source_freshness(sources, *, now: datetime | None = None, unresolved=()) -> dict[str, object]:
    """Recalculate age from captured publication times, never from sync status."""
    today = shanghai_now(now).date()
    displayed = []
    for source in sources:
        item = {key: source.get(key) for key in (
            "table_name", "module_name", "generation_id", "activated_at",
        )}
        published = _published_at(item["activated_at"])
        age = (today - published.date()).days if published else None
        status = "unknown" if age is None else "future" if age < 0 else "today" if age == 0 else "dated"
        item.update(
            published_label=publication_label(item["activated_at"]),
            age_days=age,
            age_label="日期待核对" if status in {"unknown", "future"} else "今天发布" if age == 0 else f"{age} 天前发布",
            freshness_status=status,
        )
        displayed.append(item)
    missing = list(dict.fromkeys(str(value) for value in unresolved if value))
    states = {item["freshness_status"] for item in displayed}
    status = (
        "unknown" if not displayed or missing or states & {"unknown", "future"}
        else "dated" if "dated" in states else "today"
    )
    ages = [item["age_days"] for item in displayed if isinstance(item["age_days"], int) and item["age_days"] >= 0]
    notice = (
        "相关来源的发布时间未能完整确认，请按已展示的来源日期理解本结果。"
        if status == "unknown" else
        "本回答使用已发布批次，之后发生的变更不在本次结果内；较早的历史期间仍可按已核验记录统计。"
        if status == "dated" else
        "相关来源今天发布，仍是非实时的批次镜像。"
    )
    return {
        "sources": displayed, "unresolved_sources": missing,
        "freshness_status": status, "age_days": max(ages) if ages else None,
        "notice": notice, "timezone_label": "上海时间", "boundary": SOURCE_BOUNDARY,
    }


def overview_freshness(sources, *, now: datetime | None = None) -> dict[str, object]:
    selected, unresolved = [], []
    for table in DEFAULT_SOURCE_TABLES:
        matches = [source for source in sources if source.get("table_name") == table]
        if len(matches) == 1:
            selected.extend(matches)
        else:
            unresolved.append(table)
    return source_freshness(selected, now=now, unresolved=unresolved)


def answer_freshness(result: Mapping[str, object], sources, *, now: datetime | None = None) -> dict[str, object]:
    """Bind an answer to its exact generations, including after a new publish.

Saved source metadata wins over today's catalog. Older answers can be linked
only while their exact generation is still active; their textual cutoff is
never reinterpreted as an authoritative timestamp.
"""
    captured = result.get("source_freshness")
    if isinstance(captured, Mapping) and isinstance(captured.get("sources"), list):
        return source_freshness(captured["sources"], now=now,
                                unresolved=captured.get("unresolved_sources") or ())
    selected, unresolved = [], []
    generations = tuple(dict.fromkeys(part.strip() for part in str(result.get("source_generation") or "").split(",") if part.strip()))
    for generation in generations:
        matches = [source for source in sources if source.get("generation_id") == generation]
        if len(matches) == 1:
            selected.extend(matches)
        else:
            unresolved.append(generation)
    return source_freshness(selected, now=now, unresolved=unresolved)


def present_answer_freshness(messages, sources, *, now: datetime | None = None):
    """Enrich already permission-filtered history without rewriting stored facts."""
    output = []
    for message in messages:
        item = dict(message)
        if item.get("role") == "assistant" and not item.get("is_error") and isinstance(item.get("result"), Mapping):
            result = dict(item["result"])
            result["source_freshness"] = answer_freshness(result, sources, now=now)
            # Show every supplied boundary, without guessing which warning the
            # user may consider important or hiding it inside a disclosure.
            result["visible_warnings"] = list(dict.fromkeys(
                str(warning) for warning in result.get("warnings", ()) if str(warning).strip()
            ))
            item["result"] = result
        output.append(item)
    return tuple(output)
