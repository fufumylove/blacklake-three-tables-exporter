"""Route application scratch files to runtime, with no production fallback."""
from __future__ import annotations

import os
import sys
import tempfile
from pathlib import Path

CANONICAL_RUNTIME = Path('/var/lib/local-tools-portal')


def application_runtime(project_root: Path) -> Path:
    configured = os.environ.get('PORTAL_RUNTIME_DIR', '').strip()
    if str(project_root).startswith('/opt/local-tools-portal'):
        if configured != str(CANONICAL_RUNTIME):
            # Isolated server preflights deliberately use a data-disk child.
            preflight_root = CANONICAL_RUNTIME / 'deploy-tmp'
            if not configured or not Path(configured).resolve().is_relative_to(preflight_root):
                raise RuntimeError('production PORTAL_RUNTIME_DIR must point to the data disk')
            require_data_mount(CANONICAL_RUNTIME)
    return Path(configured) if configured else project_root / '.runtime'


def require_data_mount(runtime: Path) -> None:
    if runtime.is_symlink() or not runtime.is_mount():
        raise RuntimeError('runtime data disk is not mounted; refusing system-disk writes')
    if runtime.stat().st_dev == Path('/').stat().st_dev:
        raise RuntimeError('runtime is on the system disk')


def configure_runtime_storage(runtime: Path) -> Path:
    runtime = Path(os.path.abspath(runtime.expanduser()))
    if runtime == CANONICAL_RUNTIME:
        require_data_mount(runtime)
    runtime.mkdir(parents=True, exist_ok=True)
    for name in ('tmp', 'cache'):
        directory = runtime / name
        if directory.is_symlink():
            raise RuntimeError(f'runtime {name} must not be a symlink')
        directory.mkdir(mode=0o700, exist_ok=True)
        if directory.stat().st_dev != runtime.stat().st_dev:
            raise RuntimeError(f'runtime {name} is on a different disk')
        # Probe explicitly: tempfile otherwise silently falls back to /tmp.
        descriptor, probe = tempfile.mkstemp(prefix='.storage-probe-', dir=directory)
        os.close(descriptor)
        os.unlink(probe)
    temporary = runtime / 'tmp'
    for name in ('TMPDIR', 'TMP', 'TEMP', 'SQLITE_TMPDIR'):
        os.environ[name] = str(temporary)
    os.environ['XDG_CACHE_HOME'] = str(runtime / 'cache')
    os.environ['PYTHONDONTWRITEBYTECODE'] = '1'
    sys.dont_write_bytecode = True
    tempfile.tempdir = str(temporary)
    return temporary
