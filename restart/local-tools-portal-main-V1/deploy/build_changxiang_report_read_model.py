#!/usr/bin/env python3
"""Prewarm signed report projections explicitly, without modifying Q8 or mirrors.

Default mode is a read-only preflight. Run under the actual service account and
injected environment; never pass the signing secret on a command line.
"""
from __future__ import annotations
import argparse
import json
import os
from pathlib import Path
import shutil
import sqlite3
import sys

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from portal_tools.runtime_storage import CANONICAL_RUNTIME, require_data_mount
from portal_tools.changxiang_ai_query.report_read_model import build_report_read_model, benchmark_report_read_model
from portal_tools.changxiang_ai_query.read_model_maintenance import maintain_report_read_models, inspect_report_read_model_maintenance


class PreflightError(RuntimeError):
    pass


def preflight(runtime, *, local=False):
    runtime = Path(os.path.abspath(runtime))
    if local:
        if sys.platform != 'darwin' or runtime == CANONICAL_RUNTIME or str(ROOT).startswith('/opt/local-tools-portal'):
            raise PreflightError('local_mode_not_allowed')
    else:
        if runtime != CANONICAL_RUNTIME:
            raise PreflightError('production_runtime_mismatch')
        require_data_mount(runtime)
    if runtime.is_symlink() or not runtime.is_dir():
        raise PreflightError('runtime_directory_unsafe')
    state = runtime / 'changxiang_mirror'
    if state.is_symlink() or not state.is_dir() or state.stat().st_dev != runtime.stat().st_dev:
        raise PreflightError('mirror_state_unsafe')
    if state.stat().st_uid != os.geteuid():
        raise PreflightError('run_as_mirror_state_owner')
    if not os.environ.get('PORTAL_SECRET_KEY', '').strip() or os.environ.get('PORTAL_SECRET_KEY') == 'local-tools-portal-dev-key':
        raise PreflightError('explicit_signing_key_required')
    if not all(hasattr(sqlite3.Connection, attr) for attr in ('serialize','deserialize')):
        raise PreflightError('report_read_model_runtime_unsupported')
    return state


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--runtime-dir', default=str(CANONICAL_RUNTIME))
    parser.add_argument('--local', action='store_true', help='Mac local fixtures only')
    modes = parser.add_mutually_exclusive_group()
    modes.add_argument('--build', action='store_true')
    modes.add_argument('--maintain', action='store_true', help='Scheduled production pass: verify both roles and rebuild changed or damaged indexes with durable backoff')
    modes.add_argument('--status', action='store_true', help='Read authenticated maintenance status only')
    modes.add_argument('--benchmark', action='store_true', help='Read/compare equal source rows through original and indexed paths')
    parser.add_argument('--role', choices=('admin','standard','both'), default='both')
    parser.add_argument('--limit', type=int, default=100, help='Uniform sample per module for explicit benchmark; max 50000')
    args = parser.parse_args(argv)
    try:
        if args.maintain and (args.local or os.environ.get('PORTAL_RUNTIME_DIR','').strip()!=str(CANONICAL_RUNTIME) or args.role!='both'):
            raise PreflightError('automatic_maintenance_requires_configured_production')
        state = preflight(args.runtime_dir, local=args.local)
        if args.status:
            print(json.dumps({'ok':True,'mode':'status','status':inspect_report_read_model_maintenance(state),'writes':False}))
            return 0
        if args.maintain:
            result=maintain_report_read_models(state)
            print(json.dumps({'mode':'maintain',**result,'canonical_writes':False,'formal_q8_writes':False}))
            return 0 if result['ok'] else 1
        if not args.build and not args.benchmark:
            print(json.dumps({'ok': True, 'mode': 'preflight', 'writes': False}))
            return 0
        if args.build and shutil.disk_usage(state).free < 1024*1024*1024:
            raise PreflightError('insufficient_cache_disk_space')
        roles = (False, True) if args.role == 'both' else (args.role == 'admin',)
        results = []
        for administrator in roles:
            result = (build_report_read_model(state, administrator=administrator) if args.build
                      else benchmark_report_read_model(state, administrator=administrator, limit=args.limit))
            results.append(result)
        print(json.dumps({'ok': True, 'mode': 'build' if args.build else 'benchmark',
                          'results': results, 'canonical_writes': False, 'formal_q8_writes': False}))
        return 0
    except Exception as exc:
        safe_codes = {'report_read_model_runtime_unsupported','report_read_model_not_ready',
                      'report_read_model_benchmark_limit_invalid','report_read_model_too_large','report_read_model_busy',
                      'maintenance_directory_unsafe','maintenance_lock_unsafe','report_read_model_build_timeout'}
        code = str(exc) if isinstance(exc, PreflightError) or str(exc) in safe_codes else 'report_read_model_failed'
        print(json.dumps({'ok': False, 'code': code, 'error_type': type(exc).__name__}))
        return 1


if __name__ == '__main__':
    raise SystemExit(main())
