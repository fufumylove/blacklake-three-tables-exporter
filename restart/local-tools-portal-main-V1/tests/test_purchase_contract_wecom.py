"""End-to-end procurement transitions with synthetic users and no external I/O."""
import json
import unittest
from unittest.mock import Mock
from urllib.parse import parse_qs, urlsplit

from flask import Flask

from portal_tools.purchase_contracts.amendments import Amendments
from portal_tools.purchase_contracts.routes import create_blueprint
from portal_tools.purchase_contracts.service import Rejected
from portal_tools.purchase_contracts.wecom import Delivery, Gateway, configure, retry
from portal_tools.purchase_contracts.workbooks import digest
from tests import test_purchase_contract_lifecycle as fixtures
from tests.test_purchase_contracts import ROOT, plan, workbook


class Notifications(unittest.TestCase):
    def setUp(self):
        self.flow = fixtures.LifecycleTests()
        self.flow.setUp()
        self.addCleanup(self.flow.doCleanups)
        self.s, self.f = self.flow.s, self.flow.f
        self.api = Mock()
        self.api.send.return_value = ('sent', '')
        self.worker = Delivery(self.s, 'https://portal.example/tools', self.api, enabled=True)
        self.worker.scheduled_pass()

    def settings(self, enabled=True, **override):
        with self.s.store.connect() as db:
            revision = digest(self.s.settings(db))
        bindings = {f'wecom:{user["id"]}': f'test-{user["id"]}' for user in self.f.users}
        return bindings | {'config_revision': revision, 'wecom_enabled': 'yes' if enabled else ''} | override

    def drain(self, expected):
        self.api.send.reset_mock()
        self.assertEqual(self.worker.run(), len(expected))
        sent = [c.args for c in self.api.send.call_args_list]
        self.assertCountEqual([u for u, card in sent], expected)
        self.assertEqual(self.worker.run(), 0)
        self.assertEqual(len(sent), self.api.send.call_count)
        return [card for u, card in sent]

    def rows(self):
        with self.s.store.connect() as db:
            return [dict(r) for r in db.execute('SELECT * FROM wecom_deliveries ORDER BY event_id,recipient')]

    def page(self, actor, url, *, demo=False):
        app = Flask(__name__, template_folder=str(ROOT / 'templates'))
        app.secret_key = 'test'
        app.config['PURCHASE_CONTRACT_AMENDMENTS_DEMO'] = demo
        app.add_url_rule('/favicon.ico', endpoint='favicon', view_func=lambda: '')
        app.register_blueprint(create_blueprint(self.s.store, lambda:self.f.users, lambda:actor, self.s.template, lambda:{}))
        parts = urlsplit(url)
        self.assertEqual(parts.netloc, 'portal.example')
        self.assertTrue(parts.path.startswith('/tools/purchase-contracts/contracts/'))
        response = app.test_client().get(parts.path.removeprefix('/tools') + '?' + parts.query, follow_redirects=True)
        if response.status_code == 200:
            self.assertTrue(response.history)
            destination = urlsplit(response.history[-1].location)
            if parts.fragment:
                self.assertEqual(destination.fragment, parts.fragment)
            if destination.fragment:
                self.assertEqual(response.get_data(as_text=True).count(f'id="{destination.fragment}"'), 1)
            if 'amendment' in parse_qs(parts.query):
                self.assertEqual(parse_qs(destination.query)['amendment'], parse_qs(parts.query)['amendment'])
        return response

    def test_amendment_two_leaders_open_same_comparison_and_read_completed_record(self):
        ident = self.flow.signed()
        configure(self.s, self.f.admin, self.settings())
        amendments = Amendments(self.s)
        amendments.initialize()
        case = amendments.create(self.f.buyer, ident, dict(contract_revision=self.s.detail(self.f.buyer,ident)['revision'],
            kind='price',row='0',quantity='4',price='3',locked_quantity='2',reason='核实价格',scope='未生产批次'))
        self.drain([])
        amendments.act(self.f.buyer, case, 'submit', 1)
        cards = self.drain(['test-5', 'test-7'])
        self.assertEqual(cards[0]['url'], cards[1]['url'])
        self.assertEqual(parse_qs(urlsplit(cards[0]['url']).query)['amendment'], [case])
        for leader in (self.f.second, self.f.third):
            response = self.page(leader, cards[0]['url'], demo=True)
            self.assertEqual(response.status_code, 200)
            self.assertIn('批准本次变更', response.get_data(as_text=True))
        self.assertEqual(self.page(self.f.other, cards[0]['url'], demo=True).status_code, 403)
        amendments.act(self.f.second, case, 'reject', 2, note='请核对数量')
        rejected, = self.drain(['test-3'])
        for person, card in ((self.f.buyer,rejected),(self.f.third,cards[1])):
            text = self.page(person,card['url'],demo=True).get_data(as_text=True)
            self.assertIn('请核对数量',text)
            self.assertNotIn('批准本次变更',text)

    def test_formal_change_partial_failure_only_resends_failed_recipient(self):
        ident = self.flow.signed()
        self.s.import_plan(self.f.uploader, workbook([plan(**{'采购总价':'30','合同数量':'12'})]))
        configure(self.s, self.f.admin, self.settings(**{'wecom:7':''}))
        self.s.lifecycle(self.f.buyer, ident, {'action':'change_submit','revision':self.s.detail(self.f.buyer,ident)['revision'],
                         'resolution':'original','note':'沿用原合同'},('依据.pdf',fixtures.pdf()))
        first, = self.drain(['test-5'])
        case = self.s.detail(self.f.buyer, ident)['changes'][0]
        self.assertEqual(urlsplit(first['url']).fragment, 'change-'+case['id'])
        self.assertIn('沿用原合同',self.page(self.f.second,first['url']).get_data(as_text=True))
        sent, blocked = self.rows()
        self.assertEqual((sent['status'], blocked['status']), ('sent','blocked'))
        configure(self.s, self.f.admin, self.settings())
        with self.assertRaises(Rejected): retry(self.s, self.f.buyer, blocked['event_id'],7)
        with self.assertRaises(Rejected): retry(self.s, self.f.admin, sent['event_id'],5)
        retry(self.s, self.f.admin, blocked['event_id'],7)
        second, = self.drain(['test-7'])
        self.assertEqual(first['url'], second['url'])
        self.flow.call(self.f.third,ident,'change_approve',change_id=case['id'],change_revision=case['revision'])
        self.assertIn('已核实',self.page(self.f.second,first['url']).get_data(as_text=True))

    def test_payment_submit_reject_resubmit_and_finance(self):
        ident = self.flow.signed()
        configure(self.s, self.f.admin, self.settings())
        pay = self.flow.request(ident)
        initial = self.drain(['test-5','test-7'])
        self.flow.decision(self.f.third, ident, pay, 'payment_reject', note='重新核对')
        returned, = self.drain(['test-3'])
        self.assertIn('重新核对',self.page(self.f.buyer, returned['url']).get_data(as_text=True))
        pay = self.s.detail(self.f.buyer, ident)['payments'][0]
        self.flow.call(self.f.buyer,ident,'payment_resubmit',payment_id=pay['id'],payment_revision=pay['revision'],
                       kind='deposit',amount='7.50',basis='percent',percent='30',expected_date='2026-11-30',note='核对完成')
        resubmitted = self.drain(['test-5','test-7'])
        pay = self.s.detail(self.f.buyer, ident)['payments'][0]
        self.flow.decision(self.f.second, ident, pay, 'payment_approve')
        finance, = self.drain(['test-8'])
        self.assertIn('本次已付款',self.page(self.f.finance, finance['url']).get_data(as_text=True))
        for card in [*initial,returned,*resubmitted,finance]:
            self.assertEqual(urlsplit(card['url']).fragment, 'payment-'+pay['id'])
            for sensitive in ('账号：','银行','凭证','核对完成'):
                self.assertNotIn(sensitive,card['description'])

    def test_worker_ignores_completed_payment_round_when_same_payment_reenters_review(self):
        ident = self.flow.signed()
        configure(self.s, self.f.admin, self.settings())
        pay = self.flow.request(ident)
        self.flow.decision(self.f.third, ident, pay, 'payment_reject', note='核对数量')
        rejected = self.s.detail(self.f.buyer, ident)['payments'][0]
        self.flow.call(self.f.buyer, ident, 'payment_resubmit', payment_id=pay['id'],
                       payment_revision=rejected['revision'], kind='deposit', amount='9',
                       expected_date='2026-11-30', note='已修正')
        current = self.drain(['test-5', 'test-7'])
        self.assertEqual(current[0]['url'], current[1]['url'])
        self.assertCountEqual([r['status'] for r in self.rows()], ['cancelled'] * 3 + ['sent'] * 2)

    def test_contract_rounds_and_old_events_are_not_backfilled(self):
        ident = self.f.generate()
        self.assertFalse(self.rows())
        configure(self.s, self.f.admin, self.settings())
        self.drain([])
        self.f.command(self.f.buyer,ident,'submit',confirmed=True)
        self.drain(['test-4'])
        self.f.command(self.f.first,ident,'approve')
        self.drain(['test-5','test-7'])
        self.f.command(self.f.third,ident,'reject',note='请改正')
        configure(self.s, self.f.admin, self.settings(enabled=False))
        configure(self.s, self.f.admin, self.settings())
        self.drain([])
        self.assertEqual(self.rows()[-1]['status'],'cancelled')

    def test_binding_and_channel_controls(self):
        for payload in ({'wecom:3':'@all'}, {'wecom:3':'test-3|test-4'}, {'wecom:4':'TEST-3'}, {'config_revision':'stale'}):
            with self.subTest(payload=payload), self.assertRaises(Rejected):
                configure(self.s, self.f.admin,self.settings(**payload))
        with self.assertRaises(Rejected): configure(self.s,self.f.buyer,self.settings())
        ident = self.f.generate()
        configure(self.s,self.f.admin,self.settings())
        self.f.command(self.f.buyer,ident,'submit',confirmed=True)
        for url, enabled in [('https://portal.example',False),('http://portal.example',True)]:
            self.assertEqual(Delivery(self.s,url,self.api,enabled=enabled).run(),0)
        self.api.send.assert_not_called()
        with self.assertRaisesRegex(RuntimeError, 'rollback'):
            with self.s.store.connect(True) as db:
                self.s.event(db,0,'rollback test',ident,targets=[3])
                raise RuntimeError('rollback')
        self.drain(['test-4'])

    def test_retry_limit_and_interrupted_send(self):
        ident = self.f.generate()
        configure(self.s,self.f.admin,self.settings())
        self.f.command(self.f.buyer,ident,'submit',confirmed=True)
        self.api.send.return_value = ('retry','temporary')
        for attempt in range(1,6):
            self.assertEqual(self.worker.run(),0)
            row, = self.rows()
            self.assertEqual(row['attempts'],attempt)
            self.assertEqual(row['status'],'retry' if attempt < 5 else 'blocked')
            self.worker.run()
            self.assertEqual(self.api.send.call_count,attempt)
            with self.s.store.connect(True) as db: db.execute('UPDATE wecom_deliveries SET next_attempt=0')
        with self.s.store.connect(True) as db: db.execute("UPDATE wecom_deliveries SET status='sending'")
        self.worker.run()
        self.assertEqual(self.rows()[0]['status'],'unknown')
        self.assertEqual(self.api.send.call_count,5)


class Provider(unittest.TestCase):
    def test_token_refresh_member_errors_and_redacted_unknown(self):
        def reply(**data):
            r = Mock()
            r.json.return_value = data
            return r
        session = Mock()
        session.get.side_effect = [reply(errcode=0,access_token=token,expires_in=7200) for token in ('sample-one','sample-two')]
        session.post.side_effect = [reply(errcode=0),reply(errcode=42001),reply(errcode=0,unlicenseduser='person'),
                                    reply(errcode=0,invaliduser='person'),TimeoutError('private request details')]
        gateway = Gateway('corp','100','sample', session=session)
        card = {'title':'通知','description':'测试合同','url':'https://portal.example/record','btntxt':'详情'}
        self.assertEqual(gateway.send('person',card), ('sent',''))
        self.assertEqual(gateway.send('person',card)[0], 'blocked')
        self.assertEqual(gateway.send('person',card)[0], 'blocked')
        state, error = gateway.send('person',card)
        self.assertEqual(state,'unknown')
        self.assertNotIn('private',error)
        self.assertEqual(session.get.call_count,2)
        for call in session.post.call_args_list:
            body = call.kwargs['json']
            self.assertEqual((body['touser'],body['msgtype'],body['textcard']),('person','textcard',card))
            self.assertNotIn('sample',json.dumps(body))
