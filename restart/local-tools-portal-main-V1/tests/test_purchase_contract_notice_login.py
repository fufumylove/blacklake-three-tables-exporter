"""A fresh browser session must retain the record through the portal's login form."""
import secrets
import unittest
from pathlib import Path
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit

from flask import Flask, g
from lxml import html

import app as portal
from auth_store import create_user, list_users
from portal_tools.path_mount import install_path_mount
from portal_tools.purchase_contracts.routes import create_blueprint
from tests import test_purchase_contract_lifecycle as fixtures
from tests.test_purchase_contracts import ROOT


class NoticeLoginTests(unittest.TestCase):
    def setUp(self):
        self.flow = fixtures.LifecycleTests()
        self.flow.setUp()
        self.addCleanup(self.flow.doCleanups)
        self.f = self.flow.f
        self.auth = Path(self.f.tmp.name) / 'test-auth.db'
        self.password = secrets.token_urlsafe(24)
        for u in sorted(self.f.users, key=lambda user: user['id']):
            created = create_user(self.auth, username=u['username'], display_name=u['display_name'],
                                  role=u['role'], department_id=u['department_id'], password=self.password)
            self.assertEqual(created['id'], u['id'])
        self.enterContext(patch.object(portal, 'AUTH_DB_PATH', self.auth))
        app = Flask(__name__, template_folder=str(ROOT / 'templates'))
        app.secret_key = secrets.token_hex(32)
        app.add_url_rule('/favicon.ico', endpoint='favicon', view_func=lambda: '')
        app.add_url_rule('/login', view_func=portal.login, methods=['GET','POST'])
        app.before_request(portal._apply_auth_guard)
        app.register_blueprint(create_blueprint(self.flow.store, lambda:list_users(self.auth),
                               lambda:g.auth_user, self.flow.s.template, lambda:{}))
        install_path_mount(app, prefix='/tools', trust_proxy=True)
        self.app = app

    def test_mounted_login_preserves_payment_and_checks_current_reader(self):
        ident = self.flow.signed()
        pay = self.flow.request(ident)
        contract = self.flow.s.detail(self.f.buyer, ident)
        event = next(e for e in contract['events'] if e['body'].get('payment_id') == pay['id'])
        path = '/purchase-contracts/contracts/' + ident
        # The proxy strips /tools; the browser does not send #payment-id in HTTP.
        incoming = path + '?notice=' + str(event['id'])
        headers = {'X-Portal-Path-Prefix':'/tools'}
        for user, allowed in ((self.f.third,True),(self.f.other,False)):
            with self.subTest(user=user['username']):
                client = self.app.test_client()
                login = client.get(incoming, headers=headers)
                location = urlsplit(login.location)
                self.assertEqual(location.path, '/tools/login')
                self.assertEqual(parse_qs(location.query)['next'], [incoming])
                form = client.get('/login?' + location.query, headers=headers)
                fields = html.fromstring(form.data).xpath('//input[@name="next"]/@value')
                self.assertEqual(fields, [incoming])
                redirect = client.post('/login', data={'username':user['username'], 'password':self.password,
                                                       'next':fields[0]}, headers=headers)
                self.assertEqual(redirect.location, '/tools'+incoming)
                # Flask's test client talks to stripped paths; emulate the proxy's cookie path.
                cookie = client.get_cookie('session_tools', path='/tools')
                client.set_cookie('session_tools',cookie.value,path='/')
                dest = client.get(incoming, headers=headers)
                if not allowed:
                    self.assertEqual(dest.status_code,403)
                    self.assertNotIn(contract['number'],dest.get_data(as_text=True))
                    continue
                self.assertEqual(dest.location,'/tools'+path+'#payment-'+pay['id'])
                page = client.get(path, headers=headers)
                self.assertEqual(page.status_code,200)
                targets = html.fromstring(page.data).xpath('//*[@id=$anchor]',anchor='payment-'+pay['id'])
                self.assertEqual(len(targets),1)
                self.assertEqual(len(targets[0].xpath('.//button[@value="payment_approve"]')),1)
