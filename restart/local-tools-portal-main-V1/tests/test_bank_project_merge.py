import hashlib
import tempfile
import unittest
from decimal import Decimal
from io import BytesIO
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

from openpyxl import Workbook, load_workbook
from processors.bank_project_merge import build_bank_project_merge, inspect_bank_workbook


class BankProjectMergeTest(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.path = Path(directory.name) / 'bank.xlsx'
        workbook = Workbook()
        workbook.remove(workbook.active)
        for name, rows in {
            '公司甲': [['日期', '名称', '金额', '金额', '项目'],
                     ['日期', '对方', 100, None, '收入'],
                     [None, '对方', None, 20, '费用 '],
                     [None, '退款', None, -5, '费用'],
                     [None, '待分类收款', None, 7, None],
                     [None, '合计', 100, 22, None]],
            '公司乙': [['日期', '名称', '汇入金额', '汇出金额', '项目'],
                     [None, '对方', 30, 2, '收入']],
            '个人': [['名称', '项目', '金额'], ['甲', '费用', 999]],
        }.items():
            sheet = workbook.create_sheet(name)
            for row in rows:
                sheet.append(row)
        workbook.save(self.path)
        workbook.close()

    def output(self, names, **options):
        workbook = load_workbook(BytesIO(build_bank_project_merge(self.path, names, **options)), data_only=True)
        self.addCleanup(workbook.close)
        return workbook

    def test_inspection_reports_positions_and_incompatible_sheet(self):
        reports = inspect_bank_workbook(self.path)
        self.assertEqual([r['eligible'] for r in reports], [True, True, True])
        self.assertEqual(reports[0]['blank_projects'], [{'row': 5, 'incoming': '0', 'outgoing': '7'}])
        self.assertEqual(reports[0]['skipped_rows'], [6])

    def test_only_selected_sheet_exported_and_three_columns(self):
        workbook = self.output(['公司乙'])
        self.assertEqual(workbook.sheetnames, ['项目汇总'])
        self.assertEqual(list(workbook.active.values), [('项目', '汇入金额', '汇出金额'), ('收入', 30, 2), ('合计', 30, 2)])

    def test_cross_sheet_sum_negative_and_explicit_blank_decision(self):
        with self.assertRaisesRegex(ValueError, '处理方式'):
            self.output(['公司甲'])
        workbook = self.output(['公司甲', '公司乙'], blank_policy='include')
        self.assertEqual(list(workbook.active.values)[1:], [('收入', 130, 2), ('费用', 0, 15), ('未填写项目', 0, 7), ('合计', 130, 24)])
        workbook = self.output(['公司甲'], blank_policy='skip')
        self.assertEqual(list(workbook.active.values)[-1], ('合计', 100, 15))

    def test_separate_sheets_and_invalid_selection(self):
        self.assertEqual(self.output(['公司乙', '公司甲'], mode='separate', blank_policy='include').sheetnames, ['公司乙', '公司甲'])
        for names in ([], ['不存在'], ['公司乙', '公司乙']):
            with self.subTest(names=names), self.assertRaises(ValueError):
                self.output(names)

    def test_invalid_amount_and_uncached_formula_block_export(self):
        for value in ('bad', '=1+2'):
            workbook = load_workbook(self.path)
            workbook['公司乙']['C2'] = value
            workbook.save(self.path)
            workbook.close()
            with self.assertRaises(ValueError):
                self.output(['公司乙'])
            self.assertFalse(inspect_bank_workbook(self.path)[1]['eligible'])

    def test_route_requires_inspection_and_selection(self):
        from flask import Flask, send_file
        from portal_tools.finance.bank_project_merge import run_bank_project_merge
        app = Flask(__name__)
        def save(upload, directory, label):
            target = directory / 'source.xlsx'
            upload.save(target)
            return target
        deps = SimpleNamespace(set_audit_context=Mock(), record_tool_run_event=Mock(), save_uploaded_workbook=save,
                               send_archived_bytes=lambda data, **kwargs: send_file(BytesIO(data), as_attachment=True, **kwargs))
        app.add_url_rule('/run', 'run', lambda: run_bank_project_merge(deps), methods=['POST'])
        client = app.test_client()
        def post(**fields):
            return client.post('/run', data={'workbook': (BytesIO(self.path.read_bytes()), 'bank.xlsx'), **fields})
        response = post(action='inspect')
        self.assertEqual(response.status_code, 200)
        digest = response.json['digest']
        self.assertEqual(digest, hashlib.sha256(self.path.read_bytes()).hexdigest())
        self.assertEqual(post(action='export', sheets='公司乙').status_code, 400)
        self.assertEqual(post(action='export', digest=digest).status_code, 400)
        response = post(action='export', digest=digest, sheets='公司乙')
        self.assertEqual(response.status_code, 200)
        workbook = load_workbook(BytesIO(response.data), data_only=True)
        self.assertEqual(workbook.active['B3'].value, 30)
        workbook.close()
        self.assertEqual(post(action='export', digest=digest, sheets='个人').status_code, 200)


    def test_personal_merged_names_and_projects(self):
        workbook = load_workbook(self.path)
        sheet = workbook['个人']
        sheet.delete_rows(2, sheet.max_row)
        for row in [['甲', '车费', 10], [None, None, 20], [None, '餐费', 5],
                    [None, '车费', -2], ['乙', '车费', 100], [None, '餐费', 7]]:
            sheet.append(row)
        sheet.merge_cells('A2:A5')
        sheet.merge_cells('B2:B3')
        sheet.merge_cells('A6:A7')
        workbook.save(self.path)
        workbook.close()
        reports = inspect_bank_workbook(self.path)
        self.assertEqual(reports[2]['kind'], 'personal')
        self.assertEqual(reports[2]['blank_projects'], [])
        result = self.output(['个人'])
        sheet = result.active
        self.assertEqual(list(sheet.values), [('名称', '项目', '金额'), ('甲', '车费', 28),
                         (None, '餐费', 5), ('乙', '车费', 100), (None, '餐费', 7), ('合计', None, 140)])
        self.assertEqual(set(map(str, sheet.merged_cells.ranges)), {'A2:A3', 'A4:A5'})
        result = self.output(['个人', '公司乙'])
        self.assertEqual(result.sheetnames, ['个人项目汇总', '项目汇总'])
        self.assertEqual(result['项目汇总']['B3'].value, 30)

    def test_personal_blank_name_is_not_guessed(self):
        workbook = load_workbook(self.path)
        workbook['个人'].append([None, '费用', 20])
        workbook.save(self.path)
        workbook.close()
        with self.assertRaisesRegex(ValueError, '名称为空'):
            self.output(['个人'])

    def test_personal_blank_project_policy_and_same_name_across_sheets(self):
        workbook = load_workbook(self.path)
        other = workbook.create_sheet('报销')
        other.append(['名称', '项目', '金额'])
        other.append(['甲', '费用', 1])
        other.append(['甲', None, 2])
        workbook.save(self.path)
        workbook.close()
        with self.assertRaisesRegex(ValueError, '处理方式'):
            self.output(['个人', '报销'])
        result = self.output(['个人', '报销'], blank_policy='include')
        self.assertEqual(list(result.active.values), [('名称', '项目', '金额'), ('甲', '费用', 1000),
                         (None, '未填写项目', 2), ('合计', None, 1002)])
        self.assertEqual(set(map(str, result.active.merged_cells.ranges)), {'A2:A3'})


    def test_bank_excludes_only_rows_with_both_date_and_name_blank(self):
        workbook = load_workbook(self.path)
        sheet = workbook['公司乙']
        sheet.append([None, None, 1000, 2000, '收入'])
        sheet.append(['  ', '', 3000, 4000, None])
        sheet.append(['2026-11-05', None, 5, 6, '收入'])
        sheet.append([None, '手续费', 0, 7, '银行费用'])
        workbook.save(self.path)
        workbook.close()
        report = inspect_bank_workbook(self.path)[1]
        self.assertEqual(report['skipped_rows'], [3, 4])
        self.assertEqual(report['blank_projects'], [])
        result = self.output(['公司乙'])
        self.assertEqual(list(result.active.values)[-1], ('合计', 35, 15))
