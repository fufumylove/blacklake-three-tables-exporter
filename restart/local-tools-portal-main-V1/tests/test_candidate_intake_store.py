from __future__ import annotations

import hashlib
import io
import sqlite3
import tempfile
import unittest
import uuid
from contextlib import closing
from pathlib import Path

from PIL import Image

from portal_tools.product_library.candidate_intake_store import (
    CandidateIntakeConflictError,
    candidate_intake_stats,
    ensure_candidate_intake_store,
    get_candidate_intake_batch,
    get_candidate_intake_batch_by_operation_token,
    get_candidate_intake_item,
    list_candidate_intake_batches,
    mark_candidate_intake_classified,
    safe_candidate_intake_source_path,
    save_candidate_intake_batch,
)
from portal_tools.product_library.candidate_store import ensure_candidate_store
from product_library_store import ensure_store


def _png_bytes(color: tuple[int, int, int]) -> bytes:
    output = io.BytesIO()
    Image.new("RGB", (8, 6), color).save(output, format="PNG")
    return output.getvalue()


class CandidateIntakeStoreTest(unittest.TestCase):
    def setUp(self) -> None:
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)
        self.db_path = self.root / "product_library.db"
        self.intake_root = self.root / "candidate_intake"
        self.intake_root.mkdir(mode=0o700)
        ensure_store(self.db_path)
        ensure_candidate_store(self.db_path)
        ensure_candidate_intake_store(self.db_path)

    def _blob(self, content: bytes, *, write_file: bool = True) -> dict[str, object]:
        digest = hashlib.sha256(content).hexdigest()
        relpath = f"blobs/{digest[:2]}/{digest}.png"
        if write_file:
            path = self.intake_root / relpath
            path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
            path.write_bytes(content)
        with Image.open(io.BytesIO(content)) as image:
            width, height = image.size
        return {
            "sha256": digest,
            "stored_relpath": relpath,
            "suffix": ".png",
            "mimetype": "image/png",
            "size_bytes": len(content),
            "width": width,
            "height": height,
        }

    @staticmethod
    def _item(blob: dict[str, object], *, name: str, order: int) -> dict[str, object]:
        return {
            "blob_sha256": blob["sha256"],
            "original_name": name,
            "sort_order": order,
        }

    def _save(
        self,
        *,
        blobs: list[dict[str, object]],
        items: list[dict[str, object]],
        batch_id: str | None = None,
        operation_token: str | None = None,
        payload_hash: str | None = None,
        note: str = "同一客户提供的午餐包图片",
    ) -> dict[str, object]:
        return save_candidate_intake_batch(
            self.db_path,
            batch_id=batch_id or str(uuid.uuid4()),
            operation_token=operation_token or str(uuid.uuid4()),
            payload_hash=payload_hash or hashlib.sha256(b"intake-payload").hexdigest(),
            note=note,
            user_id=7,
            blobs=blobs,
            items=items,
        )

    def _business_counts(self) -> dict[str, int]:
        tables = (
            "products",
            "candidate_items",
            "candidate_blobs",
            "candidate_item_assets",
            "candidate_sources",
            "candidate_search_profiles",
        )
        with closing(sqlite3.connect(self.db_path)) as connection:
            return {
                table: int(
                    connection.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]
                )
                for table in tables
            }

    def test_save_creates_only_pending_intake_rows_and_public_reads_are_consistent(self) -> None:
        before = self._business_counts()
        red = self._blob(_png_bytes((255, 0, 0)))
        blue = self._blob(_png_bytes((0, 0, 255)))
        token = str(uuid.uuid4())

        saved = self._save(
            blobs=[red, blue],
            items=[
                self._item(red, name="正面.png", order=0),
                self._item(blue, name="侧面.png", order=1),
            ],
            operation_token=token,
        )

        self.assertEqual(saved["status"], "pending")
        self.assertEqual(saved["created"], 1)
        self.assertEqual(saved["reused"], 0)
        self.assertEqual(saved["candidate_ids"], [])
        self.assertEqual(saved["created_by_user_id"], 7)
        self.assertEqual([item["original_filename"] for item in saved["items"]], ["正面.png", "侧面.png"])
        self.assertEqual(self._business_counts(), before)

        stored = get_candidate_intake_batch(self.db_path, saved["id"])
        self.assertIsNotNone(stored)
        assert stored is not None
        for key in ("id", "operation_token", "payload_hash", "note", "status", "items"):
            self.assertEqual(stored[key], saved[key])
        by_token = get_candidate_intake_batch_by_operation_token(self.db_path, token)
        self.assertIsNotNone(by_token)
        assert by_token is not None
        self.assertEqual(by_token["id"], saved["id"])
        self.assertEqual(len(list_candidate_intake_batches(self.db_path, status="pending")), 1)
        first_item = get_candidate_intake_item(self.db_path, saved["items"][0]["item_id"])
        self.assertIsNotNone(first_item)
        assert first_item is not None
        self.assertEqual(first_item["blob_sha256"], red["sha256"])
        self.assertEqual(
            candidate_intake_stats(self.db_path),
            {
                "batch_total": 1,
                "pending_batch_total": 1,
                "classified_batch_total": 0,
                "item_total": 2,
                "pending_item_total": 2,
                "classified_item_total": 0,
                "blob_total": 2,
                "blob_bytes": len(_png_bytes((255, 0, 0))) + len(_png_bytes((0, 0, 255))),
                "completed_batch_total": 0,
                "completed_item_total": 0,
            },
        )

    def test_operation_token_replay_is_stable_and_changed_payload_conflicts(self) -> None:
        content = _png_bytes((20, 80, 120))
        blob = self._blob(content)
        token = str(uuid.uuid4())
        batch_id = str(uuid.uuid4())
        payload_hash = hashlib.sha256(b"same-payload").hexdigest()
        kwargs = {
            "blobs": [blob],
            "items": [self._item(blob, name="front.png", order=0)],
            "batch_id": batch_id,
            "operation_token": token,
            "payload_hash": payload_hash,
        }
        first = self._save(**kwargs)

        replay = self._save(**kwargs)

        self.assertEqual(replay["id"], first["id"])
        self.assertEqual(replay["created"], 0)
        self.assertEqual(replay["reused"], 1)
        self.assertEqual(replay["created_blob_record_count"], 0)
        self.assertEqual(candidate_intake_stats(self.db_path)["batch_total"], 1)
        with self.assertRaisesRegex(CandidateIntakeConflictError, "operation_token"):
            self._save(
                **{**kwargs, "payload_hash": hashlib.sha256(b"changed").hexdigest()}
            )
        with self.assertRaisesRegex(CandidateIntakeConflictError, "operation_token"):
            self._save(**{**kwargs, "note": "不同备注"})
        self.assertEqual(candidate_intake_stats(self.db_path)["batch_total"], 1)

    def test_different_tokens_reuse_one_blob_record_without_merging_batches(self) -> None:
        content = _png_bytes((90, 60, 30))
        blob = self._blob(content)
        first = self._save(
            blobs=[blob],
            items=[self._item(blob, name="first.png", order=0)],
        )
        second = self._save(
            blobs=[blob],
            items=[self._item(blob, name="renamed.png", order=0)],
            payload_hash=hashlib.sha256(b"another-logical-upload").hexdigest(),
        )

        self.assertNotEqual(first["id"], second["id"])
        self.assertEqual(first["created_blob_record_count"], 1)
        self.assertEqual(second["created_blob_record_count"], 0)
        self.assertEqual(second["reused_blob_record_count"], 1)
        stats = candidate_intake_stats(self.db_path)
        self.assertEqual(stats["batch_total"], 2)
        self.assertEqual(stats["item_total"], 2)
        self.assertEqual(stats["blob_total"], 1)

    def test_mark_classified_records_future_result_without_creating_candidates(self) -> None:
        blob = self._blob(_png_bytes((0, 160, 80)))
        saved = self._save(
            blobs=[blob],
            items=[self._item(blob, name="pending.png", order=0)],
        )
        before = self._business_counts()
        candidate_id = str(uuid.uuid4())

        classified = mark_candidate_intake_classified(
            self.db_path,
            saved["id"],
            candidate_ids=[candidate_id],
            user_id=9,
        )

        self.assertEqual(classified["status"], "classified")
        self.assertEqual(classified["candidate_ids"], [candidate_id])
        self.assertEqual(classified["classified_by_user_id"], 9)
        self.assertFalse(classified["replay"])
        self.assertEqual(self._business_counts(), before)
        replay = mark_candidate_intake_classified(
            self.db_path,
            saved["id"],
            candidate_ids=[candidate_id],
            user_id=9,
        )
        self.assertTrue(replay["replay"])
        with self.assertRaisesRegex(CandidateIntakeConflictError, "另一组"):
            mark_candidate_intake_classified(
                self.db_path,
                saved["id"],
                candidate_ids=[str(uuid.uuid4())],
                user_id=9,
            )
        stats = candidate_intake_stats(self.db_path)
        self.assertEqual(stats["pending_batch_total"], 0)
        self.assertEqual(stats["completed_batch_total"], 1)

    def test_safe_source_path_verifies_content_address_size_hash_and_symlinks(self) -> None:
        content = _png_bytes((120, 20, 120))
        blob = self._blob(content)
        expected = (self.intake_root / str(blob["stored_relpath"])).resolve()

        self.assertEqual(
            safe_candidate_intake_source_path(self.intake_root, blob), expected
        )

        expected.write_bytes(content + b"tampered")
        self.assertIsNone(safe_candidate_intake_source_path(self.intake_root, blob))
        expected.unlink()
        outside = self.root / "outside.png"
        outside.write_bytes(content)
        expected.symlink_to(outside)
        self.assertIsNone(safe_candidate_intake_source_path(self.intake_root, blob))
        self.assertIsNone(
            safe_candidate_intake_source_path(
                self.intake_root,
                {**blob, "stored_relpath": "../outside.png"},
            )
        )


if __name__ == "__main__":
    unittest.main()
