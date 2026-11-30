"""Per-module ERP roles, with explicit allow lists and an audit trail."""
from pathlib import Path
from .inventory_store import initialize, _require_text, _log
from .sales_store import connect

MODULES = {'sales': '销售管理', 'purchase': '采购管理', 'production': '生产管理', 'inventory': '库存管理', 'master': '基础资料'}
ACTIONS = {'view': '查看', 'create': '制单', 'approve': '审核', 'reverse': '反审核', 'print': '打印'}


def has_usage_permission(path: Path, user_id: int | None, module: str, action: str) -> bool:
    """Logged-in members can work; approval privileges still come from roles."""
    if not isinstance(user_id, int) or user_id <= 0 or module not in MODULES or action not in ACTIONS:
        return False
    return action in {'view', 'create', 'print'} or has_permission(path, user_id, module, action)


def init_permissions(path: Path):
    initialize(path)
    with connect(path) as db:
        db.executescript('''
          CREATE TABLE IF NOT EXISTS erp_roles_v2 (id INTEGER PRIMARY KEY, name TEXT NOT NULL COLLATE NOCASE UNIQUE);
          CREATE TABLE IF NOT EXISTS erp_role_permissions_v2 (role_id INTEGER NOT NULL REFERENCES erp_roles_v2(id) ON DELETE CASCADE, module TEXT NOT NULL, action TEXT NOT NULL, PRIMARY KEY(role_id,module,action));
          CREATE TABLE IF NOT EXISTS erp_role_users_v2 (role_id INTEGER NOT NULL REFERENCES erp_roles_v2(id) ON DELETE CASCADE, user_id INTEGER NOT NULL, PRIMARY KEY(role_id,user_id));
        ''')


def has_permission(path: Path, user_id: int | None, module: str, action: str) -> bool:
    if user_id is None or module not in MODULES or action not in ACTIONS:
        return False
    init_permissions(path)
    with connect(path) as db:
        return bool(db.execute('SELECT 1 FROM erp_role_users_v2 u JOIN erp_role_permissions_v2 p ON p.role_id=u.role_id WHERE u.user_id=? AND p.module=? AND p.action=? LIMIT 1', (user_id, module, action)).fetchone())


def create_role(path: Path, *, name: str, permissions: list[tuple[str, str]], actor_id: int) -> int:
    init_permissions(path)
    if any(m not in MODULES or a not in ACTIONS for m, a in permissions):
        raise ValueError('权限无效')
    with connect(path) as db:
        db.execute('BEGIN IMMEDIATE')
        role = db.execute('INSERT INTO erp_roles_v2(name) VALUES(?)', (_require_text(name, '角色名称'),))
        db.executemany('INSERT INTO erp_role_permissions_v2(role_id,module,action) VALUES(?,?,?)', [(role.lastrowid, m, a) for m, a in sorted(set(permissions))])
        _log(db, 'role', role.lastrowid, '新增角色', actor_id)
        return role.lastrowid


def set_role_permissions(path: Path, *, role_id: int, permissions: list[tuple[str, str]], actor_id: int):
    init_permissions(path)
    if any(m not in MODULES or a not in ACTIONS for m, a in permissions):
        raise ValueError('权限无效')
    with connect(path) as db:
        db.execute('BEGIN IMMEDIATE')
        if not db.execute('SELECT 1 FROM erp_roles_v2 WHERE id=?', (role_id,)).fetchone():
            raise ValueError('角色不存在')
        db.execute('DELETE FROM erp_role_permissions_v2 WHERE role_id=?', (role_id,))
        db.executemany('INSERT INTO erp_role_permissions_v2(role_id,module,action) VALUES(?,?,?)', [(role_id, m, a) for m, a in sorted(set(permissions))])
        _log(db, 'role', role_id, '修改权限', actor_id)


def set_membership(path: Path, *, role_id: int, user_id: int, enabled: bool, actor_id: int):
    init_permissions(path)
    with connect(path) as db:
        db.execute('BEGIN IMMEDIATE')
        if not db.execute('SELECT 1 FROM erp_roles_v2 WHERE id=?', (role_id,)).fetchone():
            raise ValueError('角色不存在')
        if enabled:
            db.execute('INSERT OR IGNORE INTO erp_role_users_v2(role_id,user_id) VALUES(?,?)', (role_id, user_id))
        else:
            db.execute('DELETE FROM erp_role_users_v2 WHERE role_id=? AND user_id=?', (role_id, user_id))
        _log(db, 'role', role_id, ('添加成员:' if enabled else '移除成员:') + str(user_id), actor_id)
