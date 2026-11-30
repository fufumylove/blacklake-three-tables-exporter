#!/usr/bin/env python3
"""Check group webhook format offline, or validate personal application credentials."""
import argparse
import http.client
import json
import os
from pathlib import Path
import sys
import re
from urllib.parse import urlencode


class CheckFailed(Exception):
    """Only sanitized messages may be shown to operators."""


def read_api(path, params):
    conn = http.client.HTTPSConnection('qyapi.weixin.qq.com', timeout=10)
    try:
        conn.request('GET', path + '?' + urlencode(params))
        response = conn.getresponse()
        if response.status != 200:
            raise CheckFailed(f'接口返回 HTTP {response.status}。')
        # Application metadata can contain the application's full visibility list.
        limit = 8 * 1024 * 1024
        raw = response.read(limit + 1)
        if len(raw) > limit:
            raise CheckFailed('接口响应超过大小限制。')
        data = json.loads(raw)
    except (OSError, http.client.HTTPException, ValueError, RecursionError):
        raise CheckFailed('连接失败或接口响应无效，请检查 HTTPS 出口和可信 IP。') from None
    finally:
        conn.close()
    if not isinstance(data, dict) or type(data.get('errcode')) is not int:
        raise CheckFailed('接口未返回有效状态码。')
    if data['errcode']:
        raise CheckFailed(f"企业微信错误码 {data['errcode']}，请核对应用配置和可信 IP。")
    return data


def main(argv=None):
    argparse.ArgumentParser(description=__doc__).parse_args(argv)
    prefix = 'PORTAL_PURCHASE_CONTRACT_WECOM_'
    channel = os.environ.get(prefix + 'CHANNEL', '').strip().lower()
    if channel == 'group':
        sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
        from portal_tools.purchase_contracts.wecom_group import valid_webhook
        if not valid_webhook(os.environ.get(prefix + 'GROUP_WEBHOOK', '').strip()):
            print('请配置目标企微内部群的完整机器人 Webhook。')
            return 2
        print('群机器人地址格式有效。此项离线检查不发送消息；实际群和 @ 提醒须通过获准试发验收。')
        return 0
    if channel != 'personal':
        print('请指定采购企微渠道 group（内部群）或 personal（个人应用）。')
        return 2
    corp, agent, secret = (os.environ.get(prefix + k, '').strip() for k in ('CORP_ID','AGENT_ID','SECRET'))
    if not corp or not secret or not re.fullmatch(r'[1-9][0-9]{0,12}', agent):
        print('缺少有效的采购企微 CORP_ID、AGENT_ID 或 SECRET。')
        return 2
    step = '获取访问凭证'
    try:
        data = read_api('/cgi-bin/gettoken', {'corpid':corp, 'corpsecret':secret})
        token = data.get('access_token')
        if not isinstance(token, str) or not token.strip():
            raise CheckFailed('未返回有效访问凭证。')
        step = '查询指定应用'
        app = read_api('/cgi-bin/agent/get', {'access_token':token,'agentid':agent})
        if str(app.get('agentid')) != agent:
            raise CheckFailed('接口返回的应用标识与配置不一致。')
        if str(app.get('close')) == '1':
            raise CheckFailed('凭据匹配，但该应用已停用。')
    except CheckFailed as exc:
        print(f'{step}失败。{exc}')
        return 1
    print('访问凭证有效，已读取与配置匹配的企业微信应用。消息投递和手机收件仍待试发验证。')
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
