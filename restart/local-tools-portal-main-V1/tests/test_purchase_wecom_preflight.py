"""All HTTP responses are synthetic, and no recipient is configured."""
import io
import json
import unittest
from contextlib import redirect_stdout
from unittest.mock import Mock, patch
from urllib.parse import parse_qs, urlsplit

from deploy import check_purchase_wecom as check


class ReadOnlyPreflightTests(unittest.TestCase):
    def run_check(self, responses, **values):
        prefix = 'PORTAL_PURCHASE_CONTRACT_WECOM_'
        env = {prefix+k:v for k,v in dict(CHANNEL='personal', CORP_ID='fixture-corp', AGENT_ID='120', SECRET='fixture-secret').items()}
        env.update({prefix+k:v for k,v in values.items()})
        with patch.dict(check.os.environ, env, clear=True), patch.object(check.http.client, 'HTTPSConnection') as factory:
            connection = factory.return_value
            connection.getresponse.side_effect = [Mock(status=status, read=Mock(return_value=json.dumps(data).encode()))
                                                  for status, data in responses]
            output = io.StringIO()
            with redirect_stdout(output):
                result = check.main([])
            calls = [(c.args[0], urlsplit(c.args[1])) for c in connection.request.call_args_list]
            for value in ('fixture-corp', 'fixture-secret', 'fixture-token', 'private-name', 'private-error'):
                self.assertNotIn(value, output.getvalue())
            for call in factory.call_args_list:
                self.assertEqual(call.args, ('qyapi.weixin.qq.com',))
            return result, calls, output.getvalue()

    def test_group_check_never_contacts_provider_or_prints_the_webhook(self):
        address = 'https://qyapi.weixin.qq.com/cgi-bin/webhook/send?key=' + 'private-test-key'
        code, calls, message = self.run_check([], CHANNEL='group', GROUP_WEBHOOK=address, SECRET='')
        self.assertEqual((code, calls), (0, []))
        self.assertIn('离线', message)
        self.assertNotIn('private-test-key', message)
        self.assertEqual(self.run_check([], CHANNEL='group', GROUP_WEBHOOK='')[:2], (2, []))
        self.assertEqual(self.run_check([], CHANNEL='')[:2], (2, []))

    def test_matches_credentials_and_queries_only_target_agent(self):
        status, calls, _ = self.run_check([
            (200, {'errcode':0,'access_token':'fixture-token'}),
            (200, {'errcode':0,'agentid':120,'name':'private-name','close':0})])
        self.assertEqual(status,0)
        self.assertEqual([(method,u.path) for method,u in calls],
                         [('GET','/cgi-bin/gettoken'), ('GET','/cgi-bin/agent/get')])
        self.assertEqual(parse_qs(calls[1][1].query), {'access_token':['fixture-token'], 'agentid':['120']})

    def test_rejects_missing_credentials_and_stops_on_gettoken_error(self):
        self.assertEqual(self.run_check([], SECRET='')[:2], (2, []))
        for response in ((302,{}),(200,{'errcode':40013, 'errmsg':'private-error'}),
                         (200,{'errcode':0}),(200,[])):
            with self.subTest(response=response):
                status, calls, _ = self.run_check([response])
                self.assertEqual((status, len(calls)), (1,1))

    def test_mismatched_or_disabled_agent_and_permission_denied(self):
        for reply in ({'errcode':0,'agentid':'444'},{'errcode':0,'agentid':'120','close':1},
                      {'errcode':60020,'errmsg':'private-error'}):
            with self.subTest(reply=reply):
                status, calls, _ = self.run_check([(200, {'errcode':0,'access_token':'fixture-token'}),(200,reply)])
                self.assertEqual((status,len(calls)),(1,2))
