# Copyright © Michal Čihař <michal@weblate.org>
#
# SPDX-License-Identifier: GPL-3.0-or-later

"""Output helpers for the command-line interface."""

from __future__ import annotations

import json
import unicodedata
from collections import UserDict
from datetime import datetime
from typing import TYPE_CHECKING, TypeVar, overload

if TYPE_CHECKING:
    from collections.abc import Iterator, Mapping

# CSV injection mitigation: spreadsheet tools can interpret cells starting with
# these characters, or their Unicode compatibility forms, as formulas.
CSV_FORMULA_PREFIXES = ("=", "+", "-", "@")
# Check past leading controls, whitespace, marks, and unassigned characters.
# Some invisible characters are letters or symbols rather than one of those
# categories. This check only identifies a formula; it never removes content.
CSV_IGNORABLE_CATEGORIES = frozenset(
    {"Cc", "Cf", "Cn", "Cs", "Zs", "Zl", "Zp", "Mn", "Mc", "Me"}
)
CSV_IGNORABLE_CHARACTERS = frozenset("\u115f\u1160\u3164\uffa0\u2800")
TERMINAL_CONTROL_REPLACEMENTS = {
    "\a": r"\a",
    "\b": r"\b",
    "\t": r"\t",
    "\n": r"\n",
    "\v": r"\v",
    "\f": r"\f",
    "\r": r"\r",
}
TERMINAL_DEL_CODEPOINT = 0x7F
TERMINAL_C0_START = 0x00
TERMINAL_C0_END_EXCLUSIVE = 0x20
TERMINAL_C1_START = 0x80
TERMINAL_C1_END_EXCLUSIVE = 0xA0
# Unicode characters that can invisibly alter the visual ordering or identity of
# terminal text. Keep this explicit so behavior does not vary with the Unicode
# database bundled with Python.
TERMINAL_UNICODE_CONTROL_CODEPOINTS = frozenset(
    {
        0x00AD,
        0x061C,
        0x115F,
        0x1160,
        0x180E,
        0x200B,
        *range(0x200E, 0x2010),
        0x2028,
        0x2029,
        *range(0x202A, 0x202F),
        *range(0x2060, 0x2070),
        0x3164,
        0xFEFF,
        0xFFA0,
        *range(0xFFF9, 0xFFFC),
    }
)

ValueT = TypeVar("ValueT")


def csv_starts_with_formula(value: str) -> bool:
    """Detect formula signs behind leading invisible or spacing characters."""
    for char in value:
        if (
            unicodedata.category(char) in CSV_IGNORABLE_CATEGORIES
            or char in CSV_IGNORABLE_CHARACTERS
        ):
            continue
        return unicodedata.normalize("NFKC", char).startswith(CSV_FORMULA_PREFIXES)
    return False


def sorted_items(value: Mapping[str, object]) -> Iterator[tuple[str, object]]:
    """Sorted items iterator."""
    for key in sorted(value.keys()):
        yield key, value[key]


class DateTimeEncoder(json.JSONEncoder):
    """JSON encoder with datetime and UserDict support."""

    def default(self, o: object) -> object:
        """Encode datetimes and UserDict objects as JSON-compatible values."""
        if isinstance(o, datetime):
            return o.isoformat()

        if isinstance(o, UserDict):
            return dict(o.items())

        return super().default(o)


def stream_isatty(stream: object) -> bool:
    """Check whether the given stream is an interactive terminal."""
    isatty = getattr(stream, "isatty", None)
    if callable(isatty):
        return isatty()
    return False


def escape_terminal_text(value: str) -> str:
    """Render terminal control characters visibly instead of executing them."""
    escaped: list[str] = []
    for char in value:
        if char in TERMINAL_CONTROL_REPLACEMENTS:
            escaped.append(TERMINAL_CONTROL_REPLACEMENTS[char])
            continue

        code = ord(char)
        if (
            code == TERMINAL_DEL_CODEPOINT
            or TERMINAL_C0_START <= code < TERMINAL_C0_END_EXCLUSIVE
            or TERMINAL_C1_START <= code < TERMINAL_C1_END_EXCLUSIVE
        ):
            escaped.append(f"\\x{code:02x}")
            continue

        if code in TERMINAL_UNICODE_CONTROL_CODEPOINTS or "\ud800" <= char <= "\udfff":
            escaped.append(f"\\u{code:04x}")
            continue

        if "\U000e0000" <= char <= "\U000e007f":
            escaped.append(f"\\U{code:08x}")
            continue

        escaped.append(char)
    return "".join(escaped)


@overload
def format_for_stream(value: str, stream: object) -> str: ...


@overload
def format_for_stream(value: ValueT, stream: object) -> ValueT: ...


def format_for_stream(value: ValueT | str, stream: object) -> ValueT | str:
    """Format output for a stream, escaping control characters on terminals."""
    if isinstance(value, str) and stream_isatty(stream):
        return escape_terminal_text(value)
    return value
