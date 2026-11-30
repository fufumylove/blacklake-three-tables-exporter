from __future__ import annotations
import unittest
from dataclasses import replace
from urllib.parse import urlencode
from tests import test_personal_mailbox as fixtures
from tests import test_personal_mailbox_provider as provider_fixtures
from portal_tools.mailbox.folders import MailFolder, parse_folder_list, quote_folder
from portal_tools.mailbox.provider_263 import Mailbox263Config, MailboxProtocolError


class FolderGateway(fixtures.FakeMailboxGateway):
    def __init__(self, name='INBOX', root=None):
        super().__init__()
        self.name = name
        self.root = root or self
        if root is None:
            self.folder_calls = []
    def list_folders(self, *args):
        return (MailFolder('INBOX','收件箱','inbox'), MailFolder('Sent','已发送','sent'), MailFolder('Drafts','草稿箱','drafts'), MailFolder('Custom','工作台自动消息'))
    def for_folder(self, name, flagged_only=False):
        return FolderGateway(name, self.root)
    def sync_recent(self, *args, **kwargs):
        value = super().sync_recent(*args, **kwargs)
        self.root.folder_calls.append(('sync',self.name))
        return replace(value, unread_count=9 if self.name != 'INBOX' else 1, messages=tuple(replace(m,subject='Mail in '+self.name) for m in value.messages))
    def fetch_message(self,*args,**kwargs):
        self.root.folder_calls.append(('body',self.name))
        return replace(super().fetch_message(*args,**kwargs),text='Body in '+self.name)
    def fetch_attachment(self,*args,**kwargs):
        self.root.folder_calls.append(('attachment',self.name))
        return fixtures.AttachmentDownload('folder.txt', ('Attachment in '+self.name).encode())


class MailboxFoldersTest(unittest.TestCase):
    def setUp(self):
        self.helper=fixtures.PersonalMailboxTest()
        self.helper.setUp()
        self.addCleanup(self.helper.doCleanups)
        self.gateway=FolderGateway()
        self.h=self.helper._build_harness(gateway=self.gateway)
        self.client=self.h.app.test_client()
        self.csrf=self.helper._connect(self.h,self.client)

    def test_server_sent_drafts_custom_keep_sidebar_and_inbox_count(self):
        for path in ('sent','drafts'):
            response=self.client.get('/account/mailbox/'+path)
            self.assertEqual(response.status_code,200)
            html=response.get_data(as_text=True)
            self.assertIn('mail-folder-pane',html)
            self.assertIn('Mail in '+('Sent' if path=='sent' else 'Drafts'),html)
            self.assertIn('工作台自动消息',html)
        self.assertEqual(self.h.store().get_connection(1).unread_count,1)
        for path in ('compose',):
            self.assertIn('mail-folder-pane',self.client.get('/account/mailbox/'+path).get_data(as_text=True))

    def test_same_uid_is_scoped_for_body_attachment_ai_and_other_owner(self):
        self.client.get('/account/mailbox?folder=Custom')
        path=f'/account/mailbox/messages/{fixtures.UID_VALIDITY}/{fixtures.MESSAGE_UID}'
        response=self.client.get(path+'?folder=Custom')
        self.assertIn('Body in Custom',response.get_data(as_text=True))
        self.assertIn('folder=Custom',response.get_data(as_text=True))
        self.assertIn(('body','Custom'),self.gateway.folder_calls)
        self.assertEqual(self.client.get(path+'?folder=Sent').status_code,404)
        self.assertEqual(self.client.get(path+'/attachments/0/download?folder=Custom').status_code,200)
        self.assertIn(('attachment','Custom'),self.gateway.folder_calls)
        response=self.client.post(path+'/draft?folder=Custom',data={'csrf_token':self.csrf,'confirm_ai':'1','preferred_language':'英文','tone':'专业'})
        self.assertEqual(response.status_code,302)
        draft=self.h.store().list_reply_drafts(1)[0]
        self.assertEqual(draft.source_folder,'Custom')
        self.assertIn('folder=Custom',self.client.get(response.location).get_data(as_text=True))
        self.h.user_state['id']=2
        self.assertEqual(self.client.get(path+'?folder=Custom').status_code,404)

    def test_starred_uses_separate_cache_and_no_bodies(self):
        response=self.client.get('/account/mailbox?folder=@starred')
        self.assertEqual(response.status_code,200)
        self.assertIn('Mail in Custom',response.get_data(as_text=True))
        self.assertFalse(any(kind=='body' for kind,_ in self.gateway.folder_calls))
        self.assertEqual(self.h.store().get_message_page(1,folder='INBOX',page_number=1).messages[0].subject,'Mail in INBOX')
        self.assertIn('mail-folder-pane', self.client.get('/account/mailbox/drafts').get_data(as_text=True))

    def test_folder_parse_utf7_literal_noselect_and_injection(self):
        folders=parse_folder_list([b'(\\Sent) "/" "&XfJT0ZAB-"',b'(\\Noselect) "/" "Parent"',(b'() "/" {6}',b'Custom')])
        self.assertEqual(folders[0].label,'已发送')
        self.assertFalse(next(f for f in folders if f.name=='Parent').selectable)
        self.assertEqual(quote_folder('A "B"'), '"A \\"B\\""')
        with self.assertRaises(ValueError): Mailbox263Config(mailbox_name='INBOX\r\nLOGOUT')
        with self.assertRaises(MailboxProtocolError): parse_folder_list([b'invalid'])
        response=self.client.get('/account/mailbox?'+urlencode({'folder':'Unknown'}))
        self.assertNotIn(('sync','Unknown'),self.gateway.folder_calls)
        self.assertIn('mail-folder-pane',response.get_data(as_text=True))

    def test_flagged_pagination_is_readonly_and_bounded(self):
        c=provider_fixtures.FakeImapClient([10,20,30,40,50])
        c.search=lambda *args: ('OK',[b'1 3 5'])
        g=provider_fixtures.GatewayHarness(c,config=Mailbox263Config(mailbox_name='Sent Items',flagged_only=True))
        result=g.sync_recent(provider_fixtures.ACCOUNT_EMAIL,provider_fixtures.AUTHORIZATION_CODE,limit=2)
        self.assertEqual([m.uid for m in result.messages],[50,30])
        self.assertEqual(result.next_before_uid,30)
        result=g.sync_recent(provider_fixtures.ACCOUNT_EMAIL,provider_fixtures.AUTHORIZATION_CODE,limit=2,before_uid=30)
        self.assertEqual([m.uid for m in result.messages],[10])
        self.assertIsNone(result.next_before_uid)
        self.assertTrue(all(folder=='"Sent Items"' and readonly for folder,readonly in c.select_calls))
        self.assertEqual(c.store_calls,0)

    def test_list_folder_unread_counts_skip_noselect(self):
        c = provider_fixtures.FakeImapClient([], unread_count=3)
        c.list = lambda: ('OK', [b'() "/" "INBOX"', b'(\\Junk) "/" "Junk Mail"', b'(\\Noselect) "/" "Parent"'])
        g = provider_fixtures.GatewayHarness(c)
        folders = g.list_folders(provider_fixtures.ACCOUNT_EMAIL, provider_fixtures.AUTHORIZATION_CODE)
        self.assertEqual([f.unread_count for f in folders if f.selectable], [3, 3])
        self.assertEqual(c.status_calls, [('"INBOX"', '(UNSEEN)'), ('"Junk Mail"', '(UNSEEN)')])
        self.assertEqual(c.fetch_calls, [])
