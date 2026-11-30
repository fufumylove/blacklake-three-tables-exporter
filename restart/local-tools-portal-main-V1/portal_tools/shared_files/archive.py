"""Build private folder downloads on the file-library data disk."""
from __future__ import annotations

from collections import defaultdict
import json
import tempfile
import zipfile

from .store import FileLibraryError, clean_name


def build_folder_archive(store, user, node_id):
    with store.connect() as db:
        access = store.snapshot(db, user)
        root = store.require(access, node_id)
        if root['kind'] != 'folder':
            raise FileLibraryError('请选择文件夹下载。')
        children = defaultdict(list)
        for node in access.nodes.values():
            children[node['parent_id']].append(node)
        selected = []
        stack = [(root, clean_name(root['name']))]
        while stack:
            node, name = stack.pop()
            if not access.views(node):
                continue
            selected.append((node, name))
            if node['kind'] == 'folder':
                for child in sorted(children[node['id']], key=lambda n: n['name'].casefold(), reverse=True):
                    # Never reveal an inaccessible folder's name or hierarchy.
                    if access.views(child):
                        stack.append((child, name + '/' + clean_name(child['name'])))

    stream = tempfile.TemporaryFile(mode='w+b', dir=store.root / 'tmp', prefix='folder-download-')
    try:
        # Store original bytes without recompressing large Office/CAD files.
        # ZIP64 supports large folders without buffering them in application RAM.
        with zipfile.ZipFile(stream, 'w', compression=zipfile.ZIP_STORED, allowZip64=True) as archive:
            for node, name in selected:
                if node['kind'] == 'folder':
                    archive.writestr(name + '/', b'')
                else:
                    path = store.path(node['blob'])
                    if not path.is_file():
                        raise FileLibraryError('文件夹内有原文件缺失，无法完整打包。请联系管理员后重试。', 409)
                    archive.write(path, name)
        # A permission change while packaging must not release stale contents.
        with store.connect(write=True) as db:
            current = store.snapshot(db, user)
            for node, _ in selected:
                updated = store.require(current, node['id'])
                if any(updated[key] != node[key] for key in ('parent_id', 'name', 'blob')):
                    raise FileLibraryError('打包期间文件夹内容发生变化，请重新下载。', 409)
            store.audit(db, user, 'download_folder', node_id,
                        json.dumps({'files': sum(n['kind'] == 'file' for n, _ in selected)}))
        size = stream.tell()
        stream.seek(0)
        return stream, root['name'] + '.zip', size
    except BaseException:
        stream.close()
        raise
