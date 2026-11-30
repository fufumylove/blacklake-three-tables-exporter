#!/usr/bin/env python3
from __future__ import annotations

import argparse
import base64
import binascii
import ipaddress
import os
from pathlib import Path
from urllib.parse import urlsplit

try:
    from .read_env_value import read_env_value
except ImportError:  # pragma: no cover - direct script execution on the server
    from read_env_value import read_env_value


FALSE_VALUES = {"0", "false", "no", "off"}
TRUE_VALUES = {"1", "true", "yes", "on"}
PLACEHOLDER_SECRETS = {
    "change-me",
    "local-tools-portal-dev-key",
    "replace-me",
    "your-secret-here",
}


def _value(env_file: Path, key: str) -> str:
    return read_env_value(env_file, key).strip()


def _strong_secret(value: str) -> bool:
    normalized = value.strip()
    return (
        len(normalized.encode("utf-8")) >= 32
        and normalized.lower() not in PLACEHOLDER_SECRETS
        and len(set(normalized)) >= 4
    )


def _valid_fernet_key(value: str) -> bool:
    """Validate a canonical Fernet key without importing application packages."""

    normalized = value.strip()
    try:
        encoded = normalized.encode("ascii")
        decoded = base64.b64decode(encoded, altchars=b"-_", validate=True)
    except (UnicodeEncodeError, binascii.Error, ValueError):
        return False
    return (
        len(decoded) == 32
        and base64.urlsafe_b64encode(decoded).decode("ascii") == normalized
    )


def _loopback_gunicorn_bind(value: str) -> bool:
    """Accept one numeric loopback TCP endpoint and reject public/multi binds."""

    normalized = value.strip()
    if not normalized or "," in normalized:
        return False
    if normalized.startswith("["):
        closing = normalized.find("]")
        if closing <= 1 or normalized[closing + 1 : closing + 2] != ":":
            return False
        host = normalized[1:closing]
        raw_port = normalized[closing + 2 :]
    else:
        if normalized.count(":") != 1:
            return False
        host, raw_port = normalized.rsplit(":", 1)
    try:
        address = ipaddress.ip_address(host)
        port = int(raw_port)
    except (ValueError, TypeError):
        return False
    return address.is_loopback and 1 <= port <= 65535


def validate_server_env(
    env_file: Path,
    *,
    expected_runtime_dir: Path = Path("/var/lib/local-tools-portal"),
) -> list[str]:
    errors: list[str] = []
    if not env_file.is_file():
        return ["服务环境文件不存在"]

    runtime_dir = _value(env_file, "PORTAL_RUNTIME_DIR")
    expected_runtime = os.path.abspath(os.fspath(expected_runtime_dir))
    if not runtime_dir or os.path.abspath(runtime_dir) != expected_runtime:
        errors.append("PORTAL_RUNTIME_DIR 必须指向受控持久目录")

    if _value(env_file, "CHANGXIANG_NODE_ROLE").lower() != "receiver":
        errors.append("CHANGXIANG_NODE_ROLE 必须为 receiver")
    if _value(env_file, "CHANGXIANG_AUTO_SYNC").lower() not in FALSE_VALUES:
        errors.append("CHANGXIANG_AUTO_SYNC 必须关闭")
    if _value(env_file, "CHANGXIANG_SYNC_PUSH_AUTH_MODE").lower() != "hmac":
        errors.append("CHANGXIANG_SYNC_PUSH_AUTH_MODE 必须为 hmac")
    if _value(env_file, "CHANGXIANG_SYNC_PUSH_TOKEN"):
        errors.append("旧 CHANGXIANG_SYNC_PUSH_TOKEN 必须为空")
    configured_sync_year = _value(env_file, "CHANGXIANG_SYNC_YEAR")
    if configured_sync_year:
        errors.append("CHANGXIANG_SYNC_YEAR 必须为空；全部模块同步完整历史")

    portal_secret = _value(env_file, "PORTAL_SECRET_KEY")
    push_secret = _value(env_file, "CHANGXIANG_SYNC_PUSH_HMAC_SECRET")
    document_secret = _value(env_file, "CHANGXIANG_DOCUMENT_HMAC_KEY")
    mailbox_enabled_raw = _value(env_file, "PORTAL_MAILBOX_ENABLED").lower()
    mailbox_key = _value(env_file, "PORTAL_MAILBOX_CREDENTIAL_KEY")
    packaging_email_enabled_raw = _value(
        env_file,
        "PORTAL_PACKAGING_EMAIL_REMINDERS_ENABLED",
    ).lower()
    packaging_email_hourly_enabled_raw = _value(
        env_file,
        "PORTAL_PACKAGING_EMAIL_HOURLY_DIGESTS_ENABLED",
    ).lower()
    packaging_email_sender_raw = _value(
        env_file,
        "PORTAL_PACKAGING_EMAIL_SENDER_USER_ID",
    )
    if not _strong_secret(portal_secret):
        errors.append("PORTAL_SECRET_KEY 必须为至少 32 字节的强密钥")
    if not _strong_secret(push_secret):
        errors.append("CHANGXIANG_SYNC_PUSH_HMAC_SECRET 必须为至少 32 字节的强密钥")
    if not _strong_secret(document_secret):
        errors.append("CHANGXIANG_DOCUMENT_HMAC_KEY 必须为至少 32 字节的强密钥")
    if push_secret and document_secret and push_secret == document_secret:
        errors.append("推送与文档 HMAC 密钥必须相互独立")
    if portal_secret and push_secret and portal_secret == push_secret:
        errors.append("会话与推送 HMAC 密钥必须相互独立")
    if portal_secret and document_secret and portal_secret == document_secret:
        errors.append("会话与文档 HMAC 密钥必须相互独立")
    if mailbox_enabled_raw not in TRUE_VALUES | FALSE_VALUES:
        errors.append("PORTAL_MAILBOX_ENABLED 必须显式为 true 或 false")
    mailbox_enabled = mailbox_enabled_raw in TRUE_VALUES
    if packaging_email_enabled_raw not in FALSE_VALUES:
        errors.append("旧包装 24 小时邮件催办必须显式为 false；该提醒只保留钉钉")
    if packaging_email_hourly_enabled_raw not in TRUE_VALUES | FALSE_VALUES:
        errors.append("PORTAL_PACKAGING_EMAIL_HOURLY_DIGESTS_ENABLED 必须显式为 true 或 false")
    packaging_email_hourly_enabled = packaging_email_hourly_enabled_raw in TRUE_VALUES
    try:
        packaging_email_sender_user_id = int(packaging_email_sender_raw or "0")
    except ValueError:
        packaging_email_sender_user_id = -1
    if packaging_email_sender_user_id < 0:
        errors.append("PORTAL_PACKAGING_EMAIL_SENDER_USER_ID 必须为非负整数")
    if packaging_email_hourly_enabled and not mailbox_enabled:
        errors.append("启用包装小时汇总邮件前必须先启用个人邮箱")
    if packaging_email_hourly_enabled and packaging_email_sender_user_id <= 0:
        errors.append("启用包装小时汇总邮件时必须配置有效的发件人用户 ID")
    if mailbox_enabled and not _valid_fernet_key(mailbox_key):
        errors.append("启用个人邮箱时必须配置有效的独立 Fernet 密钥")
    elif mailbox_key and not _valid_fernet_key(mailbox_key):
        errors.append("PORTAL_MAILBOX_CREDENTIAL_KEY 必须为空或为有效 Fernet 密钥")
    if mailbox_key and portal_secret and mailbox_key == portal_secret:
        errors.append("邮箱与会话密钥必须相互独立")
    if mailbox_key and push_secret and mailbox_key == push_secret:
        errors.append("邮箱与推送 HMAC 密钥必须相互独立")
    if mailbox_key and document_secret and mailbox_key == document_secret:
        errors.append("邮箱与文档 HMAC 密钥必须相互独立")
    if mailbox_enabled:
        allowed_domains = tuple(
            item.strip().lower()
            for item in _value(env_file, "PORTAL_MAILBOX_ALLOWED_DOMAINS").split(",")
            if item.strip()
        )
        if allowed_domains != ("orientgrow.com",):
            errors.append("个人263邮箱只允许 orientgrow.com 域名")
        if _value(env_file, "PORTAL_MAILBOX_IMAP_HOST").lower() != "imap.263.net":
            errors.append("个人263邮箱 IMAP 主机必须为 imap.263.net")
        if _value(env_file, "PORTAL_MAILBOX_IMAP_PORT") != "993":
            errors.append("个人263邮箱 IMAP 必须使用 SSL 端口 993")
        if _value(env_file, "PORTAL_MAILBOX_SMTP_HOST").lower() != "smtp.263.net":
            errors.append("个人263邮箱 SMTP 主机必须为 smtp.263.net")
        if _value(env_file, "PORTAL_MAILBOX_SMTP_PORT") != "465":
            errors.append("个人263邮箱 SMTP 必须使用 SSL 端口 465")
        if _value(env_file, "PORTAL_TRUST_PROXY").lower() not in TRUE_VALUES:
            errors.append("启用个人邮箱时 PORTAL_TRUST_PROXY 必须开启以恢复原始 HTTPS 请求")
        if not _loopback_gunicorn_bind(_value(env_file, "GUNICORN_BIND")):
            errors.append("启用个人邮箱时 GUNICORN_BIND 必须为单个本机回环 TCP 地址")

    public_url = _value(env_file, "PORTAL_PUBLIC_BASE_URL")
    parsed_url = urlsplit(public_url)
    if (
        parsed_url.scheme.lower() != "https"
        or not parsed_url.netloc
        or parsed_url.username is not None
        or parsed_url.password is not None
    ):
        errors.append("PORTAL_PUBLIC_BASE_URL 必须为不含凭据的 HTTPS 地址")

    raw_workers = _value(env_file, "GUNICORN_WORKERS")
    try:
        workers = int(raw_workers)
    except (TypeError, ValueError):
        workers = 0
    if workers < 2:
        errors.append("GUNICORN_WORKERS 必须至少为 2")
    return errors


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="验证正式站实际环境契约，不输出密钥值。")
    parser.add_argument("env_file", type=Path)
    parser.add_argument(
        "--expected-runtime-dir",
        type=Path,
        default=Path("/var/lib/local-tools-portal"),
    )
    args = parser.parse_args(argv)
    errors = validate_server_env(
        args.env_file,
        expected_runtime_dir=args.expected_runtime_dir,
    )
    if errors:
        for error in errors:
            print(f"服务器环境契约失败：{error}")
        return 1
    print("server_env_contract=OK")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
