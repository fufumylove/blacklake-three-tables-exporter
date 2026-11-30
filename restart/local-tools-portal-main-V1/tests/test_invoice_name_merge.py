import tempfile
import unittest
from pathlib import Path
from io import BytesIO
from decimal import Decimal
from openpyxl import Workbook, load_workbook
from processors.invoice_name_merge import analyze_invoice_names, build_invoice_name_merge


class InvoiceNameMergeTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.path = Path(self.tmp.name) / 'input.xlsx'

    def write(self, rows):
        wb = Workbook()
        for row in rows: wb.active.append(row)
        wb.save(self.path)
        wb.close()

    def test_merge_exact_names_and_skip_total(self):
        self.write([['名称', '数量', '价格'], ['杯', 2, .1], ['杯 ', -1, .2],
                    ['保温杯', 3, 4], [None, None, '=SUM(C2:C4)']])
        result = analyze_invoice_names(self.path)
        self.assertEqual(result['groups'], [['杯', Decimal(1), Decimal('.3')], ['保温杯', Decimal(3), Decimal(4)]])
        self.assertEqual(result['skipped'], [5])
        wb = load_workbook(BytesIO(build_invoice_name_merge(self.path)), data_only=True)
        self.assertEqual(wb['名称合并']['C4'].value, 4.3)
        self.assertEqual(wb['原始明细'].max_row, 4)
        wb.close()

    def test_invalid_rows_fail_instead_of_silent_loss(self):
        for row in ([None, 1, 2], ['杯', None, 2], ['杯', 1, 'bad'], ['杯', 1, '=1+2']):
            with self.subTest(row=row):
                self.write([['名称', '数量', '价格'], row])
                with self.assertRaises(ValueError): analyze_invoice_names(self.path)

    def test_headers_empty_and_zero(self):
        self.write([['名称', '数量', '价格'], ['杯', 0, 0]])
        self.assertEqual(analyze_invoice_names(self.path)['totals'], [0, 0])
        for rows in ([['名称','数量','单价']], [['名称','数量','价格']]):
            self.write(rows)
            with self.assertRaises(ValueError): analyze_invoice_names(self.path)

    def test_route_download_and_validation(self):
        from flask import Flask, send_file
        from types import SimpleNamespace
        from unittest.mock import Mock
        from portal_tools.finance.invoice_name_merge import run_invoice_name_merge
        app = Flask(__name__)
        app.secret_key = 'test-only'
        app.add_url_rule('/tools/<tool_id>', 'tool_page', lambda tool_id: tool_id)
        self.write([['名称','数量','价格'], ['杯',1,2]])
        def save(upload, directory, label):
            path = directory / 'input.xlsx'
            upload.save(path)
            return path
        deps = SimpleNamespace(set_audit_context=Mock(), record_tool_run_event=Mock(),
                               save_uploaded_workbook=save,
                               send_archived_bytes=lambda data, **kw: send_file(BytesIO(data), as_attachment=True, **kw))
        app.add_url_rule('/run', 'run', lambda: run_invoice_name_merge(deps), methods=['POST'])
        client = app.test_client()
        response = client.post('/run', data={'workbook': (BytesIO(self.path.read_bytes()), 'test.xlsx')})
        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.data.startswith(b'PK'))
        self.assertEqual(client.post('/run').status_code, 302)
        self.assertEqual(client.post('/run', data={'workbook': (BytesIO(b'bad'), 'test.xlsx')}).status_code, 302)
