"""Document traceability must preserve source scope, decimals and view access."""
import unittest

from tests import test_materials_erp_sources_v2 as fixtures
from portal_tools.materials_erp.related_documents import related_documents
from portal_tools.materials_erp.sales_store import connect, set_order_approval
from portal_tools.materials_erp.inventory_store import create_inventory_doc, create_task_from_sales, create_bom, approve_bom
from portal_tools.materials_erp.inventory_edit import change_inventory_draft
from portal_tools.materials_erp.purchase_store import create_purchase_order, set_purchase_approval


class RelatedDocumentsTests(unittest.TestCase):
    setUp = fixtures.SourceDocumentTest.setUp

    def relations(self, source, identifier, denied=()):
        with connect(self.db) as db:
            return related_documents(db, source, identifier, lambda module: module not in denied)

    def task(self):
        set_order_approval(self.db, self.sales, approve=True, actor_id=7)
        bom = create_bom(self.db, product_id=self.product, version='V1', lines=[dict(material_id=self.material, usage='2')], actor_id=7)
        approve_bom(self.db, bom, 7)
        return create_task_from_sales(self.db, task_no='TRACE-TASK', sales_line_id=self.sales_line,
            bom_id=bom, warehouse_id=self.warehouse, task_quantity='3', actor_id=7)

    def receipt(self):
        other = create_purchase_order(self.db, order_no='OTHER-PO', supplier='供应商', currency='人民币',
            lines=[dict(product_id=self.product, quantity='10', tax_price='1')], actor_id=7)
        with connect(self.db) as db:
            other_line = db.execute('SELECT id FROM erp_purchase_lines_v2 WHERE order_id=?', (other,)).fetchone()[0]
        for order in (other, self.purchase):
            set_purchase_approval(self.db, order, approve=True, actor_id=7)
        return create_inventory_doc(self.db, doc_no='MIXED-RECEIPT', kind='采购入库', actor_id=7, lines=[
            dict(product_id=self.product, warehouse_id=self.warehouse, location_id=self.location, quantity=qty, purchase_line_id=line)
            for line, qty in [(self.purchase_line, '0.1'), (self.purchase_line, '0.2'), (other_line, '8')]])

    def test_mixed_order_receipt_only_sums_current_rows_and_tracks_delete_restore(self):
        receipt = self.receipt()
        rows = self.relations('purchase', self.purchase)
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]['quantities'], [('个', '0.3')])
        self.assertEqual(rows[0]['status'], '未审核')
        change_inventory_draft(self.db, receipt, action='删除', expected_revision=0, reason='测试', actor_id=7)
        self.assertEqual(self.relations('purchase', self.purchase), [])
        change_inventory_draft(self.db, receipt, action='恢复', expected_revision=1, reason='测试', actor_id=7)
        self.assertEqual(self.relations('purchase', self.purchase)[0]['quantities'], [('个', '0.3')])

    def test_task_procurement_units_and_reverse_links(self):
        task = self.task()
        purchase = create_purchase_order(self.db, order_no='TRACE-PO', supplier='供应商', currency='人民币',
            lines=[dict(product_id=self.product, quantity='2', tax_price='1'),
                   dict(product_id=self.material, quantity='0.1', tax_price='1'),
                   dict(product_id=self.material, quantity='0.2', tax_price='1'),
                   dict(product_id=self.material, quantity='9', tax_price='1')], actor_id=7)
        # Fixture allocations mimic a mixed shortage-plan order; the last row is unallocated.
        with connect(self.db) as db:
            ids = [r[0] for r in db.execute('SELECT id FROM erp_purchase_lines_v2 WHERE order_id=? ORDER BY id', (purchase,))]
            db.executemany('UPDATE erp_purchase_lines_v2 SET production_task_id=? WHERE id=?', [(task, i) for i in ids[:3]])
        rows = self.relations('task', task)
        self.assertEqual([(r['number'], r['quantities']) for r in rows], [
            ('SO-1', [('个', '3')]), ('TRACE-PO', [('个', '2'), ('米', '0.3')])])
        self.assertEqual(self.relations('purchase', purchase)[0]['quantities'], [('个', '2'), ('米', '0.3')])
        self.assertEqual(self.relations('sales', self.sales)[0]['number'], 'TRACE-TASK')
        page = self.client.get(f'/materials-erp/v2/production/task/{task}')
        self.assertEqual(page.status_code, 200)
        self.assertIn(f'href="/materials-erp/v2/purchase/{purchase}"', page.get_data(as_text=True))

    def test_view_only_links_and_denied_data_are_suppressed(self):
        self.receipt()
        self.denied.update({('inventory', 'create'), ('purchase', 'create')})
        url = f'/materials-erp/v2/purchase/{self.purchase}'
        page = self.client.get(url).get_data(as_text=True)
        self.assertIn('MIXED-RECEIPT', page)
        self.denied.add(('inventory', 'view'))
        page = self.client.get(url).get_data(as_text=True)
        self.assertNotIn('MIXED-RECEIPT', page)
        self.assertEqual(self.relations('purchase', self.purchase, denied=['inventory']), [])
        task = self.task()
        self.denied.add(('production', 'view'))
        self.assertNotIn('TRACE-TASK', self.client.get(f'/materials-erp/v2/sales/{self.sales}').get_data(as_text=True))
        self.assertEqual(self.relations('task', task, denied=['sales', 'purchase']), [])

    def test_sales_shipment_and_standalone_sales_schema(self):
        self.task()
        create_inventory_doc(self.db, doc_no='TRACE-SHIP', kind='销售出库', actor_id=7, lines=[
            dict(product_id=self.product, warehouse_id=self.warehouse, location_id=self.location, quantity='0.1', sales_line_id=self.sales_line),
            dict(product_id=self.product, warehouse_id=self.warehouse, location_id=self.location, quantity='0.2', sales_line_id=self.sales_line)])
        rows = self.relations('sales', self.sales)
        self.assertEqual(rows[0]['number'], 'TRACE-SHIP')
        self.assertEqual(rows[0]['quantities'], [('个', '0.3')])
        self.assertEqual(self.client.get(f'/materials-erp/v2/sales/{self.sales}').status_code, 200)
        from portal_tools.materials_erp.sales_store import initialize
        standalone = self.db.with_name('sales-only.db')
        initialize(standalone)
        with connect(standalone) as db:
            self.assertEqual(related_documents(db, 'sales', 1, lambda _: True), [])
