"""Self-contained synthetic SQLite/CAS fixture; no dashboard or app imports."""
import hashlib
import json
from pathlib import Path
import sqlite3
import tempfile
import unittest

from portal_tools.q8_data.active_catalog import ActiveCatalogReader


class SettlementCanonicalFixture(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory(prefix="cx-settlement-test-")
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        (self.root / "streaming").mkdir()
        self.db = self.root / "streaming" / "source_rows.sqlite3"
        with sqlite3.connect(self.db) as connection:
            connection.executescript("""
                CREATE TABLE module_generations (
                    generation_id TEXT PRIMARY KEY, module_key TEXT,
                    table_name TEXT, module_name TEXT, status TEXT,
                    fields_json TEXT, run_id TEXT);
                CREATE TABLE active_modules (
                    module_key TEXT PRIMARY KEY, generation_id TEXT,
                    table_name TEXT, module_name TEXT, row_count INTEGER,
                    activated_at REAL);
                CREATE TABLE row_objects (row_digest TEXT PRIMARY KEY, payload_json TEXT);
                CREATE TABLE generation_rows (
                    generation_id TEXT, source_order INTEGER,
                    row_identity TEXT, row_digest TEXT);
                CREATE INDEX fixture_generation_order ON generation_rows(generation_id, source_order);
                CREATE TABLE generation_details (generation_id TEXT, rid TEXT, digest TEXT);
                CREATE TABLE detail_objects (digest TEXT, byte_count INTEGER, relative_path TEXT);
                CREATE TABLE transfer_receipts (
                    run_id TEXT, phase TEXT, item_key TEXT,
                    fingerprint TEXT, byte_count INTEGER);
            """)

    def publish(self, table, name, rows, details=None):
        generation = f"generation-{table}-{name}"
        key, run = f"key-{table}-{name}", f"run-{table}-{name}"
        with sqlite3.connect(self.db) as connection:
            connection.execute("INSERT INTO module_generations VALUES (?, ?, ?, ?, 'complete', ?, ?)",
                               (generation, key, table, name, json.dumps(list(rows[0]) if rows else []), run))
            connection.execute("INSERT INTO active_modules VALUES (?, ?, ?, ?, ?, 1788884800)",
                               (key, generation, table, name, len(rows)))
            for index, row in enumerate(rows):
                payload = json.dumps(row, ensure_ascii=False)
                digest = hashlib.sha256(payload.encode()).hexdigest()
                connection.execute("INSERT OR IGNORE INTO row_objects VALUES (?, ?)", (digest, payload))
                connection.execute("INSERT INTO generation_rows VALUES (?, ?, ?, ?)",
                                   (generation, index, row["rid"], digest))
                if details is None or row["rid"] not in details:
                    continue
                document = {"module_name": name, "rid": row["rid"], "complete": True,
                            "query_errors": {}, "dataset": {"data": details[row["rid"]]}}
                raw = json.dumps(document, ensure_ascii=False).encode()
                digest = hashlib.sha256(raw).hexdigest()
                relative_path = f"detail-{digest}.json"
                (self.root / relative_path).write_bytes(raw)
                connection.execute("INSERT INTO generation_details VALUES (?, ?, ?)", (generation, row["rid"], digest))
                connection.execute("INSERT INTO detail_objects VALUES (?, ?, ?)", (digest, len(raw), relative_path))
                connection.execute("INSERT INTO transfer_receipts VALUES (?, 'details', ?, ?, ?)",
                                   (run, f"@q8-detail:{generation}:{row['rid']}", digest, len(raw)))
        return ActiveCatalogReader(self.root).active_module(table, name)
