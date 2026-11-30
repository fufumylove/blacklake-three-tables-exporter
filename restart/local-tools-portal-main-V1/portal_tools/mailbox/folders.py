"""Read-only IMAP folder names and presentation; no client-local labels."""
from __future__ import annotations

import base64
import re
from dataclasses import dataclass

STARRED = "@starred"
STAR_PREFIX = "@starred:"


def validate_wire_folder(name: str) -> str:
    if not name or len(name) > 230 or any(ord(c) < 32 or ord(c) >= 127 for c in name):
        raise ValueError("邮箱文件夹名称无效。")
    return name


def quote_folder(name: str) -> str:
    return '"' + validate_wire_folder(name).replace('\\', '\\\\').replace('"', '\\"') + '"'


def decode_folder(name: str) -> str:
    def decode(match):
        text = match.group(1)
        if not text:
            return "&"
        encoded = text.replace(',', '/')
        return base64.b64decode(encoded + '=' * (-len(encoded) % 4), validate=True).decode('utf-16-be')
    return re.sub(r'&([A-Za-z0-9+,]*)-', decode, name)


@dataclass(frozen=True)
class MailFolder:
    name: str
    label: str
    role: str = "folder"
    selectable: bool = True
    depth: int = 0
    unread_count: int | None = None

    @property
    def icon(self):
        return {"inbox": "inbox", "sent": "send", "drafts": "file-pen-line", "trash": "trash-2", "junk": "shield-alert", "archive": "archive", "starred": "star"}.get(self.role, "folder")


_LIST = re.compile(rb'^\(([^)]*)\)\s+(?:"(?:[^"\\]|\\.)*"|NIL)\s+(.+)$')

def parse_folder_list(data):
    from .provider_263 import MailboxProtocolError
    if len(data or []) > 1000:
        raise MailboxProtocolError("邮箱文件夹数量超出读取范围。")
    result = []
    seen = set()
    for entry in data or []:
        literal = None
        if isinstance(entry, tuple):
            entry, literal = entry
        if entry in (None, b')'):
            continue
        match = _LIST.fullmatch(entry) if isinstance(entry, bytes) else None
        if not match:
            raise MailboxProtocolError("邮箱文件夹列表格式无效。")
        flags, raw = match.groups()
        if literal is not None:
            raw = literal
        elif raw.startswith(b'"') and raw.endswith(b'"'):
            raw = re.sub(rb'\\(.)', rb'\1', raw[1:-1])
        try:
            name = validate_wire_folder(raw.decode('ascii'))
            label = decode_folder(name)
        except (ValueError, UnicodeError) as exc:
            raise MailboxProtocolError("邮箱文件夹名称无法解析。") from exc
        if name in seen:
            continue
        seen.add(name)
        lowered = flags.lower().split()
        role = 'inbox' if name.upper() == 'INBOX' else next((role for flag, role in [(b'\\sent','sent'),(b'\\drafts','drafts'),(b'\\trash','trash'),(b'\\junk','junk'),(b'\\archive','archive')] if flag in lowered), 'folder')
        if label in ('已归档', 'Archive', 'Archives'):
            role = 'archive'
        if role == 'inbox':
            label = '收件箱'
        result.append(MailFolder(name, label, role, b'\\noselect' not in lowered, min(name.count('/'), 5)))
    order = {'inbox':0, 'sent':2, 'drafts':3, 'trash':4, 'junk':5}
    return tuple(sorted(result, key=lambda f: order.get(f.role, 6)))
