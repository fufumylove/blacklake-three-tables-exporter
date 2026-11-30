from __future__ import annotations

import sqlite3
import json
from contextlib import contextmanager
from pathlib import Path


class Connection(sqlite3.Connection):
    pass


class Store:
    def __init__(self, root):
        self.root = Path(root)
        self.path = self.root / 'contracts.db'

    def initialize(self):
        self.root.mkdir(parents=True, exist_ok=True)
        (self.root / 'files').mkdir(exist_ok=True)
        with self.connect() as db:
            db.executescript('''
            PRAGMA journal_mode=WAL;
            CREATE TABLE IF NOT EXISTS settings(id INTEGER PRIMARY KEY CHECK(id=1), body TEXT NOT NULL);
            INSERT OR IGNORE INTO settings VALUES(1,'{"uploader_id":0,"reviewer1_id":0,"reviewer2_id":0,"buyers":{}}');
            CREATE TABLE IF NOT EXISTS imports(id INTEGER PRIMARY KEY, hash TEXT NOT NULL, actor INTEGER NOT NULL, created TEXT NOT NULL, summary TEXT NOT NULL);
            CREATE TABLE IF NOT EXISTS plans(key TEXT PRIMARY KEY, fingerprint TEXT NOT NULL, body TEXT NOT NULL, buyer TEXT NOT NULL, supplier TEXT NOT NULL, active INTEGER NOT NULL, task TEXT NOT NULL, contract_id TEXT NOT NULL DEFAULT '');
            CREATE INDEX IF NOT EXISTS plans_owner ON plans(buyer,supplier,task);
            CREATE TABLE IF NOT EXISTS import_rows(import_id INTEGER NOT NULL,key TEXT NOT NULL,body TEXT NOT NULL,PRIMARY KEY(import_id,key));
            CREATE TABLE IF NOT EXISTS contacts(owner INTEGER NOT NULL,short TEXT NOT NULL,body TEXT NOT NULL,PRIMARY KEY(owner,short));
            CREATE TABLE IF NOT EXISTS contracts(id TEXT PRIMARY KEY,owner INTEGER NOT NULL,number TEXT NOT NULL UNIQUE,supplier TEXT NOT NULL,state TEXT NOT NULL,revision INTEGER NOT NULL,body TEXT NOT NULL);
            CREATE TABLE IF NOT EXISTS versions(contract_id TEXT NOT NULL,version INTEGER NOT NULL,body TEXT NOT NULL,file_id TEXT NOT NULL,PRIMARY KEY(contract_id,version));
            CREATE TABLE IF NOT EXISTS files(id TEXT PRIMARY KEY,contract_id TEXT NOT NULL,name TEXT NOT NULL,kind TEXT NOT NULL,hash TEXT NOT NULL);
            CREATE TABLE IF NOT EXISTS events(id INTEGER PRIMARY KEY,contract_id TEXT NOT NULL,actor INTEGER NOT NULL,kind TEXT NOT NULL,created TEXT NOT NULL,body TEXT NOT NULL);
            CREATE TABLE IF NOT EXISTS outbox(id INTEGER PRIMARY KEY,event_id INTEGER NOT NULL UNIQUE,body TEXT NOT NULL,status TEXT NOT NULL DEFAULT 'pending',attempts INTEGER NOT NULL DEFAULT 0,next_attempt REAL NOT NULL DEFAULT 0,error TEXT NOT NULL DEFAULT '');
            CREATE TABLE IF NOT EXISTS wecom_deliveries(event_id INTEGER NOT NULL,recipient INTEGER NOT NULL,status TEXT NOT NULL DEFAULT 'pending',attempts INTEGER NOT NULL DEFAULT 0,next_attempt REAL NOT NULL DEFAULT 0,error TEXT NOT NULL DEFAULT '',updated TEXT NOT NULL DEFAULT '',PRIMARY KEY(event_id,recipient));
            CREATE TABLE IF NOT EXISTS mail_jobs(contract_id TEXT NOT NULL,version INTEGER NOT NULL,state TEXT NOT NULL,message_id TEXT NOT NULL,body TEXT NOT NULL,PRIMARY KEY(contract_id,version));
            CREATE TABLE IF NOT EXISTS returns(id TEXT PRIMARY KEY,contract_id TEXT NOT NULL,version INTEGER NOT NULL,source TEXT NOT NULL UNIQUE,body TEXT NOT NULL,status TEXT NOT NULL DEFAULT 'pending');
            CREATE TABLE IF NOT EXISTS plan_sources(id INTEGER PRIMARY KEY,import_id INTEGER NOT NULL,file_id TEXT NOT NULL,body TEXT NOT NULL,created TEXT NOT NULL);
            CREATE TABLE IF NOT EXISTS supplier_documents(id TEXT PRIMARY KEY,supplier TEXT NOT NULL,file_id TEXT NOT NULL,actor INTEGER NOT NULL,created TEXT NOT NULL);
            CREATE TABLE IF NOT EXISTS payments(id TEXT PRIMARY KEY,contract_id TEXT NOT NULL,state TEXT NOT NULL,revision INTEGER NOT NULL,token TEXT NOT NULL UNIQUE,body TEXT NOT NULL);
            CREATE INDEX IF NOT EXISTS payments_contract ON payments(contract_id);
            CREATE TABLE IF NOT EXISTS changes(id TEXT PRIMARY KEY,contract_id TEXT NOT NULL,state TEXT NOT NULL,revision INTEGER NOT NULL,body TEXT NOT NULL);
            CREATE TABLE IF NOT EXISTS migrations(name TEXT PRIMARY KEY);
            CREATE TABLE IF NOT EXISTS worker_state(key TEXT PRIMARY KEY,body TEXT NOT NULL);
            CREATE TABLE IF NOT EXISTS shipment_rows(
                id TEXT PRIMARY KEY,business_key TEXT NOT NULL,buyer TEXT NOT NULL,body TEXT NOT NULL,
                position INTEGER NOT NULL,active INTEGER NOT NULL DEFAULT 1,
                shipped TEXT NOT NULL DEFAULT '' CHECK(shipped IN ('','yes','no')),
                revision INTEGER NOT NULL DEFAULT 1,updated TEXT NOT NULL DEFAULT '',updated_by INTEGER);
            CREATE INDEX IF NOT EXISTS shipment_rows_buyer ON shipment_rows(buyer,active,position);
            CREATE TABLE IF NOT EXISTS shipment_metadata(id INTEGER PRIMARY KEY CHECK(id=1),headers TEXT NOT NULL);
            CREATE TABLE IF NOT EXISTS q8_contracts(
                id TEXT PRIMARY KEY,number TEXT NOT NULL,buyer TEXT NOT NULL,supplier TEXT NOT NULL,
                source_status TEXT NOT NULL,currency TEXT NOT NULL,order_date TEXT NOT NULL,
                snapshot TEXT NOT NULL,fingerprint TEXT NOT NULL,body TEXT NOT NULL);
            CREATE INDEX IF NOT EXISTS q8_contracts_buyer ON q8_contracts(buyer,order_date);
            CREATE INDEX IF NOT EXISTS q8_contracts_number ON q8_contracts(number);
            CREATE TABLE IF NOT EXISTS q8_shipment_links(
                shipment_id TEXT PRIMARY KEY,contract_id TEXT NOT NULL,method TEXT NOT NULL);
            CREATE INDEX IF NOT EXISTS q8_shipment_contract ON q8_shipment_links(contract_id);
            CREATE TABLE IF NOT EXISTS q8_contract_imports(
                fingerprint TEXT PRIMARY KEY,snapshot TEXT NOT NULL,created TEXT NOT NULL,body TEXT NOT NULL);
            ''')
        with self.connect(True) as db:
            if 'channel' not in {r['name'] for r in db.execute('PRAGMA table_info(wecom_deliveries)')}:
                db.execute("ALTER TABLE wecom_deliveries ADD COLUMN channel TEXT NOT NULL DEFAULT 'personal'")
            db.execute("CREATE INDEX IF NOT EXISTS wecom_pending ON wecom_deliveries(channel,status,next_attempt,event_id)")
            db.execute("CREATE TABLE IF NOT EXISTS wecom_group_attempts(at REAL NOT NULL)")
            from .shipment_tracking import migrate_rows
            migrate_rows(db, self.root)
            if not db.execute("SELECT 1 FROM migrations WHERE name='fulfillment-v1'").fetchone():
                for row in db.execute("SELECT id,body FROM contracts WHERE state='complete'").fetchall():
                    body=json.loads(row['body'])
                    body['legacy_return_completed']=True
                    db.execute("UPDATE contracts SET state='fulfillment',body=?,revision=revision+1 WHERE id=?",(json.dumps(body,ensure_ascii=False),row['id']))
                db.execute("INSERT INTO migrations VALUES('fulfillment-v1')")

    @contextmanager
    def connect(self, write=False):
        db = sqlite3.connect(self.path, timeout=30, factory=Connection)
        db.row_factory = sqlite3.Row
        db.new_paths = []
        try:
            if write: db.execute('BEGIN IMMEDIATE')
            yield db
            db.commit()
        except Exception:
            db.rollback()
            for path in db.new_paths: path.unlink(missing_ok=True)
            raise
        finally: db.close()
