from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
import hashlib
import json
import os
from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest.mock import patch

from portal_tools.q8_data.active_catalog import ActiveCatalogReadError, ActiveCatalogReader
from portal_tools.q8_data.detail_projection_cache import DetailProjectionCache
from portal_tools.changxiang_ai_query.source_integrity import SourceIntegrityError, validate_detail_table


class DetailProjectionCacheTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.state = Path(temporary.name) / "mirror"
        self.state.mkdir()
        self.database = self.state / "streaming" / "source_rows.sqlite3"
        self.database.parent.mkdir()
        self.secret = patch.dict(os.environ, {"PORTAL_SECRET_KEY": "test-projection-signing-secret"})
        self.secret.start()
        self.addCleanup(self.secret.stop)
        self.document = {
            "module_name": "采购计划", "rid": "P1", "complete": True, "query_errors": {},
            "queries": {"unrelated": {"data": [{"private": "not requested"}]}},
            "dataset": {"complete": True, "data": {
                "PurchasePlans": {"isChild": False, "columns": [{"name": "rid"}], "row_count": 1,
                                  "data": {"rid": "P1", "PurchasePlanNo": "PLAN1"}},
                "PurchasePlansLine": {"isChild": True, "parent_table": "PurchasePlans", "complete": True,
                                      "table_name": "PurchasePlansLine", "row_count": 1,
                                      "columns": [{"name": "OrderQty", "display": "数量"}],
                                      "data": [{"rid": "L1", "pid": "P1", "ItemNo": "K1", "Unit": "PCS", "OrderQty": "10"}]},
                "OtherTable": {"isChild": True, "data": [{"private": "not requested"}]},
            }},
        }
        with sqlite3.connect(self.database) as connection:
            connection.executescript("""
                CREATE TABLE module_generations (generation_id TEXT PRIMARY KEY, module_key TEXT,
                    table_name TEXT,module_name TEXT,status TEXT,fields_json TEXT,run_id TEXT);
                CREATE TABLE active_modules (module_key TEXT PRIMARY KEY,generation_id TEXT,
                    table_name TEXT,module_name TEXT,row_count INTEGER,activated_at REAL);
                CREATE TABLE generation_rows (generation_id TEXT,source_order INTEGER);
                CREATE TABLE generation_details (generation_id TEXT,rid TEXT,digest TEXT,PRIMARY KEY(generation_id,rid));
                CREATE TABLE detail_objects (digest TEXT PRIMARY KEY,relative_path TEXT,byte_count INTEGER);
                CREATE TABLE transfer_receipts (run_id TEXT,phase TEXT,item_key TEXT,fingerprint TEXT,
                    byte_count INTEGER,PRIMARY KEY(run_id,phase,item_key));
            """)
        self.publish()

    def publish(self, *, generation="g1"):
        raw = json.dumps(self.document, ensure_ascii=False).encode("utf-8")
        self.digest = hashlib.sha256(raw).hexdigest()
        self.source = self.state / "cas" / (self.digest + ".json")
        self.source.parent.mkdir(exist_ok=True)
        self.source.write_bytes(raw)
        with sqlite3.connect(self.database) as connection:
            connection.execute("INSERT INTO module_generations VALUES(?,?,?,?,?,?,?)",
                               (generation,"plans","PurchasePlans","采购计划","complete","[]","run-"+generation))
            connection.execute("INSERT OR REPLACE INTO active_modules VALUES(?,?,?,?,?,?)",
                               ("plans",generation,"PurchasePlans","采购计划",1,1789000000))
            connection.execute("INSERT INTO generation_rows VALUES(?,?)", (generation,0))
            connection.execute("INSERT INTO generation_details VALUES(?,?,?)", (generation,"P1",self.digest))
            connection.execute("INSERT OR REPLACE INTO detail_objects VALUES(?,?,?)",
                               (self.digest,str(self.source.relative_to(self.state)),len(raw)))
            connection.execute("INSERT INTO transfer_receipts VALUES(?,?,?,?,?)",
                               ("run-"+generation,"details",f"@q8-detail:{generation}:P1",self.digest,len(raw)))
        self.reader = ActiveCatalogReader(self.state)
        self.module = self.reader.catalog()[0]

    def read(self, reader=None):
        return (reader or self.reader).read_active_detail_projection(self.module,"P1","PurchasePlansLine")

    def cache_file(self):
        files = list((self.state / "query_projection_cache" / "v2").glob("*.json"))
        self.assertEqual(len(files),1)
        return files[0]

    def test_projection_preserves_validation_declarations_and_legacy_api_is_complete(self):
        full = self.reader.read_active_detail_payload(self.module,"P1")
        projected = self.read()
        self.assertEqual(full["detail_payload"],self.document)
        self.assertNotIn("queries",projected["detail_payload"])
        tables = projected["detail_payload"]["dataset"]["data"]
        self.assertEqual(set(tables),{"PurchasePlans","PurchasePlansLine"})
        for name,table in tables.items():
            self.assertEqual(table,{k:v for k,v in self.document["dataset"]["data"][name].items() if k!="columns"})
        self.assertEqual(validate_detail_table(projected,self.module,"P1","PurchasePlansLine")[0]["OrderQty"],"10")
        self.assertEqual(projected["detail_digest"],self.digest)

    def test_signed_hit_skips_full_source_decode_and_returns_fresh_objects(self):
        first = self.read()
        first["detail_payload"]["dataset"]["data"]["PurchasePlansLine"]["data"][0]["OrderQty"] = "999"
        with patch.object(self.reader,"_decode_detail_document",side_effect=AssertionError("full source decoded")):
            second = self.read()
        self.assertEqual(validate_detail_table(second,self.module,"P1","PurchasePlansLine")[0]["OrderQty"],"10")

    def test_real_q8_form_shape_is_small_without_discarding_rows_or_declarations(self):
        dataset = self.document["dataset"]
        # Synthetic values with the production container names and shapes;
        # form schemas dominate ordinary Q8 documents even with one product.
        field = {"fieldname":"OrderQty", "fullname":"PurchasePlansLine.OrderQty",
                 "caption":{"zh-CN":"数量"}, "presentation":"x"*2048}
        display = {
            "gf":[[deepcopy(field)for _ in range(7)]for _ in range(4)],
            "g":[{"name":"main","caption":"主表"}],
            "gridDefine":{"PurchasePlansLine":{"colmodel":[deepcopy(field)for _ in range(20)]}},
            "dataFills":[{"name":"fill","params":"x"*4096}for _ in range(10)],
            "dataLink":[{"name":"link","params":"x"*2048}],
            "dataQuery":[{"name":"associated query","params":"x"*2048}],
            "edit_menus":[{"name":"menu","caption":"x"*2048}],
            "fieldFormulas":[{"name":"OrderQty","formula":"x"*2048}],
            "index_groups":[{"name":"index","definition":"x"*2048}],
        }
        dataset.update(display)
        dataset["module"] = {"table_name":"PurchasePlans", "module_name":"采购计划"}
        dataset["future_integrity_declaration"] = {"complete":False,"error":"must remain visible"}
        self.publish(generation="g2")
        source_bytes = len(json.dumps(self.document).encode())
        for _ in range(2):
            projected = self.read()
            reduced = projected["detail_payload"]["dataset"]
            self.assertTrue(set(display).isdisjoint(reduced))
            self.assertEqual(reduced["future_integrity_declaration"],dataset["future_integrity_declaration"])
            self.assertEqual(reduced["module"],dataset["module"])
            for table in ("PurchasePlans","PurchasePlansLine"):
                self.assertEqual(reduced["data"][table],
                                 {key:value for key,value in dataset["data"][table].items()if key!="columns"})
            self.assertEqual(validate_detail_table(projected,self.module,"P1","PurchasePlansLine"),
                             dataset["data"]["PurchasePlansLine"]["data"])
            self.assertLess(len(json.dumps(projected["detail_payload"]).encode()),source_bytes//10)
        self.assertEqual(self.reader.read_active_detail_payload(self.module,"P1")["detail_payload"],self.document)

    def test_v1_entries_remain_untouched_and_cannot_satisfy_v2_read(self):
        prefix = "portal_tools.q8_data.detail_projection_cache."
        with patch(prefix+"PROJECTION_VERSION","detail-parent-child-v1"), \
             patch(prefix+"_CACHE_PARTS",("query_projection_cache","v1")), \
             patch(prefix+"_PURPOSE",b"local-tools-portal:changxiang-detail-projection:v1"):
            old = DetailProjectionCache(self.state)
            binding = old.binding(root=self.state.resolve(),digest=self.digest,byte_count=self.source.stat().st_size,
                                  table_name=self.module.table_name,module_name=self.module.module_name,
                                  rid="P1",child_table="PurchasePlansLine")
            old.store(binding,self.document)
        old_file = next((self.state/"query_projection_cache"/"v1").glob("*.json"))
        old_bytes = old_file.read_bytes()
        with patch.object(self.reader,"_decode_detail_document",wraps=self.reader._decode_detail_document) as decode:
            self.read()
            self.assertEqual(decode.call_count,1)
        self.assertEqual(old_file.read_bytes(),old_bytes)
        self.assertEqual(json.loads(self.cache_file().read_text())["binding"]["version"],"detail-parent-child-v2")

    def test_unsigned_quantity_change_is_rebuilt_from_source(self):
        self.read()
        target = self.cache_file()
        envelope = json.loads(target.read_text())
        envelope["projection"]["dataset"]["data"]["PurchasePlansLine"]["data"][0]["OrderQty"] = "999"
        target.write_text(json.dumps(envelope))
        with patch.object(self.reader,"_decode_detail_document",wraps=self.reader._decode_detail_document) as decode:
            result = self.read()
        self.assertEqual(decode.call_count,1)
        self.assertEqual(validate_detail_table(result,self.module,"P1","PurchasePlansLine")[0]["OrderQty"],"10")
        self.assertNotEqual(json.loads(target.read_text())["signature"],"")

    def test_cache_binding_or_secret_change_cannot_reuse_old_signature(self):
        self.read()
        target = self.cache_file()
        envelope = json.loads(target.read_text())
        envelope["binding"]["rid"] = "OTHER"
        target.write_text(json.dumps(envelope))
        with patch.object(self.reader,"_decode_detail_document",wraps=self.reader._decode_detail_document) as decode:
            self.read()
            self.assertEqual(decode.call_count,1)
        with patch.dict(os.environ,{"PORTAL_SECRET_KEY":"rotated-key"}):
            fresh = ActiveCatalogReader(self.state)
            with patch.object(fresh,"_decode_detail_document",wraps=fresh._decode_detail_document) as decode:
                self.read(fresh)
                self.assertEqual(decode.call_count,1)

    def test_cache_never_hides_changed_current_receipt(self):
        self.read()
        with sqlite3.connect(self.database) as connection:
            connection.execute("UPDATE transfer_receipts SET fingerprint=?",("0"*64,))
        with self.assertRaises(ActiveCatalogReadError):
            self.read()

    def test_cache_never_hides_same_size_cas_corruption_or_missing_file(self):
        self.read()
        raw = self.source.read_bytes()
        self.source.write_bytes(raw.replace(b'"10"',b'"99"'))
        self.assertEqual(self.source.stat().st_size,len(raw))
        with self.assertRaises(ActiveCatalogReadError):
            self.read()
        self.source.unlink()
        with self.assertRaises(ActiveCatalogReadError):
            self.read()

    def test_same_digest_reused_only_after_new_generation_receipt_verification(self):
        self.read()
        self.publish(generation="g2")
        with patch.object(self.reader,"_decode_detail_document",side_effect=AssertionError("unexpected decode")):
            self.read()
        with sqlite3.connect(self.database) as connection:
            connection.execute("DELETE FROM transfer_receipts WHERE run_id='run-g2'")
        with self.assertRaises(ActiveCatalogReadError):
            self.read()

    def test_no_secret_means_projection_without_persistent_cache(self):
        with patch.dict(os.environ,{"PORTAL_SECRET_KEY":""}):
            reader = ActiveCatalogReader(self.state)
            with patch.object(reader,"_decode_detail_document",wraps=reader._decode_detail_document) as decode:
                self.read(reader); self.read(reader)
                self.assertEqual(decode.call_count,2)
        self.assertFalse((self.state/"query_projection_cache").exists())

    def test_invalid_cache_json_and_write_failure_fall_back_without_wrong_answer(self):
        self.read()
        target = self.cache_file()
        target.write_bytes(b'{"truncated')
        with patch("portal_tools.q8_data.detail_projection_cache.os.replace",side_effect=OSError("disk full")):
            result = self.read()
        self.assertEqual(validate_detail_table(result,self.module,"P1","PurchasePlansLine")[0]["OrderQty"],"10")
        self.assertFalse(list(target.parent.glob("*.tmp")))
        self.read()
        self.assertIsInstance(json.loads(target.read_text()),dict)

    def test_cache_directory_symlink_is_not_followed_or_written(self):
        outside = self.state.parent/"outside"
        outside.mkdir()
        (self.state/"query_projection_cache").symlink_to(outside,target_is_directory=True)
        self.read()
        self.assertFalse(list(outside.iterdir()))

    def test_cache_file_symlink_cannot_change_target(self):
        self.read()
        target = self.cache_file()
        outside = self.state.parent/"outside.json"
        outside.write_text("sentinel")
        target.unlink()
        target.symlink_to(outside)
        self.read()
        self.assertEqual(outside.read_text(),"sentinel")
        self.assertFalse(target.is_symlink())

    def test_concurrent_writers_publish_only_complete_authenticated_json(self):
        self.read()
        envelope = json.loads(self.cache_file().read_text())
        def write_and_read(_):
            cache = DetailProjectionCache(self.state)
            cache.store(envelope["binding"],envelope["projection"])
            return cache.load(envelope["binding"])
        with ThreadPoolExecutor(max_workers=4) as executor:
            results = list(executor.map(write_and_read,range(20)))
        self.assertTrue(all(result==envelope["projection"]for result in results))
        self.assertFalse(list(self.cache_file().parent.glob("*.tmp")))

    def test_snapshot_checks_module_once_but_reads_and_verifies_each_cas(self):
        with patch.object(self.reader,"_verify_active_in_connection",wraps=self.reader._verify_active_in_connection) as verify:
            with self.reader.detail_snapshot() as snapshot:
                self.read(snapshot)
                self.read(snapshot)
                self.assertEqual(verify.call_count,1)
                self.source.unlink()
                with self.assertRaises(ActiveCatalogReadError):
                    self.read(snapshot)

    def test_child_contradictions_are_preserved_in_cached_projection(self):
        self.document["dataset"]["data"]["PurchasePlansLine"]["isChild"] = False
        self.publish(generation="g2")
        for _ in range(2):
            with self.assertRaises(SourceIntegrityError):
                validate_detail_table(self.read(),self.module,"P1","PurchasePlansLine")


if __name__ == "__main__":
    unittest.main()
