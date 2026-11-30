"""Shared basic-record identity table, available to standalone sales ledgers."""


def initialize_schema(db):
    db.execute("""CREATE TABLE IF NOT EXISTS erp_basic_records_v2 (
        id INTEGER PRIMARY KEY, kind TEXT NOT NULL CHECK(kind IN ('supplier','department','employee','currency','unit')),
        code TEXT NOT NULL COLLATE NOCASE, name TEXT NOT NULL,
        details TEXT NOT NULL DEFAULT '', active INTEGER NOT NULL DEFAULT 1,
        UNIQUE(kind, code)
    )""")
    columns = {row[1] for row in db.execute('PRAGMA table_info(erp_basic_records_v2)')}
    if 'symbol' not in columns:
        db.execute("ALTER TABLE erp_basic_records_v2 ADD COLUMN symbol TEXT NOT NULL DEFAULT ''")
