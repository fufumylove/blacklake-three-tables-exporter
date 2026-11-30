#!/usr/bin/env python3
"""Keep releases from the last three weekdays, plus the active version.

The historical filename is retained for existing deployment callers. Default is
read-only. --apply shares the promotion lock and never creates new archives.
"""
from __future__ import annotations

import argparse
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo
import json
import os
import re
import shutil
import stat
import subprocess
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from deploy.secure_deploy_lock import _acquire, _validate_inherited
from portal_tools.runtime_storage import CANONICAL_RUNTIME, require_data_mount

RELEASE_ROOT = Path('/opt/local-tools-portal.releases')
APP_LINK = Path('/opt/local-tools-portal')
ARCHIVE_ROOT = CANONICAL_RUNTIME / 'system-archives'
LEGACY_ARCHIVE_ROOT = CANONICAL_RUNTIME / 'ops-backups/legacy-system-files'
LOCK_PATH = '/run/lock/local-tools-portal.deploy.lock'
SERVER_TIMEZONE = ZoneInfo('Asia/Shanghai')
VERSION_PATTERN = re.compile(r'(?:legacy-)?[0-9]{8,14}[-A-Za-z0-9_.]*')


def version_time(name: str) -> datetime:
    # Release IDs are deployment time in Asia/Shanghai. Directory repair mtimes
    # do not create a new version or extend its retention window.
    match = re.match(r'(?:legacy-)?([0-9]{8,14})(?:[-_]([0-9]{6})(?:-|$))?', name)
    if not match or not VERSION_PATTERN.fullmatch(name):
        raise RuntimeError('invalid release version')
    stamp = match.group(1)
    if len(stamp) == 8 and match.group(2):
        stamp += match.group(2)
    if len(stamp) not in {8, 10, 12, 14}:
        raise RuntimeError('invalid release timestamp')
    return datetime.strptime(stamp.ljust(14, '0'), '%Y%m%d%H%M%S').replace(tzinfo=SERVER_TIMEZONE)


def workday_cutoff(now: datetime) -> datetime:
    """Rewind 72 weekday hours; Saturday and Sunday consume no retention time."""
    if now.tzinfo is None:
        raise ValueError('retention clock must include a timezone')
    cursor = now.astimezone(SERVER_TIMEZONE)
    remaining = timedelta(days=3)
    while remaining:
        start = cursor.replace(hour=0, minute=0, second=0, microsecond=0)
        if cursor == start:
            start -= timedelta(days=1)
        available = cursor - start
        if start.weekday() < 5:
            consumed = min(available, remaining)
            cursor -= consumed
            remaining -= consumed
        else:
            cursor = start
    return cursor


def regular_archive_records(root: Path) -> list[tuple[Path, Path, dict]]:
    """Accept only complete, paired receipts written by the former archiver."""
    if root.is_symlink():
        raise RuntimeError('archive root must not be a symlink')
    if not root.exists():
        return []
    records = []
    recognized: set[Path] = set()
    for receipt in sorted(root.glob('*.tar.json')):
        archive = receipt.with_suffix('.gz')
        if not stat.S_ISREG(receipt.lstat().st_mode) or not stat.S_ISREG(archive.lstat().st_mode):
            raise RuntimeError('archive and receipt must be ordinary files')
        item = json.loads(receipt.read_text())
        if (item.get('status') != 'archived' or item.get('archive') != str(archive)
                or item.get('archive_bytes') != archive.stat().st_size
                or not re.fullmatch(r'[a-f0-9]{64}', str(item.get('sha256', '')))):
            raise RuntimeError('archive receipt does not match its file')
        records.append((archive, receipt, item))
        recognized.update((archive, receipt))
    if set(root.iterdir()) != recognized:
        raise RuntimeError('unrecognized or incomplete archive entries; preserve for inspection')
    return records


def retention_plan(root: Path, active: Path, archives: Path,
                   legacy_archives: Path | None = None, *, now: datetime | None = None) -> dict:
    if root.is_symlink() or not root.is_dir() or active.parent != root:
        raise RuntimeError('active release layout is unexpected')
    if active.is_symlink() or not active.is_dir():
        raise RuntimeError('active release must be an ordinary directory')
    directories = {p.name: p for p in root.iterdir()
                   if not p.is_symlink() and p.is_dir() and VERSION_PATTERN.fullmatch(p.name)}
    if active.name not in directories:
        raise RuntimeError('active release is not in version inventory')
    archive_records = regular_archive_records(archives)
    archive_versions = {}
    for archive, receipt, item in archive_records:
        source = Path(item.get('source', ''))
        if source.parent != root or not VERSION_PATTERN.fullmatch(source.name) or archive.name != source.name + '.tar.gz':
            raise RuntimeError('archive source is not a release in the controlled root')
        archive_versions[source.name] = (archive, receipt)
    observed_at = now or datetime.now(SERVER_TIMEZONE)
    cutoff = workday_cutoff(observed_at)
    versions = set(directories) | set(archive_versions)
    retained = {name for name in versions if version_time(name) >= cutoff} | {active.name}
    obsolete_dirs = [directories[name] for name in sorted(set(directories) - retained, key=version_time)]
    obsolete_archives = [paths for name, paths in archive_versions.items() if name not in retained]
    legacy = []
    if legacy_archives is not None:
        legacy = [(archive, receipt) for archive, receipt, _item in regular_archive_records(legacy_archives)]
    # Only broken aliases into this controlled root are disposable. Never follow them.
    aliases = []
    for p in root.iterdir():
        if p.is_symlink() and VERSION_PATTERN.fullmatch(p.name):
            target = p.resolve()
            if target.parent == root and (not target.exists() or target.name not in retained):
                aliases.append(p)
    return {'active': str(active), 'observed_at': observed_at.isoformat(), 'cutoff': cutoff.isoformat(), 'retained_versions': sorted(retained, key=version_time, reverse=True),
            'delete_release_dirs': [str(p) for p in obsolete_dirs],
            'delete_release_archives': [[str(p) for p in pair] for pair in obsolete_archives],
            'delete_legacy_archives': [[str(p) for p in pair] for pair in legacy],
            'delete_aliases': [str(p) for p in aliases]}


def process_references(path: Path) -> bool:
    prefix = str(path).encode()
    for process in Path('/proc').iterdir():
        if not process.name.isdigit() or int(process.name) == os.getpid():
            continue
        try:
            for name in ('cmdline', 'maps'):
                if prefix in (process / name).read_bytes():
                    return True
            for entry in [process / 'cwd', process / 'exe', *list((process / 'fd').iterdir())]:
                try:
                    target = os.readlink(entry).encode()
                    if target == prefix or target.startswith(prefix + b'/') or target == prefix + b' (deleted)':
                        return True
                except FileNotFoundError:
                    pass
        except (FileNotFoundError, ProcessLookupError):
            continue
    return False


def apply_plan(plan: dict, *, app_link: Path = APP_LINK) -> None:
    """Validate all candidates before deleting any; never delete a live version."""
    active = Path(plan['active'])
    directories = [Path(p) for p in plan['delete_release_dirs']]
    pairs = [tuple(Path(p) for p in pair) for key in ('delete_release_archives', 'delete_legacy_archives') for pair in plan[key]]
    aliases = [Path(p) for p in plan['delete_aliases']]
    if app_link.resolve(strict=True) != active:
        raise RuntimeError('active release changed; refusing cleanup')
    for p in directories:
        if p.parent != active.parent or p.name in plan['retained_versions'] or p.is_symlink() or not p.is_dir() or p.is_mount():
            raise RuntimeError('unsafe release deletion candidate')
    # Nested mounts and readers must be checked before changing anything.
    for p in directories:
        for current, dirs, _files in os.walk(p, followlinks=False):
            for name in dirs:
                entry = Path(current) / name
                if not entry.is_symlink() and entry.is_mount():
                    raise RuntimeError('release contains a nested mount')
    for p in [*directories, *(p for pair in pairs for p in pair), *aliases]:
        if process_references(p):
            raise RuntimeError(f'cleanup candidate is in use: {p.name}')
    for p in directories:
        if app_link.resolve(strict=True) != active or process_references(p):
            raise RuntimeError('release became active or referenced; cleanup stopped')
        shutil.rmtree(p)
    for archive, receipt in pairs:
        if app_link.resolve(strict=True) != active or process_references(archive):
            raise RuntimeError('archive became referenced; cleanup stopped')
        archive.unlink()
        receipt.unlink()
    for alias in aliases:
        if alias.is_symlink():
            alias.unlink()
    print(json.dumps({'ok': True, 'retained_versions': plan['retained_versions'],
                      'deleted_release_dirs': len(directories), 'deleted_archives': len(pairs),
                      'deleted_aliases': len(aliases)}), flush=True)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--apply', action='store_true')
    parser.add_argument('--lock-fd', type=int, choices=[9])
    parser.add_argument('--prune-legacy-archives', action='store_true',
                        help='also remove the verified legacy archives migrated on 2026-09-11')
    args = parser.parse_args()
    descriptor = None
    try:
        require_data_mount(CANONICAL_RUNTIME)
        if args.apply:
            if os.geteuid() != 0:
                raise RuntimeError('release cleanup requires root')
            if args.lock_fd is not None:
                _validate_inherited(LOCK_PATH, args.lock_fd)
            else:
                descriptor = _acquire(LOCK_PATH)
        active = APP_LINK.resolve(strict=True)
        plan = retention_plan(RELEASE_ROOT, active, ARCHIVE_ROOT,
                              LEGACY_ARCHIVE_ROOT if args.prune_legacy_archives else None)
        print(json.dumps({'apply': args.apply, **plan}), flush=True)
        if args.apply:
            if subprocess.run(['systemctl', 'is-active', '--quiet', 'local-tools-portal']).returncode:
                raise RuntimeError('main service is not active; refusing cleanup')
            require_data_mount(CANONICAL_RUNTIME)
            apply_plan(plan)
        return 0
    except Exception as exc:
        print(json.dumps({'ok': False, 'error': str(exc)}), flush=True)
        return 1
    finally:
        if descriptor is not None:
            os.close(descriptor)


if __name__ == '__main__':
    raise SystemExit(main())
