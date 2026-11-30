"""Lazy public exports for processor helpers.

Importing every processor at app startup pulls in heavy PDF/Excel libraries.
Keep the old ``from processors import ...`` API, but load each processor only
when the exported helper is first accessed.
"""

from importlib import import_module
from typing import Any


_EXPORTS = {
    "build_customs_workbook_bytes": ("customs", "build_customs_workbook_bytes"),
    "customs_output_name": ("customs", "customs_output_name"),
    "build_domestic_invoice_workbook_bytes": (
        "domestic",
        "build_domestic_invoice_workbook_bytes",
    ),
    "domestic_output_name": ("domestic", "domestic_output_name"),
    "PdfExcelOutputFile": ("pdf_to_excel", "PdfExcelOutputFile"),
    "build_pdf_to_excel_output_files": (
        "pdf_to_excel",
        "build_pdf_to_excel_output_files",
    ),
    "build_pdf_to_excel_workbook_bytes": (
        "pdf_to_excel",
        "build_pdf_to_excel_workbook_bytes",
    ),
    "pdf_to_excel_archive_name": ("pdf_to_excel", "pdf_to_excel_archive_name"),
    "pdf_to_excel_output_name": ("pdf_to_excel", "pdf_to_excel_output_name"),
    "ExcelHeaderMergeSourceReport": (
        "excel_header_merge",
        "ExcelHeaderMergeSourceReport",
    ),
    "build_excel_header_merge_workbook_bytes": (
        "excel_header_merge",
        "build_excel_header_merge_workbook_bytes",
    ),
    "should_skip_generated_workbook": (
        "excel_header_merge",
        "should_skip_generated_workbook",
    ),
    "build_label_index": ("label_splitter", "build_label_index"),
    "build_label_split_pdf_bytes": ("label_splitter", "build_label_split_pdf_bytes"),
    "resolve_label_selection": ("label_splitter", "resolve_label_selection"),
    "MARK_FILENAME_FIELD_KEYS": ("mark_tools", "MARK_FILENAME_FIELD_KEYS"),
    "MARK_FILENAME_FIELD_OPTIONS": ("mark_tools", "MARK_FILENAME_FIELD_OPTIONS"),
    "generate_cambodia_mark_files": ("mark_tools", "generate_cambodia_mark_files"),
    "generate_christmas_mark_files": ("mark_tools", "generate_christmas_mark_files"),
    "generate_standard_mark_files": ("mark_tools", "generate_standard_mark_files"),
    "generate_xmas_mark_files": ("mark_tools", "generate_xmas_mark_files"),
    "build_payment_workbook_bytes": ("pickup_payment", "build_payment_workbook_bytes"),
    "pickup_payment_output_name": ("pickup_payment", "default_output_name"),
    "extract_pickup_payment_rows_from_images": (
        "pickup_payment",
        "extract_rows_from_images",
    ),
    "SUPPLIER_MAP_HEADERS": ("purchase_inbound", "SUPPLIER_MAP_HEADERS"),
    "booking_code_from_paths": ("purchase_inbound", "booking_code_from_paths"),
    "build_purchase_inbound_workbook_bytes": (
        "purchase_inbound",
        "build_purchase_inbound_workbook_bytes",
    ),
    "default_output_name": ("purchase_inbound", "default_output_name"),
    "load_supplier_map_rows": ("purchase_inbound", "load_supplier_map_rows"),
    "prepare_purchase_inbound_context": (
        "purchase_inbound",
        "prepare_purchase_inbound_context",
    ),
    "supplier_short_conflicts": ("purchase_inbound", "supplier_short_conflicts"),
    "preview_inbound_no": ("purchase_inbound", "preview_inbound_no"),
    "save_supplier_map_rows": ("purchase_inbound", "save_supplier_map_rows"),
    "supplier_map_stats": ("purchase_inbound", "supplier_map_stats"),
    "generate_purchase_dispatch_files": (
        "purchase_dispatch",
        "generate_purchase_dispatch_files",
    ),
    "add_chinese_names_to_purchase_remarks": (
        "purchase_remark_names",
        "add_chinese_names_to_purchase_remarks",
    ),
    "split_shipment_workbook_by_supplier": (
        "purchase_supplier_split",
        "split_shipment_workbook_by_supplier",
    ),
    "SUPPLIER_ADDRESS_BOOK_HEADERS": (
        "purchase_supplier_addresses",
        "SUPPLIER_ADDRESS_BOOK_HEADERS",
    ),
    "SupplierAddressBookRow": (
        "purchase_supplier_addresses",
        "SupplierAddressBookRow",
    ),
    "fill_production_task_supplier_addresses": (
        "purchase_supplier_addresses",
        "fill_production_task_supplier_addresses",
    ),
    "load_supplier_address_rows": (
        "purchase_supplier_addresses",
        "load_supplier_address_rows",
    ),
    "save_supplier_address_rows": (
        "purchase_supplier_addresses",
        "save_supplier_address_rows",
    ),
    "supplier_address_book_stats": (
        "purchase_supplier_addresses",
        "supplier_address_book_stats",
    ),
    "update_supplier_address_book": (
        "purchase_supplier_addresses",
        "update_supplier_address_book",
    ),
    "build_translation_pdf_bytes": ("translation", "build_translation_pdf_bytes"),
    "translation_output_name": ("translation", "translation_output_name"),
    "build_checklist_spec_package": (
        "checklist_spec_agent",
        "build_checklist_spec_package",
    ),
    "build_template_knowledge": (
        "checklist_spec_agent",
        "build_template_knowledge",
    ),
    "AUDITOR_REGISTRY_HEADERS": (
        "inspection_spot_report",
        "AUDITOR_REGISTRY_HEADERS",
    ),
    "build_inspection_spot_report_workbook_bytes": (
        "inspection_spot_report",
        "build_inspection_spot_report_workbook_bytes",
    ),
    "auditor_registry_stats": ("inspection_spot_report", "auditor_registry_stats"),
    "default_auditor_registry_rows": (
        "inspection_spot_report",
        "default_auditor_registry_rows",
    ),
    "load_auditor_registry_rows": (
        "inspection_spot_report",
        "load_auditor_registry_rows",
    ),
    "save_auditor_registry_rows": (
        "inspection_spot_report",
        "save_auditor_registry_rows",
    ),
    "InspectionApplicationSourceReport": (
        "inspection_application_merge",
        "InspectionApplicationSourceReport",
    ),
    "build_inspection_application_merge_workbook_bytes": (
        "inspection_application_merge",
        "build_inspection_application_merge_workbook_bytes",
    ),
    "ExcelCompressionResult": ("excel_compressor", "ExcelCompressionResult"),
    "compress_excel_workbook": ("excel_compressor", "compress_excel_workbook"),
    "PaperGridTransferResult": (
        "paper_grid_transfer",
        "PaperGridTransferResult",
    ),
    "paper_grid_output_name": (
        "paper_grid_transfer",
        "paper_grid_output_name",
    ),
    "transfer_paper_grid_workbook": (
        "paper_grid_transfer",
        "transfer_paper_grid_workbook",
    ),
}


__all__ = list(_EXPORTS)


def __getattr__(name: str) -> Any:
    if name not in _EXPORTS:
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
    module_name, attr_name = _EXPORTS[name]
    value = getattr(import_module(f".{module_name}", __name__), attr_name)
    globals()[name] = value
    return value
