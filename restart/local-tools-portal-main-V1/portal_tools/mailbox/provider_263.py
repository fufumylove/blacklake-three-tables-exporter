"""Security-focused IMAP/SMTP gateway for 263 personal mailboxes.

This module deliberately owns no persistence and never logs credentials or mail
content.  Callers are expected to decrypt an authorization code only for the
duration of one gateway call and to persist the returned UIDVALIDITY alongside
remote UIDs.
"""

from __future__ import annotations

import hashlib
import imaplib
import math
import re
import secrets
import smtplib
import socket
import ssl
from contextlib import contextmanager
from dataclasses import dataclass, field, replace
from datetime import datetime, timezone
from email import policy
from email.errors import HeaderParseError
from email.headerregistry import Address
from email.message import EmailMessage, Message
from email.parser import BytesParser
from email.utils import format_datetime, getaddresses, parsedate_to_datetime
from html.parser import HTMLParser
from typing import Iterator, Sequence


DEFAULT_ALLOWED_DOMAIN = "orientgrow.com"
DEFAULT_IMAP_HOST = "imap.263.net"
DEFAULT_SMTP_HOST = "smtp.263.net"
MAX_CONFIGURED_TIMEOUT_SECONDS = 60.0
MAX_CONFIGURED_MESSAGE_BYTES = 25 * 1024 * 1024
MAX_CONFIGURED_RECENT_MESSAGES = 100
MAX_RECIPIENTS = 50
MAX_ATTACHMENT_METADATA = 200
MAX_HEADER_CHARS = 998
MAX_HEADER_LITERAL_BYTES = 64 * 1024

_HOST_RE = re.compile(r"^[A-Za-z0-9](?:[A-Za-z0-9.-]{0,251}[A-Za-z0-9])?$")
_INTERNALDATE_VALUE_RE = re.compile(
    rb'^"([ 0-3]\d)-([A-Z][a-z]{2})-(\d{4}) '
    rb'(\d{2}:\d{2}:\d{2}) ([+-]\d{4})"$'
)
_UIDVALIDITY_RE = re.compile(rb"\bUIDVALIDITY\s+(\d+)\b", re.IGNORECASE)
_STATUS_UNSEEN_RE = re.compile(rb"\bUNSEEN\s+(\d+)\b", re.IGNORECASE)
_FETCH_SEQUENCE_RE = re.compile(rb"^\s*(\d+)\s+\(")
_SAFE_MESSAGE_ID_RE = re.compile(r"^<[^<>\s@]{1,512}@[^<>\s@]{1,253}>$")
_MESSAGE_ID_FINDER_RE = re.compile(r"<[^<>\s]{1,766}>")
_BIDI_CONTROLS_RE = re.compile("[\u202a-\u202e\u2066-\u2069]")
_CONTROL_CHARS_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")


class Mailbox263Error(RuntimeError):
    """Base class for safe, user-displayable mailbox failures."""


class MailboxValidationError(Mailbox263Error):
    """A caller supplied an invalid address, header, UID, or size."""


class MailboxAuthenticationError(Mailbox263Error):
    """263 rejected the mailbox login or client authorization code."""


class MailboxConnectionError(Mailbox263Error):
    """A TLS connection to the configured 263 endpoint could not be made."""


class MailboxTimeoutError(MailboxConnectionError):
    """A mailbox network operation exceeded the configured timeout."""


class MailboxProtocolError(Mailbox263Error):
    """263 returned an unexpected IMAP/SMTP protocol response."""


class MailboxNotFoundError(Mailbox263Error):
    """The requested IMAP UID does not exist in the selected mailbox."""


class MailboxStaleUidError(Mailbox263Error):
    """The mailbox UIDVALIDITY changed, invalidating previously cached UIDs."""


class MailboxMessageTooLargeError(Mailbox263Error):
    """The message exceeds the configured pre-fetch size limit."""

    def __init__(self, *, size_bytes: int, max_bytes: int) -> None:
        self.size_bytes = int(size_bytes)
        self.max_bytes = int(max_bytes)
        super().__init__(f"邮件大小 {self.size_bytes} 字节，超过读取上限 {self.max_bytes} 字节。")


class MailboxSendError(Mailbox263Error):
    """The SMTP server did not accept a reply."""


class MailboxSendUnknownError(MailboxSendError):
    """The connection failed after sending began, so delivery is uncertain."""

    def __init__(self, *, message_id: str, message: str) -> None:
        self.message_id = message_id
        super().__init__(message)


class MailboxPartialSendError(MailboxSendError):
    """Some recipients were accepted and others were rejected by SMTP."""

    def __init__(
        self,
        *,
        message_id: str,
        accepted_recipients: Sequence[str],
        refused_recipients: Sequence[str],
    ) -> None:
        self.message_id = message_id
        self.accepted_recipients = tuple(accepted_recipients)
        self.refused_recipients = tuple(refused_recipients)
        super().__init__("邮件仅发送给部分收件人；请勿直接向已成功的地址重试。")


@dataclass(frozen=True)
class Mailbox263Config:
    """Connection and resource limits for one 263 gateway instance."""

    imap_host: str = DEFAULT_IMAP_HOST
    imap_port: int = 993
    smtp_host: str = DEFAULT_SMTP_HOST
    smtp_port: int = 465
    allowed_domain: str = DEFAULT_ALLOWED_DOMAIN
    timeout_seconds: float = 15.0
    max_message_bytes: int = 8 * 1024 * 1024
    max_recent_messages: int = 50
    mailbox_name: str = "INBOX"
    flagged_only: bool = False

    def __post_init__(self) -> None:
        for field_name in ("imap_host", "smtp_host"):
            value = str(getattr(self, field_name) or "").strip().lower()
            if not _HOST_RE.fullmatch(value) or ".." in value:
                raise ValueError(f"{field_name} must be a plain DNS hostname")
            object.__setattr__(self, field_name, value)

        domain = str(self.allowed_domain or "").strip().rstrip(".").lower()
        if not _HOST_RE.fullmatch(domain) or "." not in domain or ".." in domain:
            raise ValueError("allowed_domain must be a valid DNS domain")
        object.__setattr__(self, "allowed_domain", domain)

        for field_name in ("imap_port", "smtp_port"):
            value = getattr(self, field_name)
            if isinstance(value, bool) or not isinstance(value, int) or not 1 <= value <= 65535:
                raise ValueError(f"{field_name} must be between 1 and 65535")

        timeout = self.timeout_seconds
        if isinstance(timeout, bool) or not isinstance(timeout, (int, float)):
            raise ValueError("timeout_seconds must be numeric")
        timeout = float(timeout)
        if not math.isfinite(timeout) or not 1.0 <= timeout <= MAX_CONFIGURED_TIMEOUT_SECONDS:
            raise ValueError(f"timeout_seconds must be between 1 and {MAX_CONFIGURED_TIMEOUT_SECONDS:g}")
        object.__setattr__(self, "timeout_seconds", timeout)

        max_bytes = self.max_message_bytes
        if isinstance(max_bytes, bool) or not isinstance(max_bytes, int):
            raise ValueError("max_message_bytes must be an integer")
        if not 1 <= max_bytes <= MAX_CONFIGURED_MESSAGE_BYTES:
            raise ValueError(f"max_message_bytes must be between 1 and {MAX_CONFIGURED_MESSAGE_BYTES}")

        max_recent = self.max_recent_messages
        if isinstance(max_recent, bool) or not isinstance(max_recent, int):
            raise ValueError("max_recent_messages must be an integer")
        if not 1 <= max_recent <= MAX_CONFIGURED_RECENT_MESSAGES:
            raise ValueError(
                f"max_recent_messages must be between 1 and {MAX_CONFIGURED_RECENT_MESSAGES}"
            )

        mailbox_name = str(self.mailbox_name or "").strip()
        from .folders import validate_wire_folder
        validate_wire_folder(mailbox_name)
        object.__setattr__(self, "mailbox_name", mailbox_name)


@dataclass(frozen=True)
class MailAddress:
    display_name: str
    address: str


@dataclass(frozen=True)
class CredentialProbeResult:
    account_email: str
    imap_authenticated: bool = True
    smtp_authenticated: bool = True


@dataclass(frozen=True)
class AttachmentMetadata:
    filename: str
    content_type: str
    size_bytes: int
    content_id: str
    inline: bool


@dataclass(frozen=True)
class AttachmentDownload:
    filename: str
    data: bytes = field(repr=False)


@dataclass(frozen=True)
class MessageHeader:
    uid: int
    message_id: str
    subject: str
    sender: MailAddress
    received_at: datetime | None
    is_unread: bool
    has_attachments: bool
    size_bytes: int


@dataclass(frozen=True)
class MailboxSyncResult:
    account_email: str
    uid_validity: int
    unread_count: int
    messages: tuple[MessageHeader, ...]
    next_before_uid: int | None


@dataclass(frozen=True)
class MessageDetail:
    uid: int
    uid_validity: int
    message_id: str
    subject: str
    sender: MailAddress
    to: tuple[MailAddress, ...]
    cc: tuple[MailAddress, ...]
    received_at: datetime | None
    in_reply_to: str
    references: tuple[str, ...]
    text: str = field(repr=False)
    attachments: tuple[AttachmentMetadata, ...]
    size_bytes: int


@dataclass(frozen=True)
class _ParsedFetchResponse:
    sequence: int
    attributes: dict[bytes, bytes] = field(repr=False)
    metadata: bytes = field(repr=False)
    literal: bytes | None = field(default=None, repr=False)


@dataclass(frozen=True)
class SendReplyResult:
    message_id: str
    accepted_recipients: tuple[str, ...]
    sent_at: datetime


def _contains_header_injection(value: str) -> bool:
    return "\r" in value or "\n" in value or "\x00" in value


def _sanitize_display_text(value: object, *, max_chars: int = MAX_HEADER_CHARS) -> str:
    text = str(value or "")
    text = _BIDI_CONTROLS_RE.sub("", text)
    text = _CONTROL_CHARS_RE.sub(" ", text)
    text = re.sub(r"[\r\n\t]+", " ", text)
    return re.sub(r"\s{2,}", " ", text).strip()[:max_chars]


def _normalize_plain_text(value: str, *, max_chars: int) -> str:
    text = str(value or "").replace("\r\n", "\n").replace("\r", "\n")
    text = _BIDI_CONTROLS_RE.sub("", text)
    text = _CONTROL_CHARS_RE.sub(" ", text)
    text = re.sub(r"[ \t]+\n", "\n", text)
    text = re.sub(r"\n{4,}", "\n\n\n", text)
    return text.strip()[:max_chars]


def _validate_bare_address(value: object, *, field_name: str) -> str:
    raw = str(value or "").strip()
    if not raw or len(raw) > 254 or _contains_header_injection(raw):
        raise MailboxValidationError(f"{field_name}格式无效。")
    try:
        parsed = Address(addr_spec=raw)
    except (HeaderParseError, TypeError, ValueError) as exc:
        raise MailboxValidationError(f"{field_name}格式无效。") from exc
    if not parsed.username or not parsed.domain or raw != parsed.addr_spec:
        raise MailboxValidationError(f"{field_name}必须是单个完整邮箱地址，不能包含显示名称。")
    if any(character.isspace() for character in parsed.addr_spec):
        raise MailboxValidationError(f"{field_name}格式无效。")
    try:
        normalized_domain = parsed.domain.rstrip(".").encode("idna").decode("ascii").lower()
    except (UnicodeError, ValueError) as exc:
        raise MailboxValidationError(f"{field_name}域名格式无效。") from exc
    labels = normalized_domain.split(".")
    if (
        len(normalized_domain) > 253
        or len(labels) < 2
        or any(
            not label
            or len(label) > 63
            or label.startswith("-")
            or label.endswith("-")
            or not re.fullmatch(r"[a-z0-9-]+", label)
            for label in labels
        )
    ):
        raise MailboxValidationError(f"{field_name}域名格式无效。")
    normalized = f"{parsed.username}@{normalized_domain}"
    if len(parsed.username.encode("utf-8")) > 64 or len(normalized) > 254:
        raise MailboxValidationError(f"{field_name}格式无效。")
    return normalized


def _deduplicate_addresses(addresses: Sequence[str]) -> tuple[str, ...]:
    """Keep the first spelling of each SMTP address, ignoring case."""

    unique: list[str] = []
    seen: set[str] = set()
    for address in addresses:
        identity = address.casefold()
        if identity in seen:
            continue
        seen.add(identity)
        unique.append(address)
    return tuple(unique)


def validate_personal_email(
    email_address: object,
    *,
    allowed_domain: str = DEFAULT_ALLOWED_DOMAIN,
) -> str:
    """Validate and normalize a bare personal address under the allowed domain."""

    normalized = _validate_bare_address(email_address, field_name="邮箱账号")
    domain = normalized.rsplit("@", 1)[1].rstrip(".").lower()
    expected = str(allowed_domain or "").strip().rstrip(".").lower()
    if not expected or domain != expected:
        raise MailboxValidationError(f"仅支持 {expected or DEFAULT_ALLOWED_DOMAIN} 后缀的个人邮箱。")
    return normalized


def _validate_authorization_code(value: object) -> str:
    secret = str(value or "")
    if not secret or len(secret) > 1024 or "\x00" in secret or "\r" in secret or "\n" in secret:
        raise MailboxValidationError("客户端授权码格式无效。")
    return secret


def _validate_uid(value: object) -> int:
    if isinstance(value, bool):
        raise MailboxValidationError("邮件 UID 格式无效。")
    try:
        uid = int(value)
    except (TypeError, ValueError, OverflowError) as exc:
        raise MailboxValidationError("邮件 UID 格式无效。") from exc
    if uid <= 0 or str(uid) != str(value).strip():
        raise MailboxValidationError("邮件 UID 格式无效。")
    return uid


def _validate_uid_validity(value: object) -> int:
    if isinstance(value, bool):
        raise MailboxValidationError("UIDVALIDITY 格式无效。")
    try:
        uid_validity = int(value)
    except (TypeError, ValueError, OverflowError) as exc:
        raise MailboxValidationError("UIDVALIDITY 格式无效。") from exc
    if uid_validity <= 0 or str(uid_validity) != str(value).strip():
        raise MailboxValidationError("UIDVALIDITY 格式无效。")
    return uid_validity


def _validate_outbound_header(value: object, *, field_name: str, max_chars: int) -> str:
    text = str(value or "").strip()
    if _contains_header_injection(text) or len(text) > max_chars:
        raise MailboxValidationError(f"{field_name}格式无效。")
    return text


def _normalize_message_id(value: object, *, field_name: str, required: bool) -> str:
    text = str(value or "").strip()
    if not text and not required:
        return ""
    if (
        not text
        or len(text) > MAX_HEADER_CHARS
        or _contains_header_injection(text)
        or not _SAFE_MESSAGE_ID_RE.fullmatch(text)
    ):
        raise MailboxValidationError(f"{field_name}格式无效。")
    return text


def _incoming_message_id(value: object) -> str:
    text = str(value or "").strip()
    if len(text) <= MAX_HEADER_CHARS and not _contains_header_injection(text):
        match = _MESSAGE_ID_FINDER_RE.search(text)
        if match:
            candidate = match.group(0)
            if _SAFE_MESSAGE_ID_RE.fullmatch(candidate):
                return candidate
    return ""


def _incoming_references(value: object) -> tuple[str, ...]:
    text = str(value or "")[: 16 * 1024]
    found: list[str] = []
    for match in _MESSAGE_ID_FINDER_RE.finditer(text):
        candidate = match.group(0)
        if _SAFE_MESSAGE_ID_RE.fullmatch(candidate) and candidate not in found:
            found.append(candidate)
    return tuple(found[-20:])


def _parse_incoming_addresses(headers: Sequence[object]) -> tuple[MailAddress, ...]:
    safe_headers = [str(header or "")[: 16 * 1024] for header in headers]
    parsed: list[MailAddress] = []
    for display_name, raw_address in getaddresses(safe_headers):
        address = str(raw_address or "").strip()
        if not address or len(address) > 254 or _contains_header_injection(address):
            continue
        parsed.append(
            MailAddress(
                display_name=_sanitize_display_text(display_name, max_chars=255),
                address=_sanitize_display_text(address, max_chars=254),
            )
        )
    return tuple(parsed[:MAX_RECIPIENTS])


def _parse_received_at(value: object) -> datetime | None:
    text = str(value or "").strip()
    if not text or _contains_header_injection(text):
        return None
    try:
        parsed = parsedate_to_datetime(text)
    except (TypeError, ValueError, OverflowError):
        return None
    if parsed is None:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    try:
        return parsed.astimezone(timezone.utc)
    except (ValueError, OverflowError):
        return None


def _parse_internaldate(response: _ParsedFetchResponse) -> datetime | None:
    value = response.attributes.get(b"INTERNALDATE", b"")
    match = _INTERNALDATE_VALUE_RE.fullmatch(value)
    if not match:
        return None
    day, month, year, clock, offset = (
        item.decode("ascii", errors="ignore").strip() for item in match.groups()
    )
    return _parse_received_at(f"{day} {month} {year} {clock} {offset}")


def _header_values(message: Message, name: str) -> tuple[object, ...]:
    try:
        return tuple(message.get_all(name, []) or [])
    except (AttributeError, TypeError, ValueError):
        return ()


def _header_value(message: Message, name: str) -> object:
    try:
        return message.get(name, "")
    except (AttributeError, TypeError, ValueError):
        return ""


def _decode_part_text(part: Message) -> str:
    payload = part.get_payload(decode=True)
    if payload is None:
        undecoded = part.get_payload()
        return undecoded if isinstance(undecoded, str) else ""
    charset = part.get_content_charset() or "utf-8"
    try:
        return payload.decode(charset, errors="replace")
    except (LookupError, UnicodeError):
        return payload.decode("utf-8", errors="replace")


def _body_candidates(message: Message) -> tuple[list[Message], list[Message]]:
    plain_parts: list[Message] = []
    html_parts: list[Message] = []

    def visit(part: Message) -> None:
        disposition = str(part.get_content_disposition() or "").lower()
        filename = part.get_filename()
        content_type = str(part.get_content_type() or "").lower()
        if disposition == "attachment" or filename or content_type == "message/rfc822":
            return
        if part.is_multipart():
            payload = part.get_payload()
            if isinstance(payload, list):
                for child in payload:
                    if isinstance(child, Message):
                        visit(child)
            return
        if content_type == "text/plain":
            plain_parts.append(part)
        elif content_type == "text/html":
            html_parts.append(part)

    visit(message)
    return plain_parts, html_parts


class _SafeHTMLTextParser(HTMLParser):
    _IGNORED = frozenset({"script", "style", "noscript", "template", "svg", "canvas", "head"})
    _BLOCKS = frozenset(
        {
            "address",
            "article",
            "aside",
            "blockquote",
            "div",
            "dl",
            "dt",
            "dd",
            "fieldset",
            "figcaption",
            "figure",
            "footer",
            "form",
            "h1",
            "h2",
            "h3",
            "h4",
            "h5",
            "h6",
            "header",
            "hr",
            "li",
            "main",
            "nav",
            "ol",
            "p",
            "pre",
            "section",
            "table",
            "tr",
            "ul",
        }
    )

    def __init__(self, *, max_chars: int) -> None:
        super().__init__(convert_charrefs=True)
        self.max_chars = max(1, int(max_chars))
        self._parts: list[str] = []
        self._length = 0
        self._ignored_stack: list[str] = []

    def _append(self, text: str) -> None:
        if not text or self._ignored_stack or self._length >= self.max_chars:
            return
        remaining = self.max_chars - self._length
        chunk = text[:remaining]
        self._parts.append(chunk)
        self._length += len(chunk)

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        normalized = tag.lower()
        if self._ignored_stack:
            if normalized in self._IGNORED:
                self._ignored_stack.append(normalized)
            return
        if normalized in self._IGNORED:
            self._ignored_stack.append(normalized)
            return
        if normalized == "br":
            self._append("\n")
        elif normalized == "li":
            self._append("\n- ")
        elif normalized in self._BLOCKS:
            self._append("\n")
        elif normalized in {"td", "th"}:
            self._append("\t")
        # Attributes are intentionally ignored: no href/src/remote resource survives.

    def handle_startendtag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        normalized = tag.lower()
        if normalized in self._IGNORED or self._ignored_stack:
            return
        self.handle_starttag(tag, attrs)
        self.handle_endtag(tag)

    def handle_endtag(self, tag: str) -> None:
        normalized = tag.lower()
        if self._ignored_stack:
            if normalized in self._ignored_stack:
                reverse_index = self._ignored_stack[::-1].index(normalized)
                del self._ignored_stack[len(self._ignored_stack) - reverse_index - 1 :]
            return
        if normalized in self._BLOCKS:
            self._append("\n")

    def handle_data(self, data: str) -> None:
        self._append(data)

    def text(self) -> str:
        return "".join(self._parts)


def _safe_render_body(message: Message, *, max_chars: int) -> str:
    plain_parts, html_parts = _body_candidates(message)
    if plain_parts:
        combined = "\n\n".join(_decode_part_text(part) for part in plain_parts)
        return _normalize_plain_text(combined, max_chars=max_chars)
    if html_parts:
        parser = _SafeHTMLTextParser(max_chars=max_chars)
        for part in html_parts:
            try:
                parser.feed(_decode_part_text(part))
            except (ValueError, AssertionError):
                continue
            parser.feed("\n")
        parser.close()
        return _normalize_plain_text(parser.text(), max_chars=max_chars)
    return ""


def _decoded_part_bytes(part: Message) -> bytes:
    payload = part.get_payload(decode=True)
    if isinstance(payload, bytes):
        return payload
    raw_payload = part.get_payload()
    if isinstance(raw_payload, str):
        return raw_payload.encode("utf-8", errors="replace")
    if isinstance(raw_payload, list):
        return b"".join(child.as_bytes(policy=policy.default) for child in raw_payload if isinstance(child, Message))
    return b""


def _attachment_parts(message: Message) -> list[Message]:
    attachments: list[Message] = []

    def visit(part: Message) -> None:
        if len(attachments) >= MAX_ATTACHMENT_METADATA:
            return
        disposition = str(part.get_content_disposition() or "").lower()
        content_type = str(part.get_content_type() or "application/octet-stream").lower()
        raw_filename = part.get_filename()
        is_container = part.is_multipart() and content_type != "message/rfc822"
        is_attachment = bool(
            raw_filename
            or disposition in {"attachment", "inline"}
            or (not is_container and content_type not in {"text/plain", "text/html"})
        )
        if is_attachment:
            attachments.append(part)
            return
        if is_container:
            payload = part.get_payload()
            if isinstance(payload, list):
                for child in payload:
                    if isinstance(child, Message):
                        visit(child)

    visit(message)
    return attachments


def _attachment_filename(part: Message, index: int) -> str:
    name = _sanitize_display_text(part.get_filename() or "", max_chars=255)
    name = name.replace("\\", "/").rsplit("/", 1)[-1].strip().strip(".")
    suffix = ".eml" if part.get_content_type() == "message/rfc822" else ""
    return name or f"attachment-{index + 1}{suffix}"


def _attachment_metadata(message: Message) -> tuple[AttachmentMetadata, ...]:
    return tuple(
        AttachmentMetadata(
            filename=_attachment_filename(part, index),
            content_type=part.get_content_type()[:255],
            size_bytes=len(_decoded_part_bytes(part)),
            content_id=_sanitize_display_text(part.get("Content-ID", ""), max_chars=255),
            inline=part.get_content_disposition() == "inline",
        )
        for index, part in enumerate(_attachment_parts(message))
    )


def _parenthesis_delta(fragment: bytes) -> int:
    depth = 0
    quoted = False
    escaped = False
    for byte in fragment:
        if quoted:
            if escaped:
                escaped = False
            elif byte == 0x5C:
                escaped = True
            elif byte == 0x22:
                quoted = False
            continue
        if byte == 0x22:
            quoted = True
        elif byte == 0x28:
            depth += 1
        elif byte == 0x29:
            depth -= 1
    return depth


def _fetch_record_parts(data: object) -> list[tuple[bytes, tuple[bytes, ...]]]:
    if not isinstance(data, (list, tuple)):
        return []
    records: list[tuple[bytes, tuple[bytes, ...]]] = []
    fragments: list[bytes] = []
    literals: list[bytes] = []
    depth = 0

    for item in data:
        fragment: bytes | None = None
        literal: bytes | None = None
        if isinstance(item, tuple) and item and isinstance(item[0], bytes):
            fragment = item[0]
            if len(item) >= 2 and isinstance(item[1], bytes):
                literal = item[1]
        elif isinstance(item, bytes):
            fragment = item
        if fragment is None:
            continue

        if not fragments:
            if not _FETCH_SEQUENCE_RE.match(fragment):
                continue
            depth = 0
        elif depth <= 0:
            raise MailboxProtocolError("263 邮箱返回了无法分隔的 FETCH 响应。")

        fragments.append(fragment)
        if literal is not None:
            literals.append(literal)
        depth += _parenthesis_delta(fragment)
        if depth < 0:
            raise MailboxProtocolError("263 邮箱返回了无效的 FETCH 括号结构。")
        if depth == 0:
            records.append((b" ".join(fragments), tuple(literals)))
            fragments = []
            literals = []

    if fragments:
        raise MailboxProtocolError("263 邮箱返回了不完整的 FETCH 响应。")
    return records


def _scan_quoted_value(metadata: bytes, start: int) -> int:
    index = start + 1
    escaped = False
    while index < len(metadata):
        byte = metadata[index]
        if escaped:
            escaped = False
        elif byte == 0x5C:
            escaped = True
        elif byte == 0x22:
            return index + 1
        index += 1
    raise MailboxProtocolError("263 邮箱返回了未闭合的 FETCH 字符串。")


def _scan_parenthesized_value(metadata: bytes, start: int) -> int:
    index = start
    depth = 0
    while index < len(metadata):
        byte = metadata[index]
        if byte == 0x22:
            index = _scan_quoted_value(metadata, index)
            continue
        if byte == 0x28:
            depth += 1
        elif byte == 0x29:
            depth -= 1
            if depth == 0:
                return index + 1
        index += 1
    raise MailboxProtocolError("263 邮箱返回了未闭合的 FETCH 属性。")


def _parse_fetch_record(
    metadata: bytes,
    literals: tuple[bytes, ...],
) -> _ParsedFetchResponse:
    match = _FETCH_SEQUENCE_RE.match(metadata)
    if not match:
        raise MailboxProtocolError("263 邮箱未确认返回邮件的序号。")
    try:
        sequence = int(match.group(1))
    except (TypeError, ValueError, OverflowError) as exc:
        raise MailboxProtocolError("263 邮箱返回了无效的邮件序号。") from exc
    if not 1 <= sequence <= 0xFFFFFFFF:
        raise MailboxProtocolError("263 邮箱返回了无效的邮件序号。")

    attributes: dict[bytes, bytes] = {}
    index = match.end()
    while index < len(metadata):
        while index < len(metadata) and metadata[index] in b" \t\r\n":
            index += 1
        if index >= len(metadata) or metadata[index] == 0x29:
            break

        name_start = index
        bracket_depth = 0
        while index < len(metadata):
            byte = metadata[index]
            if byte == 0x5B:
                bracket_depth += 1
            elif byte == 0x5D and bracket_depth:
                bracket_depth -= 1
            elif bracket_depth == 0 and (byte in b" \t\r\n" or byte in b"()"):
                break
            index += 1
        name = metadata[name_start:index].upper()
        if not name or bracket_depth:
            raise MailboxProtocolError("263 邮箱返回了无效的 FETCH 属性名。")
        while index < len(metadata) and metadata[index] in b" \t\r\n":
            index += 1
        if index >= len(metadata) or metadata[index] == 0x29:
            raise MailboxProtocolError("263 邮箱返回了缺少值的 FETCH 属性。")

        value_start = index
        if metadata[index] == 0x22:
            index = _scan_quoted_value(metadata, index)
        elif metadata[index] == 0x28:
            index = _scan_parenthesized_value(metadata, index)
        else:
            while index < len(metadata) and metadata[index] not in b" \t\r\n)":
                index += 1
        value = metadata[value_start:index]
        if name in attributes:
            raise MailboxProtocolError("263 邮箱返回了重复的 FETCH 属性。")
        attributes[name] = value

    if len(literals) > 1:
        raise MailboxProtocolError("263 邮箱返回了超出请求范围的多个 FETCH 正文。")
    return _ParsedFetchResponse(
        sequence=sequence,
        attributes=attributes,
        metadata=metadata,
        literal=literals[0] if literals else None,
    )


def _fetch_responses(data: object) -> tuple[_ParsedFetchResponse, ...]:
    return tuple(
        _parse_fetch_record(metadata, literals)
        for metadata, literals in _fetch_record_parts(data)
    )


def _require_imap_ok(status: object, data: object, *, operation: str) -> None:
    normalized = status.decode("ascii", errors="ignore") if isinstance(status, bytes) else str(status or "")
    if normalized.upper() != "OK":
        raise MailboxProtocolError(f"263 邮箱未能完成{operation}。")


def _numeric_fetch_attribute(
    response: _ParsedFetchResponse,
    name: bytes,
    *,
    allow_zero: bool,
    error_label: str,
) -> int:
    raw_value = response.attributes.get(name)
    if raw_value is None or not raw_value.isdigit():
        raise MailboxProtocolError(f"263 邮箱未返回有效的{error_label}。")
    try:
        value = int(raw_value)
    except (TypeError, ValueError, OverflowError) as exc:
        raise MailboxProtocolError(f"263 邮箱返回了无效的{error_label}。") from exc
    minimum = 0 if allow_zero else 1
    if not minimum <= value <= 0xFFFFFFFFFFFFFFFF:
        raise MailboxProtocolError(f"263 邮箱返回了无效的{error_label}。")
    return value


def _extract_message_size(response: _ParsedFetchResponse) -> int:
    if b"RFC822.SIZE" not in response.attributes:
        raise MailboxProtocolError("263 邮箱未返回邮件大小，已停止读取。")
    return _numeric_fetch_attribute(
        response,
        b"RFC822.SIZE",
        allow_zero=True,
        error_label="邮件大小",
    )


def _extract_fetch_uid(response: _ParsedFetchResponse) -> int:
    if b"UID" not in response.attributes:
        raise MailboxProtocolError("263 邮箱未确认返回邮件的 UID。")
    uid = _numeric_fetch_attribute(
        response,
        b"UID",
        allow_zero=False,
        error_label="邮件 UID",
    )
    if uid > 0xFFFFFFFF:
        raise MailboxProtocolError("263 邮箱返回了无效的邮件 UID。")
    return uid


def _select_fetch_response(
    data: object,
    *,
    expected_sequence: int | None = None,
    expected_uid: int | None = None,
    required_attributes: tuple[bytes, ...] = (),
    require_literal: bool = False,
    missing_as_not_found: bool = False,
) -> _ParsedFetchResponse:
    candidates: list[_ParsedFetchResponse] = []
    for response in _fetch_responses(data):
        if expected_sequence is not None and response.sequence != expected_sequence:
            continue
        if expected_uid is not None:
            if b"UID" not in response.attributes:
                continue
            if _extract_fetch_uid(response) != expected_uid:
                continue
        if any(name not in response.attributes for name in required_attributes):
            continue
        if require_literal and response.literal is None:
            continue
        candidates.append(response)

    if len(candidates) == 1:
        return candidates[0]
    if not candidates and missing_as_not_found:
        raise MailboxNotFoundError("找不到指定邮件，邮件可能已被移动或删除。")
    if not candidates:
        raise MailboxProtocolError("263 邮箱未返回请求的 FETCH 邮件。")
    raise MailboxProtocolError("263 邮箱返回了重复的 FETCH 邮件。")


def _selected_message_count(data: object) -> int:
    if not isinstance(data, (list, tuple)):
        raise MailboxProtocolError("263 邮箱未返回收件箱邮件数量。")
    for item in data:
        if not isinstance(item, bytes):
            continue
        token = item.strip()
        if token.isdigit():
            try:
                count = int(token)
            except (TypeError, ValueError, OverflowError):
                break
            if 0 <= count <= 0xFFFFFFFF:
                return count
            break
    raise MailboxProtocolError("263 邮箱返回了无效的收件箱邮件数量。")


def _unseen_message_count(data: object) -> int:
    if isinstance(data, (list, tuple)):
        for item in data:
            if not isinstance(item, bytes):
                continue
            match = _STATUS_UNSEEN_RE.search(item)
            if match:
                try:
                    count = int(match.group(1))
                except (TypeError, ValueError, OverflowError):
                    break
                if 0 <= count <= 0xFFFFFFFF:
                    return count
                break
    raise MailboxProtocolError("263 邮箱返回了无效的未读邮件数量。")


def _parse_uid_validity_number(raw_value: bytes) -> int:
    token = raw_value.strip()
    if not token.isdigit():
        raise MailboxProtocolError("263 邮箱返回了无效的 UIDVALIDITY。")
    try:
        value = int(token)
    except (TypeError, ValueError, OverflowError) as exc:
        raise MailboxProtocolError("263 邮箱返回了无效的 UIDVALIDITY。") from exc
    if not 1 <= value <= 0xFFFFFFFF:
        raise MailboxProtocolError("263 邮箱返回了无效的 UIDVALIDITY。")
    return value


def _uid_validity(client: imaplib.IMAP4_SSL) -> int:
    response = client.response("UIDVALIDITY")
    if isinstance(response, tuple) and len(response) >= 2:
        data = response[1]
        if isinstance(data, (list, tuple)):
            for item in data:
                if isinstance(item, bytes):
                    match = _UIDVALIDITY_RE.search(item)
                    if match:
                        return _parse_uid_validity_number(match.group(1))
                    if item.strip().isdigit():
                        return _parse_uid_validity_number(item)
    untagged = getattr(client, "untagged_responses", {}).get("UIDVALIDITY", [])
    for item in untagged if isinstance(untagged, list) else []:
        if isinstance(item, bytes) and item.strip().isdigit():
            return _parse_uid_validity_number(item)
    raise MailboxProtocolError("263 邮箱未返回 UIDVALIDITY，无法安全缓存邮件 UID。")


def _message_header_from_fetch(
    sequence: int,
    data: object,
    *,
    max_header_bytes: int,
) -> MessageHeader:
    response = _select_fetch_response(
        data,
        expected_sequence=sequence,
        required_attributes=(b"UID", b"FLAGS", b"RFC822.SIZE"),
        require_literal=True,
    )
    raw_header = response.literal
    if raw_header is None:
        raise MailboxProtocolError("263 邮箱未返回请求的邮件头。")
    if len(raw_header) > max_header_bytes:
        raise MailboxMessageTooLargeError(
            size_bytes=len(raw_header),
            max_bytes=max_header_bytes,
        )
    uid = _extract_fetch_uid(response)
    size_bytes = _extract_message_size(response)
    try:
        message = BytesParser(policy=policy.default).parsebytes(raw_header, headersonly=True)
    except Exception as exc:
        raise MailboxProtocolError("邮件头解析失败。") from exc
    senders = _parse_incoming_addresses(_header_values(message, "From"))
    flags_value = response.attributes[b"FLAGS"].strip()
    if not flags_value.startswith(b"(") or not flags_value.endswith(b")"):
        raise MailboxProtocolError("263 邮箱返回了无效的邮件 FLAGS。")
    flags = flags_value[1:-1].upper().split()
    content_type = str(_header_value(message, "Content-Type")).lower()
    disposition = str(_header_value(message, "Content-Disposition")).lower()
    has_attachments = "multipart/mixed" in content_type or "attachment" in disposition
    return MessageHeader(
        uid=uid,
        message_id=_incoming_message_id(_header_value(message, "Message-ID")),
        subject=_sanitize_display_text(_header_value(message, "Subject")),
        sender=senders[0] if senders else MailAddress(display_name="", address=""),
        received_at=(
            _parse_internaldate(response)
            or _parse_received_at(_header_value(message, "Date"))
        ),
        is_unread=b"\\SEEN" not in flags,
        has_attachments=has_attachments,
        size_bytes=size_bytes,
    )


def _uid_for_sequence(client: imaplib.IMAP4_SSL, sequence: int) -> int:
    status, data = client.fetch(str(sequence), "(UID)")
    _require_imap_ok(status, data, operation="定位邮件 UID")
    returned_uids = {
        _extract_fetch_uid(response)
        for response in _fetch_responses(data)
        if response.sequence == sequence and b"UID" in response.attributes
    }
    if not returned_uids:
        raise MailboxProtocolError("263 邮箱未返回邮件 UID，已停止分页。")
    if len(returned_uids) != 1:
        raise MailboxProtocolError("263 邮箱返回了冲突的邮件 UID，已停止分页。")
    return next(iter(returned_uids))


def _last_sequence_before_uid(
    client: imaplib.IMAP4_SSL,
    *,
    message_count: int,
    before_uid: int,
) -> int:
    """Locate a UID cursor with bounded single-message sequence probes.

    IMAP UIDs increase monotonically with message sequence numbers inside one
    selected mailbox.  Binary search therefore needs at most 32 probes for the
    protocol's 32-bit sequence-number space and never materializes a mailbox-
    wide UID list.
    """

    low = 1
    high = message_count
    result = 0
    while low <= high:
        sequence = low + ((high - low) // 2)
        uid = _uid_for_sequence(client, sequence)
        if uid < before_uid:
            result = sequence
            low = sequence + 1
        else:
            high = sequence - 1
    return result


class Mailbox263Gateway:
    """One-shot 263 IMAP/SMTP operations with no credential retention."""

    def __init__(
        self,
        config: Mailbox263Config | None = None,
        *,
        ssl_context: ssl.SSLContext | None = None,
    ) -> None:
        self.config = config or Mailbox263Config()
        context = ssl_context or ssl.create_default_context()
        if not context.check_hostname or context.verify_mode != ssl.CERT_REQUIRED:
            raise ValueError("ssl_context must verify trusted server hostnames")
        if (
            hasattr(ssl, "TLSVersion")
            and context.minimum_version < ssl.TLSVersion.TLSv1_2
        ):
            context.minimum_version = ssl.TLSVersion.TLSv1_2
        self._ssl_context = context

    def for_folder(self, name: str, *, flagged_only: bool = False):
        return Mailbox263Gateway(replace(self.config, mailbox_name=name, flagged_only=flagged_only), ssl_context=self._ssl_context)

    def _mailbox_arg(self):
        from .folders import quote_folder
        return "INBOX" if self.config.mailbox_name == "INBOX" else quote_folder(self.config.mailbox_name)

    def list_folders(self, email_address: object, authorization_code: object):
        from .folders import parse_folder_list
        with self._imap(self._account(email_address), _validate_authorization_code(authorization_code)) as client:
            try:
                status, data = client.list()
                _require_imap_ok(status, data, operation="读取文件夹")
                folders = []
                for folder in parse_folder_list(data):
                    if folder.selectable:
                        from .folders import quote_folder
                        count_status, count_data = client.status(quote_folder(folder.name), "(UNSEEN)")
                        if str(count_status).upper() == "OK":
                            folder = replace(folder, unread_count=_unseen_message_count(count_data))
                    folders.append(folder)
                return tuple(folders)
            except (socket.timeout, TimeoutError) as exc:
                raise MailboxTimeoutError("读取邮箱文件夹超时。") from exc
            except (OSError, imaplib.IMAP4.error) as exc:
                raise MailboxProtocolError("读取邮箱文件夹失败。") from exc

    def _account(self, email_address: object) -> str:
        return validate_personal_email(
            email_address,
            allowed_domain=self.config.allowed_domain,
        )

    @contextmanager
    def _imap(self, account_email: str, authorization_code: str) -> Iterator[imaplib.IMAP4_SSL]:
        try:
            client = imaplib.IMAP4_SSL(
                self.config.imap_host,
                self.config.imap_port,
                ssl_context=self._ssl_context,
                timeout=self.config.timeout_seconds,
            )
            # Do not inherit imaplib's process-global debug level: LOGIN carries
            # the client authorization code on the protocol command.
            client.debug = 0
        except (socket.timeout, TimeoutError) as exc:
            raise MailboxTimeoutError("连接 263 收件服务器超时。") from exc
        except (ssl.SSLError, OSError, imaplib.IMAP4.error) as exc:
            raise MailboxConnectionError("无法安全连接 263 收件服务器。") from exc
        authenticated = False
        try:
            try:
                status, _ = client.login(account_email, authorization_code)
                normalized_status = (
                    status.decode("ascii", errors="ignore")
                    if isinstance(status, bytes)
                    else str(status or "")
                )
                if normalized_status.upper() != "OK":
                    raise MailboxAuthenticationError("邮箱账号或客户端授权码验证失败。")
                authenticated = True
            except MailboxAuthenticationError:
                raise
            except imaplib.IMAP4.abort as exc:
                raise MailboxConnectionError("263 收件服务器在登录时中断连接。") from exc
            except imaplib.IMAP4.error as exc:
                raise MailboxAuthenticationError("邮箱账号或客户端授权码验证失败。") from exc
            except (socket.timeout, TimeoutError) as exc:
                raise MailboxTimeoutError("263 收件服务器登录超时。") from exc
            except (ssl.SSLError, OSError) as exc:
                raise MailboxConnectionError("263 收件服务器在登录时中断连接。") from exc
            yield client
        finally:
            try:
                if authenticated:
                    client.logout()
                else:
                    client.shutdown()
            except Exception:
                pass

    @contextmanager
    def _smtp(self, account_email: str, authorization_code: str) -> Iterator[smtplib.SMTP_SSL]:
        try:
            client = smtplib.SMTP_SSL(
                self.config.smtp_host,
                self.config.smtp_port,
                timeout=self.config.timeout_seconds,
                context=self._ssl_context,
            )
            if hasattr(client, "set_debuglevel"):
                client.set_debuglevel(0)
        except (socket.timeout, TimeoutError) as exc:
            raise MailboxTimeoutError("连接 263 发件服务器超时。") from exc
        except (ssl.SSLError, OSError, smtplib.SMTPException) as exc:
            raise MailboxConnectionError("无法安全连接 263 发件服务器。") from exc
        authenticated = False
        try:
            try:
                client.login(account_email, authorization_code)
                authenticated = True
            except smtplib.SMTPAuthenticationError as exc:
                raise MailboxAuthenticationError("邮箱账号或客户端授权码验证失败。") from exc
            except (socket.timeout, TimeoutError) as exc:
                raise MailboxTimeoutError("263 发件服务器登录超时。") from exc
            except (ssl.SSLError, OSError, smtplib.SMTPException) as exc:
                raise MailboxConnectionError("263 发件服务器在登录时中断连接。") from exc
            yield client
        finally:
            try:
                if authenticated:
                    client.quit()
                else:
                    client.close()
            except Exception:
                try:
                    client.close()
                except Exception:
                    pass

    def probe_credentials(
        self,
        email_address: object,
        authorization_code: object,
    ) -> CredentialProbeResult:
        """Authenticate to both servers without selecting mail or sending data."""

        account = self._account(email_address)
        secret = _validate_authorization_code(authorization_code)
        with self._imap(account, secret) as imap_client:
            try:
                status, _ = imap_client.noop()
            except (socket.timeout, TimeoutError) as exc:
                raise MailboxTimeoutError("263 收件服务器验证超时。") from exc
            except (OSError, imaplib.IMAP4.abort) as exc:
                raise MailboxConnectionError("263 收件服务器验证时连接中断。") from exc
            except imaplib.IMAP4.error as exc:
                raise MailboxProtocolError("263 收件服务器验证失败。") from exc
            _require_imap_ok(status, None, operation="账号验证")
        with self._smtp(account, secret) as smtp_client:
            try:
                code, _ = smtp_client.noop()
            except (socket.timeout, TimeoutError) as exc:
                raise MailboxTimeoutError("263 发件服务器验证超时。") from exc
            except (OSError, smtplib.SMTPServerDisconnected) as exc:
                raise MailboxConnectionError("263 发件服务器验证时连接中断。") from exc
            except smtplib.SMTPException as exc:
                raise MailboxProtocolError("263 发件服务器验证失败。") from exc
            try:
                normalized_code = int(code)
            except (TypeError, ValueError, OverflowError) as exc:
                raise MailboxProtocolError("263 发件服务器返回了无效状态码。") from exc
            if not 200 <= normalized_code < 300:
                raise MailboxProtocolError("263 发件服务器未确认账号验证。")
        return CredentialProbeResult(account_email=account)

    def sync_recent(
        self,
        email_address: object,
        authorization_code: object,
        *,
        limit: int = 20,
        before_uid: int | None = None,
    ) -> MailboxSyncResult:
        """Read recent INBOX headers and unread count without setting ``\\Seen``."""

        account = self._account(email_address)
        secret = _validate_authorization_code(authorization_code)
        if isinstance(limit, bool) or not isinstance(limit, int) or not 1 <= limit <= self.config.max_recent_messages:
            raise MailboxValidationError(
                f"邮件列表数量必须在 1 到 {self.config.max_recent_messages} 之间。"
            )
        normalized_before = _validate_uid(before_uid) if before_uid is not None else None
        with self._imap(account, secret) as client:
            try:
                status, unseen_data = client.status(
                    self._mailbox_arg(),
                    "(UNSEEN)",
                )
                _require_imap_ok(status, unseen_data, operation="统计未读邮件")
                unread_count = _unseen_message_count(unseen_data)
                status, select_data = client.select(
                    self._mailbox_arg(),
                    readonly=True,
                )
                _require_imap_ok(status, select_data, operation="只读打开收件箱")
                message_count = _selected_message_count(select_data)
                uid_validity = _uid_validity(client)
                upper_sequence = message_count
                if normalized_before is not None and message_count:
                    upper_sequence = _last_sequence_before_uid(
                        client,
                        message_count=message_count,
                        before_uid=normalized_before,
                    )

                fetched: list[tuple[int, MessageHeader]] = []
                max_header_bytes = min(
                    self.config.max_message_bytes,
                    MAX_HEADER_LITERAL_BYTES,
                )
                # Ask for one byte beyond the accepted limit.  A compliant
                # server therefore cannot make the client materialize an
                # unbounded header, and the extra byte tells us the header was
                # truncated instead of silently parsing an incomplete value.
                header_fetch_bytes = max_header_bytes + 1
                fetch_items = (
                    "(UID FLAGS RFC822.SIZE INTERNALDATE "
                    "BODY.PEEK[HEADER.FIELDS (SUBJECT FROM DATE MESSAGE-ID CONTENT-TYPE CONTENT-DISPOSITION)]"
                    f"<0.{header_fetch_bytes}>)"
                )
                # The selected message count proves whether older sequence
                # numbers exist, so no look-ahead message needs to be read.
                sequences = range(upper_sequence, max(0, upper_sequence - limit), -1)
                flagged_has_more = False
                if self.config.flagged_only and message_count:
                    search_status, search_data = client.search(None, "FLAGGED")
                    _require_imap_ok(search_status, search_data, operation="读取星标邮件")
                    raw = b" ".join(x for x in search_data or [] if isinstance(x, bytes))
                    if len(raw) > 1024 * 1024 or not re.fullmatch(rb"[0-9 ]*", raw):
                        raise MailboxProtocolError("星标邮件索引无效。")
                    flagged = sorted({int(x) for x in raw.split() if len(x) <= 10 and 0 < int(x) <= upper_sequence}, reverse=True)
                    flagged_has_more = len(flagged) > limit
                    sequences = flagged[:limit]
                for sequence in sequences:
                    fetch_status, fetch_data = client.fetch(str(sequence), fetch_items)
                    _require_imap_ok(fetch_status, fetch_data, operation="读取邮件头")
                    fetched.append(
                        (
                            sequence,
                            _message_header_from_fetch(
                                sequence,
                                fetch_data,
                                max_header_bytes=max_header_bytes,
                            ),
                        )
                    )
            except Mailbox263Error:
                raise
            except (socket.timeout, TimeoutError) as exc:
                raise MailboxTimeoutError("读取 263 收件箱超时。") from exc
            except imaplib.IMAP4.abort as exc:
                raise MailboxConnectionError("读取 263 收件箱时连接中断。") from exc
            except imaplib.IMAP4.error as exc:
                raise MailboxProtocolError("263 收件箱返回了无效响应。") from exc
            except (ssl.SSLError, OSError) as exc:
                raise MailboxConnectionError("读取 263 收件箱时连接中断。") from exc

        page = fetched
        messages = tuple(item[1] for item in page)
        next_before_uid = None
        if page and (flagged_has_more if self.config.flagged_only else page[-1][0] > 1):
            next_before_uid = page[-1][1].uid
        return MailboxSyncResult(
            account_email=account,
            uid_validity=uid_validity,
            unread_count=unread_count,
            messages=messages,
            next_before_uid=next_before_uid,
        )

    def _fetch_parsed_message(
        self,
        email_address: object,
        authorization_code: object,
        *,
        uid: object,
        expected_uid_validity: object | None = None,
    ) -> tuple[Message, int, int, int, _ParsedFetchResponse]:
        """Fetch one bounded message using ``BODY.PEEK[]`` in readonly mode."""

        account = self._account(email_address)
        secret = _validate_authorization_code(authorization_code)
        normalized_uid = _validate_uid(uid)
        expected_validity = (
            _validate_uid_validity(expected_uid_validity)
            if expected_uid_validity is not None
            else None
        )
        with self._imap(account, secret) as client:
            try:
                status, _ = client.select(self._mailbox_arg(), readonly=True)
                _require_imap_ok(status, None, operation="只读打开收件箱")
                current_validity = _uid_validity(client)
                if expected_validity is not None and current_validity != expected_validity:
                    raise MailboxStaleUidError(
                        "收件箱已重建，缓存邮件编号失效，请先刷新邮件列表。"
                    )

                size_status, size_data = client.uid(
                    "FETCH",
                    str(normalized_uid),
                    "(UID RFC822.SIZE INTERNALDATE)",
                )
                _require_imap_ok(size_status, size_data, operation="检查邮件大小")
                size_response = _select_fetch_response(
                    size_data,
                    expected_uid=normalized_uid,
                    required_attributes=(b"UID", b"RFC822.SIZE"),
                    missing_as_not_found=True,
                )
                size_bytes = _extract_message_size(size_response)
                if size_bytes > self.config.max_message_bytes:
                    raise MailboxMessageTooLargeError(
                        size_bytes=size_bytes,
                        max_bytes=self.config.max_message_bytes,
                    )

                fetch_status, fetch_data = client.uid(
                    "FETCH",
                    str(normalized_uid),
                    "(UID RFC822.SIZE BODY.PEEK[])",
                )
                _require_imap_ok(fetch_status, fetch_data, operation="读取邮件正文")
                fetch_response = _select_fetch_response(
                    fetch_data,
                    expected_uid=normalized_uid,
                    required_attributes=(b"UID", b"RFC822.SIZE"),
                    require_literal=True,
                    missing_as_not_found=True,
                )
                raw_message = fetch_response.literal
                if raw_message is None:
                    raise MailboxProtocolError("263 邮箱未返回请求的邮件正文。")
                fetched_size = _extract_message_size(fetch_response)
                if (
                    fetched_size > self.config.max_message_bytes
                    or len(raw_message) > self.config.max_message_bytes
                ):
                    raise MailboxMessageTooLargeError(
                        size_bytes=max(fetched_size, len(raw_message)),
                        max_bytes=self.config.max_message_bytes,
                    )
                try:
                    message = BytesParser(policy=policy.default).parsebytes(raw_message)
                except Exception as exc:
                    raise MailboxProtocolError("邮件正文解析失败。") from exc
            except Mailbox263Error:
                raise
            except (socket.timeout, TimeoutError) as exc:
                raise MailboxTimeoutError("读取 263 邮件正文超时。") from exc
            except imaplib.IMAP4.abort as exc:
                raise MailboxConnectionError("读取 263 邮件正文时连接中断。") from exc
            except imaplib.IMAP4.error as exc:
                raise MailboxProtocolError("263 邮箱返回了无效正文响应。") from exc
            except (ssl.SSLError, OSError) as exc:
                raise MailboxConnectionError("读取 263 邮件正文时连接中断。") from exc

        return message, normalized_uid, current_validity, size_bytes, size_response

    def fetch_attachment(
        self, email_address: object, authorization_code: object, *,
        uid: object, attachment_index: int, expected_uid_validity: object,
    ) -> AttachmentDownload:
        if type(attachment_index) is not int or not 0 <= attachment_index < MAX_ATTACHMENT_METADATA:
            raise MailboxNotFoundError("附件不存在。")
        message, *_ = self._fetch_parsed_message(
            email_address, authorization_code, uid=uid,
            expected_uid_validity=expected_uid_validity,
        )
        parts = _attachment_parts(message)
        if attachment_index >= len(parts):
            raise MailboxNotFoundError("附件不存在。")
        part = parts[attachment_index]
        data = _decoded_part_bytes(part)
        if len(data) > self.config.max_message_bytes:
            raise MailboxMessageTooLargeError(size_bytes=len(data), max_bytes=self.config.max_message_bytes)
        return AttachmentDownload(filename=_attachment_filename(part, attachment_index), data=data)

    def fetch_message(
        self, email_address: object, authorization_code: object, *,
        uid: object, expected_uid_validity: object | None = None,
    ) -> MessageDetail:
        message, normalized_uid, current_validity, size_bytes, size_response = self._fetch_parsed_message(
            email_address, authorization_code, uid=uid,
            expected_uid_validity=expected_uid_validity,
        )
        senders = _parse_incoming_addresses(_header_values(message, "From"))
        in_reply_to = _incoming_message_id(_header_value(message, "In-Reply-To"))
        references = _incoming_references(_header_value(message, "References"))
        return MessageDetail(
            uid=normalized_uid,
            uid_validity=current_validity,
            message_id=_incoming_message_id(_header_value(message, "Message-ID")),
            subject=_sanitize_display_text(_header_value(message, "Subject")),
            sender=senders[0] if senders else MailAddress(display_name="", address=""),
            to=_parse_incoming_addresses(_header_values(message, "To")),
            cc=_parse_incoming_addresses(_header_values(message, "Cc")),
            received_at=(
                _parse_internaldate(size_response)
                or _parse_received_at(_header_value(message, "Date"))
            ),
            in_reply_to=in_reply_to,
            references=references,
            text=_safe_render_body(message, max_chars=self.config.max_message_bytes),
            attachments=_attachment_metadata(message),
            size_bytes=size_bytes,
        )

    def generate_message_id(
        self,
        email_address: object,
        *,
        idempotency_key: object | None = None,
    ) -> str:
        """Create a caller-persistable Message-ID; a supplied key is deterministic."""

        account = self._account(email_address)
        if idempotency_key is None:
            token = secrets.token_urlsafe(32)
        else:
            raw_key = str(idempotency_key or "")
            if not raw_key or len(raw_key) > 1024 or _contains_header_injection(raw_key):
                raise MailboxValidationError("Message-ID 幂等键格式无效。")
            token = raw_key
        digest = hashlib.sha256(f"{account.lower()}\0{token}".encode("utf-8")).hexdigest()
        return f"<portal-{digest[:40]}@{self.config.allowed_domain}>"

    def send_reply(
        self,
        email_address: object,
        authorization_code: object,
        *,
        to: str | Sequence[str],
        subject: object,
        body_text: object,
        message_id: object,
        cc: Sequence[str] = (),
        bcc: Sequence[str] = (),
        in_reply_to: object = "",
        references: Sequence[str] = (),
        attachments: Sequence[tuple[str, bytes, str]] = (),
    ) -> SendReplyResult:
        """Send one UTF-8 plaintext reply over SMTP_SSL with a fixed Message-ID."""

        account = self._account(email_address)
        secret = _validate_authorization_code(authorization_code)
        raw_to = [to] if isinstance(to, str) else list(to)
        raw_cc = [cc] if isinstance(cc, str) else list(cc)
        raw_bcc = [bcc] if isinstance(bcc, str) else list(bcc)
        if not raw_to:
            raise MailboxValidationError("至少需要一个收件地址。")
        if len(raw_to) + len(raw_cc) + len(raw_bcc) > MAX_RECIPIENTS:
            raise MailboxValidationError(f"单封邮件最多允许 {MAX_RECIPIENTS} 个收件地址。")
        to_addresses = tuple(
            _validate_bare_address(value, field_name="收件地址") for value in raw_to
        )
        cc_addresses = tuple(
            _validate_bare_address(value, field_name="抄送地址") for value in raw_cc
        )
        bcc_addresses = tuple(
            _validate_bare_address(value, field_name="密送地址") for value in raw_bcc
        )
        # Bcc recipients belong only to the SMTP envelope.  They are
        # deliberately omitted from the MIME headers below.  Case-insensitive
        # de-duplication also prevents a recipient from receiving two copies
        # when the same mailbox appears in To/Cc/Bcc with different casing.
        all_recipients = _deduplicate_addresses(
            (*to_addresses, *cc_addresses, *bcc_addresses)
        )
        if not all_recipients:
            raise MailboxValidationError("至少需要一个有效收件地址。")

        normalized_subject = _validate_outbound_header(
            subject,
            field_name="邮件主题",
            max_chars=MAX_HEADER_CHARS,
        )
        normalized_body = str(body_text or "").replace("\r\n", "\n").replace("\r", "\n")
        if "\x00" in normalized_body:
            raise MailboxValidationError("邮件正文包含无效字符。")
        encoded_body_size = len(normalized_body.encode("utf-8"))
        if encoded_body_size > self.config.max_message_bytes:
            raise MailboxMessageTooLargeError(
                size_bytes=encoded_body_size,
                max_bytes=self.config.max_message_bytes,
            )
        normalized_message_id = _normalize_message_id(
            message_id,
            field_name="Message-ID",
            required=True,
        )
        normalized_in_reply_to = _normalize_message_id(
            in_reply_to,
            field_name="In-Reply-To",
            required=False,
        )
        raw_references = [references] if isinstance(references, str) else list(references)
        if len(raw_references) > 20:
            raise MailboxValidationError("References 邮件链过长。")
        normalized_references = tuple(
            _normalize_message_id(value, field_name="References", required=True)
            for value in raw_references
        )

        sent_at = datetime.now(timezone.utc)
        message = EmailMessage(policy=policy.SMTP)
        message["From"] = Address(addr_spec=account)
        message["To"] = ", ".join(to_addresses)
        if cc_addresses:
            message["Cc"] = ", ".join(cc_addresses)
        message["Subject"] = normalized_subject
        message["Date"] = format_datetime(sent_at)
        message["Message-ID"] = normalized_message_id
        if normalized_in_reply_to:
            message["In-Reply-To"] = normalized_in_reply_to
        reply_chain = (normalized_in_reply_to,) if normalized_in_reply_to else ()
        combined_references = tuple(
            dict.fromkeys((*normalized_references, *reply_chain))
        )
        if combined_references:
            message["References"] = " ".join(combined_references[-20:])
        message.set_content(normalized_body, subtype="plain", charset="utf-8")
        if len(attachments) > 20:
            raise MailboxValidationError("单封邮件最多允许 20 个附件。")
        for filename, content, mime_type in attachments:
            if (not filename or len(filename) > 200 or any(ord(c) < 32 for c in filename)
                    or '/' in filename or '\\' in filename or not isinstance(content, bytes)):
                raise MailboxValidationError("邮件附件名称或内容无效。")
            if not re.fullmatch(r"[a-zA-Z0-9.+-]+/[a-zA-Z0-9.+-]+", mime_type):
                raise MailboxValidationError("邮件附件类型无效。")
            if len(content) > self.config.max_message_bytes:
                raise MailboxMessageTooLargeError(size_bytes=len(content), max_bytes=self.config.max_message_bytes)
            main_type, sub_type = mime_type.split('/', 1)
            message.add_attachment(content, maintype=main_type, subtype=sub_type, filename=filename)
        outbound_size = len(message.as_bytes(policy=policy.SMTP))
        if outbound_size > self.config.max_message_bytes:
            raise MailboxMessageTooLargeError(
                size_bytes=outbound_size,
                max_bytes=self.config.max_message_bytes,
            )

        try:
            with self._smtp(account, secret) as client:
                refused = client.send_message(
                    message,
                    from_addr=account,
                    to_addrs=list(all_recipients),
                )
        except Mailbox263Error:
            raise
        except smtplib.SMTPRecipientsRefused as exc:
            raise MailboxSendError("263 发件服务器拒绝了所有收件地址。") from exc
        except smtplib.SMTPSenderRefused as exc:
            raise MailboxSendError("263 发件服务器拒绝了发件账号。") from exc
        except smtplib.SMTPDataError as exc:
            raise MailboxSendError("263 发件服务器未接受邮件正文。") from exc
        except (socket.timeout, TimeoutError) as exc:
            raise MailboxSendUnknownError(
                message_id=normalized_message_id,
                message=(
                    "发送邮件超时，结果未知；"
                    "请先检查已发送邮件再决定是否重试。"
                ),
            ) from exc
        except (ssl.SSLError, OSError, smtplib.SMTPException) as exc:
            raise MailboxSendUnknownError(
                message_id=normalized_message_id,
                message=(
                    "发送邮件时连接中断，结果未知；"
                    "请先检查已发送邮件再决定是否重试。"
                ),
            ) from exc

        refused_addresses = tuple(
            recipient for recipient in all_recipients if recipient in (refused or {})
        )
        if refused_addresses:
            accepted = tuple(
                recipient for recipient in all_recipients if recipient not in refused_addresses
            )
            if accepted:
                raise MailboxPartialSendError(
                    message_id=normalized_message_id,
                    accepted_recipients=accepted,
                    refused_recipients=refused_addresses,
                )
            raise MailboxSendError("263 发件服务器拒绝了所有收件地址。")
        return SendReplyResult(
            message_id=normalized_message_id,
            accepted_recipients=all_recipients,
            sent_at=sent_at,
        )


__all__ = [
    "AttachmentMetadata",
    "CredentialProbeResult",
    "MailAddress",
    "Mailbox263Config",
    "Mailbox263Error",
    "Mailbox263Gateway",
    "MailboxAuthenticationError",
    "MailboxConnectionError",
    "MailboxMessageTooLargeError",
    "MailboxNotFoundError",
    "MailboxPartialSendError",
    "MailboxProtocolError",
    "MailboxSendError",
    "MailboxSendUnknownError",
    "MailboxStaleUidError",
    "MailboxSyncResult",
    "MailboxTimeoutError",
    "MailboxValidationError",
    "MessageDetail",
    "MessageHeader",
    "SendReplyResult",
    "validate_personal_email",
]
