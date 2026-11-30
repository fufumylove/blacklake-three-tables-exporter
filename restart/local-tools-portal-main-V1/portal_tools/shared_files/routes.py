"""Authenticated file-library endpoints; no public or static business files."""
from __future__ import annotations

import hashlib
import hmac
import json
import mimetypes
import os
import re
import sqlite3
import tempfile
import time
import uuid
from pathlib import Path

from flask import Blueprint, current_app, jsonify, render_template, request, send_file, url_for
from werkzeug.exceptions import RequestEntityTooLarge

from .permissions import admin, internal
from .archive import build_folder_archive
from .preview import PreviewService, enqueue, kind_for
from .store import FileLibraryError, Store, clean_name


def create_blueprint(*, store: Store, current_user, users, departments, context, csrf_token, max_upload_bytes):
    bp = Blueprint("shared_files", __name__, url_prefix="/shared-files")
    preview = PreviewService(store)
    department_ids = {d["id"] for d in departments}

    def employees():
        return [u for u in users() if internal(u)]

    def body():
        payload = request.get_json(silent=True)
        if not isinstance(payload, dict):
            raise FileLibraryError("请求内容无效，请刷新后重试。")
        return payload

    def read_node(node_id, *, manage=False):
        with store.connect() as db:
            access = store.snapshot(db, current_user())
            return store.require(access, node_id, manage=manage)

    @bp.before_request
    def guard():
        if not internal(current_user()):
            raise FileLibraryError("共享文件库仅向已登录的正式员工开放。", 403)
        if request.method not in {"GET", "HEAD", "OPTIONS"}:
            supplied = request.headers.get("X-CSRF-Token") or request.form.get("csrf_token", "")
            if not supplied or not hmac.compare_digest(str(supplied).encode(), csrf_token().encode()):
                raise FileLibraryError("页面已过期，请刷新后重试。", 403)

    @bp.after_request
    def private_response(response):
        response.headers["Cache-Control"] = "private, no-store, max-age=0"
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["Referrer-Policy"] = "same-origin"
        response.headers["X-Frame-Options"] = "SAMEORIGIN"
        # Never execute uploaded HTML/SVG; frame content also has its own CSP.
        if request.endpoint == "shared_files.download":
            response.headers["Content-Security-Policy"] = "sandbox; default-src 'none'"
        return response

    @bp.errorhandler(FileLibraryError)
    def expected_error(exc):
        if "/api/" in request.path:
            return jsonify(ok=False, message=str(exc)), exc.status
        return render_template("shared_files.html", **context(), shared_error=str(exc), shared_csrf=csrf_token(), shared_node=None), exc.status

    @bp.errorhandler(RequestEntityTooLarge)
    def too_large(_exc):
        return jsonify(ok=False, message=f"文件超过站点上传上限（{max_upload_bytes // 1024 // 1024} MB）。"), 413

    @bp.errorhandler(OSError)
    @bp.errorhandler(sqlite3.Error)
    def storage_error(exc):
        current_app.logger.exception("Shared file storage operation failed")
        message = "文件保存或读取失败，存储空间不足或服务暂不可用。请稍后重试；仍失败时联系管理员。"
        return expected_error(FileLibraryError(message, 503))

    def serialized(node, access, names, preview_records=None):
        status = preview.status(node, preview_records) if node["kind"] == "file" else None
        return {
            "id": node["id"], "parent_id": node["parent_id"], "category": node["category"],
            "name": node["name"], "kind": node["kind"], "size": node["size"], "is_root": bool(node["is_root"]),
            "owner": names.get(node["owner_id"], "已停用员工" if node["owner_id"] else "系统"),
            "created_at": node["created_at"], "updated_at": node["updated_at"],
            "preview": {k: status.get(k, "") for k in ("state", "message")} if status else None,
            "can_manage": access.manages(node), "deleted": bool(node["deleted_at"]),
            "can_upload": node["kind"] == "folder" and access.views(node),
            "acl": node["acl"], "effective_acl": access.effective_acl(node),
            "detail_url": url_for("shared_files.detail", node_id=node["id"]),
            "download_url": url_for("shared_files.download", node_id=node["id"]),
        }

    @bp.get("")
    def home():
        return render_template("shared_files.html", **context(), shared_error="", shared_csrf=csrf_token(), shared_node=None)

    @bp.get("/files/<node_id>")
    def detail(node_id):
        node = read_node(node_id)
        if node["kind"] != "file":
            raise FileLibraryError("请选择文件进行预览。")
        with store.connect() as db:
            access = store.snapshot(db, current_user())
            node = store.require(access, node_id)
            names = {u["id"]: u.get("display_name") or u["username"] for u in employees()}
            public_node = serialized(node, access, names)
            public_node["preview_kind"] = kind_for(node)
            public_node["supplement_name"] = node["supplement_name"]
            parent = access.nodes.get(node["parent_id"])
            if parent and access.views(parent):
                public_node["back_url"] = url_for("shared_files.home", view="folder", folder=parent["id"])
                public_node["back_label"] = "返回上一层"
            else:
                public_node["back_url"] = url_for("shared_files.home", view="shared")
                public_node["back_label"] = "返回分享给我"
        return render_template("shared_files.html", **context(), shared_error="", shared_csrf=csrf_token(), shared_node=public_node)

    @bp.get("/api/entries")
    def entries():
        preview.ensure_worker()
        user = current_user()
        with store.connect() as db:
            access = store.snapshot(db, user)
            preview_records = {r["node_id"]: dict(r) for r in db.execute("SELECT * FROM previews")}
            directory = employees()
            names = {u["id"]: u.get("display_name") or u["username"] for u in directory}
            roots = [n for n in access.nodes.values() if n["is_root"] and access.active(n)]
            view = request.args.get("view", "folder")
            if view not in {"folder", "shared", "mine", "trash"}:
                raise FileLibraryError("列表类型无效。")
            query = request.args.get("q", "").strip().casefold()[:200]
            folder = None
            breadcrumbs = []
            if view == "folder":
                folder_id = request.args.get("folder") or "public"
                folder = next((n for n in roots if n["id"] == folder_id), None)
                if folder is None:
                    folder = store.require(access, folder_id)
                if folder["kind"] != "folder":
                    raise FileLibraryError("请选择文件夹。")
                crumb = folder
                while crumb and (crumb["is_root"] or access.views(crumb)):
                    breadcrumbs.append({"id": crumb["id"], "name": crumb["name"]})
                    crumb = access.nodes.get(crumb["parent_id"])
                breadcrumbs.reverse()
            selected = []
            for node in access.nodes.values():
                if node["is_root"]:
                    continue
                if view == "trash":
                    included = bool(node["deleted_at"]) and access.manages(node)
                else:
                    included = access.views(node)
                    if not query and view == "folder":
                        included = included and node["parent_id"] == folder["id"]
                    elif view == "mine":
                        included = included and node["owner_id"] == user["id"]
                    elif view == "shared":
                        acl = access.effective_acl(node)
                        included = included and node["owner_id"] != user["id"] and node["category"] != "public" and (
                            node["department"] != user.get("department_id") or user["id"] in acl["users"])
                if included and (not query or query in node["name"].casefold()):
                    selected.append(node)
            selected.sort(key=lambda n: (n["kind"] != "folder", -n["updated_at"], n["name"].casefold()))
            try:
                page = max(1, int(request.args.get("page", 1)))
            except ValueError:
                raise FileLibraryError("页码无效。")
            total = len(selected)
            page = min(page, max(1, (total + 39) // 40))
            manager_rows = [{"department": d, "user_id": u} for d, u in sorted(access.managers)] if admin(user) else []
            # Department names are a directory; showing them grants no content or write access.
            folder_data = serialized(folder, access, names) if folder and access.views(folder) else (
                {"id": folder["id"], "name": folder["name"], "category": folder["category"],
                 "can_manage": False, "can_upload": False} if folder else None)
            return jsonify(ok=True, items=[serialized(n, access, names, preview_records) for n in selected[(page-1)*40:page*40]],
                           roots=[{"id": n["id"], "name": n["name"]} for n in roots], breadcrumbs=breadcrumbs,
                           folder=folder_data,
                           total=total, page=page, pages=max(1, (total+39)//40), is_admin=admin(user), managers=manager_rows,
                           departments=departments,
                           employees=[{"id": u["id"], "name": names[u["id"]], "department": u.get("department_id", "")} for u in directory])

    @bp.post("/api/folders")
    def create_folder():
        data = body()
        token = data.get("upload_token")
        if token is not None and (not isinstance(token, str) or not re.fullmatch(r"[a-f0-9-]{32,36}", token)):
            raise FileLibraryError("上传标识无效，请重新选择文件夹。")
        name = clean_name(data.get("name"))
        digest = hashlib.sha256(name.encode()).hexdigest() if token else ""
        node_id, _ = store.create(current_user(), data.get("parent_id"), name, token=token, digest=digest)
        return jsonify(ok=True, id=node_id), 201

    def save_upload(upload, area):
        if not upload or not upload.filename:
            raise FileLibraryError("请先选择文件。")
        name = clean_name(upload.filename)
        suffix = Path(name).suffix.lower()
        storage_suffix = suffix if re.fullmatch(r"\.[a-z0-9]{1,12}", suffix) else ""
        relative = area + "/" + uuid.uuid4().hex + storage_suffix
        destination = store.path(relative)
        fd, temporary = tempfile.mkstemp(prefix="upload-", dir=store.root / "tmp")
        size = 0
        digest = hashlib.sha256()
        try:
            with os.fdopen(fd, "wb") as output:
                while chunk := upload.stream.read(1024 * 1024):
                    size += len(chunk)
                    if size > max_upload_bytes:
                        raise RequestEntityTooLarge()
                    digest.update(chunk)
                    output.write(chunk)
                output.flush()
                os.fsync(output.fileno())
            os.replace(temporary, destination)
            return name, relative, size, digest.hexdigest()
        finally:
            Path(temporary).unlink(missing_ok=True)

    @bp.post("/api/upload")
    def upload():
        parent = request.form.get("parent_id", "")
        read_node(parent)  # Reject denied uploads before copying any bytes.
        token = request.form.get("upload_token", "")
        if not re.fullmatch(r"[a-f0-9-]{32,36}", token):
            raise FileLibraryError("上传标识无效，请刷新后重新选择文件。")
        name, blob, size, digest = save_upload(request.files.get("file"), "originals")
        keep = False
        try:
            node_id, keep = store.create(current_user(), parent, name, kind="file", blob=blob, size=size, digest=digest, token=token)
            preview.ensure_worker()
            status = preview.status(read_node(node_id))
            return jsonify(ok=True, id=node_id, preview={k: status.get(k, "") for k in ("state", "message")}), 201 if keep else 200
        finally:
            if not keep:
                store.path(blob).unlink(missing_ok=True)

    @bp.post("/api/nodes/<node_id>/permissions")
    def permissions(node_id):
        data = body()
        mode = data.get("mode")
        if mode not in {"inherit", "custom"}:
            raise FileLibraryError("请选择继承权限或自定义权限。")
        acl = {"mode": mode}
        if mode == "custom":
            deps, people = data.get("departments", []), data.get("users", [])
            if not isinstance(deps, list) or not isinstance(people, list) or not isinstance(data.get("all", False), bool):
                raise FileLibraryError("查看范围格式无效。")
            valid_users = {u["id"] for u in employees()}
            if any(not isinstance(d, str) or d not in department_ids for d in deps) or any(type(u) is not int or u not in valid_users for u in people):
                raise FileLibraryError("查看范围中有无效部门或已停用员工，请刷新后重选。")
            acl.update(all=data.get("all", False), departments=sorted(set(deps)), users=sorted(set(people)))
        store.set_acl(current_user(), node_id, acl)
        return jsonify(ok=True)

    @bp.post("/api/nodes/<node_id>/rename")
    def rename(node_id):
        store.rename(current_user(), node_id, body().get("name"))
        return jsonify(ok=True)

    @bp.post("/api/nodes/<node_id>/delete")
    def delete(node_id):
        store.delete(current_user(), node_id)
        return jsonify(ok=True)

    @bp.get("/api/move-folders")
    def move_folders():
        with store.connect() as db:
            access = store.snapshot(db, current_user())
            folders = []
            for n in access.nodes.values():
                if n["kind"] != "folder" or not access.views(n):
                    continue
                parts = [n["name"]]
                parent = access.nodes.get(n["parent_id"])
                while parent and access.views(parent):
                    parts.insert(0, parent["name"])
                    parent = access.nodes.get(parent["parent_id"])
                folders.append({"id": n["id"], "name": " / ".join(parts), "category": n["category"]})
            return jsonify(ok=True, folders=sorted(folders, key=lambda n: n["name"]))

    @bp.post("/api/batch")
    def batch():
        data = body()
        count = store.batch(current_user(), data.get("ids"), data.get("operation"), data.get("parent_id"))
        return jsonify(ok=True, count=count)

    @bp.post("/api/nodes/<node_id>/restore")
    def restore(node_id):
        store.restore(current_user(), node_id)
        preview.ensure_worker()
        return jsonify(ok=True)

    @bp.post("/api/managers")
    def managers():
        user = current_user()
        if not admin(user):
            raise FileLibraryError("只有总管理员可以设置部门管理员。", 403)
        data = body()
        department, user_id, enabled = data.get("department"), data.get("user_id"), data.get("enabled")
        if not isinstance(department, str) or department not in department_ids or type(user_id) is not int or type(enabled) is not bool:
            raise FileLibraryError("部门管理员设置无效。")
        if enabled and user_id not in {u["id"] for u in employees()}:
            raise FileLibraryError("请选择有效的正式员工。")
        with store.connect(write=True) as db:
            if enabled:
                db.execute("INSERT OR IGNORE INTO department_managers(department,user_id) VALUES(?,?)", (department, user_id))
            else:
                db.execute("DELETE FROM department_managers WHERE department=? AND user_id=?", (department, user_id))
            store.audit(db, user, "department_manager", detail=json.dumps(data, ensure_ascii=False))
        return jsonify(ok=True)

    @bp.get("/files/<node_id>/download")
    def download(node_id):
        node = read_node(node_id)
        if node["kind"] == "folder":
            stream, name, size = build_folder_archive(store, current_user(), node_id)
            try:
                response = send_file(stream, as_attachment=True, download_name=name,
                                     mimetype="application/zip", conditional=False, etag=False, max_age=0)
                response.content_length = size
                response.call_on_close(stream.close)
                return response
            except BaseException:
                stream.close()
                raise
        path = store.path(node["blob"])
        if not path.is_file():
            raise FileLibraryError("原文件缺失，请联系管理员。", 404)
        with store.connect(write=True) as db:
            store.require(store.snapshot(db, current_user()), node_id)
            store.audit(db, current_user(), "download", node_id)
        return send_file(path, as_attachment=True, download_name=node["name"], mimetype="application/octet-stream", conditional=True, etag=False, max_age=0)

    @bp.get("/api/files/<node_id>/preview")
    def preview_status(node_id):
        preview.ensure_worker()
        node = read_node(node_id)
        status = preview.status(node)
        # Never expose internal storage paths, fingerprints or job metadata.
        result = {k: status.get(k, "") for k in ("state", "kind", "message")}
        if result["state"] == "ready":
            result["url"] = url_for("shared_files.preview_asset", node_id=node_id)
        return jsonify(ok=True, **result)

    @bp.post("/api/files/<node_id>/preview")
    def start_preview(node_id):
        preview.request(current_user(), node_id, retry=body().get("retry") is True)
        return preview_status(node_id)

    @bp.get("/files/<node_id>/preview-content")
    def preview_asset(node_id):
        node = read_node(node_id)
        path, kind = preview.asset(node)
        mimetype = {"pdf": "application/pdf", "image": "image/png", "text": "text/plain; charset=utf-8", "rhino-scene": "application/json", "step-scene": "application/json", "glb": "model/gltf-binary"}.get(kind)
        if not mimetype:
            mimetype = mimetypes.guess_type(node["supplement_name"] or node["name"])[0] or "application/octet-stream"
        response = send_file(path, mimetype=mimetype, conditional=True, etag=False, max_age=0)
        response.headers["Content-Security-Policy"] = "sandbox; default-src 'none'"
        return response

    @bp.post("/api/files/<node_id>/supplement")
    def supplement(node_id):
        node = read_node(node_id, manage=True)
        original_suffix = Path(node["name"]).suffix.lower()
        allowed = ".pdf" if original_suffix == ".ai" else ".glb" if original_suffix in {".3dm", ".stp", ".step"} else ""
        upload = request.files.get("file")
        if not allowed or not upload or Path(upload.filename or "").suffix.lower() != allowed:
            raise FileLibraryError("AI 文件请补充 PDF；3DM、STP 文件请补充 GLB 预览。")
        name, relative, size, _ = save_upload(upload, "supplements")
        keep = False
        try:
            with store.path(relative).open("rb") as handle:
                head = handle.read(4096)
            if (allowed == ".pdf" and b"%PDF-" not in head) or (allowed == ".glb" and (head[:4] != b"glTF" or len(head) < 12 or int.from_bytes(head[4:8], "little") != 2 or int.from_bytes(head[8:12], "little") != size)):
                raise FileLibraryError("补充文件内容与格式不符，请选择有效的 PDF 或 GLB。")
            with store.connect(write=True) as db:
                store.require(store.snapshot(db, current_user()), node_id, manage=True)
                db.execute("UPDATE nodes SET supplement=?,supplement_name=?,updated_at=? WHERE id=?", (relative, name, time.time(), node_id))
                db.execute("DELETE FROM previews WHERE node_id=?", (node_id,))
                enqueue(db, store.snapshot(db, current_user()).nodes[node_id])
                store.audit(db, current_user(), "supplement", node_id)
            keep = True
        finally:
            if not keep:
                store.path(relative).unlink(missing_ok=True)
        preview.ensure_worker()
        return jsonify(ok=True)

    @bp.post("/api/files/<node_id>/supplement/remove")
    def remove_supplement(node_id):
        with store.connect(write=True) as db:
            store.require(store.snapshot(db, current_user()), node_id, manage=True)
            db.execute("UPDATE nodes SET supplement='',supplement_name='',updated_at=? WHERE id=?", (time.time(), node_id))
            db.execute("DELETE FROM previews WHERE node_id=?", (node_id,))
            enqueue(db, store.snapshot(db, current_user()).nodes[node_id])
            store.audit(db, current_user(), "remove_supplement", node_id)
        preview.ensure_worker()
        return jsonify(ok=True)

    return bp
