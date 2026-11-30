from __future__ import annotations

import io
import sqlite3
import tempfile
import unittest
import uuid
from contextlib import closing
from pathlib import Path
from unittest import mock

from PIL import Image

from portal_tools.product_library import candidate_upload
from portal_tools.product_library.candidate_intake_store import (
    CandidateIntakeStoreError,
    ensure_candidate_intake_store,
)
from portal_tools.product_library.candidate_store import ensure_candidate_store
from portal_tools.product_library.candidate_upload import (
    CandidateUploadConflictError,
    CandidateUploadError,
    import_candidate_uploads,
    save_candidate_intake_uploads,
)
from product_library_store import ensure_store


class _Upload:
    def __init__(self, filename: str, content: bytes) -> None:
        self.filename = filename
        self.stream = io.BytesIO(content)


def _png_bytes(
    color: tuple[int, int, int], *, width: int = 5, height: int = 4
) -> bytes:
    output = io.BytesIO()
    Image.new("RGB", (width, height), color).save(output, format="PNG")
    return output.getvalue()


def _jpeg_bytes(color: tuple[int, int, int]) -> bytes:
    output = io.BytesIO()
    Image.new("RGB", (6, 4), color).save(output, format="JPEG")
    return output.getvalue()


RED_PNG = _png_bytes((255, 0, 0))
BLUE_PNG = _png_bytes((0, 0, 255))
GREEN_PNG = _png_bytes((0, 255, 0))
YELLOW_JPEG = _jpeg_bytes((255, 220, 0))


class CandidateUploadServiceTest(unittest.TestCase):
    def setUp(self) -> None:
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)
        self.db_path = self.root / "product_library.db"
        self.intake_root = self.root / "candidate_intake"
        self.intake_root.mkdir(mode=0o700)
        self.temp_root = self.root / "private-temp"
        self.temp_root.mkdir(mode=0o700)
        ensure_store(self.db_path)
        ensure_candidate_store(self.db_path)
        ensure_candidate_intake_store(self.db_path)

    def _uploads(self, *values: tuple[str, bytes]) -> list[_Upload]:
        return [_Upload(name, content) for name, content in values]

    def _save(
        self,
        uploads: list[_Upload],
        *,
        note: str = "同一客户提供的午餐包图片",
        operation_token: str | None = None,
        **kwargs: object,
    ) -> dict[str, object]:
        return save_candidate_intake_uploads(
            uploads,
            db_path=self.db_path,
            intake_root=self.intake_root,
            temp_root=self.temp_root,
            note=note,
            operation_token=operation_token or str(uuid.uuid4()),
            user_id=42,
            **kwargs,
        )

    def _table_counts(self, tables: tuple[str, ...]) -> dict[str, int]:
        with closing(sqlite3.connect(self.db_path)) as connection:
            return {
                table: int(
                    connection.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]
                )
                for table in tables
            }

    def _business_counts(self) -> dict[str, int]:
        return self._table_counts(
            (
                "products",
                "candidate_items",
                "candidate_blobs",
                "candidate_item_assets",
                "candidate_sources",
                "candidate_tags",
                "candidate_import_batches",
                "candidate_search_profiles",
            )
        )

    def _intake_counts(self) -> dict[str, int]:
        return self._table_counts(
            (
                "candidate_intake_batches",
                "candidate_intake_blobs",
                "candidate_intake_items",
            )
        )

    def _blob_files(self) -> dict[str, bytes]:
        blob_root = self.intake_root / "blobs"
        if not blob_root.exists():
            return {}
        return {
            path.relative_to(self.intake_root).as_posix(): path.read_bytes()
            for path in blob_root.rglob("*")
            if path.is_file()
        }

    def _durable_snapshot(
        self,
    ) -> tuple[dict[str, int], dict[str, int], dict[str, bytes]]:
        return self._business_counts(), self._intake_counts(), self._blob_files()

    def test_success_stages_pending_batch_with_note_and_no_business_side_effects(self) -> None:
        audited: list[tuple[str, str, bool]] = []

        def log_upload(path: Path, *, field_name: str, original_name: str) -> None:
            audited.append((field_name, original_name, Path(path).is_file()))

        before_business = self._business_counts()
        result = self._save(
            self._uploads(("front.png", RED_PNG), ("side.png", BLUE_PNG)),
            note="  午餐包正面\r\n午餐包侧面\u200b  ",
            log_saved_upload=log_upload,
        )

        self.assertEqual(result["status"], "pending")
        self.assertEqual(result["note"], "午餐包正面\n午餐包侧面")
        self.assertEqual(result["created"], 1)
        self.assertEqual(result["reused"], 0)
        self.assertEqual(result["asset_count"], 2)
        self.assertEqual(result["created_blob_count"], 2)
        self.assertEqual(result["reused_blob_count"], 0)
        self.assertEqual(result["candidate_ids"], [])
        self.assertEqual(
            [item["original_filename"] for item in result["items"]],
            ["front.png", "side.png"],
        )
        self.assertEqual(
            audited,
            [
                ("待整理候选图片", "front.png", True),
                ("待整理候选图片", "side.png", True),
            ],
        )
        self.assertEqual(list(self.temp_root.iterdir()), [])
        self.assertEqual(self._business_counts(), before_business)
        self.assertEqual(
            self._intake_counts(),
            {
                "candidate_intake_batches": 1,
                "candidate_intake_blobs": 2,
                "candidate_intake_items": 2,
            },
        )
        self.assertEqual(len(self._blob_files()), 2)

    def test_empty_note_and_exact_2000_characters_are_allowed_but_2001_is_rejected(self) -> None:
        empty = self._save(self._uploads(("empty-note.png", RED_PNG)), note="")
        self.assertEqual(empty["note"], "")
        exact = self._save(
            self._uploads(("exact-note.png", BLUE_PNG)), note="备" * 2000
        )
        self.assertEqual(len(exact["note"]), 2000)
        before = self._durable_snapshot()

        with self.assertRaisesRegex(CandidateUploadError, "2000"):
            self._save(
                self._uploads(("too-long.png", GREEN_PNG)), note="备" * 2001
            )

        self.assertEqual(self._durable_snapshot(), before)

    def test_exact_token_and_payload_replay_returns_same_batch_without_writes(self) -> None:
        token = str(uuid.uuid4())
        values = (("front.png", RED_PNG), ("side.png", BLUE_PNG))
        first = self._save(self._uploads(*values), operation_token=token)
        before = self._durable_snapshot()

        replay = self._save(self._uploads(*values), operation_token=token)

        self.assertTrue(replay["replay"])
        self.assertEqual(replay["batch_id"], first["batch_id"])
        self.assertEqual(replay["payload_hash"], first["payload_hash"])
        self.assertEqual(replay["created"], 0)
        self.assertEqual(replay["reused"], 1)
        self.assertEqual(replay["created_blob_count"], 0)
        self.assertEqual(replay["reused_blob_count"], 2)
        self.assertEqual(replay["candidate_ids"], [])
        self.assertEqual(self._durable_snapshot(), before)

    def test_same_token_with_changed_bytes_order_or_note_conflicts_without_writes(self) -> None:
        token = str(uuid.uuid4())
        values = (("front.png", RED_PNG), ("side.png", BLUE_PNG))
        self._save(self._uploads(*values), operation_token=token)
        before = self._durable_snapshot()
        conflicts = (
            (
                self._uploads(("front.png", GREEN_PNG), ("side.png", BLUE_PNG)),
                "同一客户提供的午餐包图片",
            ),
            (
                self._uploads(("side.png", BLUE_PNG), ("front.png", RED_PNG)),
                "同一客户提供的午餐包图片",
            ),
            (self._uploads(*values), "另一批备注"),
        )
        for uploads, note in conflicts:
            with self.subTest(note=note, filenames=[item.filename for item in uploads]):
                with self.assertRaisesRegex(
                    CandidateUploadConflictError, "operation_token"
                ):
                    self._save(uploads, note=note, operation_token=token)
                self.assertEqual(self._durable_snapshot(), before)

    def test_duplicate_content_in_one_request_is_rejected_atomically(self) -> None:
        before = self._durable_snapshot()

        with self.assertRaisesRegex(CandidateUploadError, "内容完全重复"):
            self._save(
                self._uploads(("first.png", RED_PNG), ("copy.png", RED_PNG))
            )

        self.assertEqual(self._durable_snapshot(), before)
        self.assertEqual(list(self.temp_root.iterdir()), [])

    def test_different_tokens_reuse_content_addressed_blob_but_keep_two_items(self) -> None:
        before_business = self._business_counts()
        first = self._save(
            self._uploads(("front.png", RED_PNG)), operation_token=str(uuid.uuid4())
        )
        second = self._save(
            self._uploads(("renamed.png", RED_PNG)), operation_token=str(uuid.uuid4())
        )

        self.assertNotEqual(first["batch_id"], second["batch_id"])
        self.assertEqual(first["created_blob_count"], 1)
        self.assertEqual(second["created_blob_count"], 0)
        self.assertEqual(second["reused_blob_count"], 1)
        self.assertEqual(
            self._intake_counts(),
            {
                "candidate_intake_batches": 2,
                "candidate_intake_blobs": 1,
                "candidate_intake_items": 2,
            },
        )
        self.assertEqual(len(self._blob_files()), 1)
        self.assertEqual(self._business_counts(), before_business)

    def test_only_verified_raster_images_and_matching_extensions_are_accepted(self) -> None:
        cases = (
            ("script.svg", RED_PNG, "栅格图片后缀"),
            ("fake.png", b"not-an-image", "可验证的栅格图片"),
            ("wrong.jpg", RED_PNG, "真实图片格式"),
        )
        for filename, content, message in cases:
            with self.subTest(filename=filename):
                before = self._durable_snapshot()
                with self.assertRaisesRegex(CandidateUploadError, message):
                    self._save(self._uploads((filename, content)))
                self.assertEqual(self._durable_snapshot(), before)

        jpeg = self._save(self._uploads(("photo.jpeg", YELLOW_JPEG)))
        self.assertEqual(jpeg["items"][0]["mimetype"], "image/jpeg")
        self.assertTrue(str(jpeg["items"][0]["stored_relpath"]).endswith(".jpg"))

    def test_40_megapixel_gate_rejects_before_durable_writes(self) -> None:
        before = self._durable_snapshot()

        with mock.patch.object(candidate_upload, "MAX_IMAGE_PIXELS", 4):
            with self.assertRaisesRegex(CandidateUploadError, "4000 万像素"):
                self._save(self._uploads(("too-many-pixels.png", RED_PNG)))

        self.assertEqual(self._durable_snapshot(), before)

    def test_file_count_single_file_and_total_size_limits_are_independent(self) -> None:
        cases = (
            (
                "count",
                self._uploads(("one.png", RED_PNG), ("two.png", BLUE_PNG)),
                {"max_files": 1},
                "文件数",
            ),
            (
                "single",
                self._uploads(("one.png", RED_PNG)),
                {"max_file_bytes": len(RED_PNG) - 1},
                "单文件",
            ),
            (
                "total",
                self._uploads(("one.png", RED_PNG), ("two.png", BLUE_PNG)),
                {
                    "max_file_bytes": max(len(RED_PNG), len(BLUE_PNG)),
                    "max_total_bytes": len(RED_PNG) + len(BLUE_PNG) - 1,
                },
                "总大小",
            ),
        )
        for label, uploads, limits, message in cases:
            with self.subTest(label=label):
                before = self._durable_snapshot()
                with self.assertRaisesRegex(CandidateUploadError, message):
                    self._save(uploads, **limits)
                self.assertEqual(self._durable_snapshot(), before)

    def test_invalid_token_unsafe_temp_root_and_client_path_fail_closed(self) -> None:
        before = self._durable_snapshot()
        with self.assertRaisesRegex(CandidateUploadError, "operation_token"):
            self._save(
                self._uploads(("front.png", RED_PNG)), operation_token="not-a-uuid"
            )
        self.assertEqual(self._durable_snapshot(), before)

        symlink = self.root / "temp-link"
        symlink.symlink_to(self.temp_root, target_is_directory=True)
        with self.assertRaisesRegex(CandidateUploadError, "temp_root"):
            save_candidate_intake_uploads(
                self._uploads(("front.png", RED_PNG)),
                db_path=self.db_path,
                intake_root=self.intake_root,
                temp_root=symlink,
                note="",
                operation_token=str(uuid.uuid4()),
            )
        self.assertEqual(self._durable_snapshot(), before)

        saved = self._save(self._uploads(("../../unsafe/front.png", RED_PNG)))
        self.assertEqual(saved["items"][0]["original_filename"], "front.png")
        self.assertNotIn("..", saved["items"][0]["stored_relpath"])

    def test_store_failure_compensates_new_blob_files_and_same_request_can_retry(self) -> None:
        token = str(uuid.uuid4())
        values = (("front.png", RED_PNG), ("side.png", BLUE_PNG))
        before = self._durable_snapshot()

        with mock.patch.object(
            candidate_upload.candidate_intake_store,
            "save_candidate_intake_batch",
            side_effect=CandidateIntakeStoreError("forced intake store failure"),
        ):
            with self.assertRaisesRegex(CandidateUploadError, "forced intake store failure"):
                self._save(self._uploads(*values), operation_token=token)

        self.assertEqual(self._durable_snapshot(), before)
        self.assertEqual(list(self.temp_root.iterdir()), [])
        retried = self._save(self._uploads(*values), operation_token=token)
        self.assertEqual(retried["created"], 1)
        self.assertEqual(retried["asset_count"], 2)

    def test_audit_failure_does_not_turn_committed_intake_into_false_failure(self) -> None:
        def broken_audit(*_args: object, **_kwargs: object) -> None:
            raise RuntimeError("audit storage unavailable")

        result = self._save(
            self._uploads(("front.png", RED_PNG)),
            log_saved_upload=broken_audit,
        )

        self.assertEqual(result["status"], "pending")
        self.assertEqual(result["created"], 1)
        self.assertEqual(self._business_counts()["candidate_items"], 0)
        self.assertEqual(self._intake_counts()["candidate_intake_batches"], 1)

    def test_retired_direct_candidate_import_api_fails_closed(self) -> None:
        before = self._durable_snapshot()

        with self.assertRaisesRegex(CandidateUploadError, "直接创建"):
            import_candidate_uploads(
                self._uploads(("front.png", RED_PNG)),
                db_path=self.db_path,
                asset_root=self.root / "candidate-assets",
            )

        self.assertEqual(self._durable_snapshot(), before)


if __name__ == "__main__":
    unittest.main()
