from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable


@dataclass(frozen=True)
class MaterialsErpOperationDeps:
    ensure_db: Callable[[], Path]
    current_actor: Callable[[], dict[str, Any] | None]
    request_path: Callable[[], str]
    log_operation: Callable[..., object]


def record_materials_erp_operation(
    deps: MaterialsErpOperationDeps,
    *,
    module: str,
    action: str,
    status: str,
    target_type: str = "",
    target_label: str = "",
    error_message: str = "",
    details: dict[str, object] | None = None,
) -> None:
    try:
        deps.log_operation(
            deps.ensure_db(),
            actor=deps.current_actor(),
            route=deps.request_path(),
            module=module,
            action=action,
            status=status,
            target_type=target_type,
            target_label=target_label,
            error_message=error_message,
            details=details or {},
        )
    except Exception:
        pass
