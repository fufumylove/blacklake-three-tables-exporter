"""Exercise the actual timer assembly and fixed HTTPS transport entirely offline."""
import json
import os
import stat
import unittest
from unittest.mock import Mock, patch
from urllib.parse import parse_qs, urlsplit

from portal_tools.purchase_contracts.wecom import Delivery, Gateway, configure
from portal_tools.purchase_contracts.workbooks import digest
from tests import test_purchase_contracts as fixtures


def response(payload, status=200):
    result = Mock(status=status)
    result.read.return_value = json.dumps(payload).encode()
    return result


class ScheduledDeliveryTests(unittest.TestCase):
    def test_first_enable_pause_and_resume_do_not_release_old_notices(self):
        fixture = fixtures.PurchaseContractTests()
        fixture.setUp()
        self.addCleanup(fixture.doCleanups)
        service = fixture.service
        with service.store.connect() as db:
            revision = digest(service.settings(db))
        with patch.dict(os.environ, {
            'PORTAL_PURCHASE_CONTRACT_WECOM_CHANNEL': 'personal',
            'PORTAL_PURCHASE_CONTRACT_WECOM_CORP_ID': 'sample-corp',
            'PORTAL_PURCHASE_CONTRACT_WECOM_AGENT_ID': '123',
            'PORTAL_PURCHASE_CONTRACT_WECOM_SECRET': 'sample-app',
            'PORTAL_PURCHASE_CONTRACT_WECOM_ENABLED': 'true',
        }), patch('portal_tools.purchase_contracts.wecom.http.client.HTTPSConnection') as connect:
            def run():
                return Delivery.from_env(service, 'https://portal.example/tools').scheduled_pass()

            def new_notice():
                with service.store.connect(True) as db:
                    service.event(db, 0, '合成通知', targets=[3])

            configure(service, fixture.admin, {'wecom_enabled': 'yes', 'wecom:3': 'test-buyer', 'config_revision': revision})
            new_notice()
            self.assertEqual(run(), 0)
            connect.assert_not_called()
            new_notice()
            connection = connect.return_value
            connection.getresponse.side_effect = [
                response({'errcode': 0, 'access_token': 'sample-token', 'expires_in': 7200}),
                response({'errcode': 0}), response({'errcode': 0}),
            ]
            self.assertEqual(run(), 1)
            cache = service.store.root / '.wecom-token.json'
            self.assertEqual(stat.S_IMODE(cache.stat().st_mode), 0o600)
            with patch.dict(os.environ, {'PORTAL_PURCHASE_CONTRACT_WECOM_ENABLED': 'false'}):
                new_notice()
                self.assertEqual(run(), 0)
            self.assertEqual(run(), 0)
            new_notice()
            self.assertEqual(run(), 1)
            calls = [c.args for c in connection.request.call_args_list]
            self.assertEqual([parts[0] for parts in calls], ['GET', 'POST', 'POST'])
            self.assertEqual(urlsplit(calls[0][1]).path, '/cgi-bin/gettoken')
            self.assertEqual(parse_qs(urlsplit(calls[0][1]).query)['corpsecret'], ['sample-app'])
            for parts in calls[1:]:
                self.assertEqual(urlsplit(parts[1]).path, '/cgi-bin/message/send')
                self.assertEqual(json.loads(parts[2])['touser'], 'test-buyer')
        with service.store.connect() as db:
            statuses = [r[0] for r in db.execute('SELECT status FROM wecom_deliveries ORDER BY event_id')]
        self.assertEqual(statuses, ['cancelled', 'sent', 'cancelled', 'sent'])

    def test_first_reviewers_decision_between_two_deliveries_updates_second_card(self):
        from portal_tools.purchase_contracts.amendments import Amendments
        from tests import test_purchase_contract_lifecycle as lifecycle
        for demo in (False, True):
            with self.subTest(demo=demo):
                flow = lifecycle.LifecycleTests()
                flow.setUp()
                self.addCleanup(flow.doCleanups)
                service, people = flow.s, flow.f
                parent = flow.signed()
                if not demo:
                    service.import_plan(people.uploader, fixtures.workbook([fixtures.plan(**{'采购总价':'30','合同数量':'12'})]))
                with service.store.connect() as db:
                    revision = digest(service.settings(db))
                gateway = Mock()
                worker = Delivery(service, 'https://portal.example/tools', gateway, enabled=True)
                worker.scheduled_pass()
                configure(service, people.admin, {'wecom_enabled': 'yes', 'config_revision': revision,
                                                  'wecom:5':'leader-a', 'wecom:7':'leader-b'})
                contract = service.detail(people.buyer, parent)
                if demo:
                    amendments = Amendments(service)
                    amendments.initialize()
                    case = amendments.create(people.buyer, parent, dict(contract_revision=contract['revision'],
                        kind='price', row='0',quantity='4',price='3',locked_quantity='2',reason='核对价格',scope='本批'))
                    amendments.act(people.buyer, case, 'submit', 1)
                else:
                    service.lifecycle(people.buyer, parent, {'action':'change_submit','revision':contract['revision'],
                                      'resolution':'original','note':'沿用原合同'},('依据.pdf',lifecycle.pdf()))
                    case = service.detail(people.buyer, parent)['changes'][0]['id']

                def acknowledge(userid, card):
                    if userid == 'leader-a':
                        if demo:
                            amendments.act(people.second, case, 'approve', 2)
                        else:
                            flow.call(people.second, parent, 'change_approve', change_id=case, change_revision=1)
                    return 'sent', ''

                gateway.send.side_effect = acknowledge
                self.assertEqual(worker.run(), 2)
                (person_a, first), (person_b, second) = [c.args for c in gateway.send.call_args_list]
                self.assertEqual([person_a, person_b], ['leader-a', 'leader-b'])
                self.assertEqual(first['url'], second['url'])
                self.assertIn('待领导核实', first['description'])
                self.assertIn('已批准', second['description'])
                self.assertNotIn('待领导核实', second['description'])
                if demo:
                    with service.store.connect() as db:
                        queued = db.execute("SELECT count(*) FROM outbox WHERE json_extract(body, '$.amendment_id')=?", (case,)).fetchone()
                    self.assertEqual(queued[0], 0)

    def test_connect_failure_is_retryable_and_response_loss_is_ambiguous(self):
        with patch('portal_tools.purchase_contracts.wecom.http.client.HTTPSConnection') as factory:
            connection = factory.return_value
            connection.connect.side_effect = ConnectionRefusedError()
            gateway = Gateway('sample-corp', '123', 'sample-app')
            self.assertEqual(gateway.send('test-buyer', {})[0], 'retry')
            connection.connect.side_effect = None
            connection.getresponse.side_effect = [
                response({'errcode': 0, 'access_token': 'sample-token', 'expires_in': 7200}),
                TimeoutError('secret should not surface'),
            ]
            state, error = gateway.send('test-buyer', {})
            self.assertEqual(state, 'unknown')
            self.assertNotIn('secret', error)

    def test_broadcast_and_recipient_lists_never_reach_the_network(self):
        with patch('portal_tools.purchase_contracts.wecom.http.client.HTTPSConnection') as factory:
            gateway = Gateway('sample-corp', '123', 'sample-app')
            for invalid in ('@all', '@ALL', 'test-a|test-b', ''):
                self.assertEqual(gateway.send(invalid, {})[0], 'blocked')
            factory.assert_not_called()
