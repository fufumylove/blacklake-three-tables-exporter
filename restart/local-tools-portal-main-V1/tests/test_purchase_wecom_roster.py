"""Run the shipped roster script against fields rendered by the real admin form."""
import json
import secrets
import subprocess
import unittest

from flask import Flask
from lxml import html

from portal_tools.purchase_contracts.routes import create_blueprint
from portal_tools.purchase_contracts.wecom import configure
from portal_tools.purchase_contracts.workbooks import digest
from tests import test_purchase_contracts as fixtures


class RosterFormTests(unittest.TestCase):
    def setUp(self):
        self.f = fixtures.PurchaseContractTests()
        self.f.setUp()
        self.addCleanup(self.f.doCleanups)
        labels = ['样例管理员','样例甲','样例乙','同名示例','同名示例','已绑定丙','已绑定丁','样例戊']
        for u in self.f.users:
            u['display_name'] = labels[u['id']-1]
        with self.f.store.connect() as db:
            revision = digest(self.f.service.settings(db))
        configure(self.f.service,self.f.admin,dict(config_revision=revision,
                  **{'wecom:6':'demo-c','wecom:7':'keep-d'}))
        app = Flask(__name__,template_folder=str(fixtures.ROOT/'templates'))
        app.secret_key = secrets.token_hex(32)
        app.add_url_rule('/favicon.ico',endpoint='favicon',view_func=lambda:'')
        self.actor = self.f.admin
        app.register_blueprint(create_blueprint(self.f.store,lambda:self.f.users,lambda:self.actor,self.f.service.template,lambda:{}))
        self.client = app.test_client()

    def page(self):
        response = self.client.get('/purchase-contracts/setup')
        self.assertEqual(response.status_code,200)
        return html.fromstring(response.data.decode())

    def parse_form(self):
        page = self.page()
        form, = page.xpath('//form[@data-wecom-config]')
        picker, = form.xpath('.//input[@data-wecom-roster-file]')
        self.assertIsNone(picker.get('name'))  # browser must not upload the roster
        fields = [dict(name=i.get('name'),value=i.get('value',''),label=i.get('data-wecom-account-name'))
                  for i in form.xpath('.//input[@data-wecom-account-name]')]
        script, = page.xpath('//script[contains(@src,"purchase_contract_wecom_roster.js")]/@src')
        self.assertTrue(script.startswith('/static/'))
        return form, fields

    def preview(self, members):
        form, fields = self.parse_form()
        # The same selectors attach the actual JS change handler to a real form.
        # Missing selectors or an attempt to fetch/submit fail the subprocess.
        js = r"""
const fs=require('node:fs'),vm=require('node:vm');
const [rows,roster]=JSON.parse(fs.readFileSync(0,'utf8'));
const fields=rows.map(({name,value,label})=>({name,value,defaultValue:value,dataset:{wecomAccountName:label},getAttribute:()=>label}));
const events={},status={textContent:''};
const raw=JSON.stringify(roster);
const file={size:Buffer.byteLength(raw),text:async()=>raw};
const input={files:[file],addEventListener:(kind,fn)=>events[kind]=fn,disabled:false,value:'roster.json'};
const form={
 addEventListener:()=>{},
 querySelector:key=>key.includes('roster-file')?input:key.includes('roster-status')?status:null,
 querySelectorAll:key=>key.includes('account-name')?fields:[],
};
const document={
 querySelector:key=>key.includes('wecom-config')?form:null,
 querySelectorAll:key=>key.includes('wecom-config')?[form]:[],
};
(async()=>{
 vm.runInNewContext(fs.readFileSync(process.argv[1],'utf8'), {document,console,TextDecoder,TextEncoder});
 await events.change({target:input,currentTarget:input});
 process.stdout.write(JSON.stringify({fields:fields.map(i=>[i.name,i.value]),status:status.textContent}));
})().catch(err=>{console.error(err);process.exitCode=1;});
"""
        data = json.dumps([fields,dict(version=1,members=members)],ensure_ascii=False)
        path = fixtures.ROOT/'static/purchase_contract_wecom_roster.js'
        out = subprocess.run(['node','-e',js,str(path)],input=data,text=True,capture_output=True,timeout=8)
        self.assertEqual(out.returncode,0,out.stderr)
        result = json.loads(out.stdout)
        self.assertTrue(result['status'])
        return form, dict(result['fields'])

    def test_only_unique_unbound_accounts_change_and_explicit_save_round_trips(self):
        members = [
            ('样例甲','new-a'),('样例乙','KEEP-D'),('同名示例','dup-portal'),
            ('已绑定丙','demo-c'),('已绑定丁','other-id'),('目录才有','directory-only'),
            ('样例戊','case-one'),('样例戊','case-two'),
        ]
        form, values = self.preview([dict(name=n,userid=u) for n,u in members])
        expected = {f'wecom:{i}':'' for i in range(1,9)}
        expected.update({'wecom:2':'new-a','wecom:6':'demo-c','wecom:7':'keep-d'})
        self.assertEqual(values,expected)
        fresh, fields = self.parse_form()
        self.assertEqual(next(i['value'] for i in fields if i['name']=='wecom:2'),'')
        self.assertFalse(fresh.xpath('.//input[@name="wecom_enabled"]/@checked'))
        payload = {i.get('name'):i.get('value') for i in form.xpath('.//input[@type="hidden"]')}
        saved = self.client.post(form.action,data=payload|values,follow_redirects=True)
        self.assertEqual(saved.status_code,200)
        fresh, fields = self.parse_form()
        self.assertEqual({i['name']:i['value'] for i in fields},expected)
        self.assertFalse(fresh.xpath('.//input[@name="wecom_enabled"]/@checked'))
        with self.f.store.connect() as db:
            self.assertFalse(self.f.service.settings(db)['wecom_enabled'])
            self.assertEqual(db.execute('SELECT COUNT(*) FROM wecom_deliveries').fetchone()[0],0)

    def test_invalid_or_reused_ids_never_fill_a_binding(self):
        for members in ([('样例甲','okay'),('样例乙','@all')],
                        [('样例甲','shared-name'),('样例乙','SHARED-NAME')]):
            with self.subTest(members=members):
                _, values = self.preview([dict(name=n,userid=u) for n,u in members])
                self.assertEqual({k:v for k,v in values.items() if v},{'wecom:6':'demo-c','wecom:7':'keep-d'})

    def test_import_ui_only_available_to_admin(self):
        self.actor = self.f.buyer
        self.assertFalse(self.page().xpath('//input[@data-wecom-roster-file]'))
