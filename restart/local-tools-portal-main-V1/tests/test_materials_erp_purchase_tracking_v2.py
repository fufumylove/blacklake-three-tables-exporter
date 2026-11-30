"""Receipt progress uses approved quantities and respects inventory visibility."""
from decimal import Decimal
import unittest
from tests import test_materials_erp_related_documents_v2 as related_tests
from portal_tools.materials_erp.sales_store import connect
from portal_tools.materials_erp.purchase_tracking import purchase_tracking
from portal_tools.materials_erp.inventory_store import approve_inventory_doc, reverse_inventory_doc
from portal_tools.materials_erp.inventory_edit import change_inventory_draft

class PurchaseTrackingTests(unittest.TestCase):
    setUp = related_tests.RelatedDocumentsTests.setUp
    receipt = related_tests.RelatedDocumentsTests.receipt

    def tracking(self, visible=True):
        with connect(self.db) as db:
            order = db.execute('SELECT * FROM erp_purchase_orders_v2 WHERE id=?',(self.purchase,)).fetchone()
            return purchase_tracking(db, order, can_view_inventory=visible)

    def test_receipt_approval_reverse_and_delete(self):
        receipt = self.receipt()
        t = self.tracking()
        self.assertEqual(t['receipt_status'], '待审核入库')
        self.assertEqual(t['lines'][0]['pending'], Decimal('0.3'))
        self.assertEqual(t['lines'][0]['remaining'], Decimal('10'))
        approve_inventory_doc(self.db, receipt, 7)
        t = self.tracking()
        self.assertEqual(t['receipt_status'], '部分入库')
        self.assertEqual(t['lines'][0]['received'], Decimal('0.3'))
        self.assertEqual(t['lines'][0]['remaining'], Decimal('9.7'))
        reverse_inventory_doc(self.db, receipt, 7)
        self.assertEqual(self.tracking()['lines'][0]['received'], Decimal(0))
        with connect(self.db) as db:
            revision = db.execute('SELECT revision FROM erp_inventory_docs_v2 WHERE id=?',(receipt,)).fetchone()[0]
        change_inventory_draft(self.db, receipt, action='删除', expected_revision=revision, reason='测试', actor_id=7)
        t = self.tracking()
        self.assertEqual(t['receipt_status'], '未入库')
        self.assertTrue(any(e['number']=='MIXED-RECEIPT' for e in t['events']))
        hidden = self.tracking(False)
        self.assertFalse(any(e['number']=='MIXED-RECEIPT' for e in hidden['events']))
        self.denied.add(('inventory','view'))
        page = self.client.get('/materials-erp/v2/purchase/'+str(self.purchase)).get_data(as_text=True)
        self.assertNotIn('MIXED-RECEIPT', page)
