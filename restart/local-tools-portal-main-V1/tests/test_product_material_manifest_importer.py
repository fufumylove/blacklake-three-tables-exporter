from __future__ import annotations

import base64
import hashlib
import json
import sqlite3
import subprocess
import sys
import tempfile
import time
import unittest
import warnings
import zipfile
from contextlib import closing, contextmanager
from pathlib import Path
from unittest import mock

from portal_tools.product_library import manifest_importer
from portal_tools.product_library.manifest_importer import (
    ManifestImportError,
    compute_manifest_id,
    import_product_material_manifest,
    preflight_product_material_manifest,
)
from product_library_store import (
    create_category,
    ensure_store,
    list_assets,
    list_import_batches,
    list_products,
    merge_category,
    soft_delete_product,
    upsert_product,
)


PNG_BYTES = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNk+A8AAQUBAScY42YAAAAASUVORK5CYII="
)


class ProductMaterialManifestImporterTest(unittest.TestCase):
    def setUp(self) -> None:
        self.temporary_directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary_directory.cleanup)
        self.root = Path(self.temporary_directory.name)
        self.source_root = self.root / "source"
        self.source_root.mkdir()
        self.asset_root = self.root / "assets"
        self.db_path = self.root / "product_library.db"
        ensure_store(self.db_path)
        self.category = create_category(self.db_path, name="午餐包", aliases=["lunch bag"])
        self.loose_path = self.source_root / "bags" / "one.png"
        self.loose_path.parent.mkdir()
        self.loose_path.write_bytes(PNG_BYTES)

    @staticmethod
    def _finish_manifest(payload: dict[str, object]) -> dict[str, object]:
        result = json.loads(json.dumps(payload, ensure_ascii=False))
        result["manifest_id"] = compute_manifest_id(result)
        return result

    def _asset(
        self,
        *,
        source_item_id: str = "asset-001",
        path: str = "bags/one.png",
        content: bytes = PNG_BYTES,
    ) -> dict[str, object]:
        return {
            "source_item_id": source_item_id,
            "asset_type": "image",
            "size_bytes": len(content),
            "sha256": hashlib.sha256(content).hexdigest(),
            "source": {"kind": "loose", "path": path},
        }

    def _manifest(
        self,
        *,
        keycode: str = "BAG-001",
        source_item_id: str = "product-001",
        assets: list[dict[str, object]] | None = None,
    ) -> dict[str, object]:
        return self._finish_manifest(
            {
                "schema_version": 1,
                "products": [
                    {
                        "source_item_id": source_item_id,
                        "keycode": keycode,
                        "name_zh": "午餐包",
                        "name_en": "Lunch bag",
                        "material": "polyester",
                        "price": "12.50",
                        "stage": "sampling",
                        "category": "lunch bag",
                        "assets": assets if assets is not None else [self._asset()],
                    }
                ],
            }
        )

    def _database_counts(self) -> tuple[int, int, int]:
        with closing(sqlite3.connect(self.db_path)) as connection, connection:
            return tuple(
                int(connection.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0])
                for table in ("product_import_batches", "products", "product_assets")
            )

    def test_dry_run_is_deterministic_and_does_not_create_batch_or_files(self) -> None:
        manifest = self._manifest()
        manifest["source_root"] = "/manifest/value/is/untrusted/and/ignored"
        manifest = self._finish_manifest(manifest)

        first = import_product_material_manifest(
            manifest,
            db_path=self.db_path,
            source_root=self.source_root,
            asset_root=self.asset_root,
            dry_run=True,
        )
        second = import_product_material_manifest(
            manifest,
            db_path=self.db_path,
            source_root=self.source_root,
            asset_root=self.asset_root,
            dry_run=True,
        )

        self.assertEqual(first, second)
        self.assertEqual(first["status"], "ready")
        self.assertEqual(first["writes_planned"], 3)
        self.assertEqual(self._database_counts(), (0, 0, 0))
        self.assertFalse(self.asset_root.exists())
        self.assertEqual(
            first,
            {
                **preflight_product_material_manifest(
                    manifest,
                    db_path=self.db_path,
                    source_root=self.source_root,
                    asset_root=self.asset_root,
                ),
                "dry_run": True,
            },
        )

    def test_product_identity_stage_and_active_category_are_fail_closed(self) -> None:
        base_product = self._manifest(assets=[])["products"][0]  # type: ignore[index]
        duplicate_source = self._finish_manifest(
            {
                "schema_version": 1,
                "products": [
                    base_product,
                    {**base_product, "source_item_id": "PRODUCT-001", "keycode": "BAG-002"},
                ],
            }
        )
        duplicate_keycode = self._finish_manifest(
            {
                "schema_version": 1,
                "products": [
                    base_product,
                    {**base_product, "source_item_id": "product-002", "keycode": "bag-001"},
                ],
            }
        )
        invalid_stage = self._manifest(assets=[])
        invalid_stage["products"][0]["stage"] = "unknown"  # type: ignore[index]
        invalid_stage = self._finish_manifest(invalid_stage)
        candidate_stage = self._manifest(assets=[])
        candidate_stage["products"][0]["stage"] = "candidate"  # type: ignore[index]
        candidate_stage = self._finish_manifest(candidate_stage)

        with self.assertRaisesRegex(ManifestImportError, "请使用候选素材池"):
            import_product_material_manifest(
                candidate_stage,
                db_path=self.db_path,
                source_root=self.source_root,
                asset_root=self.asset_root,
                dry_run=True,
            )

        replacement = create_category(self.db_path, name="其他")
        merge_category(self.db_path, int(self.category["id"]), int(replacement["id"]))
        inactive_category = self._manifest(assets=[])
        inactive_category["products"][0].pop("category")  # type: ignore[index]
        inactive_category["products"][0]["category_id"] = self.category["id"]  # type: ignore[index]
        inactive_category = self._finish_manifest(inactive_category)

        for label, manifest in (
            ("source-id", duplicate_source),
            ("keycode", duplicate_keycode),
            ("stage", invalid_stage),
            ("inactive-category", inactive_category),
        ):
            with self.subTest(label=label):
                with self.assertRaises(ManifestImportError):
                    import_product_material_manifest(
                        manifest,
                        db_path=self.db_path,
                        source_root=self.source_root,
                        asset_root=self.asset_root,
                        dry_run=True,
                    )
        self.assertEqual(self._database_counts(), (0, 0, 0))

    def test_success_imports_loose_and_pptx_media_then_replay_is_no_write(self) -> None:
        deck_path = self.source_root / "bags" / "deck.pptx"
        with zipfile.ZipFile(deck_path, "w", compression=zipfile.ZIP_DEFLATED) as archive:
            archive.writestr("ppt/media/image2.png", PNG_BYTES + b"ppt")
        ppt_content = PNG_BYTES + b"ppt"
        manifest = self._manifest(
            assets=[
                self._asset(),
                {
                    "source_item_id": "asset-002",
                    "asset_type": "image",
                    "original_name": "deck-image.png",
                    "size_bytes": len(ppt_content),
                    "sha256": hashlib.sha256(ppt_content).hexdigest(),
                    "source": {
                        "kind": "pptx_member",
                        "path": "bags/deck.pptx",
                        "member": "ppt/media/image2.png",
                    },
                },
            ]
        )
        manifest["products"][0].pop("stage")  # type: ignore[index]
        manifest = self._finish_manifest(manifest)

        imported = import_product_material_manifest(
            manifest,
            db_path=self.db_path,
            source_root=self.source_root,
            asset_root=self.asset_root,
        )

        self.assertEqual(imported["status"], "completed")
        self.assertEqual(imported["database_integrity"], {"quick_check": "ok", "foreign_key_violations": 0})
        products = list_products(self.db_path)
        assets = list_assets(self.db_path)
        self.assertEqual(len(products), 1)
        self.assertEqual(products[0]["keycode"], "BAG-001")
        self.assertEqual(products[0]["lifecycle_status"], "sampling")
        self.assertEqual(products[0]["category_id"], self.category["id"])
        self.assertEqual(products[0]["category_source"], "ai")
        self.assertEqual(len(assets), 2)
        for asset in assets:
            stored = self.asset_root / str(asset["stored_relpath"])
            self.assertTrue(stored.is_file())
            self.assertEqual(hashlib.sha256(stored.read_bytes()).hexdigest(), asset["sha256"])
        before_batches = list_import_batches(self.db_path)
        before_counts = self._database_counts()

        replay = import_product_material_manifest(
            manifest,
            db_path=self.db_path,
            source_root=self.source_root,
            asset_root=self.asset_root,
        )

        self.assertEqual(replay["status"], "idempotent_replay")
        self.assertTrue(replay["replay"])
        self.assertEqual(replay["writes_planned"], 0)
        self.assertEqual(self._database_counts(), before_counts)
        self.assertEqual(len(list_import_batches(self.db_path)), len(before_batches))

    def test_replay_fails_when_imported_product_content_was_changed(self) -> None:
        manifest = self._manifest()
        import_product_material_manifest(
            manifest,
            db_path=self.db_path,
            source_root=self.source_root,
            asset_root=self.asset_root,
        )
        product, created = upsert_product(
            self.db_path,
            keycode="BAG-001",
            name_zh="后来被修改",
        )
        self.assertFalse(created)
        self.assertEqual(product["name_zh"], "后来被修改")

        with self.assertRaisesRegex(ManifestImportError, "既有产品内容已变化"):
            import_product_material_manifest(
                manifest,
                db_path=self.db_path,
                source_root=self.source_root,
                asset_root=self.asset_root,
            )
        self.assertEqual(len(list_import_batches(self.db_path)), 1)

    def test_active_and_inactive_keycodes_both_conflict_case_insensitively(self) -> None:
        active, created = upsert_product(self.db_path, keycode="Existing-A", name_zh="active")
        self.assertTrue(created)
        inactive, created = upsert_product(self.db_path, keycode="Existing-B", name_zh="inactive")
        self.assertTrue(created)
        soft_delete_product(self.db_path, int(inactive["id"]))
        baseline = self._database_counts()

        for keycode in ("existing-a", "EXISTING-B"):
            with self.subTest(keycode=keycode):
                with self.assertRaisesRegex(ManifestImportError, "包括已停用产品"):
                    import_product_material_manifest(
                        self._manifest(keycode=keycode, source_item_id=f"source-{keycode}"),
                        db_path=self.db_path,
                        source_root=self.source_root,
                        asset_root=self.asset_root,
                        dry_run=True,
                    )
        self.assertEqual(self._database_counts(), baseline)

    def test_manifest_hash_path_symlink_and_output_gates_fail_before_writes(self) -> None:
        bad_hash = self._manifest()
        bad_hash["products"][0]["name_zh"] = "tampered"  # type: ignore[index]
        cases: list[tuple[str, dict[str, object], Path]] = [("canonical", bad_hash, self.asset_root)]

        traversal = self._manifest(assets=[self._asset(path="../outside.png")])
        cases.append(("traversal", traversal, self.asset_root))
        backslash = self._manifest(assets=[self._asset(path="bags\\one.png")])
        cases.append(("backslash", backslash, self.asset_root))
        cases.append(("output-inside-source", self._manifest(), self.source_root / "output"))

        symlink_path = self.source_root / "bags" / "link.png"
        try:
            symlink_path.symlink_to(self.loose_path)
        except OSError:
            pass
        else:
            cases.append(("symlink", self._manifest(assets=[self._asset(path="bags/link.png")]), self.asset_root))

        for label, manifest, output in cases:
            with self.subTest(label=label):
                with self.assertRaises(ManifestImportError):
                    import_product_material_manifest(
                        manifest,
                        db_path=self.db_path,
                        source_root=self.source_root,
                        asset_root=output,
                        dry_run=True,
                    )
        symlink_asset_root = self.root / "symlink-assets"
        symlink_asset_root.mkdir()
        try:
            (symlink_asset_root / "manifest-import-v1").symlink_to(self.source_root)
        except OSError:
            pass
        else:
            with self.assertRaises(ManifestImportError):
                import_product_material_manifest(
                    self._manifest(),
                    db_path=self.db_path,
                    source_root=self.source_root,
                    asset_root=symlink_asset_root,
                    dry_run=True,
                )
        self.assertEqual(self._database_counts(), (0, 0, 0))

    def test_size_and_sha_mismatch_fail_before_batch(self) -> None:
        wrong_size_asset = self._asset()
        wrong_size_asset["size_bytes"] = len(PNG_BYTES) + 1
        wrong_sha_asset = self._asset()
        wrong_sha_asset["sha256"] = "0" * 64

        for label, asset in (("size", wrong_size_asset), ("sha", wrong_sha_asset)):
            with self.subTest(label=label):
                with self.assertRaises(ManifestImportError):
                    import_product_material_manifest(
                        self._manifest(assets=[asset]),
                        db_path=self.db_path,
                        source_root=self.source_root,
                        asset_root=self.asset_root,
                        dry_run=True,
                    )
        self.assertEqual(self._database_counts(), (0, 0, 0))

    def test_pptx_traversal_duplicate_external_and_command_members_are_rejected(self) -> None:
        relationship = b"""<?xml version='1.0'?>
        <Relationships xmlns='http://schemas.openxmlformats.org/package/2006/relationships'>
          <Relationship Id='rId1' Type='x' Target='https://example.invalid/x' TargetMode='External'/>
        </Relationships>"""
        deck_specs = {
            "traversal.pptx": [("../evil.png", b"evil"), ("ppt/media/image.png", PNG_BYTES)],
            "external.pptx": [("ppt/_rels/presentation.xml.rels", relationship), ("ppt/media/image.png", PNG_BYTES)],
            "command.pptx": [("ppt/media/run.cmd", b"echo bad"), ("ppt/media/image.png", PNG_BYTES)],
        }
        for deck_name, members in deck_specs.items():
            with zipfile.ZipFile(self.source_root / deck_name, "w") as archive:
                for member_name, content in members:
                    archive.writestr(member_name, content)
        duplicate_path = self.source_root / "duplicate.pptx"
        with warnings.catch_warnings():
            warnings.simplefilter("ignore", UserWarning)
            with zipfile.ZipFile(duplicate_path, "w") as archive:
                archive.writestr("ppt/media/image.png", PNG_BYTES)
                archive.writestr("ppt/media/image.png", PNG_BYTES)

        for deck_name in [*deck_specs, "duplicate.pptx"]:
            asset = {
                "source_item_id": f"asset-{deck_name}",
                "asset_type": "image",
                "size_bytes": len(PNG_BYTES),
                "sha256": hashlib.sha256(PNG_BYTES).hexdigest(),
                "source": {
                    "kind": "pptx_member",
                    "path": deck_name,
                    "member": "ppt/media/image.png",
                },
            }
            with self.subTest(deck_name=deck_name):
                with self.assertRaises(ManifestImportError):
                    import_product_material_manifest(
                        self._manifest(assets=[asset]),
                        db_path=self.db_path,
                        source_root=self.source_root,
                        asset_root=self.asset_root,
                        dry_run=True,
                    )
        self.assertEqual(self._database_counts(), (0, 0, 0))

    def test_same_product_duplicate_type_and_hash_is_rejected(self) -> None:
        second_path = self.source_root / "bags" / "same.png"
        second_path.write_bytes(PNG_BYTES)
        assets = [
            self._asset(source_item_id="asset-001"),
            self._asset(source_item_id="asset-002", path="bags/same.png"),
        ]
        with self.assertRaisesRegex(ManifestImportError, "只能出现一次"):
            import_product_material_manifest(
                self._manifest(assets=assets),
                db_path=self.db_path,
                source_root=self.source_root,
                asset_root=self.asset_root,
                dry_run=True,
            )
        self.assertEqual(self._database_counts(), (0, 0, 0))

    def test_midway_failure_rolls_back_database_and_exact_files(self) -> None:
        second_content = PNG_BYTES + b"second"
        second_path = self.source_root / "bags" / "two.png"
        second_path.write_bytes(second_content)
        manifest = self._manifest(
            assets=[
                self._asset(source_item_id="asset-001"),
                self._asset(
                    source_item_id="asset-002",
                    path="bags/two.png",
                    content=second_content,
                ),
            ]
        )
        real_add_asset = manifest_importer.add_asset_for_import
        calls = 0

        def fail_second(*args: object, **kwargs: object) -> dict[str, object]:
            nonlocal calls
            calls += 1
            if calls == 2:
                raise RuntimeError("injected asset failure")
            return real_add_asset(*args, **kwargs)

        with mock.patch.object(manifest_importer, "add_asset_for_import", side_effect=fail_second):
            with self.assertRaisesRegex(ManifestImportError, "已回滚"):
                import_product_material_manifest(
                    manifest,
                    db_path=self.db_path,
                    source_root=self.source_root,
                    asset_root=self.asset_root,
                )

        self.assertEqual(len(list_products(self.db_path, include_inactive=True)), 0)
        self.assertEqual(len(list_assets(self.db_path)), 0)
        batches = list_import_batches(self.db_path)
        self.assertEqual(len(batches), 1)
        self.assertEqual(batches[0]["status"], "rolled_back")
        remaining_files = [
            path for path in self.asset_root.rglob("*")
            if path.is_file() and ".manifest-import-locks" not in path.parts
        ]
        self.assertEqual(remaining_files, [])
        with closing(sqlite3.connect(self.db_path)) as connection, connection:
            self.assertEqual(connection.execute("PRAGMA quick_check").fetchone()[0], "ok")
            self.assertEqual(connection.execute("PRAGMA foreign_key_check").fetchall(), [])

        retried = import_product_material_manifest(
            manifest,
            db_path=self.db_path,
            source_root=self.source_root,
            asset_root=self.asset_root,
        )
        self.assertEqual(retried["status"], "completed")
        self.assertEqual(len(list_products(self.db_path, include_inactive=True)), 1)
        self.assertEqual(len(list_assets(self.db_path)), 2)
        with closing(sqlite3.connect(self.db_path)) as connection, connection:
            history_count = int(
                connection.execute("SELECT COUNT(*) FROM product_import_item_history").fetchone()[0]
            )
        self.assertGreaterEqual(history_count, 2)

    def test_raster_content_and_mime_are_derived_from_verified_suffix(self) -> None:
        valid_asset = self._asset()
        valid_asset["original_name"] = "payload.html"
        result = import_product_material_manifest(
            self._manifest(assets=[valid_asset]),
            db_path=self.db_path,
            source_root=self.source_root,
            asset_root=self.asset_root,
        )
        self.assertEqual(result["status"], "completed")
        assets = list_assets(self.db_path)
        self.assertEqual(assets[0]["original_name"], "payload.html")
        self.assertEqual(assets[0]["mimetype"], "image/png")

        other_root = self.root / "invalid-source"
        other_root.mkdir()
        invalid_bytes = b"<html><script>alert(1)</script></html>"
        invalid_path = other_root / "fake.png"
        invalid_path.write_bytes(invalid_bytes)
        invalid_asset = {
            "source_item_id": "asset-invalid",
            "asset_type": "image",
            "original_name": "fake.png",
            "size_bytes": len(invalid_bytes),
            "sha256": hashlib.sha256(invalid_bytes).hexdigest(),
            "source": {"kind": "loose", "path": "fake.png"},
        }
        with self.assertRaisesRegex(ManifestImportError, "安全栅格图片"):
            import_product_material_manifest(
                self._manifest(
                    keycode="BAG-INVALID",
                    source_item_id="product-invalid",
                    assets=[invalid_asset],
                ),
                db_path=self.db_path,
                source_root=other_root,
                asset_root=self.root / "invalid-assets",
                dry_run=True,
            )

    def test_hard_process_exit_is_recovered_before_retry(self) -> None:
        manifest = self._manifest()
        manifest_path = self.root / "crash-manifest.json"
        manifest_path.write_text(json.dumps(manifest, ensure_ascii=False), encoding="utf-8")
        child_code = """
import os
import sys
from portal_tools.product_library import manifest_importer as mi

def die_after_file_write(*args, **kwargs):
    os._exit(77)

mi.add_asset_for_import = die_after_file_write
mi.import_product_material_manifest(
    sys.argv[1],
    db_path=sys.argv[2],
    source_root=sys.argv[3],
    asset_root=sys.argv[4],
)
"""
        crashed = subprocess.run(
            [
                sys.executable,
                "-c",
                child_code,
                str(manifest_path),
                str(self.db_path),
                str(self.source_root),
                str(self.asset_root),
            ],
            cwd=Path(__file__).resolve().parents[1],
            check=False,
            capture_output=True,
            text=True,
            timeout=10,
        )
        self.assertEqual(crashed.returncode, 77, crashed.stderr)
        batches_before = list_import_batches(self.db_path)
        self.assertEqual([batch["status"] for batch in batches_before], ["started"])
        self.assertEqual(len(list_products(self.db_path, include_inactive=True)), 1)
        self.assertEqual(len(list_assets(self.db_path)), 0)
        orphan_files = [
            path for path in self.asset_root.rglob("*")
            if path.is_file() and ".manifest-import-locks" not in path.parts
        ]
        self.assertEqual(len(orphan_files), 1)

        retried = import_product_material_manifest(
            manifest,
            db_path=self.db_path,
            source_root=self.source_root,
            asset_root=self.asset_root,
        )
        self.assertEqual(retried["status"], "completed")
        self.assertEqual(retried["recovered_batch_ids"], [int(batches_before[0]["id"])])
        self.assertEqual(len(list_products(self.db_path, include_inactive=True)), 1)
        self.assertEqual(len(list_assets(self.db_path)), 1)
        batches_after = sorted(list_import_batches(self.db_path), key=lambda item: int(item["id"]))
        self.assertEqual([batch["status"] for batch in batches_after], ["rolled_back", "completed"])

    def test_second_process_waits_for_lock_then_returns_completed_replay(self) -> None:
        manifest = self._manifest()
        manifest_path = self.root / "concurrent-manifest.json"
        ready_path = self.root / "first-owner-ready"
        manifest_path.write_text(json.dumps(manifest, ensure_ascii=False), encoding="utf-8")
        first_code = """
import json
import sys
import time
from pathlib import Path
from portal_tools.product_library import manifest_importer as mi

original_write = mi._write_asset_atomic
def delayed_write(*args, **kwargs):
    Path(sys.argv[5]).write_text("ready", encoding="utf-8")
    time.sleep(0.5)
    return original_write(*args, **kwargs)

mi._write_asset_atomic = delayed_write
result = mi.import_product_material_manifest(
    sys.argv[1], db_path=sys.argv[2], source_root=sys.argv[3], asset_root=sys.argv[4]
)
print(json.dumps(result, ensure_ascii=False))
"""
        second_code = """
import json
import sys
from portal_tools.product_library import manifest_importer as mi
result = mi.import_product_material_manifest(
    sys.argv[1], db_path=sys.argv[2], source_root=sys.argv[3], asset_root=sys.argv[4]
)
print(json.dumps(result, ensure_ascii=False))
"""
        common_args = [
            str(manifest_path),
            str(self.db_path),
            str(self.source_root),
            str(self.asset_root),
        ]
        first = subprocess.Popen(
            [sys.executable, "-c", first_code, *common_args, str(ready_path)],
            cwd=Path(__file__).resolve().parents[1],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        deadline = time.monotonic() + 5
        while not ready_path.exists() and first.poll() is None and time.monotonic() < deadline:
            time.sleep(0.02)
        self.assertTrue(ready_path.exists(), first.stderr.read() if first.stderr else "")
        second = subprocess.Popen(
            [sys.executable, "-c", second_code, *common_args],
            cwd=Path(__file__).resolve().parents[1],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        first_stdout, first_stderr = first.communicate(timeout=10)
        second_stdout, second_stderr = second.communicate(timeout=10)
        self.assertEqual(first.returncode, 0, first_stderr)
        self.assertEqual(second.returncode, 0, second_stderr)
        first_result = json.loads(first_stdout)
        second_result = json.loads(second_stdout)
        self.assertEqual(first_result["status"], "completed")
        self.assertTrue(second_result["replay"])
        self.assertEqual(second_result["status"], "idempotent_replay")
        self.assertEqual(len(list_import_batches(self.db_path)), 1)
        self.assertEqual(len(list_products(self.db_path, include_inactive=True)), 1)
        self.assertEqual(len(list_assets(self.db_path)), 1)

    def test_fresh_import_never_deletes_a_preexisting_matching_destination(self) -> None:
        manifest = self._manifest()
        prepared = manifest_importer._prepare_manifest(
            manifest,
            db_path=self.db_path,
            source_root=self.source_root,
            asset_root=self.asset_root,
        )
        prepared_asset = prepared.products[0].assets[0]
        destination = self.asset_root / prepared_asset.stored_relpath
        destination.parent.mkdir(parents=True)
        destination.write_bytes(prepared_asset.content)

        with self.assertRaisesRegex(ManifestImportError, "目标已存在"):
            import_product_material_manifest(
                manifest,
                db_path=self.db_path,
                source_root=self.source_root,
                asset_root=self.asset_root,
            )

        self.assertEqual(destination.read_bytes(), prepared_asset.content)
        self.assertEqual(self._database_counts(), (0, 0, 0))

    def test_write_race_never_deletes_an_external_matching_destination(self) -> None:
        manifest = self._manifest()
        prepared = manifest_importer._prepare_manifest(
            manifest,
            db_path=self.db_path,
            source_root=self.source_root,
            asset_root=self.asset_root,
        )
        prepared_asset = prepared.products[0].assets[0]
        destination = self.asset_root / prepared_asset.stored_relpath
        original_write = manifest_importer._write_asset_atomic

        def create_external_file_before_write(asset_root: Path, asset: object) -> Path:
            destination.parent.mkdir(parents=True, exist_ok=True)
            destination.write_bytes(prepared_asset.content)
            return original_write(asset_root, asset)

        with mock.patch.object(
            manifest_importer,
            "_write_asset_atomic",
            side_effect=create_external_file_before_write,
        ):
            with self.assertRaisesRegex(ManifestImportError, "已回滚"):
                import_product_material_manifest(
                    manifest,
                    db_path=self.db_path,
                    source_root=self.source_root,
                    asset_root=self.asset_root,
                )

        self.assertEqual(destination.read_bytes(), prepared_asset.content)
        self.assertEqual(self._database_counts(), (1, 0, 0))
        self.assertEqual(list_import_batches(self.db_path)[0]["status"], "rolled_back")

    def test_manifest_file_is_bound_to_the_id_used_for_the_lock(self) -> None:
        original = self._manifest(keycode="LOCKED-ORIGINAL")
        replacement = self._manifest(
            keycode="LOCKED-REPLACEMENT",
            source_item_id="product-replacement",
        )
        manifest_path = self.root / "mutable-manifest.json"
        manifest_path.write_text(json.dumps(original, ensure_ascii=False), encoding="utf-8")

        @contextmanager
        def replace_after_lock_validation(*_args: object, **_kwargs: object):
            manifest_path.write_text(json.dumps(replacement, ensure_ascii=False), encoding="utf-8")
            yield

        with mock.patch.object(
            manifest_importer,
            "_manifest_import_lock",
            side_effect=replace_after_lock_validation,
        ):
            result = import_product_material_manifest(
                manifest_path,
                db_path=self.db_path,
                source_root=self.source_root,
                asset_root=self.asset_root,
            )

        self.assertEqual(result["status"], "completed")
        products = list_products(self.db_path, include_inactive=True)
        self.assertEqual([product["keycode"] for product in products], ["LOCKED-ORIGINAL"])


if __name__ == "__main__":
    unittest.main()
