"""Server service: project each verified Q8 snapshot once into the ERP ledger."""
import argparse
import fcntl
import json
import os
from pathlib import Path
import sqlite3
import time
from .q8_source import read_orders
from .q8_sync import sync


def run_once(runtime):
    mirror=runtime/'q8-mail-sync'
    ledger=runtime/'materials_erp/materials_erp_v2.db'
    with open(mirror/'refresh.lock','a') as lock:
        # Prevent Q8 cutover between reading the snapshot receipt and its rows.
        try:fcntl.flock(lock,fcntl.LOCK_SH|fcntl.LOCK_NB)
        except BlockingIOError:return
        receipt=json.loads((mirror/'latest.json').read_text())
        if not receipt.get('validated') or not receipt.get('promoted'):
            raise RuntimeError('Q8 snapshot is not validated')
        run_id=receipt['run_id']
        with sqlite3.connect(ledger.as_uri()+'?mode=ro',uri=True) as db:
            if db.execute("SELECT 1 FROM sqlite_master WHERE name='erp_q8_runs'").fetchone():
                if db.execute('SELECT 1 FROM erp_q8_runs WHERE run_id=?',(run_id,)).fetchone():return
        data=read_orders()
    backup=runtime/'ops-backups/q8-erp-sync';backup.mkdir(mode=0o700,exist_ok=True)
    temporary=backup/'before-sync.tmp'
    with sqlite3.connect(ledger.as_uri()+'?mode=ro',uri=True) as source, sqlite3.connect(temporary) as target:
        source.backup(target)
    temporary.replace(backup/'before-sync.db')
    # Keep SQLite journals owned by the application, including after interruption.
    owner=ledger.stat();previous_uid=os.geteuid();previous_gid=os.getegid()
    try:
        if previous_uid==0:
            os.setegid(owner.st_gid);os.seteuid(owner.st_uid)
        result=sync(ledger,data,run_id)
    finally:
        if previous_uid==0:
            os.seteuid(previous_uid);os.setegid(previous_gid)
    print(json.dumps(result,ensure_ascii=False),flush=True)


def main():
    p=argparse.ArgumentParser();p.add_argument('--once',action='store_true');args=p.parse_args()
    runtime=Path(os.environ.get('PORTAL_RUNTIME_DIR','/var/lib/local-tools-portal'))
    if not runtime.is_mount():raise RuntimeError('Runtime data disk is not mounted')
    os.umask(0o077)
    with open(runtime/'q8-mail-sync/erp-sync.lock','a') as lock:
        fcntl.flock(lock,fcntl.LOCK_EX|fcntl.LOCK_NB)
        while True:
            started=time.monotonic()
            try:run_once(runtime)
            except Exception as exc:
                print('ERP_SYNC_FAILED '+type(exc).__name__,flush=True)
                if args.once:raise SystemExit(1)
                time.sleep(45)
            if args.once:return
            time.sleep(max(0,15-(time.monotonic()-started)))


if __name__=='__main__':main()
