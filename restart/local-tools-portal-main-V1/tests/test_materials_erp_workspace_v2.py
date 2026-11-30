"""Workspace menus retain the same access boundaries as their business pages."""
import tempfile
import unittest
from pathlib import Path
from flask import Flask
from portal_tools.materials_erp.operations_web import register_operations_v2


class WorkspaceWebTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.allowed = {'sales', 'purchase', 'production', 'inventory', 'master'}
        self.admin = True
        self.user = 7
        self.denied = None
        app = Flask(__name__, template_folder=str(Path(__file__).resolve().parents[1] / 'templates'))
        app.secret_key = 'test'
        app.add_url_rule('/materials-erp/v2/sales', endpoint='materials_erp_sales_v2', view_func=lambda: '')
        register_operations_v2(app, db_path=lambda: Path(temp.name)/'erp.db', require_access=lambda *_: self.denied, current_user_id=lambda:self.user, csrf_token=lambda:'csrf', can_write=lambda:self.admin, can_action=lambda module,action:module in self.allowed)
        self.client = app.test_client()

    def test_workspace_respects_portal_and_module_access(self):
        self.allowed = {'master'}
        self.admin = False
        body = self.client.get('/materials-erp/v2/workspace').get_data(as_text=True)
        self.assertIn('商品资料', body)
        self.assertNotIn('销售管理', body)
        self.assertNotIn('采购管理', body)
        self.assertNotIn('岗位权限', body)
        self.assertEqual(self.client.get('/materials-erp/v2/production?view=bom').status_code,403)
        self.user = None
        self.assertEqual(self.client.get('/materials-erp/v2/workspace').status_code,403)
        self.denied = ('portal denied', 401)
        self.assertEqual(self.client.get('/materials-erp/v2/workspace').status_code,401)

    def test_direct_submodule_views_and_post_return(self):
        for suffix, present, absent in [
            ('production?view=bom','新增 BOM','新增生产任务'),
            ('production?view=tasks','新增生产任务','新增 BOM'),
            ('master?kind=supplier','新增供应商','新增商品'),
            ('master?kind=product','新增商品','新增仓库'),
            ('master?kind=warehouse','新增仓库','新增商品'),
            ('inventory?view=stock','可用库存','新增出入库或盘点单'),
            ('settings?view=logs','操作日志','保存打印设置'),
            ('settings?view=print','保存打印设置','新增角色'),
            ('settings?view=roles','新增角色','保存打印设置'),
        ]:
            with self.subTest(suffix=suffix):
                response = self.client.get('/materials-erp/v2/'+suffix)
                self.assertEqual(response.status_code, 200)
                body = response.get_data(as_text=True)
                self.assertIn(present, body)
                self.assertNotIn(absent, body)
        response = self.client.post('/materials-erp/v2/master?kind=supplier', data={'csrf_token':'csrf', 'kind':'supplier','code':'S1','name':'测试供应商'})
        self.assertTrue(response.location.endswith('/master?kind=supplier'))
        self.assertIn('测试供应商',self.client.get(response.location).get_data(as_text=True))

    def test_create_pages_are_separate_from_lists_and_keep_failed_values(self):
        from html.parser import HTMLParser
        class Links(HTMLParser):
            def __init__(self):
                super().__init__()
                self.new = None
            def handle_starttag(self, tag, attrs):
                attrs = dict(attrs)
                if tag == 'a' and 'ledger-new' in attrs.get('class', '').split():
                    self.new = attrs['href']
        for suffix in ['purchase', 'production?view=bom', 'production?view=tasks',
                       'inventory?kind=采购入库', 'inventory?kind=销售出库',
                       'inventory?kind=生产领料', 'inventory?kind=完工入库',
                       'inventory?kind=其他入库', 'inventory?kind=其他出库',
                       'inventory?kind=物料清点', 'master?kind=product',
                       'master?kind=supplier', 'master?kind=location']:
            with self.subTest(suffix=suffix):
                body = self.client.get('/materials-erp/v2/' + suffix).get_data(as_text=True)
                self.assertNotIn('ledger-create-dialog', body)
                links = Links(); links.feed(body)
                self.assertIsNotNone(links.new)
                self.assertIn('create=1', links.new)
                response = self.client.get(links.new)
                self.assertEqual(response.status_code, 200)
                form = response.get_data(as_text=True)
                self.assertRegex(form, r'class="erp-create-page(?: [^"]*)?"')
                self.assertIn('method="post"', form)
                self.assertNotIn('class="ledger-page"', form)
                self.assertNotIn('ledger-create-dialog', form)
        url = '/materials-erp/v2/master?kind=supplier&create=1'
        response = self.client.post(url, data={'csrf_token':'csrf','kind':'supplier','code':'KEEP','name':''})
        self.assertEqual(response.status_code, 400)
        self.assertIn('value="KEEP"', response.get_data(as_text=True))
        self.assertIn('data-has-submitted="1"', response.get_data(as_text=True))
        response = self.client.post(url, data={'csrf_token':'csrf','kind':'supplier','code':'KEEP','name':'新供应商'})
        self.assertEqual(response.status_code, 302)
        self.assertNotIn('create=', response.location)
        self.assertIn('新供应商', self.client.get(response.location).get_data(as_text=True))


class WorkspaceNavigationRuntimeTest(unittest.TestCase):
    def test_root_and_mounted_tabs_and_direct_detail_redirect(self):
        """Execute both scripts: iframe URLs and history must keep the mount."""
        import subprocess
        script = r'''
const fs = require('fs'), vm = require('vm'), assert = require('assert/strict');
const root = process.argv[1], origin = 'https://erp.example';
function element() {
  return {children: [], classList: {add(){}, remove(){}, toggle(){}},
    append(...children){this.children.push(...children)}, setAttribute(){},
    addEventListener(){}, scrollIntoView(){}};
}
for (const prefix of ['', '/tools']) {
  const mount = value => {
    const u = new URL(value, origin);
    if (u.origin === origin && !u.pathname.startsWith(prefix + '/')) u.pathname = prefix + u.pathname;
    return u.href;
  };
  for (const requested of ['/materials-erp/v2/sales/42', prefix + '/materials-erp/v2/sales/42', 'https://outside.example/materials-erp/v2/sales/42', '/admin']) {
    const nodes = Object.fromEntries(['workspace-tabs','workspace-pages','workspace-empty','workspace-confirm','workspace-confirm-cancel','workspace-confirm-accept','workspace-refresh'].map(id => [id,element()]));
    const href = origin + prefix + '/materials-erp/v2/workspace?open=' + encodeURIComponent(requested);
    const document = {body: {dataset: {workspaceUrl:'/materials-erp/v2/workspace'}},
      getElementById: id => nodes[id], createElement: element, addEventListener(){},
      querySelectorAll: selector => selector === '[data-open-tab]' ? [{href:origin+prefix+'/materials-erp/v2/sales',addEventListener(){}}] : []};
    const context = {URL, URLSearchParams, document, location:{origin,href}, history:{replaceState(a,b,u){this.url=u.href}},addEventListener(){}};
    context.window = context;
    if (prefix) context.PortalMount = {url:mount};
    vm.createContext(context);
    const workspaceSource = fs.readFileSync(root+'/static/materials_erp_workspace.js','utf8');
    vm.runInContext(workspaceSource, context);
    const keySource = workspaceSource.slice(workspaceSource.indexOf('  const pageKey ='), workspaceSource.indexOf('  let menuCloseTimer'));
    const keyContext = {URL, URLSearchParams, root:prefix+'/materials-erp/v2/'};
    vm.createContext(keyContext);
    vm.runInContext(keySource+'; globalThis.key = pageKey;', keyContext);
    const paymentURL = id => new URL(origin+prefix+'/materials-erp/v2/purchase/payments/new?kind=prepayment&order_id='+id);
    assert.notEqual(keyContext.key(paymentURL(1)), keyContext.key(paymentURL(2)));
    assert.equal(keyContext.key(paymentURL(1)), keyContext.key(paymentURL(1)));
    const expected = origin + prefix + (requested.includes('42') && !requested.startsWith('https:') ? '/materials-erp/v2/sales/42' : '/materials-erp/v2/sales');
    assert.equal(nodes['workspace-pages'].children.length,1);
    assert.equal(nodes['workspace-pages'].children[0].src, expected);
    assert.equal(new URL(context.history.url).pathname,prefix+'/materials-erp/v2/workspace');
    assert.equal(new URL(context.history.url).searchParams.get('open'),new URL(expected).pathname);
  }
  for (const embedded of [false,true]) for (const method of ['GET','POST']) {
    let redirect = null, marked = false;
    const context = {URL,location:{origin,pathname:prefix+'/materials-erp/v2/sales/42',search:'?view=detail',replace:u=>redirect=u},
      document:{currentScript:{dataset:{workspace:'/materials-erp/v2/workspace',method}},documentElement:{classList:{add:()=>marked=true}}}};
    context.window = context; context.self = context; context.top = embedded ? {} : context;
    if(prefix) context.PortalMount = {url:mount};
    vm.createContext(context);
    vm.runInContext(fs.readFileSync(root+'/static/materials_erp_frame.js','utf8'),context);
    assert.equal(marked,embedded);
    if (!embedded && method==='GET') {
      assert.equal(new URL(redirect).pathname,prefix+'/materials-erp/v2/workspace');
      assert.equal(new URL(redirect).searchParams.get('open'),prefix+'/materials-erp/v2/sales/42?view=detail');
    } else assert.equal(redirect,null);
  }
}
'''
        result = subprocess.run(['node', '-e', script, str(Path(__file__).resolve().parents[1])],
                                capture_output=True, text=True, timeout=15)
        self.assertEqual(result.returncode, 0, result.stderr)
