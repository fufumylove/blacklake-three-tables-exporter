from __future__ import annotations

import io
import importlib
import sys
from pathlib import Path
import tempfile
import time
import unittest
from zipfile import ZipFile

from openpyxl import Workbook, load_workbook
from openpyxl.styles import PatternFill

# Reuse the portal's isolated test runtime before other modules cache settings.
baseline = sys.modules.get("test_baseline") or importlib.import_module("tests.test_baseline")

from processors.bts_mark import BTS_TEMPLATE_PATH, BTS_KMART_TEMPLATE_PATH, generate_bts_mark_files


HEADERS = ["销售合同", "客户合同", "客户简称", "中文品名", "产品编号", "英文品名", "合同数量", "单箱", "箱数", "毛重", "长", "宽", "高", "备注"]
ROW = ["OG250977TG529-40", "2516464", "TARGET 040", "午餐包", "43627462（71755762*8A）", "UNICORN 10PCE LUNCH SET", 1080, 8, None, 4.75, 41, 27, 46, "BTS"]


def order_bytes(rows=None):
    workbook = Workbook()
    sheet = workbook.active
    sheet.title = "汇总"
    sheet.append(HEADERS)
    for row in rows if rows is not None else [ROW]:
        sheet.append(row)
    sheet.cell(10000, 18).fill = PatternFill(fill_type="solid", fgColor="FFFFFF")
    buffer = io.BytesIO()
    workbook.save(buffer)
    workbook.close()
    return buffer.getvalue()


class BtsMarkProcessorTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)

    def generate(self, rows=None, **kwargs):
        source = self.root / "订单.xlsx"
        source.write_bytes(order_bytes(rows))
        return generate_bts_mark_files(source, self.root / "out", **kwargs)

    def test_reference_values_layout_and_no_old_order_data(self):
        paths, issues = self.generate()
        self.assertEqual(issues, [])
        self.assertEqual(len(paths), 1)
        workbook = load_workbook(paths[0])
        self.addCleanup(workbook.close)
        self.assertEqual(workbook.sheetnames, ["Sheet1"])
        sheet = workbook.active
        expected = {"A4": "BACK TO SCHOOL  HOME", "D4": "BACK TO SCHOOL  HOME", "A6": "ANKO", "E6": "ANKO", "A7": "AU", "E7": "AU", "A8": "DEPARTMENT NO.:040", "B9": "2516464", "A10": "KEYCODE:71755762*8A", "A11": "DESCRIPTION:UNICORN 10PCE LUNCH SET", "C12": "135", "E9": "GRS.WT.: 4.75 KGS", "E10": "D:41×27×46CMS"}
        for cell, value in expected.items():
            self.assertEqual(sheet[cell].value, value, cell)
        self.assertEqual(str(sheet.print_area), "'Sheet1'!$A$3:$G$13")
        self.assertEqual(sheet.page_setup.paperSize, 9)
        self.assertEqual(sheet.page_setup.scale, 68)
        self.assertEqual(sheet["A4"].fill.fgColor.rgb, "FFFFC000")
        self.assertIn("D4:G4", [str(r) for r in sheet.merged_cells.ranges])
        self.assertFalse(any(c.data_type == "f" for row in sheet for c in row))
        notes = {
            "I4": "黄条高度",
            "I6": "a) 纸箱高度<15 cm，黄条 2cm",
            "I8": "b) 纸箱高度 15-20cm, 黄条3cm",
            "I10": "c) 纸箱高度20cm-30cm, 黄条5cm",
            "I12": "d) 纸箱高度 >30cm, 黄条 6cm",
        }
        for address, text in notes.items():
            self.assertEqual(sheet[address].value, text)
            self.assertEqual(sheet[address].font.color.rgb, "FF7030A0")
            self.assertEqual(sheet[address].font.sz, 12)
        self.assertGreaterEqual(sheet.column_dimensions['I'].width, 48)
        with ZipFile(BTS_TEMPLATE_PATH) as archive:
            for name in archive.namelist():
                if name.endswith(".xml"):
                    text = archive.read(name).decode()
                    for old in ("71755762", "2516464", "UNICORN", "润植"):
                        self.assertNotIn(old, text, name)

    def test_au_nz_and_custom_names_with_collision(self):
        au, nz = list(ROW), list(ROW)
        au[0:3] = ["SC-AU", "PO-AU", "KMART 017"]
        nz[0:3] = ["SC-NZ", "PO-NZ", "KMART 017"]
        paths, issues = self.generate([au, nz, nz], filename_fields=["customer_order", "chinese_name"])
        self.assertEqual(issues, [])
        self.assertEqual([p.name for p in paths], ["PO-AU 午餐包 BTS唛头（AU）.xlsx", "PO-NZ 午餐包 BTS唛头（NZ）.xlsx", "PO-NZ 午餐包 BTS唛头（NZ）-2.xlsx"])
        workbook = load_workbook(paths[1])
        self.addCleanup(workbook.close)
        self.assertEqual(workbook.active["E8"].value, "NZ")
        self.assertEqual(workbook.active["A11"].value, "KEYCODE:43627462")

    def test_kmart_au_nz_layout_packs_print_notes_and_no_stale_data(self):
        for market in ("AU", "NZ"):
            with self.subTest(market=market):
                row = list(ROW)
                row[0:3] = [f"SC-{market}", "21122052", "kmart 040"]
                row[4], row[5], row[7], row[8] = "43644223（71825557*8A）", "ELPHABA TOP LOADER", 12, 188
                paths, issues = self.generate([row])
                self.assertEqual(issues, [])
                with paths[0].open('rb') as source:
                    workbook = load_workbook(source)
                self.addCleanup(workbook.close)
                sheet = workbook.active
                self.assertEqual(workbook.sheetnames, ["Sheet1"])
                expected = {"A5": "BACK TO SCHOOL  HOME", "D5": "BACK TO SCHOOL  HOME",
                    "A7": "ANKO", "E7": "ANKO", "A8": market, "E8": market,
                    "A9": "DEPARTMENT NO.:040", "B10": "21122052", "A11": "KEYCODE:43644223",
                    "A12": "DESCRIPTION:ELPHABA TOP LOADER", "A13": "QTY ISSUE PACK:12pcs Only",
                    "A14": "QTY SHIPPER PACK: 12pcs Only", "C15": "188",
                    "E10": "GRS.WT.: 4.75 KGS", "E11": "D:41×27×46CMS"}
                for address, value in expected.items():
                    self.assertEqual(sheet[address].value, value, address)
                reference = load_workbook(BTS_TEMPLATE_PATH)
                for address in ("I4", "I6", "I8", "I10", "I12"):
                    self.assertEqual(sheet[address].value, reference.active[address].value)
                    self.assertEqual(sheet[address].font.color.rgb, "FF7030A0")
                    self.assertEqual(sheet[address].font.sz, 12)
                reference.close()
                self.assertEqual(sheet.column_dimensions['I'].width, 48)
                self.assertIsNone(sheet['I5'].value)
                self.assertEqual(sheet["A5"].fill.fgColor.rgb, "FFFFC000")
                self.assertEqual(str(sheet.print_area), "'Sheet1'!$A$4:$G$16")
                self.assertEqual(sheet.page_setup.scale, 94)
                self.assertEqual(sheet.max_row, 16)
                self.assertFalse(any(c.data_type == 'f' for cells in sheet for c in cells))
        with ZipFile(BTS_KMART_TEMPLATE_PATH) as archive:
            for name in archive.namelist():
                if name.endswith('.xml'):
                    for old in ('43644223', 'ELPHABA', '21122052', '润植', '工作表1'):
                        self.assertNotIn(old, archive.read(name).decode(), name)

    def test_customer_template_choice_matches_standard_marks_before_contract_market(self):
        kmart, target = list(ROW), list(ROW)
        kmart[0:3] = ["SC-TG-NZ", "KM-PO", "KMART 040"]
        target[0:3] = ["SC-NZ", "TG-PO", "TARGET 040"]
        paths, issues = self.generate([kmart, target])
        self.assertEqual(issues, [])
        self.assertTrue(paths[0].name.endswith('（NZ）.xlsx'))
        self.assertTrue(paths[1].name.endswith('（TG）.xlsx'))
        workbook = load_workbook(paths[1]); self.addCleanup(workbook.close)
        self.assertEqual(workbook.active['A10'].value, 'KEYCODE:71755762*8A')
        self.assertEqual(workbook.active['A7'].value, 'AU')

    def test_kmart_missing_packs_reported_even_with_explicit_cartons(self):
        kmart = list(ROW)
        kmart[2], kmart[7], kmart[8] = 'KMART 040', None, 135
        paths, issues = self.generate([kmart, ROW])
        self.assertEqual(len(paths), 1)
        self.assertIn('第 2 行缺少单箱装量', issues[0])

    def test_partial_rows_report_original_line_and_missing_measurements(self):
        invalid, incomplete = list(ROW), list(ROW)
        invalid[1] = None
        incomplete[9:13] = [None] * 4
        paths, issues = self.generate([invalid, incomplete])
        self.assertEqual(len(paths), 1)
        self.assertIn("第 2 行缺少客户合同", issues[0])
        self.assertIn("第 3 行缺少毛重、长、宽、高", issues[1])
        workbook = load_workbook(paths[0])
        self.addCleanup(workbook.close)
        self.assertEqual(workbook.active["E9"].value, "GRS.WT.:  KGS")
        self.assertEqual(workbook.active["E10"].value, "D:××CMS")

    def test_long_description_literal_po_and_explicit_carton_count(self):
        row = list(ROW)
        row[1] = '=12345'
        # Put formula-like PO in the input as literal text.
        wb = Workbook(); ws = wb.active; ws.append(HEADERS); ws.append(row)
        ws['B2'].data_type = 's'
        ws['F2'] = 'LONG DESCRIPTION\n' * 5
        ws['I2'] = 150
        source = self.root/'literal.xlsx'; wb.save(source); wb.close()
        paths, issues = generate_bts_mark_files(source, self.root/'out')
        self.assertEqual(issues, [])
        workbook = load_workbook(paths[0]); self.addCleanup(workbook.close)
        self.assertEqual(workbook.active['B9'].value, '=12345')
        self.assertEqual(workbook.active['B9'].data_type, 's')
        self.assertEqual(workbook.active['C12'].value, '150')
        self.assertNotIn('\n', workbook.active['A11'].value)
        self.assertTrue(workbook.active['A11'].alignment.shrinkToFit)
        self.assertFalse(workbook.active['A11'].alignment.wrapText)

    def test_invalid_and_empty_inputs_fail_clearly(self):
        with self.assertRaisesRegex(ValueError, "有效数据行"):
            self.generate([])
        row = list(ROW); row[7] = None
        with self.assertRaisesRegex(ValueError, "缺少箱数"):
            self.generate([row])

    def test_only_remarks_containing_bts_are_processed_case_insensitively(self):
        rows = []
        for index, remark in enumerate(["BTS 订单", "BTS26", "  bts订单  ", "普通订单", None]):
            row = list(ROW)
            row[1] = f"PO-{index}"
            row[-1] = remark
            # Unrelated incomplete orders should not produce validation warnings.
            if index >= 3:
                row[0] = None
                row[5] = "BTS IN DESCRIPTION ONLY"
            rows.append(row)
        paths, issues = self.generate(rows)
        self.assertEqual(issues, [])
        self.assertEqual(len(paths), 3)
        orders = []
        for path in paths:
            workbook = load_workbook(path)
            orders.append(workbook.active["B9"].value)
            workbook.close()
        self.assertEqual(orders, ["PO-0", "PO-1", "PO-2"])

    def test_remarks_header_is_required_and_no_match_fails_clearly(self):
        workbook = Workbook()
        sheet = workbook.active
        sheet.append(HEADERS[:-1])
        sheet.append(ROW[:-1])
        source = self.root / "缺少备注.xlsx"
        workbook.save(source)
        workbook.close()
        with self.assertRaisesRegex(ValueError, "缺少“备注”列"):
            generate_bts_mark_files(source, self.root / "out")
        row = list(ROW)
        row[-1] = "普通订单"
        with self.assertRaisesRegex(ValueError, "备注列中没有找到包含 BTS"):
            self.generate([row])

    def test_remarks_are_located_by_header_even_with_trailing_columns(self):
        workbook = Workbook()
        sheet = workbook.active
        sheet.append([" 备 注 "] + HEADERS[:-1] + ["辅助说明"])
        sheet.append(["BTS26"] + ROW[:-1] + ["无需印刷"])
        sheet.append([None] + ROW[:-1] + ["BTS"])
        source = self.root / "移动备注列.xlsx"
        workbook.save(source)
        workbook.close()
        paths, issues = generate_bts_mark_files(source, self.root / "out")
        self.assertEqual(len(paths), 1)
        self.assertEqual(issues, [])


class BtsMarkWebTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.portal = baseline.portal_app
        cls.portal.app.testing = True
        cls.user = baseline.create_user(cls.portal.AUTH_DB_PATH, username="bts_admin", password="bts-test-password", role="admin")
        cls.guest = baseline.create_user(cls.portal.AUTH_DB_PATH, username="bts_guest", password="bts-test-password", account_type="guest", expires_at=time.time()+3600, allowed_tool_keys=[cls.portal._official_catalog_key("mark_tools")])

    def setUp(self):
        self.client = self.portal.app.test_client()

    def login(self, user):
        with self.client.session_transaction() as session:
            session[self.portal.AUTH_SESSION_USER_ID_KEY] = user['id']
            session[self.portal.AUTH_SESSION_LOGIN_AT_KEY] = time.time()

    def test_access_guard_covers_page_and_post(self):
        for path in ('/tools/bts_mark', '/run/mark-tools/bts'):
            method = self.client.post if path.startswith('/run') else self.client.get
            self.assertEqual(method(path).status_code, 302)
        self.login(self.guest)
        denied = self.client.get('/tools/bts_mark')
        self.assertEqual(denied.status_code, 302)
        self.assertEqual(denied.headers['Location'], '/')
        self.assertEqual(self.client.post('/run/mark-tools/bts').status_code, 403)
        self.assertNotIn('id="bts-mark"', self.client.get('/tools/mark_tools').get_data(as_text=True))

    def test_catalog_group_page_and_real_download(self):
        self.login(self.user)
        tools = [t['id'] for t in self.portal.TOOL_CATALOG]
        self.assertEqual(tools.index('bts_mark'), tools.index('christmas_mark')+1)
        page = self.client.get('/tools/bts_mark')
        self.assertEqual(page.status_code, 200)
        self.assertIn('id="bts-mark" style="order: -1"', page.get_data(as_text=True))
        self.assertIn('仅生成备注中包含 BTS 的订单', page.get_data(as_text=True))
        response = self.client.post('/run/mark-tools/bts', data={'source_file': (io.BytesIO(order_bytes()), 'orders.xlsx')})
        self.assertEqual(response.status_code, 200)
        self.assertIn('spreadsheetml', response.mimetype)
        workbook = load_workbook(io.BytesIO(response.data)); self.addCleanup(workbook.close)
        self.assertEqual(workbook.active['A10'].value, 'KEYCODE:71755762*8A')

    def test_batch_zip_and_failed_upload(self):
        self.login(self.user)
        unrelated = list(ROW)
        unrelated[-1] = '普通订单'
        response = self.client.post('/run/mark-tools/bts', data={'source_file': (io.BytesIO(order_bytes([ROW, unrelated, ROW])), 'orders.xlsx')})
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.mimetype, 'application/zip')
        with ZipFile(io.BytesIO(response.data)) as archive:
            self.assertEqual(len(archive.namelist()), 2)
        failed = self.client.post('/run/mark-tools/bts', follow_redirects=True)
        self.assertIn('请先上传BTS唛头的订单汇总表', failed.get_data(as_text=True))
        no_match = self.client.post('/run/mark-tools/bts', data={'source_file': (io.BytesIO(order_bytes([unrelated])), 'orders.xlsx')}, follow_redirects=True)
        self.assertIn('备注列中没有找到包含 BTS', no_match.get_data(as_text=True))

    def test_mixed_customer_batch_download_uses_each_template(self):
        self.login(self.user)
        au, nz = list(ROW), list(ROW)
        au[0:3] = ['SC-AU', 'AU-PO', 'KMART 040']
        nz[0:3] = ['SC-NZ', 'NZ-PO', 'KMART 040']
        response = self.client.post('/run/mark-tools/bts', data={'source_file': (io.BytesIO(order_bytes([ROW, au, nz])), 'orders.xlsx')})
        self.assertEqual(response.status_code, 200)
        with ZipFile(io.BytesIO(response.data)) as archive:
            self.assertEqual(len(archive.namelist()), 3)
            for name in archive.namelist():
                workbook = load_workbook(io.BytesIO(archive.read(name)))
                sheet = workbook.active
                if '（TG）' in name:
                    self.assertEqual(sheet['A10'].value, 'KEYCODE:71755762*8A')
                else:
                    self.assertEqual(sheet['A8'].value, 'NZ' if '（NZ）' in name else 'AU')
                    self.assertEqual(sheet['A13'].value, 'QTY ISSUE PACK:8pcs Only')
                    self.assertEqual(sheet['I6'].value, 'a) 纸箱高度<15 cm，黄条 2cm')
                workbook.close()
