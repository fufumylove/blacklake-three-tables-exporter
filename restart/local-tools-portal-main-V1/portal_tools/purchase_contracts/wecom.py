"""Deliver purchase notifications to the configured group or personal application."""
from __future__ import annotations

import hashlib
import html
import http.client
import json
import os
import re
import tempfile
import time
from pathlib import Path
from urllib.parse import quote, urlencode, urlsplit


from .service import Rejected, now
from .workbooks import digest, encode
from portal_tools.product_workflow.permissions import internal

USER_ID = re.compile(r'[A-Za-z0-9_.@-]{1,64}')


def configure(service, actor, payload):
    if actor.get('role') != 'admin':
        raise Rejected('仅管理员可以配置企微通知。', 403)
    users = {str(u['id']): u for u in service.users() if internal(u)}
    bindings = {}
    for key, value in payload.items():
        if not key.startswith('wecom:'): continue
        ident, value = key[6:], value.strip()
        if not value: continue
        if ident not in users or not USER_ID.fullmatch(value) or value.casefold() == '@all':
            raise Rejected('请选择内部账号并填写有效的企业微信 UserID。')
        if value.casefold() in [v.casefold() for v in bindings.values()]:
            raise Rejected('同一企微成员不能绑定多个工具站账号。')
        bindings[ident] = value
    with service.store.connect(True) as db:
        settings = service.settings(db)
        if payload.get('config_revision') != digest(settings):
            raise Rejected('配置已变化，请刷新后保存。', 409)
        enabled = payload.get('wecom_enabled') == 'yes'
        if enabled != settings.get('wecom_enabled', False):
            # Each enable starts a new window; old pending notices never flood staff.
            db.execute("UPDATE wecom_deliveries SET status='cancelled',error='通知开关已切换，旧积压不补发' WHERE status IN ('pending','retry','blocked')")
        settings.update(wecom_enabled=enabled, wecom_bindings=bindings)
        db.execute('UPDATE settings SET body=? WHERE id=1', (encode(settings),))
        service.event(db, actor['id'], '企微通知配置更新', body={'enabled':enabled, 'bound_accounts':sorted(bindings)})


# Only these purchase/approval transitions are suitable for a shared group.
# Labels are code-owned. Free-form notes, numbers and other business fields never
# form any part of a group post.
GROUP_APPROVALS = frozenset({
    '采购已确认送审', '审批通过', '审批退回',
    '付款申请已送审', '付款审批通过', '付款已退回采购',
    '合同变更处理待领导核实', '合同变更处理已核实', '合同变更处理已退回',
    '合同变更待领导核实', '合同变更已批准', '合同变更已退回',
})


def enqueue(db, event_id, kind, contract_id, targets, settings):
    if not settings.get('wecom_enabled'):
        return
    row = db.execute("SELECT body FROM worker_state WHERE key='企微投递窗口'").fetchone()
    window = json.loads(row[0]) if row else {}
    ready = window.get('ready') and window.get('channel') in ('personal', 'group')
    channel = window['channel'] if ready else 'unconfigured'
    if channel == 'group' and (not contract_id or kind not in GROUP_APPROVALS):
        return
    state, reason = ('pending', '') if ready else ('cancelled', '发送窗口未就绪，旧记录不补发')
    db.executemany('INSERT OR IGNORE INTO wecom_deliveries(event_id,recipient,channel,status,error) VALUES(?,?,?,?,?)',
                   [(event_id, target, channel, state, reason) for target in targets])


class TransportFailure(Exception):
    def __init__(self, status, reason):
        self.result = status, reason


class Gateway:
    """Under the timer lock, reuse a private token cache across short worker runs."""
    def __init__(self, corp, agent, secret, session=None, cache_path=None):
        self.corp, self.agent, self.secret = corp, agent, secret
        self.http = session  # isolated transport supplied by integration tests
        self.cache_path = cache_path
        self.token, self.expires = '', 0
        if cache_path:
            self._load_token()

    def _identity(self):
        return hashlib.sha256(encode([self.corp, self.agent, self.secret]).encode()).hexdigest()

    def _load_token(self):
        try:
            data = json.loads(self.cache_path.read_text())
            if data['app'] == self._identity() and isinstance(data['token'], str):
                self.expires = float(data['expires'])
                self.token = data['token']
        except (OSError, ValueError, TypeError, KeyError):
            pass  # missing, rotated or malformed cache: fetch a fresh token

    def _save_token(self):
        if not self.cache_path:
            return
        tmp = None
        try:
            with tempfile.NamedTemporaryFile(mode='w', dir=self.cache_path.parent, delete=False) as cache:
                tmp = Path(cache.name)
                json.dump(dict(app=self._identity(), token=self.token, expires=self.expires), cache)
            tmp.replace(self.cache_path)
        except OSError:
            pass  # the current worker can still use the in-memory token
        finally:
            if tmp:
                tmp.unlink(missing_ok=True)

    def _request(self, path, params, payload=None):
        # Do not follow redirects or log URLs: both official endpoints place secrets in queries.
        host = 'qyapi.weixin.qq.com'
        if self.http is not None:
            url = 'https://' + host + path
            opts = dict(params=params, timeout=8, allow_redirects=False)
            response = self.http.get(url, **opts) if payload is None else self.http.post(url, json=payload, **opts)
            response.raise_for_status()
            return response.json()
        connection = http.client.HTTPSConnection(host, timeout=8)
        try:
            try:
                connection.connect()
            except OSError:
                raise TransportFailure('retry', '连接企业微信失败，稍后重试') from None
            data = json.dumps(payload).encode() if payload is not None else None
            connection.request('GET' if data is None else 'POST', path + '?' + urlencode(params), data,
                               {'Content-Type': 'application/json'})
            response = connection.getresponse()
            if response.status == 429:
                raise TransportFailure('retry', '企业微信限制发送频率，稍后重试')
            if response.status != 200:
                if payload is None or 400 <= response.status < 500:
                    status = 'retry' if response.status >= 500 else 'blocked'
                else:
                    status = 'unknown'
                raise TransportFailure(status, f'企业微信 HTTP {response.status}，请核对配置及投递结果')
            return json.loads(response.read(65537))
        finally:
            connection.close()

    def _refresh(self):
        data = self._request('/cgi-bin/gettoken', {'corpid': self.corp, 'corpsecret': self.secret})
        if data.get('errcode') != 0:
            return self.failure(data)
        token = data.get('access_token')
        if not isinstance(token, str) or not token:
            return 'retry', '接口未返回有效访问凭证'
        self.expires = time.time() + max(0, int(data['expires_in']) - 120)
        self.token = token
        self._save_token()
        return None

    def send(self, userid, card):
        if not valid_userid(userid):
            return 'blocked', '只允许投递给一个已绑定成员'
        payload = {'touser': userid, 'agentid': int(self.agent), 'msgtype': 'textcard', 'textcard': card,
                   'enable_duplicate_check': 1, 'duplicate_check_interval': 14400}
        for attempt in range(2):
            if not self.token or time.time() >= self.expires:
                try:
                    failed = self._refresh()
                except TransportFailure as exc:
                    return exc.result
                except Exception:
                    return 'retry', '获取凭证失败，请检查网络和应用配置'
                if failed:
                    return failed
            try:
                data = self._request('/cgi-bin/message/send', {'access_token': self.token}, payload)
                if not isinstance(data, dict) or type(data.get('errcode')) is not int:
                    return 'unknown', '接口未确认投递结果，请核对收件情况'
            except TransportFailure as exc:
                return exc.result
            except Exception:
                return 'unknown', '发送结果未知，请先核对收件情况；不会自动重发'
            if data['errcode'] in (40014, 42001) and attempt == 0:
                self.token, self.expires = '', 0
                self._save_token()
                continue
            if data['errcode'] != 0:
                return self.failure(data)
            if any(data.get(k) for k in ('invaliduser', 'unlicenseduser', 'invalidparty', 'invalidtag')):
                return 'blocked', '成员无效、未许可或不在应用可见范围，请管理员核对'
            return 'sent', ''

    @staticmethod
    def failure(data):
        code = data.get('errcode')
        safe = str(code) if isinstance(code, int) else '未知'
        reason = {
            60020: '请核对可信出口 IP', 81013: '请核对成员账号及应用可见范围',
            40003: '请核对成员 UserID', 40013: '请核对企业 ID', 40001: '请核对应用凭证',
            40056: '请核对 AgentID', 60111: '请核对成员 UserID',
        }.get(code, '请核对应用配置和成员可见范围')
        return ('retry' if code in (-1, 45009) else 'blocked'), f'企业微信接口错误码：{safe} · {reason}'


def valid_userid(value):
    return isinstance(value, str) and USER_ID.fullmatch(value) and value.casefold() != '@all'


def current_task(db, row, body, contract):
    if contract is None:
        return True
    if contract['body'].get('deleted_at'):
        return False
    # The event stores the stage resulting from this action, and the version it concerned.
    if body.get('state') in ('review1', 'review2', 'rejected'):
        return body['state'] == contract['state'] and body['version'] == contract['body']['version']
    kind = row['kind']
    expected = {
        '付款申请已送审': ('payments', 'payment_id', 'review'), '付款审批通过': ('payments', 'payment_id', 'approved'),
        '付款已退回采购': ('payments', 'payment_id', 'rejected'),
    }.get(kind)
    if not expected:
        return True
    table, key, state = expected
    record = db.execute(f'SELECT state FROM {table} WHERE id=? AND contract_id=?',
                        (body[key], contract['id'])).fetchone()
    if not record or record['state'] != state:
        return False
    if key == 'payment_id':
        if contract['body'].get('change_pending') or contract['body'].get('amendment_pending'):
            return False
        # The same payment ID is reused when a returned request is resubmitted.
        # Don't send a previous round's card while the new round is also in review.
        newer = db.execute("SELECT 1 FROM events WHERE contract_id=? AND id>? AND kind=? "
                           "AND json_extract(body, '$.payment_id')=? LIMIT 1",
                           (contract['id'], row['event_id'], kind, body[key])).fetchone()
        return not newer
    return True


def change_card_label(db, row, body, contract):
    # Both original reviewers receive the same submission record. A later delivery
    # is informational if the other reviewer has already decided.
    sources = {
        '合同变更处理待领导核实': ('changes', 'change_id'),
        '合同变更待领导核实': ('amendment_cases', 'amendment_id'),
    }
    source = sources.get(row['kind'])
    if not source:
        return row['kind']
    table, key = source
    change = db.execute(f'SELECT state, body FROM {table} WHERE id=? AND contract_id=?',
                        (body[key], contract['id'])).fetchone()
    if not change:
        return None
    if change['state'] == 'review':
        if table == 'changes' and json.loads(change['body'])['generation'] != contract['body'].get('change_generation', 0):
            return '合同变更资料已更新，请查看最新记录'
        return row['kind']
    labels = {'approved': '已批准', 'rejected': '已退回', 'effective': '已生效',
              'superseded': '已被新记录替代', 'cancelled': '已撤销',
              'sent': '已模拟发送', 'returned': '已模拟回签'}
    return '合同变更核实记录 · ' + labels.get(change['state'], '查看最新进度')


def card_description(*values):
    # WeCom textcard.description allows 512 UTF-8 bytes including markup.
    lines = []
    for value in values:
        line = ''
        for char in str(value):
            candidate = line + html.escape(char)
            if len(candidate.encode()) > 160:
                break
            line = candidate
        lines.append(line)
    return '<br>'.join(lines)


class Delivery:
    def __init__(self, service, public_url, gateway=None, enabled=False, channel='personal'):
        self.service, self.store = service, service.store
        self.url, self.gateway, self.enabled = public_url.rstrip('/'), gateway, enabled
        self.channel = channel

    @classmethod
    def from_env(cls, service, public_url):
        prefix = 'PORTAL_PURCHASE_CONTRACT_WECOM_'
        enabled = os.getenv(prefix + 'ENABLED', 'false').lower() == 'true'
        channel = os.getenv(prefix + 'CHANNEL', '').strip().lower()
        gateway = None
        if enabled and channel == 'group':
            from .wecom_group import GroupGateway, valid_webhook
            webhook = os.getenv(prefix + 'GROUP_WEBHOOK', '').strip()
            if valid_webhook(webhook):
                gateway = GroupGateway(webhook)
        elif enabled and channel == 'personal':
            corp, agent, secret = [os.getenv(prefix + key, '').strip() for key in ('CORP_ID', 'AGENT_ID', 'SECRET')]
            if corp and secret and re.fullmatch(r'[1-9][0-9]{0,12}', agent):
                gateway = Gateway(corp, agent, secret, cache_path=service.store.root / '.wecom-token.json')
        return cls(service, public_url, gateway, enabled, channel)

    def configuration_error(self):
        if not self.enabled:
            return '采购企微服务端开关已关闭。'
        if self.channel not in ('personal', 'group'):
            return '请明确配置采购企微渠道 group 或 personal。'
        if not self.gateway:
            if self.channel == 'group':
                return '未配置有效的企业微信群机器人 Webhook。'
            return '采购企微凭据未配齐，请核对 CorpID、AgentID 和 Secret。'
        try:
            url = urlsplit(self.url)
            valid = (url.scheme == 'https' and url.hostname and url.username is None and url.password is None
                     and not url.query and not url.fragment and not re.search(r'[\x00-\x20\\]', self.url))
            _ = url.port  # also detects malformed literal ports
        except ValueError:
            valid = False
        return '' if valid else '请配置员工手机可访问的 HTTPS 工具站根地址。'

    def scheduled_pass(self):
        """Called inside integrations.lock; an observed server re-enable starts a new window."""
        reason = self.configuration_error()
        with self.store.connect(True) as db:
            last = db.execute("SELECT body FROM worker_state WHERE key='企微投递窗口'").fetchone()
            previous = json.loads(last[0]) if last else {}
            ready = not reason
            identity = self.gateway.identity if ready and self.channel == 'group' else ''
            window = dict(ready=ready, channel=self.channel if self.channel in ('group','personal') else '',
                          destination=identity)
            if any(previous.get(k) != v for k, v in window.items()):
                db.execute("UPDATE wecom_deliveries SET status='cancelled',error='发送渠道或配置窗口已变更，旧积压不补发' "
                           "WHERE status IN ('pending','retry','blocked')")
                label = '指定内部群机器人' if self.channel == 'group' else '应用个人卡片'
                message = label + '配置就绪，仅发送新事件' if ready else '已暂停'
                db.execute("INSERT INTO worker_state VALUES('企微投递窗口',?) ON CONFLICT(key) DO UPDATE SET body=excluded.body",
                           (encode(window | {'at':now(), 'message':message}),))
        return self.run()

    def run(self):
        reason = self.configuration_error()
        if reason:
            self.status(reason)
            return 0
        deadline = time.monotonic() + 60
        users = {u['id']:u for u in self.service.users() if internal(u)}
        with self.store.connect(True) as db:
            settings = self.service.settings(db)
            if not settings.get('wecom_enabled'):
                db.execute("INSERT INTO worker_state VALUES('企业微信',?) ON CONFLICT(key) DO UPDATE SET body=excluded.body",
                           (encode({'at': now(), 'message': '服务端就绪，页面登记开关已关闭。'}),))
                return 0
            db.execute("UPDATE wecom_deliveries SET status='unknown',error='后台中断，需核对收件情况' WHERE status='sending'")
            rows = [dict(r) for r in db.execute(
                "SELECT d.*,e.kind,e.body,e.contract_id FROM wecom_deliveries d JOIN events e ON e.id=d.event_id "
                "WHERE d.channel=? AND d.status IN ('pending','retry') AND d.next_attempt<=? ORDER BY d.event_id,d.recipient LIMIT 30",
                (self.channel, time.time()))]
        if self.channel == 'group':
            return self.run_group_events(dict.fromkeys(r['event_id'] for r in rows), users, deadline)
        sent = 0
        for row in rows:
            if time.monotonic() >= deadline:
                break
            body = json.loads(row['body'])
            with self.store.connect(True) as db:
                settings = self.service.settings(db)
                if not settings.get('wecom_enabled'):
                    break
                target = settings.get('wecom_bindings',{}).get(str(row['recipient']), '')
                user = users.get(row['recipient'])
                c = self.service.get_contract(db,row['contract_id']) if row['contract_id'] else None
                label = self.eligible(db, row, body, c, user, target)
                if not label:
                    continue
                changed = db.execute("UPDATE wecom_deliveries SET status='sending',attempts=attempts+1 WHERE event_id=? AND recipient=? AND status IN ('pending','retry')",(row['event_id'],row['recipient'])).rowcount
                if not changed:
                    continue
            link = self.notice_link(row, body, c)
            description = card_description(label, c['number'] if c else body.get('buyer', ''),
                                           c['supplier'] if c else '采购计划')
            card = {'title': '采购合同通知', 'description': description, 'url': link, 'btntxt': '查看详情'}
            try:
                status, error = self.gateway.send(target, card)
            except Exception:
                status, error = 'unknown', '发送结果未知，请核对收件情况'
            if status == 'retry' and row['attempts'] >= 4:
                status = 'blocked'
                error += '；已达五次上限'
            with self.store.connect(True) as db:
                self.finish(db,row,status,error)
            sent += status == 'sent'
        self.status(f'本次接口接受 {sent} 条；请在合同详情查看逐人结果。')
        return sent

    def eligible(self, db, row, body, contract, user, target):
        if not user or not self.service.allowed(user, db) or (contract and not self.service.readable(user, contract, db)):
            self.finish(db, row, 'cancelled', '账号停用或已无访问权限')
            return None
        label = change_card_label(db, row, body, contract)
        if not label or not current_task(db, row, body, contract):
            self.finish(db, row, 'cancelled', '该轮待办已结束')
            return None
        if not valid_userid(target):
            self.finish(db, row, 'blocked', '请在上传与配置中绑定有效的企业微信 UserID')
            return None
        return label

    def notice_link(self, row, body, contract):
        link = self.url + '/purchase-contracts'
        if contract:
            link += '/contracts/' + quote(contract['id'], safe='')
        query = {'notice':row['event_id']}
        if body.get('amendment_id'):
            query['amendment'] = body['amendment_id']
        link += '?' + urlencode(query)
        if body.get('payment_id'):
            link += '#payment-' + quote(body['payment_id'], safe='')
        elif body.get('change_id'):
            link += '#change-' + quote(body['change_id'], safe='')
        return link

    def run_group_events(self, events, users, deadline):
        sent = 0
        for event_id in events:
            if time.monotonic() >= deadline:
                break
            with self.store.connect(True) as db:
                settings = self.service.settings(db)
                if not settings.get('wecom_enabled'):
                    break
                stamp = time.time()
                # The first scan limits the number of events, never the members of one message.
                rows = db.execute("SELECT d.*,e.kind,e.body,e.contract_id FROM wecom_deliveries d "
                                  "JOIN events e ON e.id=d.event_id WHERE d.channel='group' AND d.event_id=? "
                                  "AND d.status IN ('pending','retry') AND d.next_attempt<=? ORDER BY d.recipient",
                                  (event_id, stamp)).fetchall()
                if not rows:
                    continue
                if rows[0]['kind'] not in GROUP_APPROVALS or not rows[0]['contract_id']:
                    for row in rows:
                        self.finish(db, row, 'cancelled', '此事件无需群审批提醒')
                    continue
                db.execute('DELETE FROM wecom_group_attempts WHERE at<=?', (stamp - 60,))
                if db.execute('SELECT COUNT(*) FROM wecom_group_attempts').fetchone()[0] >= 20:
                    break
                event = rows[0]
                body = json.loads(event['body'])
                contract = self.service.get_contract(db, event['contract_id']) if event['contract_id'] else None
                members = {}
                for row in rows:
                    user = users.get(row['recipient'])
                    target = settings.get('wecom_bindings', {}).get(str(row['recipient']), '')
                    label = self.eligible(db, row, body, contract, user, target)
                    if label:
                        members[target] = row
                        item = label
                if not members:
                    continue
                link = self.notice_link(event, body, contract)
                content = item + '\n' + link
                db.executemany("UPDATE wecom_deliveries SET status='sending',attempts=attempts+1 "
                               "WHERE event_id=? AND recipient=?", [(event_id,r['recipient']) for r in members.values()])
                db.execute('INSERT INTO wecom_group_attempts VALUES(?)', (stamp,))
            try:
                results = self.gateway.send(list(members), content)
            except Exception:
                results = {}
            with self.store.connect(True) as db:
                completed_at = time.time()
                for name, row in members.items():
                    status, reason = results.get(name, ('unknown', '群消息结果未知，请核对群内记录'))
                    if status == 'retry' and row['attempts'] >= 4:
                        status, reason = 'blocked', reason + '；已达五次上限'
                    self.finish(db, row, status, reason, completed_at)
                    sent += status == 'sent'
        self.status(f'群机器人本轮接受 {sent} 人次提醒，手机 @ 结果请核对群内记录。')
        return sent

    def finish(self, db, row, status, error, timestamp=None):
        timestamp = time.time() if timestamp is None else timestamp
        db.execute('UPDATE wecom_deliveries SET status=?,error=?,next_attempt=?,updated=? WHERE event_id=? AND recipient=?',
                   (status,error,timestamp+min(3600,30*2**row['attempts']),now(),row['event_id'],row['recipient']))

    def status(self, message):
        with self.store.connect(True) as db:
            db.execute('INSERT INTO worker_state VALUES(?,?) ON CONFLICT(key) DO UPDATE SET body=excluded.body',('企业微信',encode({'at':now(),'message':message})))


def retry(service, actor, event_id, recipient):
    if actor.get('role') != 'admin': raise Rejected('仅管理员可补发失败项。',403)
    with service.store.connect(True) as db:
        changed = db.execute("UPDATE wecom_deliveries SET status='pending',attempts=0,next_attempt=0,error='' WHERE event_id=? AND recipient=? AND status='blocked'",(event_id,recipient)).rowcount
        if not changed: raise Rejected('仅明确失败项可补发；已发送或结果未知项不能自动补发。',409)
        service.event(db,actor['id'],'企微失败项补发',body={'event_id':event_id,'recipient':recipient})
