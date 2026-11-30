"""Verify the content manager through the portal's actual login boundary."""
import time
import unittest

import tests
import app as portal
from auth_store import create_user


class WebsiteContentIntegrationTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        portal.initialize_application_runtime()
        cls.users = {}
        for label, role, department, account in [('designer','user','design','internal'), ('admin','admin','sales','internal'), ('sales','user','sales','internal'), ('guest','user','design','guest')]:
            cls.users[label] = create_user(portal.AUTH_DB_PATH, username='cms_test_'+label,
                password='synthetic-cms-only', role=role, department_id=department,
                account_type=account, expires_at=time.time()+3600 if account=='guest' else None,
                allowed_tool_keys=['official:website_content'] if account=='guest' else [])

    def setUp(self):
        self.client = portal.app.test_client()

    def login(self, label):
        with self.client.session_transaction() as session:
            session[portal.AUTH_SESSION_USER_ID_KEY] = self.users[label]['id']
            session[portal.AUTH_SESSION_LOGIN_AT_KEY] = time.time()

    def test_anonymous_public_read_and_private_drafts(self):
        self.assertEqual(self.client.get('/website-content').status_code,302)
        self.assertEqual(self.client.get('/website-content/api/draft').status_code,302)
        response = self.client.get('/website-content/public')
        self.assertEqual(response.status_code,200)
        self.assertEqual(set(response.json),{'body','revision','productAliases'})
        self.assertEqual(response.json['productAliases']['photo-mini-butter'], 'mini-butter')

    def test_design_and_admin_can_edit_and_other_users_denied(self):
        for label in ('designer','admin'):
            self.login(label)
            self.assertEqual(self.client.get('/website-content').status_code,200)
            self.assertEqual(self.client.get('/website-content/api/draft').status_code,200)
            self.assertEqual(self.client.get('/website-content/api/versions').status_code,200)
            self.assertEqual(self.client.get('/website-content/api/image-history').status_code,200)
            self.assertEqual(self.client.get('/tools/website_content').status_code,302)
        for label in ('sales','guest'):
            self.login(label)
            self.assertEqual(self.client.get('/website-content').status_code,403)
            self.assertEqual(self.client.post('/website-content/api/apply',json={'revision':1}).status_code,403)
            self.assertIn(self.client.get('/website-content/api/versions').status_code,(302,403))
            self.assertIn(self.client.get('/website-content/api/image-history').status_code,(302,403))
            self.assertEqual(self.client.post('/website-content/api/restore',json={'source':1,'revision':1}).status_code,403)

    def test_actual_session_csrf(self):
        self.login('designer')
        self.client.get('/website-content')
        revision = self.client.get('/website-content/api/draft').json['id']
        self.assertEqual(self.client.post('/website-content/api/apply',json={'revision':revision}).status_code,403)
        with self.client.session_transaction() as session:
            csrf = session['website_content_csrf']
        self.assertEqual(self.client.post('/website-content/api/apply',json={'revision':revision},headers={'X-CSRF-Token':csrf}).status_code,200)
