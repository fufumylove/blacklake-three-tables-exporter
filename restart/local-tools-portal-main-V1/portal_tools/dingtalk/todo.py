from __future__ import annotations

import json
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass
from typing import Any


_ACCESS_TOKEN_CACHE: dict[tuple[str, str, str], tuple[str, float]] = {}


@dataclass(frozen=True)
class DingTalkTodoConfig:
    app_key: str = ""
    app_secret: str = ""
    creator_union_id: str = ""
    enabled: bool = False
    timeout_seconds: int = 5
    base_url: str = "https://api.dingtalk.com"

    @property
    def ready(self) -> bool:
        return bool(
            self.enabled
            and self.app_key.strip()
            and self.app_secret.strip()
            and self.creator_union_id.strip()
        )


@dataclass(frozen=True)
class DingTalkTodoResult:
    status: str
    message: str = ""
    task_id: str = ""
    errcode: int | None = None
    response: dict[str, Any] | None = None

    @property
    def ok(self) -> bool:
        return self.status in {"sent", "completed", "skipped"}


def _base_url(config: DingTalkTodoConfig) -> str:
    return (config.base_url or "https://api.dingtalk.com").strip().rstrip("/")


def _api_url(config: DingTalkTodoConfig, path: str) -> str:
    return f"{_base_url(config)}/{path.strip('/')}"


def _request_json(
    *,
    method: str,
    url: str,
    payload: dict[str, Any] | None = None,
    headers: dict[str, str] | None = None,
    timeout_seconds: int = 5,
) -> dict[str, Any]:
    body = json.dumps(payload or {}, ensure_ascii=False).encode("utf-8") if payload is not None else None
    request = urllib.request.Request(
        url,
        data=body,
        method=method.upper(),
        headers={
            "Content-Type": "application/json; charset=utf-8",
            **(headers or {}),
        },
    )
    with urllib.request.urlopen(request, timeout=max(int(timeout_seconds or 5), 1)) as response:
        response_body = response.read().decode("utf-8", errors="replace")
    if not response_body.strip():
        return {}
    decoded = json.loads(response_body)
    return decoded if isinstance(decoded, dict) else {"value": decoded}


def _access_token(config: DingTalkTodoConfig) -> tuple[str, dict[str, Any]]:
    cache_key = (_base_url(config), config.app_key.strip(), config.app_secret.strip())
    cached = _ACCESS_TOKEN_CACHE.get(cache_key)
    now = time.time()
    if cached and cached[1] > now + 60:
        return cached[0], {"cached": True}

    data = _request_json(
        method="POST",
        url=_api_url(config, "/v1.0/oauth2/accessToken"),
        payload={"appKey": config.app_key.strip(), "appSecret": config.app_secret.strip()},
        timeout_seconds=config.timeout_seconds,
    )
    token = str(data.get("accessToken") or "").strip()
    if not token:
        message = str(data.get("message") or data.get("errmsg") or "access_token_missing")
        raise RuntimeError(message[:300])
    try:
        expire_in = int(data.get("expireIn") or data.get("expiresIn") or 7200)
    except Exception:
        expire_in = 7200
    _ACCESS_TOKEN_CACHE[cache_key] = (token, now + max(expire_in - 120, 60))
    return token, data


def _extract_task_id(data: dict[str, Any]) -> str:
    candidates: list[object] = [
        data.get("taskId"),
        data.get("id"),
    ]
    result = data.get("result")
    if isinstance(result, dict):
        candidates.extend([result.get("taskId"), result.get("id")])
    for value in candidates:
        text = str(value or "").strip()
        if text:
            return text
    return ""


def _error_result(status: str, exc: Exception) -> DingTalkTodoResult:
    if isinstance(exc, urllib.error.HTTPError):
        detail = exc.read().decode("utf-8", errors="replace") if exc.fp else str(exc)
        return DingTalkTodoResult(status=status, message=f"http_{exc.code}: {detail[:260]}")
    return DingTalkTodoResult(status=status, message=str(exc)[:300])


def create_todo_task(
    config: DingTalkTodoConfig,
    *,
    source_id: str,
    subject: str,
    detail_url: str,
    executor_union_ids: list[str],
    description: str = "",
    due_time_ms: int | None = None,
) -> DingTalkTodoResult:
    if not config.enabled:
        return DingTalkTodoResult(status="skipped", message="dingtalk_todo_disabled")
    if not config.ready:
        return DingTalkTodoResult(status="skipped", message="dingtalk_todo_config_missing")
    executors = [str(item or "").strip() for item in executor_union_ids if str(item or "").strip()]
    if not executors:
        return DingTalkTodoResult(status="skipped", message="executor_unionid_missing")
    if not str(detail_url or "").strip():
        return DingTalkTodoResult(status="skipped", message="detail_url_missing")

    payload: dict[str, Any] = {
        "sourceId": str(source_id or "").strip()[:128],
        "subject": str(subject or "包装设计稿待办").strip()[:200],
        "creatorId": config.creator_union_id.strip(),
        "executorIds": executors,
        "participantIds": [],
        "detailUrl": {
            "appUrl": str(detail_url).strip(),
            "pcUrl": str(detail_url).strip(),
        },
        "priority": 20,
        "notifyConfigs": {"dingNotify": "1"},
    }
    if description:
        payload["description"] = str(description).strip()[:1000]
    if due_time_ms:
        payload["dueTime"] = int(due_time_ms)

    try:
        token, _ = _access_token(config)
        owner_union_id = urllib.parse.quote(config.creator_union_id.strip(), safe="")
        data = _request_json(
            method="POST",
            url=_api_url(config, f"/v1.0/todo/users/{owner_union_id}/tasks"),
            payload=payload,
            headers={"x-acs-dingtalk-access-token": token},
            timeout_seconds=config.timeout_seconds,
        )
        task_id = _extract_task_id(data)
        return DingTalkTodoResult(
            status="sent",
            message="ok",
            task_id=task_id,
            errcode=0,
            response=data,
        )
    except Exception as exc:
        return _error_result("failed", exc)


def complete_todo_task(
    config: DingTalkTodoConfig,
    *,
    task_id: str,
) -> DingTalkTodoResult:
    if not config.enabled:
        return DingTalkTodoResult(status="skipped", message="dingtalk_todo_disabled")
    if not config.ready:
        return DingTalkTodoResult(status="skipped", message="dingtalk_todo_config_missing")
    normalized_task_id = str(task_id or "").strip()
    if not normalized_task_id:
        return DingTalkTodoResult(status="skipped", message="task_id_missing")

    try:
        token, _ = _access_token(config)
        owner_union_id = urllib.parse.quote(config.creator_union_id.strip(), safe="")
        operator_union_id = urllib.parse.quote(config.creator_union_id.strip(), safe="")
        task_marker = urllib.parse.quote(normalized_task_id, safe="")
        data = _request_json(
            method="PUT",
            url=_api_url(config, f"/v1.0/todo/users/{owner_union_id}/tasks/{task_marker}?operatorId={operator_union_id}"),
            payload={"done": True},
            headers={"x-acs-dingtalk-access-token": token},
            timeout_seconds=config.timeout_seconds,
        )
        return DingTalkTodoResult(
            status="completed",
            message="ok",
            task_id=normalized_task_id,
            errcode=0,
            response=data,
        )
    except Exception as exc:
        return _error_result("failed", exc)
