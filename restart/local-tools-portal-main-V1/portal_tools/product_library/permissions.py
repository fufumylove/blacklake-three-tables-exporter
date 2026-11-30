"""Permission helpers for product-library maintenance access."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Callable


@dataclass(frozen=True)
class ProductLibraryPermissionDeps:
    ensure_db: Callable[[], Path]
    list_editor_permissions: Callable[[Path], dict[int, dict[str, object]]]
    is_admin: Callable[[dict[str, object] | None], bool]
    current_user: Callable[[], dict[str, object] | None]


def product_library_can_edit(
    deps: ProductLibraryPermissionDeps,
    user: dict[str, object] | None = None,
) -> bool:
    target_user = user if user is not None else deps.current_user()
    if not target_user:
        return False
    if deps.is_admin(target_user):
        return True
    user_id = target_user.get("id")
    try:
        user_id_int = int(user_id)
    except (TypeError, ValueError):
        return False
    permissions = deps.list_editor_permissions(deps.ensure_db())
    return bool(permissions.get(user_id_int, {}).get("can_edit"))


def product_library_editor_map(deps: ProductLibraryPermissionDeps) -> dict[int, bool]:
    permissions = deps.list_editor_permissions(deps.ensure_db())
    return {user_id: bool(item.get("can_edit")) for user_id, item in permissions.items()}
