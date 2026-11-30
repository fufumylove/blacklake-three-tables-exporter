"""Generation/permission/integrity boundaries of the disposable report read model."""
from contextlib import contextmanager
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
from portal_tools.changxiang_ai_query.access import AuthorizedCatalogReader, access_fingerprint
from portal_tools.changxiang_ai_query.report_read_model import (
    ReadModelStore, build_report_read_model, _binding, _modules, TABLES,
)
from portal_tools.changxiang_ai_query.source_integrity import validate_detail_table, SourceIntegrityError


class ReportReadModelTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.state = Path(self.temp.name)
        (self.state / 'streaming').mkdir()
        self.database = self.state / 'streaming/source_rows.sqlite3'
        secret = patch.dict(os.environ, {'PORTAL_SECRET_KEY': 'report-read-model-test-key'})
        secret.start(); self.addCleanup(secret.stop)
        with sqlite3.connect(self.database) as db:
            db.executescript('''
                PRAGMA journal_mode=WAL;
                CREATE TABLE module_generations(generation_id TEXT PRIMARY KEY,module_key TEXT,table_name TEXT,module_name TEXT,status TEXT,fields_json TEXT,run_id TEXT);
                CREATE TABLE active_modules(module_key TEXT PRIMARY KEY,generation_id TEXT,table_name TEXT,module_name TEXT,row_count INTEGER,activated_at REAL);
                CREATE TABLE generation_rows(generation_id TEXT,source_order INTEGER,row_digest TEXT);
                CREATE TABLE row_objects(row_digest TEXT PRIMARY KEY,payload_json TEXT);
                CREATE TABLE generation_details(generation_id TEXT,rid TEXT,digest TEXT,PRIMARY KEY(generation_id,rid));
                CREATE TABLE detail_objects(digest TEXT PRIMARY KEY,relative_path TEXT,byte_count INTEGER);
                CREATE TABLE transfer_receipts(run_id TEXT,phase TEXT,item_key TEXT,fingerprint TEXT,byte_count INTEGER,PRIMARY KEY(run_id,phase,item_key));
            ''')
        self.docs = {}
        for table, child in TABLES.items():
            rid = 'P1' if table == 'PurchasePlans' else 'S1'
            name = '采购计划' if table == 'PurchasePlans' else '销售合同'
            header = {'rid': rid, 'CustomerNo': 'C1', 'CustomerContractNo': 'PO1',
                      'ShippingDate': '2026-09-01', 'SalesOrderNo': 'SO1',
                      'PurchasePlanNo': 'PLAN1', 'Currency': 'USD'}
            line = {'rid': rid+'L1', 'pid': rid, 'ItemNo': '43751136（72790618*4A）',
                    'OrderQty': '10', 'Unit': 'PCS', 'SOL_RecordID': 'S1L1', 'SalesPrice': '2.5'}
            document = {'module_name': name, 'rid': rid, 'complete': True, 'query_errors': {},
                        'dataset': {'gf': 'display'*10000, 'data': {
                            table: {'isChild': False, 'data': header},
                            child: {'isChild': True, 'parent_table': table, 'data': [line]},
                        }}}
            self.docs[table] = document
            self.publish(table, document)
        self.reader = ActiveCatalogReader(self.state)
        self.module = next(m for m in self.reader.catalog() if m.table_name == 'PurchasePlans')

    def publish(self, table, document, suffix='1'):
        rid = document['rid']; generation = table+suffix; name = document['module_name']
        raw = json.dumps(document, ensure_ascii=False).encode()
        digest = hashlib.sha256(raw).hexdigest()
        target = self.state / (digest+'.json'); target.write_bytes(raw)
        header = json.dumps(document['dataset']['data'][table]['data'], ensure_ascii=False)
        row_digest = hashlib.sha256(header.encode()).hexdigest()
        with sqlite3.connect(self.database) as db:
            db.execute('INSERT INTO module_generations VALUES(?,?,?,?,?,?,?)', (generation,table,table,name,'complete','[]',generation))
            db.execute('INSERT OR REPLACE INTO active_modules VALUES(?,?,?,?,?,?)', (table,generation,table,name,1,1790000000))
            db.execute('INSERT INTO generation_rows VALUES(?,?,?)', (generation,0,row_digest))
            db.execute('INSERT OR REPLACE INTO row_objects VALUES(?,?)', (row_digest,header))
            db.execute('INSERT INTO generation_details VALUES(?,?,?)', (generation,rid,digest))
            db.execute('INSERT OR REPLACE INTO detail_objects VALUES(?,?,?)', (digest,target.name,len(raw)))
            db.execute('INSERT INTO transfer_receipts VALUES(?,?,?,?,?)', (generation,'details',f'@q8-detail:{generation}:{rid}',digest,len(raw)))
        return target

    def build(self, administrator=False):
        return build_report_read_model(self.state, administrator=administrator)

    def authorized(self, administrator=False):
        return AuthorizedCatalogReader(self.state, administrator=administrator)

    def read(self, view, module=None):
        return view.read_active_detail_projection(module or self.module, 'P1', 'PurchasePlansLine')

    def cache_path(self, administrator=False):
        store = ReadModelStore(self.state, policy=access_fingerprint(administrator))
        return self.state / 'ai_report_read_model/v2' / store.name

    def test_exact_projection_and_evidence_preserved_for_both_roles(self):
        for admin in (False, True):
            result = self.build(admin)
            self.assertEqual(result['documents'], 2)
            reader = self.authorized(admin)
            original = self.read(reader)
            with reader.detail_snapshot() as view:
                self.assertTrue(hasattr(view, 'report_read_model_metrics'))
                actual = self.read(view)
                self.assertEqual(actual, original)
                validated = validate_detail_table(actual, self.module, 'P1', 'PurchasePlansLine')
                self.assertEqual(validated[0]['OrderQty'], '10')
                self.assertEqual(view.report_read_model_metrics['indexed_reads'], 1)
                self.assertEqual(list(view.iter_active_rows(table_name='PurchasePlans', module_name='采购计划')),
                                 list(reader.iter_active_rows(table_name='PurchasePlans', module_name='采购计划')))
        self.assertNotEqual(self.cache_path(), self.cache_path(True))

    def test_index_hit_bypasses_small_projection_cache_and_point_source_sql(self):
        self.build()
        with self.authorized().detail_snapshot() as view:
            statements = []
            view.raw.connection.set_trace_callback(statements.append)
            with patch.object(view.raw.reader._projection_cache, 'load', side_effect=AssertionError('small cache opened')):
                self.read(view)
                self.read(view)
            self.assertEqual(statements, [])

    def test_each_index_read_rehashes_cas(self):
        self.build()
        with self.authorized().detail_snapshot() as view:
            wrapped = self.read(view)
            target = self.state / wrapped['detail_relative_path']
            raw = target.read_bytes()
            target.write_bytes(raw.replace(b'10', b'99', 1))
            with self.assertRaises(ActiveCatalogReadError):
                self.read(view)

    def test_bad_current_receipt_rejects_valid_index(self):
        self.build()
        with sqlite3.connect(self.database) as db:
            db.execute("UPDATE transfer_receipts SET fingerprint='bad' WHERE run_id='PurchasePlans1'")
        with self.authorized().detail_snapshot() as view:
            with self.assertRaises(ActiveCatalogReadError):
                self.read(view)

    def test_corrupt_or_unsigned_or_nonprivate_image_falls_back_without_rebuild(self):
        self.build()
        path = self.cache_path(); original = path.read_bytes()
        for content, mode in ((original[:-1]+bytes([original[-1]^1]),0o600), (b'unsigned',0o600), (original,0o644)):
            path.write_bytes(content); path.chmod(mode)
            with self.authorized().detail_snapshot() as view:
                self.assertEqual(view.report_read_model_metrics["mode"], "batch_only")
                self.assertEqual(validate_detail_table(self.read(view),self.module,'P1','PurchasePlansLine')[0]['OrderQty'],'10')
            self.assertEqual(path.read_bytes(), content)
        path.chmod(0o600)

    def test_new_generation_and_changed_rules_fall_back(self):
        self.build()
        with patch('portal_tools.changxiang_ai_query.report_read_model.READ_MODEL_VERSION','new-schema'):
            with self.authorized().detail_snapshot() as view:
                self.assertEqual(view.report_read_model_metrics["mode"], "batch_only")
        self.publish('PurchasePlans', self.docs['PurchasePlans'], suffix='2')
        module = next(m for m in self.reader.catalog() if m.table_name == 'PurchasePlans')
        with self.authorized().detail_snapshot() as view:
            self.assertEqual(view.report_read_model_metrics["mode"], "batch_only")
            self.read(view,module)

    def test_mid_query_generation_change_fails_closed(self):
        self.build()
        with self.assertRaises(ActiveCatalogReadError):
            with self.authorized().detail_snapshot() as view:
                self.read(view)
                self.publish('PurchasePlans',self.docs['PurchasePlans'],suffix='2')

    def test_no_secret_no_image_creation_and_admin_image_never_used_by_standard(self):
        self.build(True)
        with self.authorized(False).detail_snapshot() as view:
            self.assertEqual(view.report_read_model_metrics["mode"], "batch_only")
        with patch.dict(os.environ, {'PORTAL_SECRET_KEY': ''}):
            with self.authorized(True).detail_snapshot() as view:
                self.assertEqual(view.report_read_model_metrics["mode"], "batch_only")
            with self.assertRaises(ValueError):
                self.build()
        self.assertFalse(self.cache_path(False).exists())

    def test_permissions_reapplied_to_index_and_denied_child_still_denied(self):
        self.build()
        with self.authorized().detail_snapshot() as view:
            with patch.object(view.authorized, '_project', wraps=view.authorized._project) as project:
                self.read(view)
                self.assertEqual(project.call_count,1)
            with patch.object(view.authorized, '_allowed', return_value=False):
                with self.assertRaises(Exception) as caught:
                    self.read(view)
                self.assertEqual(caught.exception.code,'source_access_denied')

    def test_build_parent_contradiction_cannot_replace_existing_image(self):
        self.build()
        before = self.cache_path().read_bytes()
        bad = deepcopy(self.docs['PurchasePlans'])
        bad['dataset']['data']['PurchasePlansLine']['data'][0]['pid'] = 'wrong-parent'
        self.publish('PurchasePlans',bad,suffix='2')
        with self.assertRaises(SourceIntegrityError):
            self.build()
        self.assertEqual(self.cache_path().read_bytes(),before)

    def test_missing_historical_metadata_keeps_warning_evidence(self):
        document = deepcopy(self.docs['PurchasePlans'])
        del document['dataset']['data']['PurchasePlansLine']['data'][0]['pid']
        self.publish('PurchasePlans',document,suffix='2')
        self.module = next(m for m in self.reader.catalog() if m.table_name=='PurchasePlans')
        self.build()
        reader = self.authorized()
        with reader.detail_snapshot() as view:
            rows = validate_detail_table(self.read(view),self.module,'P1','PurchasePlansLine')
            self.assertEqual(rows.unverified_parent_count,1)
            self.assertTrue(rows.source_warnings)

    def test_atomic_replacement_allows_concurrent_authenticated_readers(self):
        self.build()
        reader = self.authorized(); binding = _binding(reader,_modules(reader))
        store = ReadModelStore(self.state,policy=reader.policy_fingerprint)
        db = store.load(binding,{})
        image = db.serialize(); db.close()
        def read():
            for _ in range(12):
                db = store.load(binding,{})
                self.assertIsNotNone(db)
                self.assertEqual(db.execute('SELECT COUNT(*) FROM details').fetchone()[0],2)
                db.close()
        with ThreadPoolExecutor(max_workers=3) as pool:
            futures = [pool.submit(read) for _ in range(2)]
            for _ in range(5):
                store.publish(binding,image,before_publish=lambda: None)
            for future in futures:
                future.result()
        self.assertEqual(list(self.cache_path().parent.glob('.*.tmp')),[])

    def test_missing_index_still_batches_receipts_without_weakening_source_checks(self):
        with self.authorized().detail_snapshot() as view:
            self.assertEqual(view.report_read_model_metrics['mode'],'batch_only')
            statements = []
            view._reader.connection.set_trace_callback(statements.append)
            self.read(view)
            self.assertEqual(statements,[])
        self.assertFalse((self.state/'ai_report_read_model').exists())

    def test_publish_generation_race_preserves_previous_atomic_image(self):
        self.build()
        previous = self.cache_path().read_bytes()
        original_publish = ReadModelStore.publish
        def publish_after_change(store,binding,image,*,before_publish):
            self.publish('PurchasePlans',self.docs['PurchasePlans'],suffix='2')
            return original_publish(store,binding,image,before_publish=before_publish)
        with patch.object(ReadModelStore,'publish',publish_after_change):
            with self.assertRaises(ActiveCatalogReadError):
                self.build()
        self.assertEqual(self.cache_path().read_bytes(),previous)
        self.assertFalse(list(self.cache_path().parent.glob('.*.tmp')))

    def test_private_image_symlink_and_hardlink_fall_back(self):
        self.build()
        path = self.cache_path()
        content = path.read_bytes()
        other = self.state/'outside.bin'
        other.write_bytes(content); other.chmod(0o600)
        path.unlink(); path.symlink_to(other)
        with self.authorized().detail_snapshot() as view:
            self.assertEqual(view.report_read_model_metrics['mode'],'batch_only')
        path.unlink(); os.link(other,path)
        with self.authorized().detail_snapshot() as view:
            self.assertEqual(view.report_read_model_metrics['mode'],'batch_only')

    def test_signed_sqlite_damage_safe_fallback(self):
        self.build()
        reader = self.authorized(); store = ReadModelStore(self.state,policy=reader.policy_fingerprint)
        store.publish(_binding(reader,_modules(reader)),b'not sqlite',before_publish=lambda:None)
        with reader.detail_snapshot() as view:
            self.assertEqual(view.report_read_model_metrics['mode'],'batch_only')
            self.read(view)

    def test_benchmark_compares_original_batch_and_index_without_business_output(self):
        from portal_tools.changxiang_ai_query.report_read_model import benchmark_report_read_model
        self.build()
        result = benchmark_report_read_model(self.state,limit=1)
        self.assertTrue(result['equal'])
        self.assertEqual(result['documents'],2)
        self.assertEqual(result['index_metrics']['indexed_reads'],2)
        self.assertGreater(result['original_seconds'],0)
        self.assertGreater(result['batch_only_seconds'],0)
        self.assertGreater(result['indexed_seconds'],0)
        self.assertNotIn('43751136',json.dumps(result))

    def test_actual_report_equal_across_all_three_read_paths(self):
        from dataclasses import asdict
        from datetime import datetime
        from portal_tools.changxiang_ai_query import business_reports as reports
        def run(reader):
            reports._REPORT_CACHE.clear(); reports._PLAN_LINE_CACHE.clear()
            reports._PLAN_LINE_CACHE_BYTES = 0
            return asdict(reports.business_report(reader,{'action':'plan_fulfillment_history',
                          'scope':'history','customer':'','keycode':'72790618','metric':'batch_count'},
                          now=datetime(2026,9,29,12)))
        # Disable only the new snapshot wrapper for the baseline; original
        # canonical and permission logic remain identical.
        @contextmanager
        def baseline(authorized,raw):
            yield authorized
        with patch('portal_tools.changxiang_ai_query.report_read_model.report_snapshot',baseline):
            original = run(self.authorized())
        batched = run(self.authorized())
        self.build()
        indexed = run(self.authorized())
        self.assertEqual(original,batched)
        self.assertEqual(original,indexed)
        self.assertTrue(indexed['records'])

    def test_oversized_artifact_is_rejected_before_deserialization(self):
        self.build()
        path = self.cache_path()
        with patch('portal_tools.changxiang_ai_query.report_read_model.MAX_IMAGE_BYTES',path.stat().st_size-1):
            with self.authorized().detail_snapshot() as view:
                self.assertEqual(view.report_read_model_metrics['mode'],'batch_only')
                self.read(view)

    def test_sqlite_builder_page_budget_stops_growth_without_replacing_image(self):
        self.build()
        old = self.cache_path().read_bytes()
        document = deepcopy(self.docs['PurchasePlans'])
        document['dataset']['data']['PurchasePlansLine']['data'][0]['opaque'] = os.urandom(200000).hex()
        self.publish('PurchasePlans',document,suffix='2')
        with patch('portal_tools.changxiang_ai_query.report_read_model.MAX_IMAGE_BYTES',128*1024):
            with self.assertRaises(sqlite3.DatabaseError):
                self.build()
        self.assertEqual(self.cache_path().read_bytes(),old)
        # A failed explicit build has no effect on the request path: the new
        # generation naturally uses batch-only canonical reads.
        with self.authorized().detail_snapshot() as view:
            self.assertEqual(view.report_read_model_metrics['mode'],'batch_only')
            self.read(view, next(m for m in view.catalog() if m.table_name=='PurchasePlans'))

    def test_index_database_always_closed_when_query_raises(self):
        self.build()
        db = None
        with self.assertRaises(RuntimeError):
            with self.authorized().detail_snapshot() as view:
                db = view.db
                raise RuntimeError('query interrupted')
        with self.assertRaises(sqlite3.ProgrammingError):
            db.execute('SELECT 1')

    def rewrite_signed_database(self, change):
        reader = self.authorized(); binding = _binding(reader,_modules(reader))
        store = ReadModelStore(self.state,policy=reader.policy_fingerprint)
        db = store.load(binding,{})
        self.assertIsNotNone(db)
        try:
            db.execute('PRAGMA query_only=OFF')
            change(db)
            db.commit()
            store.publish(binding,db.serialize(),before_publish=lambda:None)
        finally:db.close()

    def test_v2_dictionaries_bounded_and_all_complete_projection_bytes_restored(self):
        import zlib
        metrics = self.build()
        self.assertEqual(metrics['format_version'],'canonical-report-projection-v2')
        self.assertGreater(metrics['dictionary_bytes'],0)
        reader = self.authorized(); binding = _binding(reader,_modules(reader))
        db = ReadModelStore(self.state,policy=reader.policy_fingerprint).load(binding,{})
        try:
            dictionaries = dict(db.execute('SELECT module_key,dictionary FROM dictionaries'))
            self.assertEqual(set(dictionaries),set(TABLES))
            self.assertTrue(all(0<len(d)<=32768 for d in dictionaries.values()))
            for module_key,rid,child,compressed in db.execute('SELECT module_key,rid,child_table,projection FROM details'):
                decoder = zlib.decompressobj(zdict=dictionaries[module_key])
                actual = json.loads(decoder.decompress(compressed))
                module = next(m for m in reader.catalog() if m.module_key==module_key)
                self.assertEqual(actual,reader.read_active_detail_projection(module,rid,child))
                self.assertTrue(decoder.eof)
        finally:db.close()

    def test_missing_or_wrong_dictionary_falls_back_to_identical_verified_source(self):
        for change in (
            lambda db:db.execute("DELETE FROM dictionaries WHERE module_key='PurchasePlans'"),
            lambda db:db.execute("UPDATE dictionaries SET dictionary=? WHERE module_key='PurchasePlans'",(b'wrong dictionary',)),
        ):
            self.build()
            self.rewrite_signed_database(change)
            expected = self.read(self.authorized())
            with self.authorized().detail_snapshot() as view:
                self.assertEqual(self.read(view),expected)
                self.assertEqual(view.report_read_model_metrics['indexed_reads'],0)
                self.assertEqual(view.report_read_model_metrics['fallback_reads'],1)

    def test_oversized_signed_dictionary_rejects_whole_image_safely(self):
        self.build()
        self.rewrite_signed_database(lambda db:db.execute("UPDATE dictionaries SET dictionary=?",(b'x'*32769,)))
        with self.authorized().detail_snapshot() as view:
            self.assertEqual(view.report_read_model_metrics['mode'],'batch_only')
            self.read(view)

    def test_v1_directory_is_not_reused_or_deleted_by_v2_reader(self):
        self.build()
        new_path = self.cache_path()
        legacy = new_path.parent.parent/'v1'
        legacy.mkdir(mode=0o700)
        old = legacy/new_path.name
        # A valid v2 image under the old namespace also cannot be mistaken for
        # a ready v2 artifact. Real v1 uses a distinct magic and HMAC purpose.
        old.write_bytes(new_path.read_bytes()); old.chmod(0o600)
        before = old.read_bytes();new_path.unlink()
        with self.authorized().detail_snapshot() as view:
            self.assertEqual(view.report_read_model_metrics['mode'],'batch_only')
            self.read(view)
        self.assertEqual(old.read_bytes(),before)

    def test_rowid_layout_preserves_nonnull_composite_primary_key(self):
        self.build()
        reader = self.authorized();binding = _binding(reader,_modules(reader))
        db = ReadModelStore(self.state,policy=reader.policy_fingerprint).load(binding,{})
        try:
            db.execute('PRAGMA query_only=OFF')
            db.execute('SELECT rowid FROM details LIMIT 1').fetchone()
            columns = db.execute('PRAGMA table_info(details)').fetchall()
            self.assertEqual([r[1] for r in columns if r[5]],['module_key','rid','child_table'])
            self.assertTrue(all(r[3] for r in columns))
            row = db.execute('SELECT module_key,rid,child_table,digest,byte_count,projection,evidence FROM details LIMIT 1').fetchone()
            with self.assertRaises(sqlite3.IntegrityError):
                db.execute('INSERT INTO details VALUES(?,?,?,?,?,?,?)',row)
            for position in (0,1,2):
                missing=list(row);missing[position]=None
                with self.assertRaises(sqlite3.IntegrityError):
                    db.execute('INSERT INTO details VALUES(?,?,?,?,?,?,?)',missing)
        finally:db.close()

    def test_typical_compressed_documents_avoid_without_rowid_overflow_capacity_loss(self):
        self.build()
        reader = self.authorized();binding = _binding(reader,_modules(reader))
        db = ReadModelStore(self.state,policy=reader.policy_fingerprint).load(binding,{})
        try:
            schema=db.execute("SELECT sql FROM sqlite_master WHERE name='details'").fetchone()[0]
        finally:db.close()
        capacities=[]
        for suffix in ('',' WITHOUT ROWID'):
            candidate=sqlite3.connect(':memory:')
            try:
                candidate.execute('PRAGMA page_size=4096')
                candidate.execute(schema+suffix)
                # This fixture represents already compressed 1.6 KiB opaque
                # payloads; SQLite must preserve them instead of spilling each
                # into a mostly empty overflow page.
                for i in range(250):
                    candidate.execute('INSERT INTO details VALUES(?,?,?,?,?,?,?)',
                                      ('plans',f'P{i:08d}','PurchasePlansLine','a'*64,9000,b'x'*1600,'{}'))
                candidate.commit()
                capacities.append(candidate.execute('PRAGMA page_count').fetchone()[0]*4096)
                self.assertEqual(candidate.execute('SELECT COUNT(*) FROM details').fetchone()[0],250)
            finally:candidate.close()
        self.assertLess(capacities[0],capacities[1]*0.65)
