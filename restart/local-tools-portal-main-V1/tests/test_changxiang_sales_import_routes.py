from __future__ import annotations

import io
import tempfile
import unittest
from datetime import datetime
from pathlib import Path

from flask import Flask, send_file
from openpyxl import Workbook

from portal_tools.changxiang_sales_import.routes import (
    ChangxiangSalesImportRouteDeps,
    register_changxiang_sales_import_routes,
)
from portal_tools.changxiang_sales_import.service import (
    TARGET_PREVIEW_SESSION_KEY,
    ChangxiangSalesImportRuntimeDeps,
)
from portal_tools.changxiang_sales_import.store import load_mapping_rows


ROOT = Path(__file__).resolve().parents[1]
SEED_DIR = ROOT / "tool_library" / "data" / "changxiang_sales_import"


def _mapping_bytes(kmart: str, target: str) -> bytes:
    workbook = Workbook()
    worksheet = workbook.active
    worksheet.append(["KMART_KEYCODE", "TARGET_KEYCODE"])
    worksheet.append([kmart, target])
    buffer = io.BytesIO()
    workbook.save(buffer)
    return buffer.getvalue()


def _customer_export_bytes(customer_code: str, customer_name: str) -> bytes:
    workbook = Workbook()
    worksheet = workbook.active
    worksheet.append(["客户编码", "客户名称", "客户分类", "业务员", "禁用状态"])
    worksheet.append([customer_code, customer_name, "普通客户", "张颖春", "否"])
    buffer = io.BytesIO()
    workbook.save(buffer)
    return buffer.getvalue()


def _target_order_bytes(rows: list[tuple[str, str, str]]) -> bytes:
    workbook = Workbook()
    workbook.properties.created = datetime(2026, 8, 24, 2, 3, 31)
    worksheet = workbook.active
    worksheet.append(
        [
            "PO_NO",
            "PO_STATUS",
            "FF_DATE",
            "PORT_OF_LDNG",
            "VPC_CASE_PACK_ID",
            "KMART_KEYCODE",
            "ORDER_QTY",
            "DEPT_NO",
            "DEPT_NAME",
        ]
    )
    for po_number, kmart_keycode, target_keycode in rows:
        worksheet.append(
            [
                po_number,
                "On Order",
                "31/10/2026",
                "Ningbo",
                target_keycode,
                kmart_keycode,
                12,
                "040",
                "DINING",
            ]
        )
    buffer = io.BytesIO()
    workbook.save(buffer)
    return buffer.getvalue()


class ChangxiangSalesImportRouteTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temporary = tempfile.TemporaryDirectory(prefix="changxiang-sales-route-")
        self.runtime = ChangxiangSalesImportRuntimeDeps(
            state_dir=Path(self.temporary.name),
            seed_dir=SEED_DIR,
        )
        self.events: list[dict[str, object]] = []
        app = Flask(__name__)
        app.secret_key = "changxiang-sales-route-test-key"
        app.testing = True

        @app.get("/tools/<tool_id>", endpoint="tool_page")
        def tool_page(tool_id: str):
            return tool_id

        def save_upload(upload, target_dir: Path, label: str) -> Path:
            if not upload or not upload.filename:
                raise ValueError(f"请先选择{label}。")
            target_dir.mkdir(parents=True, exist_ok=True)
            path = target_dir / Path(upload.filename).name
            upload.save(path)
            return path

        def send_bytes(payload: bytes, *, download_name: str, mimetype: str, metadata=None):
            return send_file(
                io.BytesIO(payload),
                as_attachment=True,
                download_name=download_name,
                mimetype=mimetype,
            )

        register_changxiang_sales_import_routes(
            app,
            ChangxiangSalesImportRouteDeps(
                runtime=self.runtime,
                tool_map={
                    "changxiang_sales_import": {"name": "畅想销售合同导入"},
                    "changxiang_customer_map": {"name": "客户信息维护"},
                    "changxiang_target_map": {"name": "Target 编号维护"},
                },
                set_audit_context=lambda **kwargs: None,
                save_uploaded_workbook=save_upload,
                record_tool_run_event=lambda **kwargs: self.events.append(kwargs),
                send_archived_bytes=send_bytes,
            ),
        )
        self.app = app
        self.client = app.test_client()

    def tearDown(self) -> None:
        self.temporary.cleanup()

    def test_changed_target_requires_matching_preview_before_overwrite(self) -> None:
        original_rows = {row["KMART_KEYCODE"]: row for row in load_mapping_rows(self.runtime.target_spec)}
        self.assertEqual(original_rows["41406281"]["TARGET_KEYCODE"], "68741839*6A")
        payload = _mapping_bytes("41406281", "NEW-TARGET")

        preview_response = self.client.post(
            "/run/changxiang-sales-import/target-map/update",
            data={"target_file": (io.BytesIO(payload), "target-update.xlsx")},
            content_type="multipart/form-data",
        )
        self.assertEqual(preview_response.status_code, 302)
        rows_after_preview = {row["KMART_KEYCODE"]: row for row in load_mapping_rows(self.runtime.target_spec)}
        self.assertEqual(rows_after_preview["41406281"]["TARGET_KEYCODE"], "68741839*6A")
        with self.client.session_transaction() as session:
            preview = session[TARGET_PREVIEW_SESSION_KEY]
            self.assertEqual(preview["changed_count"], 1)
            self.assertTrue(preview["requires_confirmation"])

        wrong_payload = _mapping_bytes("41406281", "DIFFERENT-TARGET")
        mismatch_response = self.client.post(
            "/run/changxiang-sales-import/target-map/update",
            data={
                "target_file": (io.BytesIO(wrong_payload), "target-update.xlsx"),
                "confirm_changes": "1",
            },
            content_type="multipart/form-data",
        )
        self.assertEqual(mismatch_response.status_code, 302)
        rows_after_mismatch = {row["KMART_KEYCODE"]: row for row in load_mapping_rows(self.runtime.target_spec)}
        self.assertEqual(rows_after_mismatch["41406281"]["TARGET_KEYCODE"], "68741839*6A")

        # The mismatch created a new preview, so preview the intended payload
        # once more before confirming that exact file.
        self.client.post(
            "/run/changxiang-sales-import/target-map/update",
            data={"target_file": (io.BytesIO(payload), "target-update.xlsx")},
            content_type="multipart/form-data",
        )
        confirm_response = self.client.post(
            "/run/changxiang-sales-import/target-map/update",
            data={
                "target_file": (io.BytesIO(payload), "target-update.xlsx"),
                "confirm_changes": "1",
            },
            content_type="multipart/form-data",
        )
        self.assertEqual(confirm_response.status_code, 302)
        final_rows = {row["KMART_KEYCODE"]: row for row in load_mapping_rows(self.runtime.target_spec)}
        self.assertEqual(final_rows["41406281"]["TARGET_KEYCODE"], "NEW-TARGET")
        self.assertEqual(len(final_rows), 543)
        self.assertTrue(any((self.runtime.state_dir / "backups" / "target").glob("*.xlsx")))
        with self.client.session_transaction() as session:
            self.assertNotIn(TARGET_PREVIEW_SESSION_KEY, session)

    def test_q8_customer_export_adds_customer_without_contact_or_confirmation(self) -> None:
        payload = _customer_export_bytes("CST999", "TEST CUSTOMER")

        response = self.client.post(
            "/run/changxiang-sales-import/customer-map/update",
            data={"customer_file": (io.BytesIO(payload), "customer-export.xlsx")},
            content_type="multipart/form-data",
        )

        self.assertEqual(response.status_code, 302)
        rows = {row["客户名称"]: row for row in load_mapping_rows(self.runtime.customer_spec)}
        self.assertEqual(rows["TEST CUSTOMER"]["客户编码"], "CST999")
        self.assertEqual(len(rows), 51)
        self.assertTrue(any((self.runtime.state_dir / "backups" / "customer").glob("*.xlsx")))
        self.assertEqual(self.events[-1]["metadata"]["added_count"], 1)
        self.assertEqual(self.events[-1]["metadata"]["changed_count"], 0)

    def test_target_order_upload_appends_only_missing_unambiguous_mappings(self) -> None:
        existing_target = "68741839*6A"
        payload = _target_order_bytes(
            [
                ("PO-AUTO-1", "AUTO-KMART-1", "AUTO-TARGET-1"),
                ("PO-AUTO-2", "41406281", "DIFFERENT-TARGET"),
                ("PO-AUTO-3", "AUTO-KMART-2", existing_target),
            ]
        )

        response = self.client.post(
            "/run/changxiang-sales-import/stage-one",
            data={"source_file": (io.BytesIO(payload), "target-order.xlsx")},
            content_type="multipart/form-data",
        )

        self.assertEqual(response.status_code, 200)
        self.assertIn("attachment", response.headers.get("Content-Disposition", ""))
        rows = {row["KMART_KEYCODE"]: row for row in load_mapping_rows(self.runtime.target_spec)}
        self.assertEqual(rows["AUTO-KMART-1"]["TARGET_KEYCODE"], "AUTO-TARGET-1")
        self.assertNotIn("AUTO-KMART-2", rows)
        self.assertEqual(rows["41406281"]["TARGET_KEYCODE"], existing_target)
        backups = list((self.runtime.state_dir / "backups" / "target").glob("*.xlsx"))
        self.assertEqual(len(backups), 1)
        metadata = self.events[-1]["metadata"]
        self.assertEqual(metadata["source_format"], "target_lynx_po_extract")
        self.assertEqual(metadata["target_mapping_incoming_count"], 3)
        self.assertEqual(metadata["target_mapping_added_count"], 1)
        self.assertEqual(metadata["target_mapping_unchanged_count"], 0)
        self.assertEqual(metadata["target_mapping_conflict_count"], 2)
        with self.client.session_transaction() as session:
            notice = session["changxiang_sales_import_notice"]
            self.assertEqual(notice["kind"], "target_auto_update")
            self.assertEqual(notice["added_count"], 1)
            self.assertEqual(notice["conflict_count"], 2)

        repeated_response = self.client.post(
            "/run/changxiang-sales-import/stage-one",
            data={"source_file": (io.BytesIO(payload), "target-order.xlsx")},
            content_type="multipart/form-data",
        )

        self.assertEqual(repeated_response.status_code, 200)
        self.assertEqual(len(list((self.runtime.state_dir / "backups" / "target").glob("*.xlsx"))), 1)
        repeated_metadata = self.events[-1]["metadata"]
        self.assertEqual(repeated_metadata["target_mapping_added_count"], 0)
        self.assertEqual(repeated_metadata["target_mapping_unchanged_count"], 1)
        self.assertEqual(repeated_metadata["target_mapping_conflict_count"], 2)


if __name__ == "__main__":
    unittest.main()
