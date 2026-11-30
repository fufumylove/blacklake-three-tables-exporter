from __future__ import annotations

import re
from pathlib import Path

from pypdf import PdfReader


def strip_empty_lines(text: str) -> str:
    return "\n".join(line for line in text.splitlines() if line.strip())


def extract_customs_number(text: str) -> str:
    match = re.search(r"海关编号[:：]?\s*(\d{18})", text)
    return match.group(1) if match else ""


def extract_contract_og(text: str) -> str:
    match = re.search(r"合同协议号[:：]?\s*(OG[\w-]+)", text)
    if match:
        return match.group(1)

    fallback = re.search(r"(OG[\w-]+)", text)
    return fallback.group(1) if fallback else ""


def extract_export_date(text: str) -> str:
    match = re.search(r"出口日期\s*[:：]?\s*(\d{8})", text)
    return match.group(1) if match else ""


def extract_page_texts_from_pdf(pdf_path: Path) -> list[str]:
    reader = PdfReader(str(pdf_path))
    return [strip_empty_lines(page.extract_text() or "") for page in reader.pages]


def split_pdf_into_declarations(pdf_path: Path) -> list[dict[str, object]]:
    declarations: list[dict[str, object]] = []
    current_pages: list[str] = []
    current_page_numbers: list[int] = []
    current_customs_no = ""

    for page_number, page_text in enumerate(extract_page_texts_from_pdf(pdf_path), start=1):
        if not page_text:
            continue

        page_customs_no = extract_customs_number(page_text)
        should_start_new = (
            bool(current_pages)
            and bool(page_customs_no)
            and bool(current_customs_no)
            and page_customs_no != current_customs_no
        )

        if should_start_new:
            declaration_text = "\n".join(current_pages)
            declarations.append(
                {
                    "page_numbers": current_page_numbers.copy(),
                    "text": declaration_text,
                    "customs_no": current_customs_no or extract_customs_number(declaration_text),
                    "contract_no": extract_contract_og(declaration_text),
                    "export_date": extract_export_date(declaration_text),
                }
            )
            current_pages = []
            current_page_numbers = []
            current_customs_no = ""

        if page_customs_no and not current_customs_no:
            current_customs_no = page_customs_no

        current_pages.append(page_text)
        current_page_numbers.append(page_number)

    if current_pages:
        declaration_text = "\n".join(current_pages)
        declarations.append(
            {
                "page_numbers": current_page_numbers.copy(),
                "text": declaration_text,
                "customs_no": current_customs_no or extract_customs_number(declaration_text),
                "contract_no": extract_contract_og(declaration_text),
                "export_date": extract_export_date(declaration_text),
            }
        )

    return declarations
