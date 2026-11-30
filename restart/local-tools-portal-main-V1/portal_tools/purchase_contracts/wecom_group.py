"""Send one plain-text mention message to the configured internal WeCom group."""
import hashlib
import http.client
import json
import re


WEBHOOK_PREFIX = 'https://qyapi.weixin.qq.com/cgi-bin/webhook/send?key='


def valid_webhook(value):
    # Permit only the documented host, path and single key parameter. No redirects.
    return isinstance(value, str) and value.startswith(WEBHOOK_PREFIX) and bool(
        re.fullmatch(r'[A-Za-z0-9_-]{1,128}', value[len(WEBHOOK_PREFIX):]))


class GroupGateway:
    def __init__(self, webhook):
        if not valid_webhook(webhook):
            raise ValueError('请输入有效的企业微信群机器人 Webhook')
        self._path = webhook.removeprefix('https://qyapi.weixin.qq.com')
        self.identity = hashlib.sha256(webhook.encode()).hexdigest()

    def send(self, members, content):
        from .wecom import valid_userid

        def results(status, reason=''):
            return {member: (status, reason) for member in members}

        if not members or not all(valid_userid(member) for member in members):
            return results('blocked', '只允许 @ 已绑定的有效成员')
        if len(content.encode()) > 2048:
            return results('blocked', '通知文字超长，请检查站点地址')
        payload = {'msgtype': 'text', 'text': {'content': content, 'mentioned_list': members}}
        connection = http.client.HTTPSConnection('qyapi.weixin.qq.com', timeout=8)
        try:
            try:
                connection.connect()
            except OSError:
                return results('retry', '无法连接企业微信，稍后重试')
            connection.request('POST', self._path, json.dumps(payload, ensure_ascii=False).encode(),
                               {'Content-Type': 'application/json; charset=utf-8'})
            response = connection.getresponse()
            if response.status == 429:
                return results('retry', '群机器人达到发送频率限制，稍后重试')
            if 400 <= response.status < 500:
                return results('blocked', f'群机器人拒绝请求（HTTP {response.status}），请核对机器人配置')
            if response.status != 200:
                return results('unknown', '群机器人未确认投递，请核对群消息')
            data = json.loads(response.read(65537))
            code = data.get('errcode') if isinstance(data, dict) else None
            if type(code) is not int:
                return results('unknown', '群机器人返回的发送结果无法确认')
            if code in (-1, 45009):
                return results('retry', f'群机器人暂时无法接受消息（{code}），稍后重试')
            if code:
                return results('blocked', f'群机器人错误码 {code}，请核对机器人、群和成员配置')
            # An OK is acceptance of the group post, not proof that a member was notified.
            failed = set()
            for key in ('invaliduser', 'unlicenseduser'):
                field = data.get(key) or []
                failed.update(v.casefold() for v in (field.split('|') if isinstance(field, str) else field))
            return {m: ('blocked', '请核对群内成员及 UserID') if m.casefold() in failed else ('sent', '')
                    for m in members}
        except Exception:
            # POST may already have reached the group. Never include an exception with its URL.
            return results('unknown', '群消息结果未知，请核对群内记录；不会自动重发')
        finally:
            connection.close()
