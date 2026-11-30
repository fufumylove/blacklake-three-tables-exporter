"""Business printouts preserve source identity and never add incompatible units."""
from decimal import Decimal

from portal_tools.materials_erp.print_layout import layout
from portal_tools.materials_erp.print_web import document
from portal_tools.materials_erp.inventory_store import create_inventory_doc, create_bom, approve_bom, create_task_from_sales
from portal_tools.materials_erp.purchase_store import create_purchase_order, set_purchase_approval
from portal_tools.materials_erp.sales_store import connect, import_orders, set_order_approval
from portal_tools.materials_erp.stocktake_store import create_stocktake
from tests import test_materials_erp_print_v2 as print_tests


class BusinessPrintTests(print_tests.PrintTests):
    test_every_document_prints_from_ledger = None
    test_paper_settings_and_separate_print_permission = None

    def line(self, product=None, quantity='1', **extra):
        return dict(product_id=product or self.raw, warehouse_id=self.warehouse,
                    location_id=self.location, quantity=quantity, **extra)

    def sale(self):
        import_orders(self.db, {'items':[dict(source_row=1,order_no='SOURCE-S',order_on='2026-10-29',
            customer_code='DEMO',customer_name='演示客户',po_number='PO-TRACE',currency='USD',notes='',
            product_code='F',product_name='成品',unit='个',quantity='3',tax_price='1.125',tax_rate='13',delivery_on='2026-12-15')],
            'errors':[]}, mode='新增', actor_id=1)
        with connect(self.db) as db:
            sale = db.execute('SELECT id FROM sales_orders_v2').fetchone()[0]
            line = db.execute('SELECT id FROM sales_order_lines_v2').fetchone()[0]
        set_order_approval(self.db, sale, approve=True, actor_id=1)
        return sale, line

    def test_source_per_line_and_retired_rows_excluded(self):
        purchase = create_purchase_order(self.db,order_no='SOURCE-P',supplier='演示供应商',currency='CNY',
            lines=[dict(product_id=self.raw,quantity='10',tax_price='1')],actor_id=1)
        set_purchase_approval(self.db,purchase,approve=True,actor_id=1)
        with connect(self.db) as db:
            source = db.execute('SELECT id FROM erp_purchase_lines_v2').fetchone()[0]
        identifier = create_inventory_doc(self.db,doc_no='RECEIPT-TRACE',kind='采购入库',
            lines=[self.line(quantity='2.5',purchase_line_id=source),self.line(quantity='1',purchase_line_id=source)],actor_id=1)
        with connect(self.db) as db:
            # Retired revisions must never reappear in a current printable document.
            db.execute('UPDATE erp_inventory_lines_v2 SET retired=1 WHERE id=(SELECT max(id) FROM erp_inventory_lines_v2)')
        with connect(self.db) as db:
            data = document(db,'inventory',identifier)
        self.assertEqual(data['columns'][-1], '源单单号')
        self.assertEqual(len(data['rows']), 1)
        self.assertEqual(data['rows'][0][-2:], ['2.5','SOURCE-P'])
        sale, source = self.sale()
        outgoing = create_inventory_doc(self.db,doc_no='OUT-TRACE',kind='销售出库',lines=[self.line(self.product,sales_line_id=source)],actor_id=1)
        with connect(self.db) as db:
            self.assertEqual(document(db,'inventory',outgoing)['rows'][0][-1], 'SOURCE-S')
        for paper in ('a4-portrait','a4-landscape','third-a4'):
            body = self.client.get(f'/materials-erp/v2/print/inventory/{identifier}?paper={paper}').get_data(as_text=True)
            self.assertIn('RECEIPT-TRACE',body)
            self.assertIn('SOURCE-P',body)
            self.assertIn('米合计：',body)
            self.assertIn('数量 2.5',body)
            self.assertIn('共 1 条',body)

    def test_mixed_units_and_signed_stocktake_totals(self):
        identifier = create_inventory_doc(self.db,doc_no='MIXED',kind='其他入库',
            lines=[self.line(quantity='2.25'),self.line(quantity='0.75'),self.line(self.product,quantity='4')],actor_id=1)
        with connect(self.db) as db:
            data = document(db,'inventory',identifier)
        info = layout(data['columns'], data['rows'])
        self.assertEqual(info['quantity_totals'], [('米',{'数量':Decimal('3')}),('个',{'数量':Decimal('4')})])
        self.assertAlmostEqual(sum(info['column_widths']),100)
        count = create_stocktake(self.db,doc_no='COUNT-MIXED',lines=[self.line(counted='2'),self.line(self.product,counted='4')],actor_id=1)
        with connect(self.db) as db:
            db.execute("UPDATE erp_stocktake_lines_v2 SET snapshot='5' WHERE stocktake_id=? AND product_id=?",(count,self.raw))
        with connect(self.db) as db:
            data = document(db,'stocktake',count)
        sums = dict(layout(data['columns'],data['rows'])['quantity_totals'])
        self.assertEqual(sums['米'],{'账面数量':Decimal('5'),'实盘数量':Decimal('2'),'差异':Decimal('-3')})
        self.assertEqual(sums['个']['差异'],Decimal('4'))
        self.assertEqual(layout(['单位','每件用量'],[['米','1'],['米','2']])['quantity_totals'],[])

    def test_draft_task_print_contains_saved_requirements_and_fulfilment_context(self):
        sale, source = self.sale()
        bom = create_bom(self.db,product_id=self.product,version='V-TRACE',lines=[dict(material_id=self.raw,usage='2')],actor_id=1)
        approve_bom(self.db,bom,1)
        task = create_task_from_sales(self.db,sales_line_id=source,bom_id=bom,warehouse_id=self.warehouse,
                                      task_no='TASK-TRACE',task_quantity='3',actor_id=1)
        with connect(self.db) as db:
            data = document(db,'task',task)
        headers = dict(data['headers'])
        self.assertEqual(headers['状态'],'未审核')
        self.assertEqual(headers['客户'],'演示客户')
        self.assertEqual(headers['PO Number'],'PO-TRACE')
        self.assertEqual(headers['交货日期'],'2026-12-15')
        self.assertEqual(headers['领料仓库'],'仓库')
        self.assertEqual(data['rows'][0][-3:],['6','0',Decimal('6')])
        self.assertIn('未领数量', data['columns'])
        self.assertIn('不等于缺料', data['notes'])
        self.assertEqual(data['reference'],'TASK-TRACE')
        self.preview('task',task,'需求数量 6')
        with connect(self.db) as db:
            db.execute("UPDATE erp_reservations_v2 SET issued='7' WHERE task_id=?", (task,))
            self.assertEqual(document(db, 'task', task)['rows'][0][-1], Decimal('0'))
