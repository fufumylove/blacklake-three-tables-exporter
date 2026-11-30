"""Later confirmed customer PO revisions retain exactly one business plan."""
import unittest
from copy import deepcopy

from portal_tools.changxiang_ai_query.plan_versions import resolve_plan_versions
from portal_tools.changxiang_ai_query.source_integrity import SourceIntegrityError


class ExplicitPORevisionTests(unittest.TestCase):
    def setUp(self):
        common = dict(PurchasePlanNo='PLAN', CustomerNo='C1', SalesOrderNo='SO1')
        self.headers = [
            dict(common, rid='old', sid=1, CustomerContractNo='待定10',
                 ctime='2026-09-11 12:00:00', mtime='2026-09-11 14:00:00',
                 Remark='批次号：6300', ShippingDate='2026-12-04'),
            dict(common, rid='new', sid=2, CustomerContractNo='351840',
                 ctime='2026-09-22 18:23:00', mtime='2026-09-22 18:41:00',
                 Remark='批次号：6300\n9.22号客户合同号：待定10 更新为351840；原交期12.4号更新到12.18号',
                 ShippingDate='2026-12-18'),
        ]
        self.lines = {rid: [dict(ItemNo='K1', Unit='PCS', SOL_RecordID='SOL1', OrderQty='12')]
                      for rid in ('old', 'new')}

    def resolve(self):
        return resolve_plan_versions(self.headers, enabled=True, load_lines=lambda h:self.lines[h['rid']])

    def test_explicit_placeholder_to_actual_po_keeps_whole_latest_version(self):
        original=deepcopy(self.headers)
        result=self.resolve()
        self.assertFalse(result.version_conflicts)
        self.assertEqual([h['rid'] for h in result], ['new'])
        self.assertEqual(result[0]['CustomerContractNo'], '351840')
        self.assertEqual(result[0]['ShippingDate'], '2026-12-18')
        self.assertEqual(self.headers, original)

    def test_generic_note_wrong_direction_partial_values_and_unrelated_number_fail(self):
        for note in ('改交期', '客户合同号：待定1 更新为351840',
                     '客户合同号：待定10 更新为3518400', '客户合同号：351840 更新为待定10',
                     '数量：待定10 更新为351840', '客户合同号：待定10；更新为351840',
                     '供应商PO：待定10 更新为351840', '客户合同号：待定10 更新为351840 / 351841',
                     '客户合同号：待定10 更新为351840 351841',
                     '拟将客户合同号：待定10 更新为351840，尚未确认',
                     '客户合同号：待定10 更新为351840，此变更已撤销'):
            with self.subTest(note=note):
                self.headers[1]['Remark']='批次号：6300\n'+note
                result=self.resolve()
                self.assertEqual(len(result.version_conflicts), 1)
                with self.assertRaisesRegex(SourceIntegrityError, '采购计划 PLAN'):
                    result.assert_resolved(self.headers[1])

    def test_old_note_cannot_authorize_new_po_change(self):
        self.headers[0]['Remark']=self.headers[1]['Remark']
        self.headers[1]['Remark']+='\n交期更新'
        self.assertTrue(self.resolve().version_conflicts)

    def test_po_evidence_cannot_override_customer_sales_line_or_time_conflicts(self):
        for key,value in (('CustomerNo','C2'),('SalesOrderNo','SO2'),('sid',1),
                          ('ctime','2026-09-11 13:00:00'),('CustomerContractNo','')):
            with self.subTest(key=key):
                original=self.headers[1][key]
                self.headers[1][key]=value
                self.assertTrue(self.resolve().version_conflicts)
                self.headers[1][key]=original
        self.lines['new'][0]['SOL_RecordID']='OTHER'
        self.assertTrue(self.resolve().version_conflicts)


if __name__ == '__main__':
    unittest.main()
