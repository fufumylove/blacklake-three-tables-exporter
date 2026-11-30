import tempfile
import unittest
from pathlib import Path
from flask import Flask
from portal_tools.materials_erp.operations_web import register_operations_v2
from portal_tools.materials_erp.sales_web import register_sales_v2
from portal_tools.materials_erp.permission_store import has_permission, has_usage_permission, MODULES, create_role, set_membership
from portal_tools.materials_erp.sales_store import connect


class PermissionWebTest(unittest.TestCase):
    def test_shared_usage_routes_allow_work_but_not_approval_or_settings(self):
        app = Flask(__name__, template_folder=str(Path(__file__).resolve().parents[1] / 'templates'))
        common = dict(db_path=lambda: self.db, require_access=lambda *_: None,
                      current_user_id=lambda: 7, csrf_token=lambda: 'csrf', can_write=lambda: False,
                      can_action=lambda module, action: has_usage_permission(self.db, 7, module, action))
        register_sales_v2(app, **common)
        register_operations_v2(app, **common)
        client = app.test_client()
        self.assertEqual(client.post('/materials-erp/v2/master', data=dict(csrf_token='csrf', kind='product', category='CP', code='SHARED', name='共享商品', unit='个')).status_code, 302)
        self.assertEqual(client.get('/materials-erp/v2/print/master/0').status_code, 200)
        self.assertEqual(client.post('/materials-erp/v2/sales/bulk', data=dict(csrf_token='csrf', action='approve', order_id='1', revision_1='0')).status_code, 403)
        self.assertEqual(client.post('/materials-erp/v2/sales/bulk', data=dict(csrf_token='csrf', action='reverse', order_id='1', revision_1='0')).status_code, 403)
        self.assertEqual(client.get('/materials-erp/v2/settings').status_code, 403)
        self.assertEqual(client.post('/materials-erp/v2/settings', data=dict(csrf_token='csrf', action='创建角色', name='非法')).status_code, 403)

    def test_shared_usage_keeps_approval_and_invalid_requests_restricted(self):
        for module in MODULES:
            for action in ('view', 'create', 'print'):
                self.assertTrue(has_usage_permission(self.db, 7, module, action))
            for action in ('approve', 'reverse'):
                self.assertFalse(has_usage_permission(self.db, 7, module, action))
        for uid, module, action in [(None, 'sales', 'view'), (0, 'sales', 'create'),
                                    (7, 'settings', 'view'), (7, 'sales', 'unknown')]:
            self.assertFalse(has_usage_permission(self.db, uid, module, action))
        role = create_role(self.db, name='审核员', permissions=[('sales', 'approve')], actor_id=1)
        set_membership(self.db, role_id=role, user_id=7, enabled=True, actor_id=1)
        self.assertTrue(has_usage_permission(self.db, 7, 'sales', 'approve'))
        self.assertFalse(has_usage_permission(self.db, 7, 'sales', 'reverse'))

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.db = Path(tmp.name) / 'erp.db'
        self.admin = True
        app = Flask(__name__, template_folder=str(Path(__file__).resolve().parents[1] / 'templates'))
        app.secret_key = 'test'
        app.add_url_rule('/legacy', endpoint='materials_erp_home', view_func=lambda: '')
        common = dict(db_path=lambda: self.db, require_access=lambda *_: None, current_user_id=lambda: 7, csrf_token=lambda: 'csrf', can_write=lambda: self.admin, can_action=lambda module, action: self.admin or has_permission(self.db, 7, module, action))
        register_sales_v2(app, **common)
        register_operations_v2(app, **common, list_users=lambda: [{'id': 7, 'username': 'user', 'display_name': '用户'}])
        self.client = app.test_client()

    def test_role_permissions_are_enforced_on_read_create_and_approval(self):
        self.assertEqual(self.client.post('/materials-erp/v2/settings', data={'csrf_token': 'csrf', 'action': '创建角色', 'name': '审核员', 'permission': ['purchase:view', 'purchase:approve']}).status_code, 302)
        with connect(self.db) as db:
            role = db.execute('SELECT id FROM erp_roles_v2').fetchone()[0]
        self.assertEqual(self.client.post('/materials-erp/v2/settings', data={'csrf_token': 'csrf', 'action': '添加成员', 'role_id': role, 'user_id': 7}).status_code, 302)
        self.assertEqual(self.client.post('/materials-erp/v2/master', data={'csrf_token': 'csrf', 'kind': 'product', 'category': 'CP', 'code': 'P', 'name': '产品', 'unit': '个'}).status_code, 302)
        with connect(self.db) as db:
            product = db.execute('SELECT id FROM erp_products_v2').fetchone()[0]
        self.assertEqual(self.client.post('/materials-erp/v2/purchase', data={'csrf_token': 'csrf', 'order_no': 'PO', 'supplier': '供应商', 'currency': '人民币', 'product_id': str(product), 'quantity': '1', 'tax_price': '1', 'tax_rate': '0'}).status_code, 302)
        with connect(self.db) as db:
            order = db.execute('SELECT id FROM erp_purchase_orders_v2').fetchone()[0]
        self.admin = False
        self.assertEqual(self.client.get('/materials-erp/v2/sales').status_code, 403)
        self.assertEqual(self.client.get('/materials-erp/v2/master').status_code, 403)
        self.assertEqual(self.client.get('/materials-erp/v2/settings').status_code, 403)
        page = self.client.get('/materials-erp/v2/purchase')
        self.assertEqual(page.status_code, 200)
        self.assertNotIn('新增采购订单', page.get_data(as_text=True))
        self.assertEqual(self.client.post('/materials-erp/v2/purchase', data={'csrf_token': 'csrf'}).status_code, 403)
        self.assertEqual(self.client.post(f'/materials-erp/v2/purchase/{order}/approval', data={'csrf_token': 'csrf', 'action': '审核'}).status_code, 302)
        self.assertEqual(self.client.post(f'/materials-erp/v2/purchase/{order}/approval', data={'csrf_token': 'csrf', 'action': '反审核'}).status_code, 403)
        with connect(self.db) as db:
            self.assertEqual(db.execute('SELECT status FROM erp_purchase_orders_v2').fetchone()[0], '已审核')

    def test_print_settings_require_admin_and_csrf(self):
        form = {'csrf_token':'csrf', 'action':'保存打印设置', 'company_name':'演示公司', 'company_address':'演示地址', 'company_phone':'10000', 'paper':'a4-portrait'}
        self.assertEqual(self.client.post('/materials-erp/v2/settings', data=dict(form, csrf_token='wrong')).status_code, 403)
        self.assertEqual(self.client.post('/materials-erp/v2/settings', data=form).status_code, 302)
        self.assertIn('演示公司', self.client.get('/materials-erp/v2/settings').get_data(as_text=True))
        self.assertIn('size: A4 portrait', self.client.get('/materials-erp/v2/print/master/0').get_data(as_text=True))
        self.admin = False
        self.assertEqual(self.client.post('/materials-erp/v2/settings', data=dict(form, company_name='未经授权')).status_code, 403)
        with connect(self.db) as db:
            self.assertEqual(db.execute("SELECT value FROM erp_print_settings_v2 WHERE key='company_name'").fetchone()[0], '演示公司')


if __name__ == '__main__':
    unittest.main()
