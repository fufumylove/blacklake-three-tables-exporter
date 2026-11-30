"""Purchase contracts keep their commercial text and product snapshots atomically."""
from tests import test_materials_erp_print_v2 as print_tests
from portal_tools.materials_erp.purchase_store import create_purchase_order, update_purchase_order, set_purchase_approval
from portal_tools.materials_erp.purchase_contract import purchase_document, decode
from portal_tools.materials_erp.sales_store import connect
from portal_tools.materials_erp.print_settings import save_print_settings


class PurchaseContractTests(print_tests.PrintTests):
    # Reuse fixtures only, not the parent's test cases.
    test_every_document_prints_from_ledger = None
    test_paper_settings_and_separate_print_permission = None

    def create(self):
        return create_purchase_order(self.db, order_no='CONTRACT-1', supplier='测试供方', currency='USD',
            lines=[dict(product_id=self.product, quantity='3', tax_price='1.125', tax_rate='13', specification='30×20', details='蓝色', delivery_on='2026-12-10', notes='包装说明')],
            contract=dict(order_on='2026-10-28', buyer_name='合同需方', supplier_contact='供方经办', payment_terms='双方约定的结算方式\n第二行', quality_terms='<script>bad</script>'), actor_id=1)

    def update_args(self, identifier):
        with connect(self.db) as db:
            order = db.execute('SELECT * FROM erp_purchase_orders_v2 WHERE id=?',(identifier,)).fetchone()
            lines = [dict(r) for r in db.execute('SELECT * FROM erp_purchase_lines_v2 WHERE order_id=?',(identifier,))]
        return dict(supplier=order['supplier'], currency=order['currency'], lines=lines, expected_ids=[str(l['id']) for l in lines], expected_revision=order['revision'], actor_id=1)

    def test_print_snapshot_and_approved_edit_guard(self):
        identifier = self.create()
        set_purchase_approval(self.db, identifier, approve=True, actor_id=1)
        with connect(self.db) as db:
            db.execute("UPDATE erp_products_v2 SET name='更名后的商品',unit='套' WHERE id=?",(self.product,))
        save_print_settings(self.db, dict(company_name='新公司抬头', company_address='', company_phone='', paper='third-a4'), 1)
        body = self.preview('purchase', identifier, '3.38 USD')
        for value in ('size: A4 portrait','合同需方','30×20','蓝色','2026-12-10','供方经办','第二行','签字 / 盖章','&lt;script&gt;bad&lt;/script&gt;'):
            self.assertIn(value,body)
        self.assertNotIn('更名后的商品',body)
        self.assertNotIn('新公司抬头',body)
        with self.assertRaisesRegex(ValueError,'仅未审核'):
            update_purchase_order(self.db,identifier,**self.update_args(identifier),contract={'payment_terms':'越权变更'})
        self.denied_action = 'print'
        self.assertEqual(self.client.get(f'/materials-erp/v2/print/purchase/{identifier}').status_code,403)

    def test_invalid_contract_rolls_back_every_line_and_revision(self):
        identifier = self.create()
        original = self.update_args(identifier)
        for invalid in ({'order_on':'2026-02-30'}, {'payment_terms':'字'*1601}):
            args = self.update_args(identifier)
            args['lines'][0]['quantity'] = '99'
            with self.assertRaises(ValueError):
                update_purchase_order(self.db,identifier,**args,contract=invalid)
            self.assertEqual(self.update_args(identifier),original)
        args = self.update_args(identifier)
        args['lines'][0]['delivery_on'] = '2026-13-01'
        with self.assertRaises(ValueError):
            update_purchase_order(self.db,identifier,**args)
        self.assertEqual(self.update_args(identifier),original)
        args = self.update_args(identifier)
        args['lines'][0]['details'] = '修订颜色'
        update_purchase_order(self.db,identifier,**args,contract={'payment_terms':'新条款'})
        with connect(self.db) as db:
            doc = purchase_document(db,identifier)
            self.assertEqual(doc['contract']['payment_terms'],'新条款')
            self.assertEqual(doc['contract']['buyer_name'],'合同需方')
            self.assertEqual(doc['lines'][0]['details'],'修订颜色')
            self.assertEqual(doc['lines'][0]['specification'],'30×20')
        with self.assertRaisesRegex(ValueError,'已变化'):
            update_purchase_order(self.db,identifier,**args,contract={'buyer_name':'旧版本'})

    def test_contract_fields_save_through_permission_checked_form(self):
        from flask import Flask
        from pathlib import Path
        from portal_tools.materials_erp.operations_web import register_operations_v2
        app = Flask(__name__, template_folder=str(Path(__file__).resolve().parents[1] / 'templates'))
        app.secret_key = 'test'
        app.add_url_rule('/sales', endpoint='materials_erp_sales_v2', view_func=lambda: '')
        register_operations_v2(app, db_path=lambda:self.db, require_access=lambda *_:None, current_user_id=lambda:1, csrf_token=lambda:'csrf', can_write=lambda:True, can_action=lambda m,a:a != self.denied_action)
        client = app.test_client()
        identifier = self.create()
        args = self.update_args(identifier)
        line = args['lines'][0]
        key = str(line['id'])
        data = {'csrf_token':'csrf','revision':args['expected_revision'],'line_id':key,'supplier':'表单供应商','currency':'USD','contract_present':'1','order_on':'2026-10-28','buyer_name':'表单需方','payment_terms':'分行条款\n确认后付款','action':'save'}
        data.update({field+':'+key:str(line[field]) for field in ('product_id','quantity','tax_price','tax_rate')})
        data.update({'delivery_on:'+key:'2026-12-20','specification:'+key:'表单规格','details:'+key:'蓝色','notes:'+key:'测试备注'})
        response = client.post(f'/materials-erp/v2/purchase/{identifier}',data=data)
        self.assertEqual(response.status_code,302)
        body = client.get(response.location).get_data(as_text=True)
        for value in ('表单需方','表单规格','2026-12-20','分行条款'):
            self.assertIn(value,body)
        body = client.get(f'/materials-erp/v2/print/purchase/{identifier}').get_data(as_text=True)
        self.assertIn('表单供应商',body)
        self.assertIn('3.38 USD',body)
        self.denied_action = 'create'
        self.assertEqual(client.post(f'/materials-erp/v2/purchase/{identifier}',data=data).status_code,403)
        readonly = client.get(f'/materials-erp/v2/purchase/{identifier}').get_data(as_text=True)
        self.assertNotIn('id="purchase-editor"', readonly)
        self.assertNotIn('修改后保存更新金额', readonly)
        for value in ('表单供应商', '表单需方', '表单规格', '分行条款\n确认后付款', '3.38 USD'):
            self.assertIn(value, readonly)
        self.denied_action = None
        set_purchase_approval(self.db, identifier, approve=True, actor_id=1)
        with connect(self.db) as db:
            db.execute("UPDATE erp_products_v2 SET name='已更名的基础商品' WHERE id=?", (self.product,))
        readonly = client.get(f'/materials-erp/v2/purchase/{identifier}').get_data(as_text=True)
        self.assertNotIn('id="purchase-editor"', readonly)
        self.assertNotIn('已更名的基础商品', readonly)
        self.assertIn('成品 &lt;script&gt;alert(1)&lt;/script&gt;', readonly)
        self.assertNotIn('<script>alert(1)</script>', readonly)
        self.assertIn('反审核整单', readonly)
        rejected = client.post(f'/materials-erp/v2/purchase/{identifier}',data=data)
        self.assertEqual(rejected.status_code, 400)
        self.assertIn('仅未审核采购订单可以修改', rejected.get_data(as_text=True))
        self.assertIn('id="purchase-editor"', rejected.get_data(as_text=True))
        self.assertIn('分行条款\n确认后付款', rejected.get_data(as_text=True))
