from __future__ import annotations

import json
import os
import time
from pathlib import Path
from typing import Any


def _coerce_bool(value: object, default: bool = False) -> bool:
    if isinstance(value, bool):
        return value
    if value is None:
        return default
    text = str(value).strip().lower()
    if not text:
        return default
    return text in {"1", "true", "yes", "on", "enabled", "启用", "开启"}


def read_dingtalk_bot_runtime_state(state_path: Path, *, default_enabled: bool = False) -> dict[str, Any]:
    state = {
        "enabled": bool(default_enabled),
        "source": "env_default",
        "updated_at": None,
        "updated_by": "",
    }
    try:
        data = json.loads(state_path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return state
    except Exception as exc:
        return {
            **state,
            "source": "invalid_runtime_state",
            "error": str(exc)[:180],
        }
    if not isinstance(data, dict):
        return state
    return {
        "enabled": _coerce_bool(data.get("enabled"), bool(default_enabled)),
        "source": str(data.get("source") or "runtime"),
        "updated_at": data.get("updated_at"),
        "updated_by": str(data.get("updated_by") or ""),
    }


def write_dingtalk_bot_runtime_state(
    state_path: Path,
    *,
    enabled: bool,
    updated_by: str = "",
    source: str = "admin",
) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "enabled": bool(enabled),
        "source": str(source or "admin"),
        "updated_at": time.time(),
        "updated_by": str(updated_by or ""),
    }
    state_path.parent.mkdir(parents=True, exist_ok=True)
    temp_path = state_path.with_name(f".{state_path.name}.{os.getpid()}.tmp")
    temp_path.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    temp_path.replace(state_path)
    try:
        # This file stores only enable/disable metadata. The reminder timer runs
        # as the web service user, so keep root-written state readable by it.
        state_path.chmod(0o644)
    except Exception:
        pass
    return payload
