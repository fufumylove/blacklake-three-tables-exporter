"""Kingdee's observed product + YYMMDD + cumulative sequence barcode format."""

from datetime import date, datetime
import re
from zoneinfo import ZoneInfo


def shanghai_today() -> date:
    return datetime.now(ZoneInfo("Asia/Shanghai")).date()


def barcode_sequence(barcode: str, product_code: str, today: date) -> int | None:
    """Recognize current codes and legacy codes retained after renumbering.

    A known product prefix also supports sequence growth beyond four digits.
    Legacy recognition is deliberately limited to the observed 3/4 digit tails
    and alphabetic product prefixes, avoiding unrelated numeric retail codes.
    """
    tails: list[str] = []
    if product_code and barcode.startswith(product_code):
        tails.append(barcode[len(product_code):])
    elif re.match(r"^[A-Za-z]", barcode):
        tails.extend(barcode[-(6 + width):] for width in (3, 4) if len(barcode) > 6 + width)
    matches: set[int] = set()
    for tail in tails:
        if not re.fullmatch(r"\d{6}\d{3,}", tail):
            continue
        sequence = tail[6:]
        if len(sequence) > 3 and sequence.startswith("0"):
            continue
        try:
            stamped = date(2000 + int(tail[:2]), int(tail[2:4]), int(tail[4:6]))
        except ValueError:
            continue
        if date(2020, 1, 1) <= stamped <= today and int(sequence) > 0:
            matches.add(int(sequence))
    return next(iter(matches)) if len(matches) == 1 else None


def product_barcode(code: str, day: date, sequence: int) -> str:
    return f"{code}{day:%y%m%d}{sequence:03d}"
