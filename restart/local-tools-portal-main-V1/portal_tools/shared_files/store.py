"""Transactional metadata; immutable, randomly named blobs live outside source."""
from __future__ import annotations

import json
import re
import sqlite3
import time
import uuid
from contextlib import contextmanager
from pathlib import Path

from .permissions import Access


class FileLibraryError(ValueError):
    def __init__(self, message, status=400):
        super().__init__(message)
        self.status = status


def clean_name(value):
    name = str(value or "").strip()
    if not name or len(name) > 200 or name in {".", ".."} or re.search(r'[\x00-\x1f\x7f/\\]', name):
        raise FileLibraryError("名称需为 1–200 个字符，不能包含路径或控制字符。")
    return name


class Store:
    def __init__(self, root):
        self.root = Path(root).resolve()
        self.db = self.root / "library.sqlite3"

    def initialize(self, departments):
        self.root.mkdir(parents=True, exist_ok=True)
        for name in ("originals", "supplements", "previews", "tmp"):
            (self.root / name).mkdir(exist_ok=True)
        with self.connect() as db:
            db.executescript("""
                CREATE TABLE IF NOT EXISTS nodes (
                    id TEXT PRIMARY KEY, parent_id TEXT REFERENCES nodes(id),
                    category TEXT NOT NULL, department TEXT NOT NULL, is_root INTEGER NOT NULL DEFAULT 0,
                    kind TEXT NOT NULL, name TEXT NOT NULL, owner_id INTEGER,
                    acl TEXT NOT NULL, blob TEXT NOT NULL DEFAULT '', size INTEGER NOT NULL DEFAULT 0,
                    digest TEXT NOT NULL DEFAULT '', created_at REAL NOT NULL, updated_at REAL NOT NULL,
                    deleted_at REAL, deleted_batch TEXT, supplement TEXT NOT NULL DEFAULT '',
                    supplement_name TEXT NOT NULL DEFAULT '', upload_token TEXT,
                    UNIQUE(owner_id, upload_token)
                );
                CREATE INDEX IF NOT EXISTS nodes_parent ON nodes(parent_id, deleted_at);
                CREATE TABLE IF NOT EXISTS department_managers (
                    department TEXT NOT NULL, user_id INTEGER NOT NULL,
                    PRIMARY KEY(department, user_id)
                );
                CREATE TABLE IF NOT EXISTS audit (
                    id INTEGER PRIMARY KEY, actor_id INTEGER NOT NULL, action TEXT NOT NULL,
                    node_id TEXT, detail TEXT NOT NULL DEFAULT '', created_at REAL NOT NULL
                );
                CREATE TABLE IF NOT EXISTS previews (
                    node_id TEXT PRIMARY KEY REFERENCES nodes(id), generation TEXT NOT NULL,
                    state TEXT NOT NULL, kind TEXT NOT NULL DEFAULT '', asset TEXT NOT NULL DEFAULT '',
                    message TEXT NOT NULL DEFAULT '', updated_at REAL NOT NULL
                );
            """)
            roots = [("public", "通用文件夹", "")] + [
                ("dept-" + d["id"], d["name"], d["id"]) for d in departments
            ]
            for category, name, department in roots:
                acl = {"mode": "custom", "all": category == "public", "departments": [department] if department else [], "users": []}
                db.execute("""INSERT OR IGNORE INTO nodes
                    (id,category,department,is_root,kind,name,acl,created_at,updated_at)
                    VALUES (?,?,?,1,'folder',?,?,?,?)""",
                    (category, category, department, name, json.dumps(acl), time.time(), time.time()))

    @contextmanager
    def connect(self, *, write=False):
        db = sqlite3.connect(self.db, timeout=20)
        db.row_factory = sqlite3.Row
        db.execute("PRAGMA foreign_keys=ON")
        try:
            if write:
                db.execute("BEGIN IMMEDIATE")
            yield db
            db.commit()
        except Exception:
            db.rollback()
            raise
        finally:
            db.close()

    def snapshot(self, db, user):
        nodes = {}
        for row in db.execute("SELECT * FROM nodes"):
            item = dict(row)
            item["acl"] = json.loads(item["acl"])
            nodes[item["id"]] = item
        managers = {(r["department"], r["user_id"]) for r in db.execute("SELECT * FROM department_managers")}
        return Access(user, nodes, managers)

    def require(self, access, node_id, *, manage=False, trash=False):
        node = access.nodes.get(str(node_id))
        if not node or (not trash and not access.active(node)):
            raise FileLibraryError("文件不存在、已删除或无权访问。", 404)
        if not (access.manages(node) if manage else access.views(node)):
            raise FileLibraryError("文件不存在、已删除或无权访问。", 404)
        return node

    def path(self, relative):
        # Storage keys, never names supplied by a browser, determine disk paths.
        if not re.fullmatch(r"(originals|supplements|previews)/[a-f0-9]{32}(\.[a-z0-9]{1,12})?", str(relative)):
            raise FileLibraryError("文件存储位置无效。", 404)
        path = self.root / relative
        if path.is_symlink() or not path.resolve().is_relative_to(self.root):
            raise FileLibraryError("文件存储位置无效。", 404)
        return path

    @staticmethod
    def audit(db, user, action, node_id=None, detail=""):
        db.execute("INSERT INTO audit(actor_id,action,node_id,detail,created_at) VALUES(?,?,?,?,?)",
                   (user["id"], action, node_id, detail, time.time()))

    @staticmethod
    def unique_name(db, parent, requested, *, exclude=""):
        names = {r[0].casefold() for r in db.execute(
            "SELECT name FROM nodes WHERE parent_id=? AND deleted_at IS NULL AND id<>?", (parent, exclude))}
        name = requested
        stem, suffix = Path(requested).stem, Path(requested).suffix
        index = 2
        while name.casefold() in names:
            name = f"{stem[:170]} ({index}){suffix}"
            index += 1
        return name

    def create(self, user, parent_id, name, *, kind="folder", blob="", size=0, digest="", token=None):
        name = clean_name(name)
        with self.connect(write=True) as db:
            access = self.snapshot(db, user)
            parent = self.require(access, parent_id)
            if parent["kind"] != "folder":
                raise FileLibraryError("请选择一个文件夹。")
            if token:
                existing = db.execute("SELECT id,digest FROM nodes WHERE owner_id=? AND upload_token=?", (user["id"], token)).fetchone()
                if existing:
                    item = self.require(access, existing["id"])
                    if existing["digest"] != digest or item["parent_id"] != parent_id or item["kind"] != kind:
                        raise FileLibraryError("这次上传的内容已变化，请重新选择文件。", 409)
                    return item["id"], False
            node_id = uuid.uuid4().hex
            name = self.unique_name(db, parent_id, name)
            db.execute("""INSERT INTO nodes(id,parent_id,category,department,kind,name,owner_id,acl,blob,size,digest,created_at,updated_at,upload_token)
                VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)""", (node_id, parent_id, parent["category"], parent["department"], kind, name,
                    user["id"], json.dumps({"mode": "inherit"}), blob, size, digest, time.time(), time.time(), token))
            if kind == "file":
                from .preview import enqueue
                enqueue(db, self.snapshot(db, user).nodes[node_id])
            self.audit(db, user, "upload" if kind == "file" else "create_folder", node_id)
            return node_id, True

    def set_acl(self, user, node_id, acl):
        with self.connect(write=True) as db:
            access = self.snapshot(db, user)
            node = self.require(access, node_id, manage=True)
            if node["category"] == "public":
                raise FileLibraryError("通用文件夹内的内容始终全员可见，请将私密文件放在部门分类。")
            if node["is_root"] and acl["mode"] == "inherit":
                raise FileLibraryError("部门分类需设置明确的查看范围。")
            db.execute("UPDATE nodes SET acl=?,updated_at=? WHERE id=?", (json.dumps(acl), time.time(), node_id))
            self.audit(db, user, "permissions", node_id, json.dumps(acl))

    def rename(self, user, node_id, name):
        name = clean_name(name)
        with self.connect(write=True) as db:
            access = self.snapshot(db, user)
            node = self.require(access, node_id, manage=True)
            if node["is_root"]:
                raise FileLibraryError("系统分类不能重命名。")
            if node["kind"] == "file" and Path(name).suffix.lower() != Path(node["name"]).suffix.lower():
                raise FileLibraryError("重命名不能更改文件格式后缀。")
            name = self.unique_name(db, node["parent_id"], name, exclude=node_id)
            db.execute("UPDATE nodes SET name=?,updated_at=? WHERE id=?", (name, time.time(), node_id))
            self.audit(db, user, "rename", node_id, name)

    def descendants(self, access, node_id):
        ids = {node_id}
        children = {}
        for n in access.nodes.values():
            children.setdefault(n["parent_id"], []).append(n["id"])
        queue = [node_id]
        while queue:
            for child in children.get(queue.pop(), []):
                if child not in ids:
                    ids.add(child)
                    queue.append(child)
        return [access.nodes[i] for i in ids]

    def delete(self, user, node_id):
        return self.batch(user, [node_id], "delete")

    def batch(self, user, node_ids, operation, parent_id=None):
        if not isinstance(operation, str) or operation not in {"move", "delete"}:
            raise FileLibraryError("操作无效。")
        if not isinstance(node_ids, list) or not 1 <= len(node_ids) <= 200 or any(
            not isinstance(i, str) or not re.fullmatch(r"[a-zA-Z0-9-]{1,80}", i) for i in node_ids
        ):
            raise FileLibraryError("请选择 1–200 个有效文件或文件夹。")
        with self.connect(write=True) as db:
            access = self.snapshot(db, user)
            selected = [self.require(access, i, manage=True) for i in dict.fromkeys(node_ids)]
            if any(n["is_root"] for n in selected):
                raise FileLibraryError("系统分类不能移动或删除。")
            selected_ids = {n["id"] for n in selected}
            roots = []
            for n in selected:
                parent = access.nodes.get(n["parent_id"])
                while parent and parent["id"] not in selected_ids:
                    parent = access.nodes.get(parent["parent_id"])
                if not parent:
                    roots.append(n)
            groups = [(n, self.descendants(access, n["id"])) for n in roots]
            targets = {n["id"]: n for _, group in groups for n in group
                       if operation == "move" or access.active(n)}
            if any(not access.manages(n) for n in targets.values()):
                raise FileLibraryError("文件夹内有他人创建的内容，请由对应管理员整理后再操作。", 403)
            now = time.time()
            if operation == "move":
                parent = self.require(access, parent_id)
                if parent["kind"] != "folder":
                    raise FileLibraryError("请选择目标文件夹。")
                if parent["id"] in targets:
                    raise FileLibraryError("不能将文件夹移入自身或其子文件夹。")
                for node, group in groups:
                    if node["parent_id"] == parent["id"]:
                        continue
                    name = self.unique_name(db, parent["id"], node["name"], exclude=node["id"])
                    db.execute("UPDATE nodes SET parent_id=?,name=?,updated_at=? WHERE id=?",
                               (parent["id"], name, now, node["id"]))
                    db.executemany("UPDATE nodes SET category=?,department=?,updated_at=? WHERE id=?",
                                   [(parent["category"], parent["department"], now, n["id"]) for n in group])
                    self.audit(db, user, "move", node["id"], json.dumps({"from": node["parent_id"], "to": parent["id"]}))
            else:
                for node, group in groups:
                    batch = uuid.uuid4().hex
                    active = [n for n in group if n["id"] in targets]
                    db.executemany("UPDATE nodes SET deleted_at=?,deleted_batch=?,updated_at=? WHERE id=?",
                                   [(now, batch, now, n["id"]) for n in active])
                    self.audit(db, user, "delete", node["id"], str(len(active)))
            return len(roots)

    def restore(self, user, node_id):
        with self.connect(write=True) as db:
            access = self.snapshot(db, user)
            node = self.require(access, node_id, manage=True, trash=True)
            if not node["deleted_at"]:
                raise FileLibraryError("该文件尚未删除。")
            parent = access.nodes.get(node["parent_id"])
            if not parent or not access.active(parent):
                raise FileLibraryError("请先恢复上级文件夹。")
            targets = [n for n in self.descendants(access, node_id) if n["deleted_batch"] == node["deleted_batch"]]
            if any(not access.manages(n) for n in targets):
                raise FileLibraryError("此文件夹中有他人内容，请由对应管理员恢复。", 403)
            for item in targets:
                name = self.unique_name(db, item["parent_id"], item["name"], exclude=item["id"])
                db.execute("UPDATE nodes SET deleted_at=NULL,deleted_batch=NULL,name=?,updated_at=? WHERE id=?", (name, time.time(), item["id"]))
                if item["kind"] == "file":
                    from .preview import enqueue
                    enqueue(db, {**item, "name": name})
            self.audit(db, user, "restore", node_id, str(len(targets)))
