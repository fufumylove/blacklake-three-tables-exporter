from __future__ import annotations

import os
import stat
import tempfile
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from pathlib import Path

from cryptography.fernet import Fernet

from portal_tools.mailbox.crypto import CredentialCipher
from portal_tools.mailbox.models import (
    ConnectionStatus,
    MailboxCredentials,
    MessageSummary,
    SendState,
)
from portal_tools.mailbox.store import (
    DEFAULT_FOLDER,
    DraftRevisionConflictError,
    DraftTransitionError,
    MailboxConnectionChangedError,
    MailboxStore,
    MailboxStoreError,
    MailboxUnresolvedSendError,
    _connect,
)


ACCOUNT_A = "jack@orientgrow.com"
ACCOUNT_B = "finance@orientgrow.com"


class _BlockingCredentialCipher(CredentialCipher):
    def __init__(
        self,
        key: bytes,
        entered: threading.Event,
        release: threading.Event,
    ) -> None:
        super().__init__(Fernet(key))
        self._entered = entered
        self._release = release

    def encrypt(self, credentials: MailboxCredentials) -> bytes:
        if credentials.account_email.casefold() == ACCOUNT_A.casefold():
            self._entered.set()
            if not self._release.wait(timeout=5):
                raise RuntimeError("credential race test timed out")
        return super().encrypt(credentials)


class _BlockingText:
    def __init__(self, entered: threading.Event, release: threading.Event) -> None:
        self._entered = entered
        self._release = release

    def __str__(self) -> str:
        self._entered.set()
        if not self._release.wait(timeout=5):
            raise RuntimeError("draft race test timed out")
        return "<stale-incoming@example.test>"


class MailboxStoreSecurityTests(unittest.TestCase):
    def setUp(self) -> None:
        self._temporary_directory = tempfile.TemporaryDirectory()
        self.addCleanup(self._temporary_directory.cleanup)
        self.root = Path(self._temporary_directory.name)
        self.db_path = self.root / "mailbox" / "mailbox.db"
        self.cipher = CredentialCipher.from_key(Fernet.generate_key())

    def _store(self) -> MailboxStore:
        return MailboxStore(self.db_path, self.cipher)

    @staticmethod
    def _summary(
        owner: int,
        account: str,
        *,
        uid_validity: int = 101,
        remote_uid: int = 7,
    ) -> MessageSummary:
        now = datetime.now(timezone.utc)
        return MessageSummary(
            owner_user_id=owner,
            folder=DEFAULT_FOLDER,
            uid_validity=uid_validity,
            remote_uid=remote_uid,
            message_id=f"<{owner}-{uid_validity}-{remote_uid}@example.test>",
            subject=f"message for {account}",
            sender_name="Customer",
            sender_address="customer@example.test",
            received_at=now,
            is_unread=True,
            has_attachments=False,
            size_bytes=123,
            cached_at=now,
        )

    @staticmethod
    def _draft(
        store: MailboxStore,
        owner: int,
        *,
        account: str = ACCOUNT_A,
        body: str = "reviewed reply",
    ):
        return store.create_reply_draft(
            owner_user_id=owner,
            expected_account_email=account,
            source_folder=DEFAULT_FOLDER,
            source_uid_validity=101,
            source_uid=7,
            source_message_id="<incoming@example.test>",
            subject="Re: customer question",
            to_addresses=("customer@example.test",),
            body_text=body,
            ai_provider="test",
            ai_model="test-model",
        )

    def test_store_permissions_secure_delete_and_sensitive_repr(self) -> None:
        store = self._store()
        store.configure_connection(owner_user_id=1, account_email=ACCOUNT_A)
        marker = "PLAINTEXT_REPLY_MUST_BE_OVERWRITTEN_" * 64
        draft = self._draft(store, 1, body=marker)

        self.assertEqual(stat.S_IMODE(self.db_path.parent.stat().st_mode), 0o700)
        self.assertEqual(stat.S_IMODE(self.db_path.stat().st_mode), 0o600)
        self.assertNotIn(marker, repr(draft))
        self.assertNotIn(marker, repr(store.get_reply_draft(1, draft.draft_id)))
        with _connect(self.db_path) as connection:
            self.assertEqual(connection.execute("PRAGMA secure_delete").fetchone()[0], 1)

        self.assertIn(marker.encode("ascii"), self.db_path.read_bytes())
        self.assertTrue(store.delete_connection(1))
        self.assertNotIn(marker.encode("ascii"), self.db_path.read_bytes())

        os.chmod(self.db_path.parent, 0o755)
        os.chmod(self.db_path, 0o644)
        self._store()
        self.assertEqual(stat.S_IMODE(self.db_path.parent.stat().st_mode), 0o700)
        self.assertEqual(stat.S_IMODE(self.db_path.stat().st_mode), 0o600)

    def test_store_rejects_symlink_non_regular_and_hard_link_paths(self) -> None:
        actual_directory = self.root / "actual"
        actual_directory.mkdir()
        linked_directory = self.root / "linked-directory"
        linked_directory.symlink_to(actual_directory, target_is_directory=True)
        with self.assertRaises(MailboxStoreError):
            MailboxStore(linked_directory / "mailbox.db", self.cipher)

        safe_directory = self.root / "safe"
        safe_directory.mkdir()
        symlink_target = self.root / "target.db"
        symlink_target.write_bytes(b"not a mailbox")
        (safe_directory / "mailbox.db").symlink_to(symlink_target)
        with self.assertRaises(MailboxStoreError):
            MailboxStore(safe_directory / "mailbox.db", self.cipher)

        non_regular = self.root / "non-regular" / "mailbox.db"
        non_regular.mkdir(parents=True)
        with self.assertRaises(MailboxStoreError):
            MailboxStore(non_regular, self.cipher)

        hardlink_directory = self.root / "hardlink"
        hardlink_directory.mkdir()
        source = self.root / "hardlink-source.db"
        source.write_bytes(b"")
        os.link(source, hardlink_directory / "mailbox.db")
        with self.assertRaises(MailboxStoreError):
            MailboxStore(hardlink_directory / "mailbox.db", self.cipher)

        shared_directory = self.root / "shared"
        shared_directory.mkdir()
        os.chmod(shared_directory, 0o1777)
        shared_mode = stat.S_IMODE(shared_directory.stat().st_mode)
        with self.assertRaises(MailboxStoreError):
            MailboxStore(shared_directory / "mailbox.db", self.cipher)
        self.assertEqual(stat.S_IMODE(shared_directory.stat().st_mode), shared_mode)
        self.assertFalse((shared_directory / "mailbox.db").exists())

        with self.assertRaises(MailboxStoreError):
            MailboxStore(Path("relative-mailbox.db"), self.cipher)

    def test_owner_isolation_applies_to_summaries_drafts_and_unresolved_state(self) -> None:
        store = self._store()
        store.configure_connection(owner_user_id=1, account_email=ACCOUNT_A)
        store.configure_connection(owner_user_id=2, account_email=ACCOUNT_B)
        store.replace_message_summaries(
            1,
            folder=DEFAULT_FOLDER,
            uid_validity=101,
            summaries=(self._summary(1, ACCOUNT_A),),
            expected_account_email=ACCOUNT_A,
        )
        store.replace_message_summaries(
            2,
            folder=DEFAULT_FOLDER,
            uid_validity=202,
            summaries=(self._summary(2, ACCOUNT_B, uid_validity=202),),
            expected_account_email=ACCOUNT_B,
        )
        first = self._draft(store, 1, body="owner one body")
        second = self._draft(store, 2, account=ACCOUNT_B, body="owner two body")
        store.begin_send(1, first.draft_id, expected_revision=first.revision)

        self.assertEqual([item.owner_user_id for item in store.list_message_summaries(1)], [1])
        self.assertEqual([item.owner_user_id for item in store.list_message_summaries(2)], [2])
        self.assertEqual([item.draft_id for item in store.list_reply_drafts(1)], [first.draft_id])
        self.assertEqual([item.draft_id for item in store.list_reply_drafts(2)], [second.draft_id])
        self.assertTrue(store.has_unresolved_sends(1))
        self.assertFalse(store.has_unresolved_sends(2))
        self.assertIsNone(store.get_reply_draft(2, first.draft_id))

    def test_stale_sync_writes_cannot_mutate_a_replaced_account(self) -> None:
        store = self._store()
        store.configure_connection(owner_user_id=1, account_email=ACCOUNT_A)
        store.record_sync_started(1, expected_account_email=ACCOUNT_A)

        switched = threading.Event()
        stale_result: list[type[BaseException]] = []

        def stale_writer() -> None:
            switched.wait(timeout=5)
            try:
                store.replace_message_summaries(
                    1,
                    folder=DEFAULT_FOLDER,
                    uid_validity=101,
                    summaries=(self._summary(1, ACCOUNT_A),),
                    expected_account_email=ACCOUNT_A,
                )
            except BaseException as exc:  # capture the exact cross-thread contract
                stale_result.append(type(exc))

        thread = threading.Thread(target=stale_writer)
        thread.start()
        store.configure_connection(owner_user_id=1, account_email=ACCOUNT_B)
        switched.set()
        thread.join(timeout=5)
        self.assertFalse(thread.is_alive())
        self.assertEqual(stale_result, [MailboxConnectionChangedError])

        for operation in (
            lambda: store.record_sync_started(1, expected_account_email=ACCOUNT_A),
            lambda: store.record_sync_success(
                1, unread_count=99, expected_account_email=ACCOUNT_A
            ),
            lambda: store.record_sync_failure(
                1, error_code="old_account_failure", expected_account_email=ACCOUNT_A
            ),
        ):
            with self.subTest(operation=operation):
                with self.assertRaises(MailboxConnectionChangedError):
                    operation()

        current = store.get_connection(1)
        self.assertEqual(current.account_email, ACCOUNT_B)
        self.assertEqual(current.status, ConnectionStatus.DISCONNECTED)
        self.assertEqual(current.unread_count, 0)
        self.assertEqual(current.last_error_code, "")
        self.assertEqual(store.list_message_summaries(1), [])

    def test_revision_claim_is_atomic_under_concurrency(self) -> None:
        store = self._store()
        store.configure_connection(owner_user_id=1, account_email=ACCOUNT_A)
        draft = self._draft(store, 1)
        updated = store.update_reply_draft(
            1,
            draft.draft_id,
            subject=draft.subject,
            to_addresses=draft.to_addresses,
            cc_addresses=draft.cc_addresses,
            body_text="newly reviewed body",
            expected_revision=draft.revision,
        )
        with self.assertRaises(DraftRevisionConflictError):
            store.begin_send(1, draft.draft_id, expected_revision=draft.revision)
        self.assertEqual(store.get_reply_draft(1, draft.draft_id).send_state, SendState.DRAFT)

        barrier = threading.Barrier(8)

        def claim() -> str:
            barrier.wait(timeout=5)
            try:
                store.begin_send(1, draft.draft_id, expected_revision=updated.revision)
                return "claimed"
            except DraftTransitionError:
                return "rejected"

        with ThreadPoolExecutor(max_workers=8) as executor:
            results = list(executor.map(lambda _index: claim(), range(8)))
        self.assertEqual(results.count("claimed"), 1)
        self.assertEqual(results.count("rejected"), 7)
        self.assertEqual(store.get_reply_draft(1, draft.draft_id).send_state, SendState.SENDING)

    def test_interrupted_send_recovers_to_unknown_and_never_auto_retries(self) -> None:
        store = self._store()
        store.configure_connection(owner_user_id=1, account_email=ACCOUNT_A)
        draft = self._draft(store, 1)
        sending = store.begin_send(1, draft.draft_id, expected_revision=draft.revision)
        self.assertEqual(sending.send_state, SendState.SENDING)
        self.assertEqual(store.recover_incomplete_sends_as_unknown(), 1)

        recovered = self._store().get_reply_draft(1, draft.draft_id)
        self.assertEqual(recovered.send_state, SendState.SEND_UNKNOWN)
        self.assertEqual(recovered.last_send_error_code, "send_interrupted")
        self.assertTrue(store.has_unresolved_sends(1))
        with self.assertRaises(MailboxUnresolvedSendError):
            store.delete_connection(1)
        with self.assertRaises(MailboxUnresolvedSendError):
            store.configure_connection(owner_user_id=1, account_email=ACCOUNT_B)
        self.assertEqual(store.get_connection(1).account_email, ACCOUNT_A)
        with self.assertRaises(DraftTransitionError):
            store.begin_send(1, draft.draft_id, expected_revision=recovered.revision)
        self.assertEqual(self._store().recover_incomplete_sends_as_unknown(), 0)
        self.assertEqual(
            self._store().get_reply_draft(1, draft.draft_id).send_state,
            SendState.SEND_UNKNOWN,
        )

    def test_account_switch_preserves_credentials_and_sending_audit_state(self) -> None:
        store = self._store()
        store.configure_connection(owner_user_id=1, account_email=ACCOUNT_A)
        credentials = MailboxCredentials(ACCOUNT_A, "one-time-client-authorization-code")
        store.store_credentials(1, credentials)
        draft = self._draft(store, 1)
        store.begin_send(1, draft.draft_id, expected_revision=draft.revision)

        with self.assertRaises(MailboxUnresolvedSendError):
            store.configure_connection(owner_user_id=1, account_email=ACCOUNT_B)

        self.assertEqual(store.get_connection(1).account_email, ACCOUNT_A)
        self.assertEqual(store.load_credentials(1), credentials)
        self.assertEqual(
            store.get_reply_draft(1, draft.draft_id).send_state,
            SendState.SENDING,
        )

    def test_atomic_disconnect_never_deletes_a_concurrently_claimed_send(self) -> None:
        store = self._store()
        store.configure_connection(owner_user_id=1, account_email=ACCOUNT_A)
        draft = self._draft(store, 1)
        barrier = threading.Barrier(2)

        def claim() -> str:
            barrier.wait(timeout=5)
            try:
                store.begin_send(1, draft.draft_id, expected_revision=draft.revision)
                return "claimed"
            except MailboxStoreError:
                return "missing"

        def disconnect() -> str:
            barrier.wait(timeout=5)
            try:
                return "deleted" if store.delete_connection(1) else "missing"
            except MailboxUnresolvedSendError:
                return "blocked"

        with ThreadPoolExecutor(max_workers=2) as executor:
            claim_future = executor.submit(claim)
            disconnect_future = executor.submit(disconnect)
            claim_result = claim_future.result(timeout=10)
            disconnect_result = disconnect_future.result(timeout=10)

        if claim_result == "claimed":
            self.assertEqual(disconnect_result, "blocked")
            self.assertTrue(store.has_unresolved_sends(1))
            self.assertEqual(
                store.get_reply_draft(1, draft.draft_id).send_state,
                SendState.SENDING,
            )
        else:
            self.assertEqual(disconnect_result, "deleted")
            self.assertIsNone(store.get_connection(1))

    def test_stale_draft_and_credential_writes_lose_account_switch_races(self) -> None:
        for attempt in range(8):
            with self.subTest(attempt=attempt):
                owner = 100 + attempt
                key = Fernet.generate_key()
                credential_entered = threading.Event()
                credential_release = threading.Event()
                stale_store = MailboxStore(
                    self.db_path,
                    _BlockingCredentialCipher(
                        key,
                        credential_entered,
                        credential_release,
                    ),
                )
                winner_store = MailboxStore(
                    self.db_path,
                    CredentialCipher.from_key(key),
                )
                stale_store.configure_connection(
                    owner_user_id=owner,
                    account_email=ACCOUNT_A,
                )
                credential_errors: list[type[BaseException]] = []

                def write_stale_credentials() -> None:
                    try:
                        stale_store.store_credentials(
                            owner,
                            MailboxCredentials(ACCOUNT_A, "stale-authorization-code"),
                        )
                    except BaseException as exc:
                        credential_errors.append(type(exc))

                credential_thread = threading.Thread(target=write_stale_credentials)
                credential_thread.start()
                self.assertTrue(credential_entered.wait(timeout=5))
                winner_store.configure_connection(
                    owner_user_id=owner,
                    account_email=ACCOUNT_B,
                )
                winner_credentials = MailboxCredentials(
                    ACCOUNT_B,
                    "winner-authorization-code",
                )
                winner_store.store_credentials(owner, winner_credentials)
                credential_release.set()
                credential_thread.join(timeout=5)
                self.assertFalse(credential_thread.is_alive())
                self.assertEqual(
                    credential_errors,
                    [MailboxConnectionChangedError],
                )
                self.assertEqual(winner_store.load_credentials(owner), winner_credentials)

                winner_store.configure_connection(
                    owner_user_id=owner,
                    account_email=ACCOUNT_A,
                )
                draft_entered = threading.Event()
                draft_release = threading.Event()
                draft_errors: list[type[BaseException]] = []

                def write_stale_draft() -> None:
                    try:
                        stale_store.create_reply_draft(
                            owner_user_id=owner,
                            expected_account_email=ACCOUNT_A,
                            source_folder=DEFAULT_FOLDER,
                            source_uid_validity=101,
                            source_uid=7,
                            source_message_id=_BlockingText(
                                draft_entered,
                                draft_release,
                            ),
                            subject="Re: stale message",
                            to_addresses=("customer@example.test",),
                            body_text="stale generated body",
                        )
                    except BaseException as exc:
                        draft_errors.append(type(exc))

                draft_thread = threading.Thread(target=write_stale_draft)
                draft_thread.start()
                self.assertTrue(draft_entered.wait(timeout=5))
                winner_store.configure_connection(
                    owner_user_id=owner,
                    account_email=ACCOUNT_B,
                )
                draft_release.set()
                draft_thread.join(timeout=5)
                self.assertFalse(draft_thread.is_alive())
                self.assertEqual(draft_errors, [MailboxConnectionChangedError])
                self.assertEqual(winner_store.list_reply_drafts(owner), [])
                self.assertEqual(
                    winner_store.get_connection(owner).account_email,
                    ACCOUNT_B,
                )

    def test_conditional_cleanup_never_deletes_a_newer_account(self) -> None:
        store = self._store()
        for attempt in range(16):
            with self.subTest(attempt=attempt):
                owner = 200 + attempt
                store.configure_connection(owner_user_id=owner, account_email=ACCOUNT_A)
                switched = threading.Event()
                cleanup_results: list[bool] = []

                def stale_cleanup() -> None:
                    switched.wait(timeout=5)
                    cleanup_results.append(
                        store.delete_connection(
                            owner,
                            expected_account_email=ACCOUNT_A,
                        )
                    )

                cleanup_thread = threading.Thread(target=stale_cleanup)
                cleanup_thread.start()
                store.configure_connection(owner_user_id=owner, account_email=ACCOUNT_B)
                switched.set()
                cleanup_thread.join(timeout=5)
                self.assertFalse(cleanup_thread.is_alive())
                self.assertEqual(cleanup_results, [False])
                self.assertEqual(
                    store.get_connection(owner).account_email,
                    ACCOUNT_B,
                )


if __name__ == "__main__":
    unittest.main()
