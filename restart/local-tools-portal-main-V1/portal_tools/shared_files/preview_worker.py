"""One supervised-by-state conversion process, serialized across web workers."""
from __future__ import annotations

import fcntl
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
import uuid
from pathlib import Path

from .preview import IMAGES, OFFICE, TEXT, generation, kind_for, source
from .store import FileLibraryError, Store


def convert(store, node):
    from PIL import Image, ImageOps
    from pypdf import PdfReader, PdfWriter

    def safe_pdf(input_path, output_path):
        reader = PdfReader(input_path)
        if reader.is_encrypted or not reader.pages:
            raise FileLibraryError("PDF 已加密或没有可预览页面，请补充可读取的 PDF。")
        writer = PdfWriter()
        for page in reader.pages:
            writer.add_page(page, excluded_keys=["/Annots", "/AA"])
        with output_path.open("wb") as stream:
            writer.write(stream)
        writer.close()
        reader.close()

    original = store.path(source(node))
    suffix = Path(node["supplement_name"] or node["name"]).suffix.lower()
    kind = kind_for(node)
    target = store.path("previews/" + uuid.uuid4().hex + {"pdf": ".pdf", "image": ".png", "text": ".txt", "rhino-scene": ".json", "step-scene": ".json", "glb": ".glb"}[kind])
    try:
        if kind in {"rhino-scene", "step-scene", "glb"}:
            root = Path(__file__).resolve().parents[2]
            try:
                if (root / ".node-version").is_file():
                    from deploy.runtime_versions import resolve_runtime
                    node_binary = resolve_runtime(root, "node")
                else:
                    # Existing production releases use the server's Node 20+.
                    # Do not require an unrelated runtime migration to preview CAD.
                    node_binary = shutil.which("node")
                    if not node_binary:
                        raise RuntimeError("Missing Node")
                    version = subprocess.check_output([node_binary, "--version"], text=True, timeout=15).strip()
                    if int(version.lstrip("v").split(".")[0]) < 20:
                        raise RuntimeError("Node 20 or newer required")
            except (RuntimeError, OSError, ValueError, subprocess.SubprocessError):
                raise FileLibraryError("三维后台解析组件未就绪，请联系管理员；原文件仍可下载。")
            with tempfile.TemporaryDirectory(prefix="model-", dir=store.root / "tmp") as directory:
                result_path = Path(directory) / "result.json"
                completed = subprocess.run([
                    str(node_binary), str(Path(__file__).with_name("model_parser.cjs")),
                    kind, str(original), str(target), str(result_path)
                ], stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, check=False)
                result = json.loads(result_path.read_text()) if result_path.is_file() else {}
                if completed.returncode or not result.get("ok") or not target.is_file():
                    raise FileLibraryError(result.get("message") or "三维解析进程中断，可能文件损坏或服务器资源不足，请重试或补充 GLB 预览。")
                return str(target.relative_to(store.root)), kind, result.get("message", "")
        elif suffix in OFFICE:
            from processors.purchase_dispatch import office_converter_candidates
            converters = office_converter_candidates()
            if not converters:
                raise FileLibraryError("服务器尚未配置办公文件转换组件，请联系管理员；原文件仍可下载。")
            with tempfile.TemporaryDirectory(prefix="office-", dir=store.root / "tmp") as directory:
                work = Path(directory)
                staged = work / ("document" + suffix)
                shutil.copyfile(original, staged)
                profile = work / "profile"
                (profile / "user").mkdir(parents=True)
                (profile / "user" / "registrymodifications.xcu").write_text(
                    '<?xml version="1.0"?><oor:items xmlns:oor="http://openoffice.org/2001/registry">'
                    '<item oor:path="/org.openoffice.Office.Common/Security/Scripting"><prop oor:name="MacroSecurityLevel" oor:op="fuse"><value>3</value></prop></item>'
                    '<item oor:path="/org.openoffice.Office.Common/Load"><prop oor:name="UpdateDocMode" oor:op="fuse"><value>0</value></prop></item></oor:items>', encoding="utf-8")
                completed = subprocess.run([
                    converters[0], f"-env:UserInstallation={profile.as_uri()}", "--headless", "--nologo",
                    "--nofirststartwizard", "--norestore", "--convert-to", "pdf", "--outdir", str(work), str(staged)
                ], stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, check=False)
                pdf = work / "document.pdf"
                if completed.returncode or not pdf.is_file():
                    raise FileLibraryError("办公文件转换失败，可能已加密、损坏或格式不兼容；可下载后检查并重试。")
                safe_pdf(pdf, target)
        elif suffix in {".pdf", ".ai"}:
            with original.open("rb") as stream:
                has_pdf = b"%PDF-" in stream.read(4096)
            if not has_pdf:
                message = "此 AI 文件未包含 PDF 兼容内容，请补充 PDF 预览。" if suffix == ".ai" else "文件不是有效的 PDF。"
                raise FileLibraryError(message)
            # Only page contents are copied: no document scripts, actions or attachments.
            safe_pdf(original, target)
        elif suffix in IMAGES:
            with Image.open(original) as img:
                if img.width * img.height > 40_000_000:
                    raise FileLibraryError("图片尺寸超过网页预览能力，请下载原文件查看。")
                img.seek(0)
                img = ImageOps.exif_transpose(img)
                img.thumbnail((6000, 6000))
                img.convert("RGBA").save(target, "PNG")
        elif suffix in TEXT:
            with original.open("rb") as stream:
                payload = stream.read(2 * 1024 * 1024 + 1)
            truncated = len(payload) > 2 * 1024 * 1024
            payload = payload[:2 * 1024 * 1024]
            content = None
            for encoding in ("utf-8-sig", "gb18030", "utf-16"):
                try:
                    content = payload.decode(encoding)
                    break
                except UnicodeError:
                    continue
            if content is None:
                content = payload.decode("utf-8", errors="replace")
            if truncated:
                content += "\n\n【预览仅展示前 2 MB 内容，请下载原文件查看完整内容。】"
            target.write_text(content, encoding="utf-8")
        message = "图片预览展示第一帧／第一页。" if suffix in {".gif", ".tif", ".tiff"} else ""
        return str(target.relative_to(store.root)), kind, message
    except Exception:
        target.unlink(missing_ok=True)
        raise


def run(root, node_id, job_generation):
    """One conversion subprocess; the queue consumer owns scheduling and the lease."""
    store = Store(root)
    try:
        with store.connect(write=True) as db:
            access = store.snapshot(db, None)
            node = access.nodes.get(node_id)
            row = db.execute("SELECT * FROM previews WHERE node_id=?", (node_id,)).fetchone()
            if not node or not access.active(node) or generation(node) != job_generation or not row or row["generation"] != job_generation:
                db.execute("DELETE FROM previews WHERE node_id=? AND generation=?", (node_id, job_generation))
                return
            if row["state"] != "queued":
                return
            db.execute("UPDATE previews SET state='running',updated_at=? WHERE node_id=?", (time.time(), node_id))
        asset, kind, message = convert(store, node)
        with store.connect(write=True) as db:
            current = store.snapshot(db, None)
            updated = current.nodes.get(node_id)
            if not updated or not current.active(updated) or generation(updated) != job_generation:
                store.path(asset).unlink(missing_ok=True)
                db.execute("DELETE FROM previews WHERE node_id=? AND generation=?", (node_id, job_generation))
                return
            changed = db.execute("UPDATE previews SET state='ready',kind=?,asset=?,message=?,updated_at=? WHERE node_id=? AND generation=? AND state='running'",
                       (kind, asset, message, time.time(), node_id, job_generation)).rowcount
            if not changed:
                store.path(asset).unlink(missing_ok=True)
    except Exception as exc:
        message = str(exc) if isinstance(exc, FileLibraryError) else "无法读取文件，可能已损坏、加密或超出预览能力；请下载检查或补充预览文件。"
        with store.connect(write=True) as db:
            db.execute("UPDATE previews SET state='failed',message=?,updated_at=? WHERE node_id=? AND generation=?",
                       (message, time.time(), node_id, job_generation))


def drain(root):
    store = Store(root)
    lock_path = store.root / "tmp" / "conversion.lock"
    with os.fdopen(os.open(lock_path, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600), "w") as lock:
        while True:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                return
            # Owning this lock proves there is no surviving conversion. Recover
            # interrupted jobs regardless of their age; never expire a live job.
            with store.connect(write=True) as db:
                db.execute("UPDATE previews SET state='queued' WHERE state='running'")
            while True:
                with store.connect() as db:
                    row = db.execute("SELECT node_id,generation FROM previews WHERE state='queued' ORDER BY updated_at,node_id LIMIT 1").fetchone()
                if row is None:
                    break
                try:
                    process = subprocess.Popen(
                        [sys.executable, "-m", "portal_tools.shared_files.preview_worker", str(store.root), row["node_id"], row["generation"]],
                        stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                        pass_fds=(lock.fileno(),),
                    )
                    code = process.wait()  # No parsing or queue timeout.
                except OSError:
                    code = -1
                if code:
                    with store.connect(write=True) as db:
                        db.execute("UPDATE previews SET state='failed',message=?,updated_at=? WHERE node_id=? AND generation=? AND state IN ('queued','running')",
                                   ("后台解析进程中断，请重试；原文件已安全保存。", time.time(), row["node_id"], row["generation"]))
            fcntl.flock(lock, fcntl.LOCK_UN)
            # Close the enqueue-versus-exit race: work committed before unlock
            # is seen here; work committed after this check starts a new consumer.
            with store.connect() as db:
                if not db.execute("SELECT 1 FROM previews WHERE state='queued' LIMIT 1").fetchone():
                    return


if __name__ == "__main__":
    if sys.argv[1] == "--queue":
        drain(sys.argv[2])
    else:
        run(*sys.argv[1:4])
