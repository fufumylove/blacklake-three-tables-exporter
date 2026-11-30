"""Exact product aliases for the portal's explicit dual-code import format.

The sales importer writes ``KMART（TARGET）`` to Q8 ItemNo.  Some source records
append a packing note inside the parentheses (for example ``*4A``).  Matching
one of these identifiers still identifies the same product, not two products.
"""

from __future__ import annotations

from collections.abc import Mapping
import re


_CODE = r"[A-Za-z0-9][A-Za-z0-9._-]*"
_DUAL_CODE = re.compile(
    rf"^(?P<primary>{_CODE})\s*(?:"
    rf"（(?P<wide>{_CODE})(?:\*(?P<wide_pack>[1-9][0-9]*[A-Za-z]?))?）"
    rf"|\((?P<ascii>{_CODE})(?:\*(?P<ascii_pack>[1-9][0-9]*[A-Za-z]?))?\))$"
)


def _text(value: object) -> str:
    # Source product identities are strings.  Never turn a numeric cell into
    # an identifier: a float conversion may already have lost leading zeroes.
    return value.strip() if isinstance(value, str) else ""


def _dual_match(raw: str):
    match = _DUAL_CODE.fullmatch(raw)
    if match and all(re.search(r"[0-9]", value) for value in (
        match.group("primary"), match.group("wide") or match.group("ascii"),
    )):
        return match
    return None


def primary_keycode(row: Mapping[str, object]) -> str:
    """Return the leading code of a proven compound format, otherwise raw ItemNo."""

    raw = _text(row.get("ItemNo"))
    match = _dual_match(raw)
    return match.group("primary") if match else raw


def item_identifiers(row: Mapping[str, object]) -> tuple[str, ...]:
    """Return exact aliases while retaining the unmodified source product code.

    CustomerItemNo is an additional exact alias, never an automatic rewrite of
    the primary code.  Callers must check ambiguity when one alias identifies
    different primary products across records.
    """

    raw = _text(row.get("ItemNo"))
    values = [raw]
    match = _dual_match(raw)
    if match:
        primary = match.group("primary")
        secondary = match.group("wide") or match.group("ascii")
        pack = match.group("wide_pack") or match.group("ascii_pack")
        values.extend((primary, secondary))
        if pack:
            values.append(f"{secondary}*{pack}")
    values.append(_text(row.get("CustomerItemNo")))
    output, seen = [], set()
    for value in values:
        if value and value.casefold() not in seen:
            seen.add(value.casefold())
            output.append(value)
    return tuple(output)


def matches_keycode(row: Mapping[str, object], query: object) -> bool:
    """Match an entire source alias; never search descriptions or substrings."""

    target = _text(query).casefold()
    return bool(target) and any(value.casefold() == target for value in item_identifiers(row))


__all__ = ["item_identifiers", "primary_keycode", "matches_keycode"]
