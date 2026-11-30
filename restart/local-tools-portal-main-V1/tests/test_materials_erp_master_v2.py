"""Master edits must preserve identities, stock, and workflow availability."""
import json
import sqlite3
import tempfile
import unittest
from pathlib import Path
from flask import Flask
from portal_tools.materials_erp.inventory_store import (
    add_master, create_inventory_doc, approve_inventory_doc, reverse_inventory_doc,
    create_bom, approve_bom, initialize, stock_balance,
)
from portal_tools.materials_erp.inventory_edit import change_inventory_draft
from portal_tools.materials_erp.master_store import update_master, query_records, record
from portal_tools.materials_erp.sales_store import connect
from portal_tools.materials_erp.purchase_store import create_purchase_order
from portal_tools.materials_erp.stocktake_store import create_stocktake, set_stocktake_approval
from portal_tools.materials_erp.operations_web import register_operations_v2


class MasterTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.path = Path(temp.name)/'erp.db'
        self.product = add_master(self.path, 'product', code='P1', name='面料', unit='米', details='蓝色', actor_id=1)
        self.warehouse = add_master(self.path, 'warehouse', code='W1', name='主仓', actor_id=1)
        self.location = add_master(self.path, 'location', code='L1', name='A区', warehouse_id=self.warehouse, actor_id=1)

    def get(self, kind, identifier):
        with connect(self.path) as db:
            return dict(record(db, kind, identifier))

    def change(self, kind='product', identifier=None, action='save', revision=None, **values):
        identifier = identifier or self.product
        old = self.get(kind, identifier)
        return update_master(self.path, kind, identifier, values={**old, **values}, expected_revision=old['revision'] if revision is None else revision, actor_id=1, action=action, reason='核对资料')

    def inbound(self):
        return create_inventory_doc(self.path, doc_no='IN1', kind='其他入库', actor_id=1, lines=[dict(product_id=self.product, warehouse_id=self.warehouse, location_id=self.location, quantity='3')])

    def test_unused_edit_history_identity_and_stale_conflict(self):
        self.change(code='P2', unit='码', name='蓝色面料')
        saved = self.get('product', self.product)
        self.assertEqual((saved['code'], saved['unit'], saved['revision']), ('P2','码',1))
        with self.assertRaisesRegex(ValueError, '已被修改'):
            self.change(revision=0, name='陈旧提交')
        with connect(self.path) as db:
            histories = db.execute('SELECT * FROM erp_master_history_v2').fetchall()
            self.assertEqual(len(histories), 1)
            self.assertEqual(json.loads(histories[0]['before_json'])['unit'], '米')
        add_master(self.path, 'product', code='OTHER', name='另一个', unit='米', actor_id=1)
        with self.assertRaises(sqlite3.IntegrityError):
            self.change(code='OTHER',name='不应保存')
        self.assertEqual(self.get('product', self.product)['name'], '蓝色面料')

    def test_used_product_and_location_identities_protected_names_editable(self):
        doc = self.inbound()
        for kwargs in ({'code':'NEW'}, {'unit':'个'}):
            with self.assertRaisesRegex(ValueError,'已使用'):
                self.change(**kwargs)
        other = add_master(self.path, 'warehouse',code='W2',name='副仓',actor_id=1)
        with self.assertRaisesRegex(ValueError,'已使用'):
            self.change(kind='location',identifier=self.location,warehouse_id=other)
        self.change(name='面料新名称',details='补充说明')
        approve_inventory_doc(self.path,doc,1)
        self.assertEqual(stock_balance(self.path,self.product,self.warehouse)['actual'],3)
        self.assertEqual(self.get('product',self.product)['code'],'P1')

    def test_disable_blocks_drafts_stock_then_allows_recovered_zero(self):
        doc = self.inbound()
        for kind, identifier in [('product',self.product),('warehouse',self.warehouse),('location',self.location)]:
            with self.assertRaisesRegex(ValueError, '未审核'):
                self.change(kind,identifier,action='disable')
        approve_inventory_doc(self.path,doc,1)
        with self.assertRaisesRegex(ValueError,'即时库存'):
            self.change(action='disable')
        reverse_inventory_doc(self.path,doc,1)
        with self.assertRaisesRegex(ValueError,'未审核'):
            self.change(action='disable')
        change_inventory_draft(self.path,doc,action='删除',expected_revision=2,reason='测试回收',actor_id=1)
        self.change(action='disable')
        with self.assertRaisesRegex(ValueError,'已停用'):
            create_bom(self.path,product_id=self.product,version='1',lines=[dict(material_id=self.product,usage='1')],actor_id=1)
        with self.assertRaisesRegex(ValueError,'已停用'):
            change_inventory_draft(self.path,doc,action='恢复',expected_revision=3,reason='测试恢复',actor_id=1)
        self.change(action='enable')
        change_inventory_draft(self.path,doc,action='恢复',expected_revision=3,reason='测试恢复',actor_id=1)
        self.assertEqual(stock_balance(self.path,self.product,self.warehouse)['actual'],0)

    def test_reversal_cannot_recreate_stock_in_disabled_location(self):
        approve_inventory_doc(self.path, self.inbound(), 1)
        outbound = create_inventory_doc(self.path, doc_no='OUT1', kind='其他出库', actor_id=1,
            lines=[dict(product_id=self.product, warehouse_id=self.warehouse, location_id=self.location, quantity='3')])
        approve_inventory_doc(self.path, outbound, 1)
        self.change('location', self.location, action='disable')
        with self.assertRaisesRegex(ValueError, '先启用后反审核'):
            reverse_inventory_doc(self.path, outbound, 1)
        self.assertEqual(stock_balance(self.path, self.product, self.warehouse)['actual'], 0)
        self.change('location', self.location, action='enable')
        reverse_inventory_doc(self.path, outbound, 1)
        self.assertEqual(stock_balance(self.path, self.product, self.warehouse)['actual'], 3)

    def test_stocktake_reversal_respects_disabled_master(self):
        approve_inventory_doc(self.path, self.inbound(), 1)
        count = create_stocktake(self.path, doc_no='COUNT0', actor_id=1,
            lines=[dict(product_id=self.product, warehouse_id=self.warehouse, location_id=self.location, counted='0')])
        set_stocktake_approval(self.path, count, approve=True, actor_id=1)
        self.change('location', self.location, action='disable')
        with self.assertRaisesRegex(ValueError, '先启用后反审核'):
            set_stocktake_approval(self.path, count, approve=False, actor_id=1)
        self.assertEqual(stock_balance(self.path, self.product, self.warehouse)['actual'], 0)
        self.change('location', self.location, action='enable')
        set_stocktake_approval(self.path, count, approve=False, actor_id=1)
        self.assertEqual(stock_balance(self.path, self.product, self.warehouse)['actual'], 3)

    def test_disable_stock_by_location_not_net_sum_and_parent_enable_guard(self):
        other = add_master(self.path,'location',code='L2',name='B区',warehouse_id=self.warehouse,actor_id=1)
        doc = self.inbound()
        with connect(self.path) as db:
            line_id=db.execute('SELECT id FROM erp_inventory_lines_v2 WHERE doc_id=?',(doc,)).fetchone()[0]
            for location,qty in [(self.location,'3'),(other,'-3')]:
                db.execute('INSERT INTO erp_stock_movements_v2(doc_id,line_id,product_id,warehouse_id,location_id,delta,actor_id) VALUES(?,?,?,?,?,?,1)',(doc,line_id,self.product,self.warehouse,location,qty))
        with self.assertRaisesRegex(ValueError,'即时库存'):
            self.change(kind='warehouse',identifier=self.warehouse,action='disable')
        empty = add_master(self.path,'warehouse',code='EMPTY',name='空仓',actor_id=1)
        slot = add_master(self.path,'location',code='A',name='空仓位',warehouse_id=empty,actor_id=1)
        self.change(kind='location',identifier=slot,action='disable')
        self.change(kind='warehouse',identifier=empty,action='disable')
        with self.assertRaisesRegex(ValueError,'所属仓库已停用'):
            self.change(kind='location',identifier=slot,action='enable')
        self.change(kind='warehouse',identifier=empty,action='enable')
        self.change(kind='location',identifier=slot,action='enable')

    def test_pending_purchase_stocktake_and_bom_reapproval(self):
        create_purchase_order(self.path,order_no='PO',supplier='供应商',currency='CNY',lines=[dict(product_id=self.product,quantity='2',tax_price='1',tax_rate='0')],actor_id=1)
        with self.assertRaisesRegex(ValueError,'未完成'):
            self.change(action='disable')
        create_stocktake(self.path,doc_no='COUNT',lines=[dict(product_id=self.product,warehouse_id=self.warehouse,location_id=self.location,counted='0')],actor_id=1)
        with self.assertRaisesRegex(ValueError,'盘点'):
            self.change(kind='location',identifier=self.location,action='disable')
        fresh=add_master(self.path,'product',code='F',name='成品',unit='个',actor_id=1)
        bom=create_bom(self.path,product_id=fresh,version='1',lines=[dict(material_id=self.product,usage='1')],actor_id=1)
        self.change(identifier=fresh,action='disable')
        with self.assertRaisesRegex(ValueError,'停用'):
            approve_bom(self.path,bom,1)
        self.change(identifier=fresh,action='enable')
        approve_bom(self.path,bom,1)
        with self.assertRaisesRegex(ValueError,'BOM'):
            self.change(identifier=fresh,action='disable')

    def client(self):
        self.actions={'view','create','print','approve','reverse'}
        app=Flask(__name__,template_folder=str(Path(__file__).resolve().parents[1]/'templates'))
        app.secret_key='test'
        app.add_url_rule('/materials-erp/v2/sales',endpoint='materials_erp_sales_v2',view_func=lambda:'')
        register_operations_v2(app,db_path=lambda:self.path,require_access=lambda *_:None,current_user_id=lambda:1,csrf_token=lambda:'csrf',can_write=lambda:True,can_action=lambda _,action:action in self.actions)
        return app.test_client()

    def test_http_permission_errors_original_revision_and_audit(self):
        client=self.client()
        url=f'/materials-erp/v2/master/product/{self.product}'
        body=client.get(url).get_data(as_text=True)
        self.assertIn('资料信息',body)
        values=dict(csrf_token='csrf',revision='0',action='save',code='P1',name='改名',unit='米',details='')
        self.assertEqual(client.post(url,data={**values,'csrf_token':'wrong'}).status_code,403)
        bad=client.post(url,data={**values,'unit':''})
        self.assertEqual(bad.status_code,400)
        self.assertIn('value="改名"',bad.get_data(as_text=True))
        self.assertEqual(client.post(url,data=values).status_code,302)
        stale=client.post(url,data={**values,'name':'旧页面'})
        self.assertEqual(stale.status_code,400)
        self.assertIn('name="revision" value="0"',stale.get_data(as_text=True))
        self.actions={'view','print'}
        self.assertEqual(client.post(url,data={**values,'revision':'1'}).status_code,403)
        self.assertNotIn('保存资料',client.get(url).get_data(as_text=True))
        self.actions=set()
        self.assertEqual(client.get(url).status_code,403)

    def test_list_filters_pagination_and_filtered_print(self):
        client=self.client()
        with connect(self.path) as db:
            db.executemany('INSERT INTO erp_products_v2(code,name,unit) VALUES(?,?,?)',[(f'Z{i:03}',f'商品{i}','个') for i in range(55)])
        page=client.get('/materials-erp/v2/master?kind=product&page=2').get_data(as_text=True)
        self.assertIn('第 2 / 2 页',page)
        self.assertIn('Z054',page)
        self.assertNotIn('Z001',page)
        self.change(action='disable')
        disabled=client.get('/materials-erp/v2/master?kind=product&status=disabled').get_data(as_text=True)
        self.assertIn('P1',disabled)
        self.assertNotIn('Z001',disabled)
        printed=client.get('/materials-erp/v2/print/master/0?category=product&status=disabled').get_data(as_text=True)
        self.assertIn('P1',printed)
        self.assertNotIn('Z001',printed)
        self.assertNotIn('W1',printed)
        with connect(self.path) as db:
            self.assertEqual(query_records(db,'product','%'),[])
        self.assertEqual(client.get('/materials-erp/v2/master?kind=untrusted').status_code,404)
        self.assertEqual(client.get('/materials-erp/v2/master?status=invalid').status_code,400)
        self.assertEqual(client.get('/materials-erp/v2/master/warehouse/999').status_code,404)

    def test_migration_retains_existing_rows_and_basic_kind_isolation(self):
        supplier=add_master(self.path,'supplier',code='S1',name='供应商',details='联系人',actor_id=1)
        initialize(self.path); initialize(self.path)
        self.assertEqual(self.get('product',self.product)['details'],'蓝色')
        self.change(kind='supplier',identifier=supplier,name='供方更新')
        with self.assertRaisesRegex(ValueError,'不存在'):
            update_master(self.path,'product',999,values={},expected_revision=0,actor_id=1)
        client=self.client()
        self.assertEqual(client.get(f'/materials-erp/v2/master/department/{supplier}').status_code,404)
        self.assertEqual(self.get('supplier',supplier)['name'],'供方更新')


    def test_structured_fields_validation_history_and_legacy_updates(self):
        supplier = add_master(self.path, 'supplier', code='S-STRUCT', name='演示供应商',
                              fields=dict(contact_name='测试联系人', phone='+86 000 123', email='sample@example.test',
                                          address='演示地址', tax_number='TEST-TAX', payment_terms='验收后30天'), actor_id=1)
        self.change('supplier', supplier, phone='010-0000', payment_terms='验收后45天')
        saved = self.get('supplier', supplier)
        self.assertEqual((saved['contact_name'], saved['phone'], saved['payment_terms']), ('测试联系人','010-0000','验收后45天'))
        # Older callers may submit only the original fields; structured data survives.
        update_master(self.path, 'supplier', supplier, values=dict(code='S-STRUCT', name='改名', details=''), expected_revision=1, actor_id=1)
        self.assertEqual(self.get('supplier', supplier)['payment_terms'], '验收后45天')
        for fields, message in [(dict(email='invalid'), '邮箱'), (dict(phone='x'*81), '联系电话')]:
            with self.assertRaisesRegex(ValueError, message):
                self.change('supplier', supplier, **fields)
        self.assertEqual(self.get('supplier', supplier)['revision'], 2)
        with connect(self.path) as db:
            history = db.execute('SELECT * FROM erp_master_history_v2 WHERE record_id=? AND kind=? ORDER BY id', (supplier,'supplier')).fetchall()
            self.assertEqual(len(history), 2)
            self.assertEqual(json.loads(history[0]['before_json'])['payment_terms'], '验收后30天')
            self.assertEqual(json.loads(history[0]['after_json'])['payment_terms'], '验收后45天')
        for kind in ('currency', 'unit'):
            identifier = add_master(self.path, kind, code='EN', name='英文资料', fields=dict(symbol='$', english_name='Example', email='ignored-invalid'), actor_id=1)
            self.assertEqual(self.get(kind,identifier)['english_name'], 'Example')
            self.assertEqual(self.get(kind,identifier)['email'], '')
        initialize(self.path); initialize(self.path)
        self.assertEqual(self.get('supplier', supplier)['contact_name'], '测试联系人')

    def test_structured_schema_migrates_legacy_catalogue_without_rewriting_notes(self):
        legacy = self.path.parent / 'legacy.db'
        with sqlite3.connect(legacy) as db:
            db.execute('''CREATE TABLE erp_basic_records_v2 (
                id INTEGER PRIMARY KEY, kind TEXT NOT NULL, code TEXT NOT NULL,
                name TEXT NOT NULL, details TEXT NOT NULL DEFAULT '',
                active INTEGER NOT NULL DEFAULT 1, UNIQUE(kind,code))''')
            db.execute("INSERT INTO erp_basic_records_v2(kind,code,name,details) VALUES('supplier','OLD','旧资料','历史联系人备注')")
        initialize(legacy); initialize(legacy)
        with connect(legacy) as db:
            row = dict(record(db, 'supplier', 1))
            self.assertEqual((row['code'],row['details'],row['contact_name'],row['revision']), ('OLD','历史联系人备注','',0))
            self.assertIsNone(row['parent_id'])
            self.assertEqual(db.execute('PRAGMA foreign_key_check').fetchall(), [])

    def test_department_hierarchy_employee_relation_and_atomic_rejection(self):
        parent = add_master(self.path, 'department', code='D1', name='总部门', actor_id=1)
        child = add_master(self.path, 'department', code='D2', name='采购部', fields=dict(parent_id=parent), actor_id=1)
        employee = add_master(self.path, 'employee', code='E1', name='演示职员', fields=dict(department_id=child, job_title='采购员'), actor_id=1)
        for target in (parent, child):
            with self.assertRaisesRegex(ValueError, '下级部门'):
                self.change('department', parent, parent_id=target, name='不应保存')
        self.assertEqual(self.get('department',parent)['name'], '总部门')
        with self.assertRaisesRegex(ValueError, '不存在'):
            self.change('employee', employee, department_id=employee)
        with connect(self.path) as db:
            db.execute('UPDATE erp_basic_records_v2 SET active=0 WHERE id=?', (child,))
        with self.assertRaisesRegex(ValueError, '停用'):
            add_master(self.path, 'employee', code='BAD', name='失败', fields=dict(department_id=child), actor_id=1)
        self.change('employee', employee, job_title='采购经理')
        self.assertEqual(self.get('employee',employee)['department_id'], child)
        self.change('employee', employee, department_id='')
        self.assertIsNone(self.get('employee',employee)['department_id'])
        with connect(self.path) as db:
            self.assertFalse(db.execute("SELECT 1 FROM erp_basic_records_v2 WHERE code='BAD'").fetchone())
            history = db.execute("SELECT before_json FROM erp_master_history_v2 WHERE kind='employee' ORDER BY id DESC LIMIT 1").fetchone()
            self.assertIn('D2 · 采购部', json.loads(history[0])['department_id_label'])

    def test_structured_http_error_retention_permissions_and_print(self):
        client = self.client()
        values = dict(csrf_token='csrf', code='WEB-S', name='演示供方', contact_name='<测试>',
                      email='bad', phone='123', payment_terms='验收后付款', address='地址', tax_number='TAX')
        url = '/materials-erp/v2/master?kind=supplier'
        bad = client.post(url, data=values)
        self.assertEqual(bad.status_code, 400)
        body = bad.get_data(as_text=True)
        for text in ('class="erp-create-page"', '&lt;测试&gt;', 'value="bad"', '验收后付款'):
            self.assertIn(text, body)
        self.assertEqual(client.post(url, data={**values,'email':'demo@example.test'}).status_code, 302)
        with connect(self.path) as db:
            supplier = db.execute("SELECT id FROM erp_basic_records_v2 WHERE code='WEB-S'").fetchone()[0]
        detail = f'/materials-erp/v2/master/supplier/{supplier}'
        bad = client.post(detail, data={**values, 'revision':'0', 'action':'save'})
        self.assertEqual(bad.status_code,400)
        self.assertIn('value="bad"', bad.get_data(as_text=True))
        self.assertEqual(client.post(detail, data={**values,'email':'edited@example.test','revision':'0'}).status_code,302)
        history = client.get(detail).get_data(as_text=True)
        self.assertIn('demo@example.test',history)
        self.assertIn('edited@example.test',history)
        stale = client.post(detail,data={**values,'email':'retry@example.test','revision':'0'})
        self.assertEqual(stale.status_code,400)
        self.assertIn('name="revision" value="0"',stale.get_data(as_text=True))
        for route in (url, '/materials-erp/v2/print/master/0?category=supplier', '/materials-erp/v2/print/master/0'):
            response=client.get(route)
            self.assertEqual(response.status_code,200)
            for text in ('edited@example.test','验收后付款','TAX'):
                self.assertIn(text,response.get_data(as_text=True))
        department = add_master(self.path,'department',code='WEB-D',name='采购部门',actor_id=1)
        for kind, fields in [('department',dict(parent_id='9999')),('employee',dict(department_id='9999'))]:
            response=client.post('/materials-erp/v2/master?kind='+kind,data=dict(csrf_token='csrf',code='BAD',name='保留',**fields))
            self.assertEqual(response.status_code,400)
            self.assertIn('部门不可用（9999）',response.get_data(as_text=True))
        for kind in ('employee','department','currency','unit'):
            self.assertEqual(client.get('/materials-erp/v2/master?kind='+kind).status_code,200)
        self.actions={'view','print'}
        self.assertNotIn('保存资料',client.get(detail).get_data(as_text=True))
        self.assertEqual(client.post(detail,data={**values,'revision':'1'}).status_code,403)

    def test_readonly_master_details_and_saved_relations(self):
        client = self.client()
        department = add_master(self.path, 'department', code='D-ROOT', name='采购<总部>', actor_id=1)
        child = add_master(self.path, 'department', code='D-CHILD', name='采购一部', fields=dict(parent_id=department), actor_id=1)
        employee = add_master(self.path, 'employee', code='E1', name='测试人员', fields=dict(department_id=department, job_title='采购员'), actor_id=1)
        supplier = add_master(self.path, 'supplier', code='S1', name='供方', details='第一行\n第二行', fields=dict(payment_terms='预付30%\n验收70%', contact_name='<联系人>'), actor_id=1)
        currency = add_master(self.path, 'currency', code='USD', name='美元', fields=dict(symbol='$', english_name='US dollar'), actor_id=1)
        unit = add_master(self.path, 'unit', code='PCS', name='件', actor_id=1)
        product = add_master(self.path, 'product', code='P-UNIT', name='关联单位商品', unit_id=unit, actor_id=1)
        self.change('unit', unit, name='新单位名称')
        with connect(self.path) as db:
            db.execute('UPDATE erp_basic_records_v2 SET active=0 WHERE id IN (?,?)', (department, unit))
        self.actions = {'view'}
        for kind, identifier in [('product', product), ('warehouse', self.warehouse), ('location', self.location),
                                 ('department', child), ('employee', employee), ('supplier', supplier), ('currency', currency), ('unit', unit)]:
            with self.subTest(kind=kind):
                response = client.get(f'/materials-erp/v2/master/{kind}/{identifier}')
                self.assertEqual(response.status_code, 200)
                body = response.get_data(as_text=True)
                self.assertIn('erp-detail-fields', body)
                self.assertNotIn('id="master-edit"', body)
                self.assertNotIn('id="master-state"', body)
                self.assertNotIn('其他资料字段仍可维护', body)
        body = client.get(f'/materials-erp/v2/master/supplier/{supplier}').get_data(as_text=True)
        for text in ('预付30%\n验收70%', '第一行\n第二行', '&lt;联系人&gt;', '未填写'):
            self.assertIn(text, body)
        for kind, identifier in [('department', child), ('employee', employee)]:
            body = client.get(f'/materials-erp/v2/master/{kind}/{identifier}').get_data(as_text=True)
            self.assertIn(f'href="/materials-erp/v2/master/department/{department}"', body)
            self.assertIn('D-ROOT · 采购&lt;总部&gt;（已停用）', body)
        body = client.get(f'/materials-erp/v2/master/location/{self.location}').get_data(as_text=True)
        self.assertIn(f'href="/materials-erp/v2/master/warehouse/{self.warehouse}"', body)
        body = client.get(f'/materials-erp/v2/master/product/{product}').get_data(as_text=True)
        self.assertIn('<dt>保存单位</dt><dd>件</dd>', body)
        self.assertIn('PCS · 新单位名称（已停用）', body)
        self.assertIn(f'href="/materials-erp/v2/master/unit/{unit}"', body)
        self.assertEqual(self.get('product', product)['unit'], '件')
        self.actions.add('create')
        body = client.get(f'/materials-erp/v2/master/employee/{employee}').get_data(as_text=True)
        self.assertIn('id="master-edit"', body)
        self.assertIn('以下为已保存的关联资料', body)
        self.assertIn(f'href="/materials-erp/v2/master/department/{department}"', body)
        self.actions = set()
        self.assertEqual(client.get(f'/materials-erp/v2/master/employee/{employee}').status_code, 403)
