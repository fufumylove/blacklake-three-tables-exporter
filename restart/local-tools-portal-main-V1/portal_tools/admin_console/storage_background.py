"""Nonblocking, process-shared storage scans with a persistent last result."""
from __future__ import annotations

import copy
import fcntl
import json
import os
import threading
import time


def _read(path):
    try:
        value = json.loads(path.read_text())
        if (isinstance(value, dict) and isinstance(value.get('snapshot'), dict)
                and isinstance(value.get('updated_at'), (int, float))
                and isinstance(value.get('retry_after', 0), (int, float))):
            return value
    except (OSError, ValueError):
        pass
    return {'snapshot': {}, 'updated_at': 0}


def _write(path, value):
    temporary = path.with_name(f'{path.name}.{os.getpid()}.tmp')
    try:
        temporary.write_text(json.dumps(value, ensure_ascii=False))
        temporary.replace(path)
    finally:
        temporary.unlink(missing_ok=True)


def _refresh(monitor, lock, path):
    try:
        snapshot = monitor.snapshot(force=True)
        _write(path, {'snapshot': snapshot, 'updated_at': time.time()})
    except Exception:
        # Preserve the last good result and throttle failures across workers.
        previous = _read(path)
        previous.update(error=True, retry_after=time.time() + 60)
        try:
            _write(path, previous)
        except OSError:
            pass
    finally:
        lock.close()


def background_snapshot(monitor, force=False):
    from .storage import _filesystem_capacity, _capacity_warning

    directory = monitor.paths.runtime_dir / 'cache' / 'storage-monitor'
    path = directory / 'snapshot.json'
    envelope = _read(path)
    result = copy.deepcopy(envelope['snapshot'])
    refreshing = False
    failed = bool(envelope.get('error'))
    stale = time.time() - float(envelope.get('updated_at', 0)) >= monitor.cache_seconds
    lock = None
    try:
        directory.mkdir(parents=True, exist_ok=True)
        lock = (directory / 'scan.lock').open('a')
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            refreshing = True
        else:
            # Re-read after locking: another worker may just have finished.
            latest = _read(path)
            if latest != envelope:
                envelope = latest
                result = copy.deepcopy(envelope['snapshot'])
                stale = time.time() - float(envelope.get('updated_at', 0)) >= monitor.cache_seconds
                failed = bool(envelope.get('error'))
            if (force or stale) and (force or time.time() >= float(envelope.get('retry_after', 0))):
                thread = threading.Thread(target=_refresh, args=(monitor, lock, path), daemon=True, name='storage-scan')
                thread.start()
                lock = None  # The background thread owns the process-shared lock.
                refreshing = True
                failed = False
    except (OSError, RuntimeError):
        failed = True
    finally:
        if lock is not None:
            lock.close()

    has_snapshot = bool(result)
    if not has_snapshot:
        data = _filesystem_capacity(monitor.paths.filesystem_path or monitor.paths.runtime_dir)
        system = _filesystem_capacity(monitor.paths.system_filesystem_path or (monitor.paths.code_dirs[0] if monitor.paths.code_dirs else monitor.paths.runtime_dir))
        result = {'runtime_total_label': '统计中…', 'upload_archive_label': '统计中…',
                  'generated_archive_label': '统计中…', 'backup_total_label': '统计中…',
                  'checked_at_label': '尚未完成', 'system_components': [], 'runtime_components': [],
                  'backup_entries': [], 'backup_roots': [],
                  'storage_split': data['device'] != system['device']}
        for prefix, capacity in (('data', data), ('system', system)):
            for key, value in capacity.items():
                if key not in {'target', 'device', 'filesystem_error'}:
                    result[f'{prefix}_{key}'] = value
            result[f'{prefix}_warning'] = _capacity_warning('数据盘' if prefix == 'data' else '系统盘', capacity['capacity_status'])
        result['overall_capacity_status_label'] = '明细统计中'
        result['overall_capacity_status_tone'] = 'neutral'
    result.update(refreshing=refreshing, has_snapshot=has_snapshot, refresh_error=failed)
    if refreshing:
        result['scan_status_label'] = '后台统计中 · 显示上次结果' if has_snapshot else '正在后台统计文件明细…'
    elif failed:
        result['scan_status_label'] = '统计失败 · 保留上次结果' if has_snapshot else '统计暂不可用，请重试'
    return result
