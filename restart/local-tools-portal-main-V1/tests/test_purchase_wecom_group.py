"""Exercise procurement's locked timer using a synthetic database and a simulated HTTPS peer."""
import json
import os
import re
import unittest
from unittest.mock import Mock, patch
from urllib.parse import parse_qs, urlsplit

from flask import Flask

from deploy.run_purchase_contract_integrations import main as timer
from portal_tools.purchase_contracts.amendments import Amendments
from portal_tools.purchase_contracts.routes import create_blueprint
from portal_tools.purchase_contracts.service import Rejected
from portal_tools.purchase_contracts.wecom import configure, retry
from portal_tools.purchase_contracts.workbooks import digest
from tests import test_purchase_contract_lifecycle as fixtures
from tests.test_purchase_contracts import ROOT


PREFIX = 'PORTAL_PURCHASE_CONTRACT_WECOM_'
SITE = 'https://portal.example/tools'
HOOK = 'https://qyapi.weixin.qq.com/cgi-bin/webhook/send?' + 'key=' + 'a' * 32


class GroupTimerTests(unittest.TestCase):
    def setUp(self):
        self.flow = fixtures.LifecycleTests()
        self.flow.setUp()
        self.addCleanup(self.flow.doCleanups)
        self.service, self.people = self.flow.s, self.flow.f
        self.ident = self.flow.signed()
        self.changes = Amendments(self.service)
        self.changes.initialize()
        self.enterContext(patch.dict(os.environ, {PREFIX+'ENABLED':'true', PREFIX+'CHANNEL':'group',
            PREFIX+'GROUP_WEBHOOK':HOOK, 'PORTAL_PURCHASE_CONTRACT_MAIL_ENABLED':'false',
            'PORTAL_PURCHASE_CONTRACT_DINGTALK_ENABLED':'false'}))
        self.enterContext(patch('portal_settings.PUBLIC_BASE_URL',SITE))
        self.enterContext(patch('portal_tools.purchase_contracts.store.Store',return_value=self.service.store))
        self.enterContext(patch('auth_store.list_users',return_value=self.people.users))
        self.connect = self.enterContext(patch('http.client.HTTPSConnection'))
        self.connection = self.connect.return_value
        self.connection.getresponse.return_value = self.response({'errcode':0,'errmsg':'ok'})
        self.bind()
        self.tick()
        self.connect.assert_not_called()

    @staticmethod
    def response(data, status=200):
        return Mock(status=status,read=Mock(return_value=json.dumps(data).encode()))

    def bind(self, second='unit-yan', third='unit-zhang'):
        with self.service.store.connect() as db:
            revision = digest(self.service.settings(db))
        configure(self.service,self.people.admin,{'config_revision':revision,'wecom_enabled':'yes',
                  'wecom:3':'unit-buyer','wecom:4':'unit-manager','wecom:5':second,'wecom:7':third,'wecom:8':'unit-finance'})

    def tick(self):
        self.assertEqual(timer(),0)

    def submit(self):
        case = self.changes.create(self.people.buyer,self.ident,dict(
            contract_revision=self.service.detail(self.people.buyer,self.ident)['revision'],kind='price',
            row='0',quantity='4',price='3',locked_quantity='2',reason='不得进入采购群的机密原因',scope='某客户保密批次'))
        self.changes.act(self.people.buyer,case,'submit',1)
        return case

    def payloads(self):
        calls = self.connection.request.call_args_list
        for connect in self.connect.call_args_list:
            self.assertEqual(connect.args[0],'qyapi.weixin.qq.com')
        bodies = []
        for message in calls:
            method, path = message.args[:2]
            self.assertEqual((method,urlsplit(path).path),('POST','/cgi-bin/webhook/send'))
            raw = message.args[2] if len(message.args)>2 else message.kwargs['body']
            bodies.append(json.loads(raw))
        return bodies

    def records(self):
        with self.service.store.connect() as db:
            return [dict(row) for row in db.execute('SELECT * FROM wecom_deliveries ORDER BY event_id, recipient')]

    def test_one_group_message_mentions_both_reviewers_and_links_to_same_case(self):
        case = self.submit()
        self.tick()
        self.tick()
        payload, = self.payloads()
        self.assertEqual(payload['msgtype'],'text')
        self.assertCountEqual(payload['text']['mentioned_list'],['unit-yan','unit-zhang'])
        content = payload['text']['content']
        for forbidden in ('不得进入采购群的机密原因','某客户保密批次','收款账号','开票资料','甲方供应有限公司',
                          '甲厂','ALX-TEST-1', 'sample-token', HOOK):
            self.assertNotIn(forbidden,content)
        urls = re.findall(r'https://[^\s<>]+',content)
        self.assertEqual(len(urls),1)
        route = urlsplit(urls[0])
        self.assertEqual(route.netloc,'portal.example')
        self.assertEqual(route.path, '/tools/purchase-contracts/contracts/' + self.ident)
        records = self.records()
        self.assertEqual({row['event_id'] for row in records}, {int(parse_qs(route.query)['notice'][0])})
        self.assertEqual([(row['recipient'],row['status']) for row in records],[(5,'sent'),(7,'sent')])
        state = {'actor':self.people.second}
        app = Flask(__name__,template_folder=str(ROOT/'templates'))
        app.secret_key = 'isolated'
        app.config['PURCHASE_CONTRACT_AMENDMENTS_DEMO'] = True
        app.add_url_rule('/favicon.ico',endpoint='favicon',view_func=lambda:'')
        app.register_blueprint(create_blueprint(self.service.store,lambda:self.people.users,
                               lambda:state['actor'],self.service.template,lambda:{}))
        for user in (self.people.second,self.people.third,self.people.other):
            state['actor'] = user
            response = app.test_client().get(route.path.removeprefix('/tools')+'?'+route.query,follow_redirects=True)
            if user == self.people.other:
                self.assertEqual(response.status_code,403)
            else:
                self.assertEqual(response.status_code,200)
                self.assertEqual(parse_qs(urlsplit(response.history[-1].location).query)['amendment'],[case])
                self.assertIn('不得进入采购群的机密原因',response.get_data(as_text=True))

    def test_binding_repair_only_mentions_the_missing_member(self):
        self.bind(third='')
        self.submit()
        self.tick()
        first, = self.payloads()
        self.assertEqual(first['text']['mentioned_list'],['unit-yan'])
        accepted, failed = self.records()
        self.assertEqual((accepted['status'],failed['status']),('sent','blocked'))
        self.bind()
        with self.assertRaises(Rejected):
            retry(self.service,self.people.admin,accepted['event_id'],5)
        retry(self.service,self.people.admin,failed['event_id'],7)
        self.tick()
        self.tick()
        self.assertEqual([p['text']['mentioned_list'] for p in self.payloads()],[['unit-yan'],['unit-zhang']])

    def test_partial_provider_error_is_recorded_per_person(self):
        self.submit()
        self.connection.getresponse.side_effect = [
            self.response({'errcode':0,'invaliduser':'unit-zhang'}),
            self.response({'errcode':0}),
        ]
        self.tick()
        accepted, blocked = self.records()
        self.assertEqual((accepted['status'],blocked['status']),('sent','blocked'))
        self.bind(third='updated-unit-zhang')
        retry(self.service,self.people.admin,blocked['event_id'],7)
        self.tick()
        first, repeat = self.payloads()
        self.assertCountEqual(first['text']['mentioned_list'],['unit-yan','unit-zhang'])
        self.assertEqual(repeat['text']['mentioned_list'],['updated-unit-zhang'])
        self.assertEqual(first['text']['content'],repeat['text']['content'])

    def test_rate_limited_group_keeps_one_shared_retry(self):
        self.submit()
        self.connection.getresponse.side_effect = [self.response({},429),self.response({'errcode':0})]
        self.tick()
        self.tick()
        self.assertEqual(len(self.payloads()),1)
        self.assertEqual([r['status'] for r in self.records()],['retry','retry'])
        with self.service.store.connect(True) as db:
            db.execute('UPDATE wecom_deliveries SET next_attempt=0')
        self.tick()
        first, second = self.payloads()
        self.assertEqual(first,second)
        self.assertEqual([r['status'] for r in self.records()],['sent','sent'])

    def test_lost_response_does_not_repeat_group_delivery(self):
        self.submit()
        self.connection.getresponse.side_effect = TimeoutError('sensitive transport details')
        self.tick()
        self.tick()
        self.assertEqual(len(self.payloads()),1)
        for row in self.records():
            self.assertEqual(row['status'],'unknown')
            self.assertNotIn('sensitive',row['error'])
            with self.assertRaises(Rejected):
                retry(self.service,self.people.admin,row['event_id'],row['recipient'])

    def test_channel_switch_never_replays_notices_into_new_destination(self):
        case = self.submit()
        personal = {PREFIX+'CHANNEL':'personal',PREFIX+'CORP_ID':'sample-corp',
                    PREFIX+'AGENT_ID':'100',PREFIX+'SECRET':'sample-personal'}
        with patch.dict(os.environ,personal):
            self.tick()
            self.changes.act(self.people.second,case,'reject',2,note='重新核对')
        self.tick()
        self.connect.assert_not_called()
        self.assertFalse({'pending','retry','sending','sent'} & {r['status'] for r in self.records()})
        self.submit()
        self.tick()
        latest, = self.payloads()
        self.assertCountEqual(latest['text']['mentioned_list'],['unit-yan','unit-zhang'])

    def test_live_change_and_payment_routes_keep_workflow_assignees(self):
        from tests.test_purchase_contracts import plan, workbook
        payment = self.flow.request(self.ident)
        self.tick()
        self.flow.decision(self.people.third,self.ident,payment,'payment_reject',note='请核对')
        self.tick()
        updated = self.service.detail(self.people.buyer,self.ident)['payments'][0]
        self.flow.call(self.people.buyer,self.ident,'payment_resubmit',payment_id=payment['id'],
                       payment_revision=updated['revision'],kind='deposit',amount='9',
                       expected_date='2026-11-30',note='重新核对完毕')
        self.tick()
        updated = self.service.detail(self.people.buyer,self.ident)['payments'][0]
        self.flow.decision(self.people.second,self.ident,updated,'payment_approve')
        self.tick()
        payments = self.payloads()
        self.assertEqual([sorted(row['text']['mentioned_list']) for row in payments],
                         [['unit-yan','unit-zhang'],['unit-buyer'],['unit-yan','unit-zhang'],['unit-finance']])
        for row in payments:
            self.assertIn('#payment-'+payment['id'],row['text']['content'])
            self.assertNotIn('重新核对完毕',row['text']['content'])

        self.service.import_plan(self.people.uploader,workbook([plan(**{'采购总价':'30','合同数量':'12'})]))
        contract = self.service.detail(self.people.buyer,self.ident)
        self.service.lifecycle(self.people.buyer,self.ident,
                               {'action':'change_submit','revision':contract['revision'],
                                'resolution':'original','note':'凭据仅限内部个人查看'},('依据.pdf',fixtures.pdf()))
        self.tick()
        formal = self.service.detail(self.people.buyer,self.ident)['changes'][0]
        messages = self.payloads()
        self.assertEqual(len(messages),5)
        self.assertCountEqual(messages[-1]['text']['mentioned_list'],['unit-yan','unit-zhang'])
        self.assertIn('#change-'+formal['id'],messages[-1]['text']['content'])
        self.assertNotIn('凭据仅限内部个人查看',messages[-1]['text']['content'])

    def test_personal_only_events_never_reach_the_group(self):
        with self.service.store.connect(True) as db:
            for kind, ident in [('采购计划已更新',''),('历史计划补办',''),('合同已移入已删除',self.ident),
                                ('合同记录已恢复（保持作废）',self.ident),('盖章完成，待发送',self.ident)]:
                self.service.event(db,0,kind,ident,targets=[3])
        self.tick()
        self.connect.assert_not_called()
        self.submit()
        self.tick()
        only, = self.payloads()
        self.assertCountEqual(only['text']['mentioned_list'],['unit-yan','unit-zhang'])

    def test_rejects_untrusted_webhook_destinations_before_network(self):
        self.submit()
        for bad in (HOOK.replace('https:','http:'),HOOK.replace('qyapi.weixin.qq.com','example.org'),
                    HOOK.replace('qyapi.weixin.qq.com','qyapi.weixin.qq.com@example.org'),
                    HOOK.replace('/webhook/send','/message/send'),HOOK+'&key=extra'):
            with self.subTest(bad=bad), patch.dict(os.environ,{PREFIX+'GROUP_WEBHOOK':bad}):
                self.tick()
                self.connect.assert_not_called()
