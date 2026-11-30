"""Fail-closed encryption for mailbox client authorization codes."""
from __future__ import annotations

import json
import os
from collections.abc import Mapping

from cryptography.fernet import Fernet, InvalidToken

from .models import MailboxCredentials


CREDENTIAL_KEY_ENV = "PORTAL_MAILBOX_CREDENTIAL_KEY"
CREDENTIAL_PAYLOAD_VERSION = 1


class CredentialCryptoError(RuntimeError):
    """Base class for credential encryption/decryption failures."""


class CredentialKeyError(CredentialCryptoError):
    """The independent mailbox key is missing or is not a valid Fernet key."""


class CredentialIntegrityError(CredentialCryptoError):
    """The encrypted blob cannot be authenticated or decoded."""


class CredentialCipher:
    """Encrypt and decrypt the small mailbox credential payload.

    The constructor only accepts a Fernet instance so callers must use one of
    the validated factories.  It never consults Flask's ``SECRET_KEY`` and it
    never derives a key from a password-like string.
    """

    __slots__ = ("_fernet",)

    def __init__(self, fernet: Fernet) -> None:
        self._fernet = fernet

    def __repr__(self) -> str:
        return "CredentialCipher(<redacted>)"

    @classmethod
    def from_key(cls, key: str | bytes) -> "CredentialCipher":
        if isinstance(key, str):
            try:
                raw_key = key.strip().encode("ascii")
            except UnicodeEncodeError as exc:
                raise CredentialKeyError("邮箱凭据加密密钥格式无效。") from exc
        elif isinstance(key, bytes):
            raw_key = key.strip()
        else:
            raise CredentialKeyError("邮箱凭据加密密钥格式无效。")
        if not raw_key:
            raise CredentialKeyError("未配置邮箱凭据加密密钥。")
        try:
            return cls(Fernet(raw_key))
        except (TypeError, ValueError) as exc:
            raise CredentialKeyError("邮箱凭据加密密钥格式无效。") from exc

    @classmethod
    def from_environment(
        cls,
        environ: Mapping[str, str] | None = None,
    ) -> "CredentialCipher":
        source = os.environ if environ is None else environ
        key = source.get(CREDENTIAL_KEY_ENV)
        if key is None or not str(key).strip():
            raise CredentialKeyError(
                f"未配置邮箱凭据加密密钥环境变量 {CREDENTIAL_KEY_ENV}。"
            )
        return cls.from_key(key)

    def encrypt(self, credentials: MailboxCredentials) -> bytes:
        email = str(credentials.account_email or "").strip()
        authorization_code = str(credentials.authorization_code or "")
        if not email or not authorization_code:
            raise ValueError("邮箱账号和客户端授权码不能为空。")
        payload = json.dumps(
            {
                "version": CREDENTIAL_PAYLOAD_VERSION,
                "account_email": email,
                "authorization_code": authorization_code,
            },
            ensure_ascii=False,
            separators=(",", ":"),
        ).encode("utf-8")
        return self._fernet.encrypt(payload)

    def decrypt(self, encrypted_blob: bytes) -> MailboxCredentials:
        try:
            plaintext = self._fernet.decrypt(bytes(encrypted_blob))
        except (InvalidToken, TypeError, ValueError) as exc:
            raise CredentialIntegrityError("邮箱凭据无法解密或完整性校验失败。") from exc
        try:
            payload = json.loads(plaintext.decode("utf-8"))
            version = int(payload["version"])
            email = str(payload["account_email"]).strip()
            authorization_code = str(payload["authorization_code"])
        except (KeyError, TypeError, ValueError, UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise CredentialIntegrityError("邮箱凭据内容格式无效。") from exc
        if version != CREDENTIAL_PAYLOAD_VERSION or not email or not authorization_code:
            raise CredentialIntegrityError("邮箱凭据内容格式无效。")
        return MailboxCredentials(
            account_email=email,
            authorization_code=authorization_code,
        )


__all__ = [
    "CREDENTIAL_KEY_ENV",
    "CredentialCipher",
    "CredentialCryptoError",
    "CredentialIntegrityError",
    "CredentialKeyError",
]
