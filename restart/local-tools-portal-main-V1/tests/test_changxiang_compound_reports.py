"""Compound reports preserve snapshot, source proof and per-question outcomes."""
from collections import Counter
from contextlib import contextmanager
from dataclasses import replace
import json
import hashlib
import unittest
from unittest.mock import patch

from portal_tools.changxiang_ai_query import business_reports as reports
from portal_tools.changxiang_ai_query import compound_reports as compound
from portal_tools.changxiang_ai_query.service import ChangxiangAIQueryError
from portal_tools.changxiang_ai_query.access import AuthorizedCatalogReader
from portal_tools.q8_data.active_catalog import ActiveCatalogReadError
from tests import test_changxiang_business_reports as fixtures
from tests import test_changxiang_report_read_model as source_fixtures


class _CountingReader:
    def __init__(self, source):
        self.source = source
        self.policy_fingerprint, self.administrator = 'test:standard', False
        self.snapshots, self.headers, self.details = 0, Counter(), Counter()
        self.after_snapshot = None

    def catalog(self):
        return self.source.catalog()

    @contextmanager
    def detail_snapshot(self):
        self.snapshots += 1
        parent = self
        class Snapshot:
            policy_fingerprint, administrator = parent.policy_fingerprint, parent.administrator
            def catalog(self): return parent.catalog()
            def iter_active_rows(self, **kwargs):
                parent.headers[kwargs['table_name']] += 1
                return parent.source.iter_active_rows(**kwargs)
            def read_active_detail_payload(self, module, rid):
                parent.details[(module.table_name, rid)] += 1
                return parent.source.read_active_detail_payload(module, rid)
        yield Snapshot()
        if self.after_snapshot:
            self.after_snapshot()


class CompoundReportTests(unittest.TestCase):
    add = fixtures.BusinessReportTests.add
    reader = fixtures.BusinessReportTests.reader
    lines = fixtures.BusinessReportTests.lines
    sales_lines = fixtures.BusinessReportTests.sales_lines

    def setUp(self):
        fixtures.BusinessReportTests.setUp(self)
        for (table, rid), detail in self.details.items():
            for row in detail['detail_payload']['dataset']['data'][compound._CHILDREN[table]]['data']:
                row['pid'] = rid

    def item(self, identifier='part_1', *, amount=False, **overrides):
        metric = 'amount' if amount else 'quantity'
        return {'id': identifier, 'title': '销售额' if amount else '销量',
                'question': '最近一个月Sainsbury销售额' if amount else '最近一个月Sainsbury销量',
                'payload': {'action': 'plan_sales_detail', 'customer': 'Sainsbury', 'metrics': [metric],
                            'dimensions': [], 'start_date': '2026-08-11', 'end_date_exclusive': '2026-09-10', **overrides}}

    def run_bundle(self, items=None, reader=None):
        return compound.business_report_bundle(reader or _CountingReader(self.reader()),
            items or [self.item(), self.item('part_2', amount=True)], now=fixtures.NOW)

    def test_one_snapshot_reuses_validated_headers_and_details_with_separate_answers(self):
        reader = _CountingReader(self.reader())
        result = self.run_bundle([self.item(), self.item('part_2', amount=True), self.item('part_3', amount=True)], reader)
        self.assertEqual(reader.snapshots, 1)
        self.assertEqual(reader.headers, {'PurchasePlans': 1, 'SalesOrders': 1})
        self.assertTrue(all(count == 1 for count in reader.details.values()))
        self.assertEqual(result.intent, 'compound_business_report')
        self.assertEqual(result.verification_status, 'verified')
        self.assertEqual((result.facts, result.records, result.record_count), ((), (), 0))
        self.assertEqual(len(result.report_sections), 3)
        self.assertTrue(all(s['result']['source_generation'] == result.source_generation for s in result.report_sections))
        self.assertEqual(result.report_sections[1]['result']['records'][0]['value'], '95')

    def test_missing_price_is_insufficient_while_quantity_remains_verified(self):
        self.sales_lines('p1')[0]['SalesPrice'] = None
        result = self.run_bundle()
        self.assertEqual([s['status'] for s in result.report_sections], ['verified', 'insufficient'])
        self.assertEqual(result.verification_status, 'partial')
        self.assertFalse(result.report_sections[1]['result']['records'])

    def test_no_record_item_is_not_success_or_zero(self):
        result = self.run_bundle([self.item(), self.item('part_2', keycode='absent')])
        self.assertEqual(result.report_sections[1]['status'], 'insufficient')
        self.assertFalse(result.report_sections[1]['result']['records'])
        self.assertEqual(result.verification_status, 'partial')

    def test_bad_source_after_first_success_discards_entire_bundle(self):
        self.sales_lines('p1')[0]['pid'] = 'other-parent'
        with self.assertRaises(ChangxiangAIQueryError) as error:
            self.run_bundle()
        self.assertEqual(error.exception.code, 'source_integrity_failed')

    def test_snapshot_exit_and_live_catalog_generation_changes_discard_every_section(self):
        for failure in ('catalog', 'snapshot'):
            reader = _CountingReader(self.reader())
            def change():
                reader.source.modules = tuple(replace(m, generation_id=m.generation_id + '-new') for m in reader.source.modules)
            def corrupt(): raise ActiveCatalogReadError('private raw diagnostic')
            reader.after_snapshot = change if failure == 'catalog' else corrupt
            with self.subTest(failure=failure), self.assertRaises(ChangxiangAIQueryError) as error:
                self.run_bundle(reader=reader)
            self.assertIn(error.exception.code, {'source_changed', 'source_integrity_failed'})
            self.assertNotIn('private raw', str(error.exception))

    def test_permission_change_at_completion_discards_admin_and_standard_results(self):
        reader = _CountingReader(self.reader())
        reader.after_snapshot = lambda: setattr(reader, 'administrator', True)
        with self.assertRaises(ChangxiangAIQueryError) as error:
            self.run_bundle(reader=reader)
        self.assertEqual(error.exception.code, 'source_access_changed')

    def test_same_generation_catalog_metadata_drift_is_not_accepted(self):
        reader = _CountingReader(self.reader())
        reader.after_snapshot = lambda: setattr(reader.source, 'modules', tuple(
            replace(m, row_count=m.row_count + 1) for m in reader.source.modules))
        with self.assertRaises(ChangxiangAIQueryError) as error:
            self.run_bundle(reader=reader)
        self.assertEqual(error.exception.code, 'source_changed')

    def test_shared_cache_keeps_missing_parent_evidence(self):
        del self.lines('p1')[0]['pid']
        result = self.run_bundle([self.item(), self.item('part_2')])
        self.assertEqual([s['status'] for s in result.report_sections], ['partial', 'partial'])
        for section in result.report_sections:
            self.assertTrue(any('父 RID' in warning for warning in section['result']['warnings']))

    def test_tiny_cache_reloads_safely_without_changing_results_or_scope(self):
        reader = _CountingReader(self.reader())
        expected = self.run_bundle()
        with patch.object(compound, 'MAX_REQUEST_CACHE_BYTES', 1):
            actual = self.run_bundle(reader=reader)
        self.assertEqual(actual, expected)
        self.assertEqual(reader.headers, {'PurchasePlans': 2, 'SalesOrders': 2})
        self.assertGreater(reader.details[('PurchasePlans', 'p1')], 1)

    def test_cache_retention_and_request_cleanup_are_bounded(self):
        view = compound._RequestRows(self.reader(), tuple(self.modules), (None, None), float('inf'))
        with patch.object(compound, 'MAX_REQUEST_CACHE_BYTES', 1200):
            for key in range(20):
                self.assertEqual(view._cached(('sample', key), lambda: ['x' * 200]), ['x' * 200])
                self.assertLessEqual(view.cache_bytes, 1200)
        self.assertLess(len(view.cache), 20)
        view.close()
        self.assertEqual((len(view.cache), view.cache_bytes), (0, 0))

    def test_global_report_and_plan_line_caches_cannot_supply_bundle_rows(self):
        with patch.object(reports, '_REPORT_CACHE', object()), patch.object(reports, '_PLAN_LINE_CACHE', object()):
            result = self.run_bundle()
        self.assertEqual(result.verification_status, 'verified')

    def test_invalid_or_nested_items_are_rejected_before_any_snapshot(self):
        reader = _CountingReader(self.reader())
        bad_sets = [[self.item()], [self.item(), self.item()], [self.item(str(n)) for n in range(7)],
                    [self.item(), dict(self.item('part_2'), payload={'action': 'report_bundle'})],
                    [self.item(), dict(self.item('part_2'), unexpected='value')]]
        for items in bad_sets:
            with self.subTest(items=items), self.assertRaises(ChangxiangAIQueryError):
                self.run_bundle(items, reader)
        self.assertEqual(reader.snapshots, 0)

    def test_recoverable_subreport_error_is_visible_and_does_not_claim_all_success(self):
        original = reports._business_report
        calls = 0
        def execute(*args, **kwargs):
            nonlocal calls
            calls += 1
            if calls == 2:
                raise ChangxiangAIQueryError('请缩小本项查询范围。', code='query_scope_too_large')
            return original(*args, **kwargs)
        with patch.object(reports, '_business_report', execute):
            result = self.run_bundle()
        section = result.report_sections[1]
        self.assertEqual(section['status'], 'error')
        self.assertEqual(section['error_code'], 'query_scope_too_large')
        self.assertIn('缩小', section['result']['answer'])
        self.assertEqual(result.verification_status, 'partial')

    def test_every_failed_item_keeps_a_readable_result_without_success_badge(self):
        error = ChangxiangAIQueryError('请缩小本项范围。', code='query_scope_too_large')
        with patch.object(reports, '_business_report', side_effect=error):
            result = self.run_bundle()
        self.assertEqual(result.verification_status, 'error')
        self.assertTrue(all(s['status'] == 'error' and s['result']['answer'] for s in result.report_sections))

    def test_shared_deadline_rejects_group_instead_of_returning_finished_prefix(self):
        with patch.object(compound, 'MAX_BUNDLE_SECONDS', 0):
            with self.assertRaises(ChangxiangAIQueryError) as error:
                self.run_bundle()
        self.assertEqual(error.exception.code, 'query_timeout')

    def test_total_size_limit_withholds_whole_section_and_keeps_every_question(self):
        ordinary = self.run_bundle()
        baseline = len(json.dumps(ordinary.as_view(), ensure_ascii=False).encode())
        with patch.object(compound, 'MAX_BUNDLE_BYTES', baseline - 10):
            result = self.run_bundle()
        self.assertEqual(len(result.report_sections), 2)
        self.assertLessEqual(len(json.dumps(result.as_view(), ensure_ascii=False).encode()), baseline - 10)
        withheld = [s for s in result.report_sections if s['error_code'] == 'bundle_result_too_large']
        self.assertTrue(withheld)
        self.assertTrue(all(s['status'] == 'insufficient' and not s['result']['records'] for s in withheld))
        self.assertNotEqual(result.verification_status, 'verified')


class AuthorizedCompoundReportTests(unittest.TestCase):
    setUp = source_fixtures.ReportReadModelTests.setUp
    publish = source_fixtures.ReportReadModelTests.publish

    def items(self):
        return [{'id': f'part_{index}', 'title': '销量' if metric == 'quantity' else '销售额',
                 'question': '今年销量' if metric == 'quantity' else '今年销售额',
                 'payload': {'action': 'plan_sales_detail', 'customer': '', 'metric': metric,
                             'start_date': '2026-01-01', 'end_date_exclusive': '2026-09-10'}}
                for index, metric in enumerate(('quantity', 'amount', 'amount'), 1)]

    def test_real_authorized_snapshot_checks_each_cas_once_and_never_elevates_role(self):
        reader = AuthorizedCatalogReader(self.state, administrator=False)
        project = AuthorizedCatalogReader._project
        roles = []
        def checked_projection(authorized, value, table):
            roles.append(authorized.administrator)
            return project(authorized, value, table)
        with patch.object(reader._reader, '_read_detail_payload', wraps=reader._reader._read_detail_payload) as reads, \
             patch.object(AuthorizedCatalogReader, '_project', checked_projection):
            result = compound.business_report_bundle(reader, self.items(), now=fixtures.NOW)
        self.assertEqual(reads.call_count, 2)
        self.assertTrue(roles)
        self.assertFalse(any(roles))
        self.assertEqual(result.verification_status, 'verified')
        self.assertEqual(result.report_sections[1]['result']['records'][0]['value'], '25')

    def test_preexisting_worker_cache_cannot_hide_damaged_cas_from_bundle(self):
        reader = AuthorizedCatalogReader(self.state, administrator=False)
        reports.business_report(reader, self.items()[0]['payload'], now=fixtures.NOW)
        digest = hashlib.sha256(json.dumps(self.docs['PurchasePlans'], ensure_ascii=False).encode()).hexdigest()
        target = self.state / (digest + '.json')
        raw = target.read_bytes()
        target.write_bytes(b'[' + raw[1:])
        with self.assertRaises(ChangxiangAIQueryError) as error:
            compound.business_report_bundle(reader, self.items(), now=fixtures.NOW)
        self.assertEqual(error.exception.code, 'source_integrity_failed')
