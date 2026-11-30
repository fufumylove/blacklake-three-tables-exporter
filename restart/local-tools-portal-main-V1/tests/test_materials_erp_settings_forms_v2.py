"""Settings failures retain the intended form without applying partial changes."""
import unittest
from html.parser import HTMLParser

from portal_tools.materials_erp.sales_store import connect
from tests import test_materials_erp_permissions_v2 as permission_tests


class Forms(HTMLParser):
    def __init__(self, html):
        super().__init__()
        self.forms, self.current = {}, None
        self.feed(html)

    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)
        if tag == 'form':
            self.current = []
            self.forms[attrs.get('id', str(len(self.forms)))] = self.current
            self.current.append(('form', attrs))
        elif self.current is not None:
            self.current.append((tag, attrs))

    def handle_endtag(self, tag):
        if tag == 'form':
            self.current = None

    def inputs(self, form_id):
        return {a.get('name'): a.get('value', '') for t, a in self.forms[form_id] if t == 'input'}

    def permissions(self, role_id):
        return {a['value'] for t, a in self.forms[f'role-permissions-{role_id}']
                if t == 'input' and a.get('name') == 'permission' and 'checked' in a}


class SettingsFormTests(unittest.TestCase):
    setUp = permission_tests.PermissionWebTest.setUp

    def snapshot(self):
        with connect(self.db) as db:
            names = [r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table' ORDER BY name")]
            return {name: [tuple(r) for r in db.execute(f'SELECT * FROM "{name}" ORDER BY rowid')]
                    for name in names if not name.startswith('sqlite_')}

    def post(self, action, **values):
        return self.client.post('/materials-erp/v2/settings?view=roles', data=dict(csrf_token='csrf', action=action, **values))

    def role(self, name, permissions):
        self.assertEqual(self.post('创建角色', name=name, permission=permissions).status_code, 302)
        with connect(self.db) as db:
            return db.execute('SELECT id FROM erp_roles_v2 WHERE name=?', (name,)).fetchone()[0]

    def test_print_failure_preserves_all_fields_and_saved_values_until_retry(self):
        original = dict(company_name='原公司', company_address='原地址', company_phone='123', paper='a4-portrait')
        self.assertEqual(self.post('保存打印设置', **original).status_code, 302)
        before = self.snapshot()
        values = dict(company_name='<新公司>', company_address='新地址', company_phone='456', paper='invalid-paper')
        response = self.post('保存打印设置', **values)
        self.assertEqual(response.status_code, 400)
        html = response.get_data(as_text=True)
        form = Forms(html)
        self.assertEqual(form.forms['print-settings'][0][1]['action'], '/materials-erp/v2/settings?view=print')
        self.assertEqual({k: form.inputs('print-settings')[k] for k in values if k != 'paper'},
                         {k: v for k, v in values.items() if k != 'paper'})
        self.assertIn('&lt;新公司&gt;', html)
        self.assertIn('无效纸张，请重新选择', html)
        self.assertIn('data-has-submitted="1"', html)
        self.assertIn('打印抬头与纸张', html)
        self.assertNotIn('id="role-name"', html)
        self.assertEqual(self.snapshot(), before)
        self.assertEqual(self.post('保存打印设置', **dict(values, paper='third-a4')).status_code, 302)
        with connect(self.db) as db:
            self.assertEqual(db.execute("SELECT value FROM erp_print_settings_v2 WHERE key='company_name'").fetchone()[0], '<新公司>')

    def test_duplicate_role_preserves_name_without_creating_role_or_audit(self):
        self.role('<采购员>', ['purchase:view'])
        before = self.snapshot()
        response = self.post('创建角色', name='<采购员>')
        self.assertEqual(response.status_code, 409)
        html = response.get_data(as_text=True)
        self.assertIn('角色名称已存在', html)
        self.assertIn('value="&lt;采购员&gt;"', html)
        self.assertEqual(self.snapshot(), before)

    def test_failed_permissions_only_restore_target_role_and_never_apply(self):
        first = self.role('采购', ['purchase:view', 'purchase:approve'])
        second = self.role('仓库', ['inventory:view'])
        before = self.snapshot()
        response = self.post('更新权限', role_id=first, permission=['sales:view', 'sales:create', 'unknown:approve'])
        self.assertEqual(response.status_code, 400)
        html = response.get_data(as_text=True)
        form = Forms(html)
        self.assertEqual(form.permissions(first), {'sales:view', 'sales:create'})
        self.assertEqual(form.permissions(second), {'inventory:view'})
        self.assertIn('勾选项为本次未保存的修改', html)
        self.assertEqual(self.snapshot(), before)
        # An intentional empty selection remains a valid, complete revocation.
        self.assertEqual(self.post('更新权限', role_id=first).status_code, 302)
        with connect(self.db) as db:
            self.assertEqual(db.execute('SELECT COUNT(*) FROM erp_role_permissions_v2 WHERE role_id=?', (first,)).fetchone()[0], 0)

    def test_missing_member_selection_and_access_guards_do_not_write(self):
        role = self.role('仓库', ['inventory:view'])
        before = self.snapshot()
        response = self.post('添加成员', role_id=role, user_id='999')
        self.assertEqual(response.status_code, 400)
        html = response.get_data(as_text=True)
        self.assertIn('用户已不可用，请重新选择', html)
        self.assertIn('value="999" selected', html)
        self.assertEqual(self.snapshot(), before)
        self.assertEqual(self.client.post('/materials-erp/v2/settings', data=dict(action='更新权限', role_id=role)).status_code, 403)
        self.admin = False
        self.assertEqual(self.post('更新权限', role_id=role).status_code, 403)
        self.assertEqual(self.snapshot(), before)

    def test_invalid_audit_filters_remain_editable_without_false_empty_result(self):
        self.client.get('/materials-erp/v2/settings')
        before = self.snapshot()
        response = self.client.get('/materials-erp/v2/settings', query_string=dict(view='logs', q='<订单>', date_from='2026-10-30', date_to='2026-10-29', entity='purchase'))
        self.assertEqual(response.status_code, 400)
        html = response.get_data(as_text=True)
        self.assertIn('开始日期不能晚于结束日期', html)
        self.assertIn('value="&lt;订单&gt;"', html)
        self.assertIn('value="2026-10-30"', html)
        self.assertIn('value="2026-10-29"', html)
        self.assertIn('暂不显示查询结果', html)
        self.assertNotIn('暂无符合条件的记录', html)
        self.assertNotIn('日志分页', html)
        malformed = self.client.get('/materials-erp/v2/settings?view=logs&date_from=bad').get_data(as_text=True)
        self.assertIn('type="text" placeholder="YYYY-MM-DD" name="date_from" value="bad"', malformed)
        self.assertEqual(self.snapshot(), before)
        result = self.client.get('/materials-erp/v2/settings?view=logs&date_from=2026-10-29&date_to=2026-10-30')
        self.assertEqual(result.status_code, 200)
        self.assertIn('日志分页', result.get_data(as_text=True))


if __name__ == '__main__':
    unittest.main()
