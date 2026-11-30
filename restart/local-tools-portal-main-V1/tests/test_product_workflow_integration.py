"""Exercise the actual portal guard, identity, catalog, and storage wiring."""
import json
import time
import unittest
import uuid

import tests
import app as portal
from auth_store import create_user


class ProductWorkflowPortalIntegrationTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        portal.initialize_application_runtime()
        cls.users={}
        for label,role,account in [('admin','admin','internal'),('owner','user','internal'),('reader','user','internal'),('guest','user','guest')]:
            cls.users[label]=create_user(portal.AUTH_DB_PATH,username='pw_'+label,password='workflow-test-only',role=role,account_type=account,expires_at=time.time()+3600 if account=='guest' else None,allowed_tool_keys=['official:product_workflow'] if account=='guest' else [],department_id='sales')

    def setUp(self):self.client=portal.app.test_client()

    def login(self,label):
        with self.client.session_transaction() as s:
            s.clear();s[portal.AUTH_SESSION_USER_ID_KEY]=self.users[label]['id'];s[portal.AUTH_SESSION_LOGIN_AT_KEY]=time.time()
        response=self.client.get('/product-workflow')
        with self.client.session_transaction() as s:csrf=s.get('product_workflow_csrf','')
        return response,csrf

    def test_catalog_and_existing_entrypoints(self):
        response,csrf=self.login('owner');self.assertEqual(response.status_code,200)
        self.assertIn('产品项目工作流',response.text)
        response=self.client.get('/tools/product_workflow');self.assertEqual(response.status_code,302);self.assertTrue(response.location.endswith('/product-workflow'))
        response=self.client.get('/tools/packaging_approval');self.assertEqual(response.status_code,302)
        self.assertEqual(self.client.get('/product-workflow/api/overview').status_code,200)

    def test_anonymous_and_even_explicitly_granted_guest_denied(self):
        response=self.client.get('/product-workflow');self.assertEqual(response.status_code,302)
        response,csrf=self.login('guest');self.assertEqual(response.status_code,403)
        self.assertIn(self.client.get('/product-workflow/api/overview').status_code,(302,403))

    def test_write_read_cross_department_and_owner_boundary(self):
        _,csrf=self.login('owner')
        payload={'request_id':uuid.uuid4().hex,'action':'create','payload':{'name':'整站权限验收'}}
        response=self.client.post('/product-workflow/api/commands',json=payload,headers={'X-CSRF-Token':csrf});self.assertEqual(response.status_code,200)
        p=response.json
        _,csrf=self.login('reader')
        response=self.client.get('/product-workflow/api/projects/'+p['project_id']);self.assertEqual(response.status_code,200);self.assertFalse(response.json['can_manage'])
        response=self.client.post('/product-workflow/api/commands',json={'request_id':uuid.uuid4().hex,'action':'add_step','payload':{'name':'越权添加'},'project_id':p['project_id'],'expected_revision':p['revision']},headers={'X-CSRF-Token':csrf});self.assertEqual(response.status_code,403)
        self.assertEqual(self.client.post('/product-workflow/api/commands',json=payload).status_code,403)

    def test_bootstrap_and_registered_route_delta(self):
        storage=[s.name for s in portal._APPLICATION_BOOTSTRAP._storage_steps]
        workers=[s.name for s in portal._APPLICATION_BOOTSTRAP._worker_steps]
        self.assertIn('product_workflow_store',storage);self.assertIn('product_workflow_notifications',workers)
        from pathlib import Path
        snapshot=json.loads((Path(__file__).parent/'route_snapshot.json').read_text())
        expected=[r for r in snapshot if r['endpoint'].startswith('product_workflow.')]
        actual=[{'rule':r.rule,'endpoint':r.endpoint,'methods':sorted(r.methods-{'HEAD','OPTIONS'})} for r in portal.app.url_map.iter_rules() if r.endpoint.startswith('product_workflow.')]
        key=lambda r:r['rule']
        self.assertEqual(sorted(expected,key=key),sorted(actual,key=key))
        self.assertFalse(portal._PRODUCT_WORKFLOW_STORE.settings()['enabled'])
