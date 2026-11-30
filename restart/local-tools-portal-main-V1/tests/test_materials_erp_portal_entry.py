"""Portal entry points reach the current ERP and retain catalog access rules."""
import unittest

from tests.test_guest_access import _run_app_probe


class ErpPortalEntryTest(unittest.TestCase):
    def test_home_purchase_and_legacy_tool_entry_use_workspace(self):
        result = _run_app_probe('''
from auth_store import ROLE_ADMIN
client = portal_app.app.test_client()
workspace = '/materials-erp/v2/workspace'
anonymous = client.get(workspace)
admin = create_user(portal_app.AUTH_DB_PATH, username='erp-entry-admin', password='test-password', role=ROLE_ADMIN)
with client.session_transaction() as session:
    session[portal_app.AUTH_SESSION_USER_ID_KEY] = int(admin['id'])
    session[portal_app.AUTH_SESSION_LOGIN_AT_KEY] = time.time()
home = client.get('/')
home_html = home.get_data(as_text=True)
card = re.search(r'<section class="portal-rail-card portal-rail-card-shared-files">.*?</section>\s*<section class="portal-rail-card portal-rail-card-erp">(.*?)</section>', home_html, re.S)
purchase = client.get('/departments/purchase')
redirect = client.get('/tools/materials_erp')
erp = client.get(workspace)
member = create_user(portal_app.AUTH_DB_PATH, username='erp-entry-member', password='test-password', role=ROLE_USER)
with client.session_transaction() as session:
    session.clear()
    session[portal_app.AUTH_SESSION_USER_ID_KEY] = int(member['id'])
    session[portal_app.AUTH_SESSION_LOGIN_AT_KEY] = time.time()
member_home = client.get('/')
member_erp = client.get(workspace)
member_sales = client.get('/materials-erp/v2/sales')
member_settings = client.get('/materials-erp/v2/settings?view=roles')
guest = create_user(portal_app.AUTH_DB_PATH, username='erp-entry-guest', password='test-password', role=ROLE_USER,
    account_type=ACCOUNT_TYPE_GUEST, expires_at=time.time()+3600, allowed_tool_keys=('official:customs',))
with client.session_transaction() as session:
    session.clear()
    session[portal_app.AUTH_SESSION_USER_ID_KEY] = int(guest['id'])
    session[portal_app.AUTH_SESSION_LOGIN_AT_KEY] = time.time()
guest_home = client.get('/')
guest_erp = client.get(workspace)
guest_sales = client.get('/materials-erp/v2/sales')
guest_settings = client.get('/materials-erp/v2/settings?view=roles')
print(json.dumps(dict(anonymous=anonymous.status_code, home=home.status_code,
    adjacent=card is not None,
    links=re.findall(r'href="([^"]+)"', card.group(1)) if card else [],
    purchase=purchase.status_code, purchase_link=('href="'+workspace+'"') in purchase.get_data(as_text=True),
    redirect=redirect.location, erp=erp.status_code,
    member_has_card='portal-rail-card-erp' in member_home.get_data(as_text=True),
    member_status=member_erp.status_code, member_location=member_erp.location,
    member_sales=member_sales.status_code, member_settings=member_settings.status_code,
    member_can_create='/materials-erp/v2/sales/new' in member_sales.get_data(as_text=True),
    guest_has_card='portal-rail-card-erp' in guest_home.get_data(as_text=True),
    guest_status=guest_erp.status_code, guest_location=guest_erp.location,
    guest_sales=guest_sales.status_code, guest_settings=guest_settings.status_code)))
''')
        self.assertEqual(result['anonymous'], 302)
        self.assertEqual([result['home'], result['purchase'], result['erp']], [200, 200, 200])
        self.assertTrue(result['adjacent'])
        self.assertEqual(result['links'], ['/materials-erp/v2/workspace'] * 2)
        self.assertTrue(result['purchase_link'])
        self.assertEqual(result['redirect'], '/materials-erp/v2/workspace')
        self.assertTrue(result['member_has_card'])
        self.assertEqual(result['member_status'], 200)
        self.assertIsNone(result['member_location'])
        self.assertTrue(result['guest_has_card'])
        self.assertEqual(result['guest_status'], 200)
        self.assertIsNone(result['guest_location'])
        self.assertEqual([result['member_sales'], result['guest_sales']], [200, 200])
        self.assertEqual([result['member_settings'], result['guest_settings']], [403, 403])
        self.assertTrue(result['member_can_create'])
