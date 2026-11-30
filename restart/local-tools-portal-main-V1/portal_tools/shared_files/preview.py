"""Durable preview queue. Parsing lifetime is independent of browser requests."""
from __future__ import annotations

import fcntl
import hashlib
import os
import subprocess
import sys
import threading
import time
from pathlib import Path

from .store import FileLibraryError, Store

OFFICE = {".doc", ".docx", ".xls", ".xlsx", ".ppt", ".pptx", ".odt", ".ods", ".odp", ".rtf"}
IMAGES = {".jpg", ".jpeg", ".png", ".gif", ".webp", ".bmp", ".tif", ".tiff"}
TEXT = {".txt", ".csv", ".tsv", ".md", ".json", ".log", ".xml"}
MEDIA = {".mp3": "audio", ".wav": "audio", ".ogg": "audio", ".m4a": "audio", ".mp4": "video", ".webm": "video", ".ogv": "video"}
MODELS = {".3dm": "rhino-scene", ".stp": "step-scene", ".step": "step-scene", ".glb": "glb"}
DIRECT_KINDS = {"audio", "video"}


def source(node):
    return node["supplement"] or node["blob"]


def generation(node):
    return hashlib.sha256((source(node) + ":preview-v2").encode()).hexdigest()


def kind_for(node):
    suffix = Path(node["supplement_name"] or node["name"]).suffix.lower()
    if suffix in {".pdf", ".ai"} or suffix in OFFICE:
        return "pdf"
    if suffix in IMAGES:
        return "image"
    if suffix in TEXT:
        return "text"
    return MEDIA.get(suffix) or MODELS.get(suffix) or "unsupported"


def enqueue(db, node, *, retry=False):
    """Run inside the upload transaction so a saved file always has its job."""
    kind = kind_for(node)
    if kind in DIRECT_KINDS or kind == "unsupported":
        return
    fingerprint = generation(node)
    row = db.execute("SELECT * FROM previews WHERE node_id=?", (node["id"],)).fetchone()
    if row and row["generation"] == fingerprint and (row["state"] != "failed" or not retry):
        return
    db.execute("""INSERT INTO previews(node_id,generation,state,kind,updated_at) VALUES(?,?,'queued',?,?)
        ON CONFLICT(node_id) DO UPDATE SET generation=excluded.generation,state='queued',
        kind=excluded.kind,asset='',message='',updated_at=excluded.updated_at""",
        (node["id"], fingerprint, kind, time.time()))


class PreviewService:
    def __init__(self, store: Store):
        self.store = store

    def status(self, node, records=None):
        kind = kind_for(node)
        if kind in DIRECT_KINDS:
            return {"state": "ready", "kind": kind, "message": ""}
        if kind == "unsupported":
            return {"state": "unsupported", "kind": kind, "message": "此格式暂不支持网页预览，可下载原文件。"}
        if records is None:
            with self.store.connect() as db:
                row = db.execute("SELECT * FROM previews WHERE node_id=?", (node["id"],)).fetchone()
        else:
            row = records.get(node["id"])
        if not row or row["generation"] != generation(node):
            return {"state": "idle", "kind": kind, "message": "等待加入后台解析，原文件可直接下载。"}
        result = dict(row)
        # Elapsed time is never evidence of failure. Large jobs may take hours.
        if result["state"] == "queued":
            result["message"] = "等待后台解析，可离开页面继续工作。"
        elif result["state"] == "running":
            result["message"] = "正在后台解析，不设解析时长限制。可离开页面，完成后回来查看。"
        if result["state"] == "ready" and not self.store.path(result["asset"]).is_file():
            result.update(state="failed", message="预览文件缺失，请重新生成。")
        return result

    def ensure_worker(self):
        """Wake a detached queue consumer only when no consumer holds its lease."""
        with self.store.connect() as db:
            if not db.execute("SELECT 1 FROM previews WHERE state IN ('queued','running') LIMIT 1").fetchone():
                return
        lock_path = self.store.root / "tmp" / "conversion.lock"
        with os.fdopen(os.open(lock_path, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600), "w") as lock:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                return
        env = dict(os.environ, TMPDIR=str(self.store.root / "tmp"), SQLITE_TMPDIR=str(self.store.root / "tmp"), PYTHONDONTWRITEBYTECODE="1")
        try:
            process = subprocess.Popen(
                [sys.executable, "-m", "portal_tools.shared_files.preview_worker", "--queue", str(self.store.root)],
                cwd=Path(__file__).resolve().parents[2], env=env, stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True,
            )
            threading.Thread(target=process.wait, daemon=True).start()
        except OSError:
            # The upload is already safely committed; leave it queued for recovery.
            return

    def request(self, user, node_id, *, retry=False):
        with self.store.connect(write=True) as db:
            node = self.store.require(self.store.snapshot(db, user), node_id)
            if node["kind"] != "file":
                raise FileLibraryError("文件夹不需要生成预览。")
            status = self.status(node)
            if retry and status["state"] == "failed":
                db.execute("DELETE FROM previews WHERE node_id=?", (node_id,))
            enqueue(db, node, retry=retry)
        self.ensure_worker()
        return self.status(node)

    def asset(self, node):
        status = self.status(node)
        if status["state"] != "ready":
            raise FileLibraryError(status.get("message") or "预览尚未准备完成。", 409)
        relative = status.get("asset") or source(node)
        path = self.store.path(relative)
        if not path.is_file():
            raise FileLibraryError("文件缺失，请联系管理员。", 404)
        return path, status["kind"]
