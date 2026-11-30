"""Public, generated fixtures: no customer workbook or business identifiers.

The sizes reproduce the historical regression gates, not the source records.
All workbooks and mapping stores are created in the caller's temporary directory.
"""

from datetime import date, datetime
from pathlib import Path

from openpyxl import Workbook


def synthetic_key(number: int) -> str:
    return f"SYN-K{number:04d}"


def synthetic_vpc(number: int, pack: int = 12) -> str:
    return f"SYN-VPC{number:04d}*{pack}A"


def vendor_gate_fixture(path: Path) -> tuple[list[dict[str, str]], list[dict[str, str]]]:
    workbook = Workbook()
    worksheet = workbook.active
    worksheet.append(["Synthetic Vendor Purchase Orders"])
    headers = ["PO No.", "Customer Name", "Product Category", "PO Date", "FF Due Date",
               "Final Destination", "Keycode/ Style No.", "Total Qty"]
    worksheet.append(headers)
    quantity, remainder = divmod(121616, 92)
    for index in range(92):
        # 27 missing keys occur twice; the other 38 keys have a mapping.
        key = f"SYN-MISSING-{index % 27:02d}" if index < 54 else synthetic_key(index)
        worksheet.append([f"SYN-PO-{index % 37:02d}", "SYNTHETIC", "040 - TEST",
                          date(2026, 1, 1), date(2026, 3, 1), "AU", key,
                          quantity + (index < remainder)])
    workbook.save(path)
    workbook.close()
    return (
        [{"客户名称": "SYNTHETIC 040", "客户编码": "SYN-CUSTOMER"}],
        [{"KMART_KEYCODE": synthetic_key(index), "TARGET_KEYCODE": synthetic_vpc(index)}
         for index in range(54, 92)],
    )


def target_gate_fixture(path: Path) -> tuple[list[dict[str, str]], list[dict[str, str]]]:
    workbook = Workbook()
    workbook.properties.created = datetime(2026, 1, 1)
    worksheet = workbook.active
    headers = ["PO_NO", "PO_STATUS", "FF_DATE", "PORT_OF_LDNG", "VPC_CASE_PACK_ID",
               "KMART_KEYCODE", "ORDER_QTY", "DEPT_NO", "DEPT_NAME"]
    worksheet.append(headers)
    # 54 unchanged + 1 conflicting + 26 new source VPCs, then 8 mapping fallbacks.
    source_numbers = [*range(55), *range(600, 626), *range(55, 63)]
    quantity, remainder = divmod(62826, len(source_numbers))
    for index, number in enumerate(source_numbers):
        po_number = index % 18
        row = [f"SYN-TG-{po_number:02d}", "On Order", "01/03/2026",
               "Sihanoukville" if po_number < 5 else "Ningbo",
               synthetic_vpc(number) if index < 81 else "", synthetic_key(number),
               quantity + (index < remainder), "040", "SYNTHETIC"]
        if index == 0:
            # Exercise aggregation without changing the 89 logical rows or total.
            worksheet.append([*row[:6], 1, *row[7:]])
            row[6] -= 1
        worksheet.append(row)
    worksheet.append([None] * len(headers))
    worksheet.append(headers)
    worksheet.append(["SYN-CANCELLED", "Cancelled", "01/03/2026", "Ningbo",
                      "SYN-CANCELLED-VPC", "SYN-CANCELLED-KEY", 99999, "040", "SYNTHETIC"])
    workbook.save(path)
    workbook.close()
    return (
        [{"客户名称": "TARGET 040", "客户编码": "SYN-CUSTOMER-A"},
         {"客户名称": "TARGET 040（KH）", "客户编码": "SYN-CUSTOMER-KH"}],
        [{"KMART_KEYCODE": synthetic_key(number),
          "TARGET_KEYCODE": synthetic_vpc(number, 8 if number == 54 else 12)}
         for number in range(543)],
    )
