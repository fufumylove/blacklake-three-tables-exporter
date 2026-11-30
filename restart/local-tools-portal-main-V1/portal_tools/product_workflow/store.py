from __future__ import annotations

import json
import sqlite3
from contextlib import contextmanager
from pathlib import Path


def encode(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(',', ':'))


class Store:
    def __init__(self, root):
        self.root = Path(root)
        self.path = self.root / 'workflow.db'

    def initialize(self):
        self.root.mkdir(parents=True, exist_ok=True)
        with self.connect() as db:
            db.executescript('''
            PRAGMA journal_mode=WAL;
            CREATE TABLE IF NOT EXISTS projects(id TEXT PRIMARY KEY, revision INTEGER NOT NULL, body TEXT NOT NULL);
            CREATE TABLE IF NOT EXISTS templates(id TEXT NOT NULL, version INTEGER NOT NULL, body TEXT NOT NULL, PRIMARY KEY(id,version));
            CREATE TABLE IF NOT EXISTS events(id INTEGER PRIMARY KEY AUTOINCREMENT, project_id TEXT NOT NULL, actor_id INTEGER NOT NULL, kind TEXT NOT NULL, created TEXT NOT NULL, body TEXT NOT NULL);
            CREATE INDEX IF NOT EXISTS events_project ON events(project_id,id);
            CREATE TABLE IF NOT EXISTS receipts(actor_id INTEGER NOT NULL, request_id TEXT NOT NULL, fingerprint TEXT NOT NULL, result TEXT NOT NULL, PRIMARY KEY(actor_id,request_id));
            CREATE TABLE IF NOT EXISTS attachments(id TEXT PRIMARY KEY, project_id TEXT NOT NULL, step_id TEXT NOT NULL, name TEXT NOT NULL, size INTEGER NOT NULL, actor_id INTEGER NOT NULL, created TEXT NOT NULL);
            CREATE TABLE IF NOT EXISTS inbox(user_id INTEGER NOT NULL,event_id INTEGER NOT NULL,read INTEGER NOT NULL DEFAULT 0,PRIMARY KEY(user_id,event_id));
            CREATE TABLE IF NOT EXISTS outbox(id INTEGER PRIMARY KEY AUTOINCREMENT,dedupe TEXT NOT NULL UNIQUE,kind TEXT NOT NULL,body TEXT NOT NULL,status TEXT NOT NULL DEFAULT 'pending',attempts INTEGER NOT NULL DEFAULT 0,next_attempt REAL NOT NULL DEFAULT 0,error TEXT NOT NULL DEFAULT '');
            CREATE TABLE IF NOT EXISTS todos(source TEXT PRIMARY KEY,task_id TEXT NOT NULL,project_id TEXT NOT NULL,user_id INTEGER NOT NULL,closed INTEGER NOT NULL DEFAULT 0);
            CREATE TABLE IF NOT EXISTS settings(id INTEGER PRIMARY KEY CHECK(id=1),revision INTEGER NOT NULL,body TEXT NOT NULL);
            INSERT OR IGNORE INTO settings VALUES(1,0,'{"enabled":false,"group_enabled":false,"group_webhook":"","group_secret":""}');
            ''')
            from .service import example_template
            db.execute('INSERT OR IGNORE INTO templates VALUES(?,?,?)', ('example', 1, encode(example_template())))

    @contextmanager
    def connect(self, write=False):
        db = sqlite3.connect(self.path, timeout=30)
        db.row_factory = sqlite3.Row
        db.execute('PRAGMA foreign_keys=ON')
        try:
            if write:
                db.execute('BEGIN IMMEDIATE')
            yield db
            db.commit()
        except Exception:
            db.rollback()
            raise
        finally:
            db.close()

    def projects(self):
        with self.connect() as db:
            return [json.loads(row['body']) for row in db.execute('SELECT body FROM projects ORDER BY rowid DESC')]

    def project(self, project_id):
        with self.connect() as db:
            row = db.execute('SELECT body FROM projects WHERE id=?', (project_id,)).fetchone()
            return json.loads(row['body']) if row else None

    def templates(self):
        with self.connect() as db:
            return [json.loads(r['body']) for r in db.execute('SELECT body FROM templates ORDER BY id,version DESC')]

    def history(self, project_id, before_id=None):
        with self.connect() as db:
            return [dict(r) | {'body': json.loads(r['body'])} for r in db.execute('SELECT * FROM events WHERE project_id=? AND (? IS NULL OR id<?) ORDER BY id DESC LIMIT 100', (project_id,before_id,before_id))]

    def files(self, project_id):
        with self.connect() as db:
            return [dict(r) for r in db.execute('SELECT * FROM attachments WHERE project_id=? ORDER BY created', (project_id,))]

    def settings(self, private=False):
        with self.connect() as db:
            r = db.execute('SELECT * FROM settings WHERE id=1').fetchone()
            value = json.loads(r['body']) | {'revision': r['revision']}
        if not private:
            for key in ('group_webhook', 'group_secret'):
                value[key + '_configured'] = bool(value.pop(key, ''))
        return value

    @staticmethod
    def enqueue(db, dedupe, kind, body):
        db.execute('INSERT OR IGNORE INTO outbox(dedupe,kind,body) VALUES(?,?,?)', (dedupe, kind, encode(body)))
