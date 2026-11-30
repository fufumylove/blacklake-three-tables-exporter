import sqlite3
from contextlib import contextmanager

@contextmanager
def connect(path):
    db = sqlite3.connect(path, timeout=20)
    db.row_factory = sqlite3.Row
    db.execute('PRAGMA foreign_keys=ON')
    try:
        with db:
            yield db
    finally:
        db.close()

def initialize(path):
    with connect(path) as db:
        db.executescript('''
        CREATE TABLE IF NOT EXISTS series(id INTEGER PRIMARY KEY, name_zh TEXT NOT NULL, name_en TEXT NOT NULL DEFAULT '', UNIQUE(name_zh));
        CREATE TABLE IF NOT EXISTS products(id TEXT PRIMARY KEY, keycode TEXT UNIQUE COLLATE NOCASE NOT NULL, data TEXT NOT NULL, version INTEGER NOT NULL, updated REAL NOT NULL);
        CREATE TABLE IF NOT EXISTS operation_history(
            id INTEGER PRIMARY KEY AUTOINCREMENT,entity TEXT NOT NULL,entity_id TEXT NOT NULL,
            action TEXT NOT NULL,actor_id INTEGER NOT NULL,actor_name TEXT NOT NULL,at REAL NOT NULL,
            before_json TEXT NOT NULL,after_json TEXT NOT NULL,changes_json TEXT NOT NULL,sources_json TEXT NOT NULL);
        CREATE INDEX IF NOT EXISTS operation_history_entity ON operation_history(entity,entity_id,id);
        CREATE TRIGGER IF NOT EXISTS history_no_update BEFORE UPDATE ON operation_history BEGIN SELECT RAISE(ABORT,'History is append only'); END;
        CREATE TRIGGER IF NOT EXISTS history_no_delete BEFORE DELETE ON operation_history BEGIN SELECT RAISE(ABORT,'History is append only'); END;
        CREATE TABLE IF NOT EXISTS attempts(ip TEXT NOT NULL, ts REAL NOT NULL);
        CREATE INDEX IF NOT EXISTS attempts_ip ON attempts(ip,ts);
        ''')

        # Older versions required a Keycode. NULL allows several unnumbered products
        # while preserving case-insensitive uniqueness for supplied codes.
        db.execute('BEGIN IMMEDIATE')
        columns = {row['name']: row for row in db.execute('PRAGMA table_info(products)')}
        if columns['keycode']['notnull']:
            db.execute('CREATE TABLE products_optional_keycode(id TEXT PRIMARY KEY, keycode TEXT UNIQUE COLLATE NOCASE, data TEXT NOT NULL, version INTEGER NOT NULL, updated REAL NOT NULL)')
            db.execute("INSERT INTO products_optional_keycode SELECT id, NULLIF(TRIM(keycode), ''), data, version, updated FROM products")
            db.execute('DROP TABLE products')
            db.execute('ALTER TABLE products_optional_keycode RENAME TO products')
