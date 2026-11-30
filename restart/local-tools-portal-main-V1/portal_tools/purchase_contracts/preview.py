from __future__ import annotations

import fcntl
import hashlib
import os
import tempfile
from pathlib import Path

from .layout import compact_contract


def verified_content(source, expected_hash):
    content=Path(source).read_bytes()
    if hashlib.sha256(content).hexdigest()!=expected_hash:
        raise ValueError('合同文件校验不一致，请联系管理员。')
    return content


def contract_excel(source, expected_hash):
    return compact_contract(verified_content(source, expected_hash))


def preview_pdf(root, source, expected_hash):
    content=verified_content(source, expected_hash)
    return workbook_pdf(root, content, expected_hash, contract_layout=True)


def workbook_pdf(root, content, expected_hash, *, contract_layout=False):
    cache=Path(root)/'pdf_previews';cache.mkdir(exist_ok=True)
    target=cache/(expected_hash+('-v3.pdf' if contract_layout else '-workbook-v1.pdf'))
    with (cache/(expected_hash+'.lock')).open('a') as lock:
        fcntl.flock(lock,fcntl.LOCK_EX)
        if target.is_file() and target.read_bytes().startswith(b'%PDF-'):return target
        from processors.purchase_dispatch import convert_office_file_to_pdf
        with tempfile.TemporaryDirectory(prefix='convert-',dir=cache) as temp:
            work=Path(temp);xlsx=work/'contract.xlsx';xlsx.write_bytes(compact_contract(content) if contract_layout else content)
            pdf=convert_office_file_to_pdf(xlsx,work)
            os.replace(pdf,target)
    return target
