from __future__ import annotations

import base64
import hashlib
import hmac
import json
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass
from typing import Any


@dataclass(frozen=True)
class DingTalkBotConfig:
    webhook: str = ""
    secret: str = ""
    enabled: bool = True
    timeout_seconds: int = 5
    at_all: bool = False

    @property
    def ready(self) -> bool:
        return bool(self.enabled and self.webhook.strip())


@dataclass(frozen=True)
class DingTalkNotifyResult:
    status: str
    message: str = ""
    errcode: int | None = None

    @property
    def ok(self) -> bool:
        return self.status in {"sent", "skipped"}


def _signed_webhook_url(webhook: str, secret: str) -> str:
    if not secret:
        return webhook
    timestamp = str(round(time.time() * 1000))
    string_to_sign = f"{timestamp}\n{secret}".encode("utf-8")
    digest = hmac.new(secret.encode("utf-8"), string_to_sign, digestmod=hashlib.sha256).digest()
    sign = urllib.parse.quote_plus(base64.b64encode(digest))
    separator = "&" if "?" in webhook else "?"
    return f"{webhook}{separator}timestamp={timestamp}&sign={sign}"


def send_markdown_message(
    config: DingTalkBotConfig,
    *,
    title: str,
    markdown: str,
    at_mobiles: list[str] | None = None,
    at_user_ids: list[str] | None = None,
) -> DingTalkNotifyResult:
    if not config.enabled:
        return DingTalkNotifyResult(status="skipped", message="dingtalk_disabled")
    if not config.webhook.strip():
        return DingTalkNotifyResult(status="skipped", message="webhook_missing")

    payload: dict[str, Any] = {
        "msgtype": "markdown",
        "markdown": {
            "title": str(title or "包装设计稿提醒").strip()[:80],
            "text": str(markdown or "").strip(),
        },
        "at": {
            "atMobiles": list(at_mobiles or []),
            "atUserIds": list(at_user_ids or []),
            "isAtAll": bool(config.at_all),
        },
    }
    body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    request = urllib.request.Request(
        _signed_webhook_url(config.webhook.strip(), config.secret.strip()),
        data=body,
        headers={"Content-Type": "application/json; charset=utf-8"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(request, timeout=max(int(config.timeout_seconds or 5), 1)) as response:
            response_body = response.read().decode("utf-8", errors="replace")
    except urllib.error.HTTPError as exc:
        detail = exc.read().decode("utf-8", errors="replace") if exc.fp else str(exc)
        return DingTalkNotifyResult(status="failed", message=f"http_{exc.code}: {detail[:300]}")
    except Exception as exc:
        return DingTalkNotifyResult(status="failed", message=str(exc)[:300])

    try:
        data = json.loads(response_body or "{}")
    except Exception:
        data = {}
    errcode = data.get("errcode")
    errmsg = str(data.get("errmsg") or response_body or "").strip()
    if errcode in {0, "0", None}:
        return DingTalkNotifyResult(status="sent", message=errmsg or "ok", errcode=0)
    try:
        normalized_errcode = int(errcode)
    except Exception:
        normalized_errcode = None
    return DingTalkNotifyResult(status="failed", message=errmsg[:300], errcode=normalized_errcode)


def send_text_message(
    config: DingTalkBotConfig,
    *,
    content: str,
    at_mobiles: list[str] | None = None,
    at_user_ids: list[str] | None = None,
) -> DingTalkNotifyResult:
    if not config.enabled:
        return DingTalkNotifyResult(status="skipped", message="dingtalk_disabled")
    if not config.webhook.strip():
        return DingTalkNotifyResult(status="skipped", message="webhook_missing")

    payload: dict[str, Any] = {
        "msgtype": "text",
        "text": {"content": str(content or "").strip()},
        "at": {
            "atMobiles": list(at_mobiles or []),
            "atUserIds": list(at_user_ids or []),
            "isAtAll": bool(config.at_all),
        },
    }
    body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    request = urllib.request.Request(
        _signed_webhook_url(config.webhook.strip(), config.secret.strip()),
        data=body,
        headers={"Content-Type": "application/json; charset=utf-8"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(request, timeout=max(int(config.timeout_seconds or 5), 1)) as response:
            response_body = response.read().decode("utf-8", errors="replace")
    except urllib.error.HTTPError as exc:
        detail = exc.read().decode("utf-8", errors="replace") if exc.fp else str(exc)
        return DingTalkNotifyResult(status="failed", message=f"http_{exc.code}: {detail[:300]}")
    except Exception as exc:
        return DingTalkNotifyResult(status="failed", message=str(exc)[:300])

    try:
        data = json.loads(response_body or "{}")
    except Exception:
        data = {}
    errcode = data.get("errcode")
    errmsg = str(data.get("errmsg") or response_body or "").strip()
    if errcode in {0, "0", None}:
        return DingTalkNotifyResult(status="sent", message=errmsg or "ok", errcode=0)
    try:
        normalized_errcode = int(errcode)
    except Exception:
        normalized_errcode = None
    return DingTalkNotifyResult(status="failed", message=errmsg[:300], errcode=normalized_errcode)
