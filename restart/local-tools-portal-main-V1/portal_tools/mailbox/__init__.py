"""Personal mailbox persistence and provider integration primitives."""

from .crypto import (
    CREDENTIAL_KEY_ENV,
    CredentialCipher,
    CredentialCryptoError,
    CredentialIntegrityError,
    CredentialKeyError,
)
from .models import (
    ConnectionStatus,
    MailboxConnection,
    MailboxCredentials,
    MessageSummary,
    ReplyDraft,
    SendState,
)
from .store import (
    DEFAULT_FOLDER,
    DEFAULT_PROVIDER,
    DraftRevisionConflictError,
    DraftTransitionError,
    MailboxRecordNotFoundError,
    MailboxSchemaVersionError,
    MailboxStore,
    MailboxStoreError,
    SCHEMA_VERSION,
    ensure_store,
    mailbox_db_path,
)


__all__ = [
    "CREDENTIAL_KEY_ENV",
    "ConnectionStatus",
    "CredentialCipher",
    "CredentialCryptoError",
    "CredentialIntegrityError",
    "CredentialKeyError",
    "DEFAULT_FOLDER",
    "DEFAULT_PROVIDER",
    "DraftRevisionConflictError",
    "DraftTransitionError",
    "MailboxConnection",
    "MailboxCredentials",
    "MailboxRecordNotFoundError",
    "MailboxSchemaVersionError",
    "MailboxStore",
    "MailboxStoreError",
    "MessageSummary",
    "ReplyDraft",
    "SCHEMA_VERSION",
    "SendState",
    "ensure_store",
    "mailbox_db_path",
]
