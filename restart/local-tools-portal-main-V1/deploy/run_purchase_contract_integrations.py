#!/usr/bin/env python3
"""One locked pass over purchase contract notices, sends and return headers."""
from __future__ import annotations

import fcntl
import os
import sys
from pathlib import Path

ROOT=Path(__file__).resolve().parents[1]
sys.path.insert(0,str(ROOT))


def main():
    from portal_settings import (PORTAL_RUNTIME_DIR, PUBLIC_BASE_URL, MAILBOX_ENABLED, MAILBOX_CREDENTIAL_KEY,
        MAILBOX_IMAP_HOST, MAILBOX_IMAP_PORT, MAILBOX_SMTP_HOST, MAILBOX_SMTP_PORT, MAILBOX_TIMEOUT_SECONDS, MAILBOX_MAX_MESSAGE_BYTES)
    from auth_store import list_users
    from portal_tools.purchase_contracts.store import Store
    from portal_tools.purchase_contracts.service import Service
    from portal_tools.purchase_contracts.integrations import Integrations
    from portal_tools.dingtalk.notifier import DingTalkBotConfig
    from portal_tools.mailbox.crypto import CredentialCipher
    from portal_tools.mailbox.store import MailboxStore, mailbox_db_path
    from portal_tools.mailbox.provider_263 import Mailbox263Config, Mailbox263Gateway
    runtime=Path(PORTAL_RUNTIME_DIR) if PORTAL_RUNTIME_DIR else ROOT/'.runtime'
    store=Store(runtime/'purchase_contracts')
    if not store.path.exists():
        print('采购合同存储尚未初始化。'); return 1
    with (store.root/'integrations.lock').open('a+b') as lock:
        try: fcntl.flock(lock.fileno(),fcntl.LOCK_EX|fcntl.LOCK_NB)
        except BlockingIOError: return 0
        service=Service(store,lambda:list_users(runtime/'auth'/'users.db'),ROOT/'portal_tools/purchase_contracts/contract_template.xlsx')
        def mailbox():
            if not MAILBOX_ENABLED: raise ValueError('邮箱未启用')
            owner=int(os.getenv('PORTAL_PURCHASE_CONTRACT_MAILBOX_OWNER_ID','0'))
            if not owner: raise ValueError('发件账号未绑定')
            mail_store=MailboxStore(mailbox_db_path(runtime),CredentialCipher.from_key(MAILBOX_CREDENTIAL_KEY))
            credentials=mail_store.load_credentials(owner)
            if not credentials or credentials.account_email.lower()!='it@orientgrow.com': raise ValueError('it 邮箱未绑定')
            gateway=Mailbox263Gateway(Mailbox263Config(imap_host=MAILBOX_IMAP_HOST,imap_port=MAILBOX_IMAP_PORT,
                smtp_host=MAILBOX_SMTP_HOST,smtp_port=MAILBOX_SMTP_PORT,allowed_domain='orientgrow.com',
                timeout_seconds=MAILBOX_TIMEOUT_SECONDS,max_message_bytes=MAILBOX_MAX_MESSAGE_BYTES,max_recent_messages=50))
            return gateway,credentials
        integrations=Integrations(service,DingTalkBotConfig(
            webhook=os.getenv('PORTAL_PURCHASE_CONTRACT_DINGTALK_WEBHOOK',''),
            secret=os.getenv('PORTAL_PURCHASE_CONTRACT_DINGTALK_SECRET',''),
            enabled=os.getenv('PORTAL_PURCHASE_CONTRACT_DINGTALK_ENABLED','false').lower()=='true'),PUBLIC_BASE_URL,mailbox)
        store.initialize()
        from portal_tools.purchase_contracts.wecom import Delivery
        try:
            Delivery.from_env(service, PUBLIC_BASE_URL).scheduled_pass()
        except Exception:
            integrations.status('企业微信','后台处理异常，待下一轮核对。')
        from portal_tools.purchase_contracts.stamps import process_pending
        process_pending(integrations)
        integrations.notify()
        if os.getenv('PORTAL_PURCHASE_CONTRACT_MAIL_ENABLED','false').lower()=='true':
            for label,action in [('邮件发送',integrations.send_pending),('邮箱回传',integrations.receive)]:
                try: action()
                except Exception: integrations.status(label,'配置未就绪或连接失败，稍后重试；详情请检查受控服务配置。')
        else: integrations.status('邮箱','合同邮件与回传尚未启用。')
    return 0


if __name__=='__main__': raise SystemExit(main())
