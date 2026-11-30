"""Printable money and long contracts retain every saved field across paper choices."""
import unittest
from decimal import Decimal

from portal_tools.materials_erp.print_amounts import rmb_uppercase
from portal_tools.materials_erp.purchase_store import create_purchase_order
from tests import test_materials_erp_print_v2 as print_tests


class UppercaseTests(unittest.TestCase):
    def test_zero_fraction_rounding_and_group_gaps(self):
        cases = {
            '0': '零元整', '0.01': '零元壹分', '0.10': '零元壹角',
            '1.01': '壹元零壹分', '10.10': '壹拾元壹角',
            '1001.005': '壹仟零壹元零壹分', '9999.999': '壹万元整',
            '10001': '壹万零壹元整', '10010001': '壹仟零壹万零壹元整',
            '100000001': '壹亿零壹元整', '100010000': '壹亿零壹万元整',
            '1000010000001': '壹万亿零壹仟万零壹元整',
        }
        for value, expected in cases.items():
            with self.subTest(value=value):
                self.assertEqual(rmb_uppercase(Decimal(value), 'CNY'), expected)
                self.assertEqual(rmb_uppercase(value, '人民币'), expected)
        for currency in ('USD', 'HKD', 'EUR', '元', ''):
            self.assertEqual(rmb_uppercase('100', currency), '')
        for invalid in ('-1', 'NaN', 'Infinity', '10000000000000000', '9999999999999999.999'):
            self.assertEqual(rmb_uppercase(invalid, 'RMB'), '')


class ContractPrintLayoutTests(print_tests.PrintTests):
    test_every_document_prints_from_ledger = None
    test_paper_settings_and_separate_print_permission = None

    def test_all_papers_keep_long_contract_and_do_not_duplicate_total(self):
        identifier = create_purchase_order(self.db, order_no='LONG-PRINT-1', supplier='演示供方', currency='CNY',
            lines=[dict(product_id=self.raw, quantity='3', tax_price='1.125', tax_rate=str(n % 2 * 13),
                        details=f'ROW-{n:03d}-END', notes=f'NOTE-{n:03d}-END') for n in range(1, 61)],
            contract=dict(payment_terms='约定条款\n' * 100 + 'TERM-END', buyer_name='演示需方'), actor_id=1)
        for paper in ('a4-portrait', 'a4-landscape', 'third-a4'):
            response = self.client.get(f'/materials-erp/v2/print/purchase/{identifier}?paper={paper}')
            self.assertEqual(response.status_code, 200)
            body = response.get_data(as_text=True)
            for n in range(1, 61):
                self.assertEqual(body.count(f'ROW-{n:03d}-END'), 1)
                self.assertEqual(body.count(f'NOTE-{n:03d}-END'), 1)
            self.assertIn('TERM-END', body)
            self.assertIn('贰佰零贰元捌角', body)
            self.assertEqual(body.count('合计含税金额：'), 1)
            self.assertIn('202.80 CNY', body)
            self.assertIn('签字 / 盖章', body)
            header = body.split('<thead>')[1].split('</thead>')[0]
            self.assertIn('状态：未审核', header)
            self.assertIn('币别：CNY', header)
            signature = body.split('<footer class="contract-closing">')[1]
            self.assertIn('采购合同：LONG-PRINT-1', signature)
        identifier = create_purchase_order(self.db, order_no='FOREIGN-PRINT-1', supplier='演示供方', currency='USD',
            lines=[dict(product_id=self.raw, quantity='1', tax_price='3')], actor_id=1)
        self.assertNotIn('人民币大写', self.client.get(f'/materials-erp/v2/print/purchase/{identifier}').get_data(as_text=True))
