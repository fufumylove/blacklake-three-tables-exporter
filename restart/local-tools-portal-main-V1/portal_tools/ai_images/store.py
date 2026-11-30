"""SQLite quota reservations and persistent queue, independent of web workers."""
import json
import re
import shutil
import sqlite3
import time
import uuid
from contextlib import contextmanager
from datetime import datetime
from zoneinfo import ZoneInfo

class ImageError(Exception):
    def __init__(self, message, status=400):
        super().__init__(message)
        self.status = status

class Store:
    def __init__(self, root, config):
        self.root, self.config = root, config

    def initialize(self):
        self.root.mkdir(parents=True, exist_ok=True, mode=0o700)
        with self.connect() as db:
            db.executescript('''
            PRAGMA journal_mode=WAL;
            CREATE TABLE IF NOT EXISTS tasks (
                id TEXT PRIMARY KEY, user_id INTEGER NOT NULL, owner TEXT NOT NULL,
                request_key TEXT NOT NULL, fingerprint TEXT NOT NULL,
                created REAL NOT NULL, day TEXT NOT NULL, month TEXT NOT NULL,
                state TEXT NOT NULL, params TEXT NOT NULL, refs TEXT NOT NULL,
                outputs TEXT NOT NULL DEFAULT '[]', error TEXT NOT NULL DEFAULT '',
                usage TEXT NOT NULL DEFAULT '{}', estimate REAL, attempts INTEGER NOT NULL DEFAULT 0,
                deleted INTEGER NOT NULL DEFAULT 0, UNIQUE(user_id,request_key));
            CREATE INDEX IF NOT EXISTS image_owner ON tasks(user_id,created);
            CREATE TABLE IF NOT EXISTS quotas(user_id INTEGER PRIMARY KEY, daily INTEGER NOT NULL, monthly INTEGER NOT NULL);
            CREATE TABLE IF NOT EXISTS settings(key TEXT PRIMARY KEY,value TEXT NOT NULL);
            INSERT OR IGNORE INTO settings VALUES('enabled','1');
            CREATE TABLE IF NOT EXISTS previews(task_id TEXT NOT NULL, image_index INTEGER NOT NULL, filename TEXT NOT NULL, updated REAL NOT NULL, PRIMARY KEY(task_id,image_index));
            PRAGMA user_version=2;
            ''')

    @contextmanager
    def connect(self):
        db = sqlite3.connect(self.root / 'images.db', timeout=30)
        db.row_factory = sqlite3.Row
        try:
            with db:
                yield db
        finally:
            db.close()

    def directory(self, ident):
        if not re.fullmatch(r'[a-f0-9]{32}', ident):
            raise ImageError('记录不存在。', 404)
        return self.root / ident

    def quota(self, db, uid):
        now = datetime.now(ZoneInfo('Asia/Shanghai'))
        limits = db.execute('SELECT daily,monthly FROM quotas WHERE user_id=?', (uid,)).fetchone()
        daily, monthly = tuple(limits) if limits else (self.config.daily, self.config.monthly)
        used = db.execute("SELECT COALESCE(SUM(day=?),0),COALESCE(SUM(month=?),0) FROM tasks WHERE user_id=? AND state IN ('pending','processing','completed')", (now.strftime('%Y-%m-%d'), now.strftime('%Y-%m'), uid)).fetchone()
        return dict(daily=daily, monthly=monthly, daily_remaining=max(0,daily-used[0]), monthly_remaining=max(0,monthly-used[1]))

    def enabled(self, db):
        return db.execute("SELECT value FROM settings WHERE key='enabled'").fetchone()[0] == '1'

    def submit(self, user, key, fingerprint, params, refs):
        ident = uuid.uuid4().hex
        with self.connect() as db:
            db.execute('BEGIN IMMEDIATE')
            old = db.execute('SELECT * FROM tasks WHERE user_id=? AND request_key=?', (user['id'],key)).fetchone()
            if old:
                if old['fingerprint'] != fingerprint:
                    raise ImageError('重复提交编号已用于其他内容，请重新提交。',409)
                return old['id']
            if not self.config.ready or not self.enabled(db):
                raise ImageError('图片生成功能尚未配置或已暂停，请联系管理员。',503)
            quota = self.quota(db, user['id'])
            if not quota['daily_remaining'] or not quota['monthly_remaining']:
                raise ImageError('今日或本月生成次数已用完。',429)
            if db.execute('SELECT COUNT(*) FROM tasks WHERE user_id=? AND created>?', (user['id'],time.time()-60)).fetchone()[0] >= 6:
                raise ImageError('提交过于频繁，请一分钟后再试。',429)
            now = datetime.now(ZoneInfo('Asia/Shanghai'))
            directory = self.directory(ident)
            try:
                directory.mkdir(mode=0o700)
                names=[]
                for i, content in enumerate(refs):
                    name=f'ref-{i}.png'; (directory/name).write_bytes(content); names.append(name)
                db.execute('INSERT INTO tasks(id,user_id,owner,request_key,fingerprint,created,day,month,state,params,refs) VALUES(?,?,?,?,?,?,?,?,?,?,?)',
                    (ident,user['id'],user.get('display_name') or user.get('username',''),key,fingerprint,time.time(),now.strftime('%Y-%m-%d'),now.strftime('%Y-%m'),'pending',json.dumps(params),json.dumps(names)))
                db.commit()
            except Exception:
                shutil.rmtree(directory, ignore_errors=True)
                raise
        return ident

    def require(self, db, ident, user, *, owner_only=False):
        self.directory(ident)
        row=db.execute('SELECT * FROM tasks WHERE id=? AND deleted=0',(ident,)).fetchone()
        if not row or (row['user_id'] != user['id'] and (owner_only or user.get('role') != 'admin')):
            raise ImageError('记录不存在。',404)
        return row

    def delete(self, ident, user):
        with self.connect() as db:
            db.execute('BEGIN IMMEDIATE')
            row=self.require(db, ident, user, owner_only=True)
            if row['state'] in ('pending','processing'):
                raise ImageError('任务尚未结束，请完成后删除。',409)
            # Keep quota/usage ledger; removing history never refunds successful use.
            params=json.loads(row['params']); params.pop('prompt',None)
            db.execute("UPDATE tasks SET deleted=1,params=?,refs='[]',outputs='[]' WHERE id=?",(json.dumps(params),ident))
            db.execute('DELETE FROM previews WHERE task_id=?',(ident,))
        shutil.rmtree(self.directory(ident), ignore_errors=True)

    def claim(self):
        with self.connect() as db:
            db.execute('BEGIN IMMEDIATE')
            if not self.enabled(db):
                return None
            row=db.execute("SELECT * FROM tasks WHERE state='pending' ORDER BY created LIMIT 1").fetchone()
            if row:
                db.execute("UPDATE tasks SET state='processing' WHERE id=?",(row['id'],))
                return dict(row)

    def finish(self, ident, *, outputs=(), usage=None, estimate=None, error=''):
        with self.connect() as db:
            db.execute('UPDATE tasks SET state=?,outputs=?,usage=?,estimate=?,error=? WHERE id=? AND state=?',
                       ('failed' if error else 'completed',json.dumps(outputs),json.dumps(usage or {}),estimate,error,ident,'processing'))

    def recover(self):
        # Called only while holding the single-worker process lock. Never replay uncertain API calls.
        with self.connect() as db:
            db.execute("UPDATE tasks SET state='failed',error='服务重启，调用结果未确认；请检查后手动重试。' WHERE state='processing'")
            rows=db.execute('SELECT id FROM tasks WHERE deleted=1').fetchall()
        for row in rows:
            shutil.rmtree(self.directory(row['id']), ignore_errors=True)

    def preview(self, ident, index, raw, fmt):
        name=f'preview-{index}.{fmt}'
        path=self.directory(ident)/name
        temporary=path.with_suffix('.tmp')
        temporary.write_bytes(raw); temporary.replace(path)
        with self.connect() as db:
            db.execute('INSERT INTO previews VALUES(?,?,?,?) ON CONFLICT(task_id,image_index) DO UPDATE SET filename=excluded.filename,updated=excluded.updated',(ident,index,name,time.time()))

    def count_call(self, ident):
        with self.connect() as db:
            db.execute('UPDATE tasks SET attempts=attempts+1 WHERE id=?',(ident,))
