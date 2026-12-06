"""Channel numbers as exact values (#1290).

A channel number is stored as text and Dispatcharr holds a float, so the same
number arrives as ``'5012'``, ``5012``, ``5012.0`` or ``'5012.0'``. A keyword
channel placed as a sub-channel holds ``'5012.1'``. Reading any of these with
``int(float(value))`` turns a sub-channel into its main channel's number, so
every comparison and every number sent goes through these helpers.
"""

from __future__ import annotations

from decimal import Decimal, InvalidOperation
from typing import Any

# One decimal digit: ``.10`` is the same number as ``.1``.
MAX_SUB_CHANNEL = 9


def parse_channel_number(value: Any) -> Decimal | None:
    """The number as an exact decimal, or None when there is none to read."""
    if value is None or value == "" or isinstance(value, bool):
        return None
    try:
        number = Decimal(str(value).strip())
    except (InvalidOperation, ValueError):
        return None
    return number if number.is_finite() else None


def format_channel_number(value: Any) -> str | None:
    """Canonical text: ``'5012'`` for a whole number, ``'5012.1'`` otherwise."""
    number = parse_channel_number(value)
    if number is None:
        return None
    if number == number.to_integral_value():
        return str(int(number))
    return format(number.normalize(), "f")


def whole_channel_number(value: Any) -> int | None:
    """The number as an int when it is whole; None for a sub-channel or no number."""
    number = parse_channel_number(value)
    if number is None or number != number.to_integral_value():
        return None
    return int(number)


def is_sub_channel_number(value: Any) -> bool:
    number = parse_channel_number(value)
    return number is not None and number != number.to_integral_value()


def sub_channel_number(parent: int, position: int) -> str:
    """``5012`` and ``1`` give ``'5012.1'``. ``position`` is 1 to 9."""
    if not 1 <= position <= MAX_SUB_CHANNEL:
        raise ValueError(f"sub-channel position {position} is outside 1-{MAX_SUB_CHANNEL}")
    return f"{int(parent)}.{position}"


def same_channel_number(left: Any, right: Any) -> bool:
    """Whether two stored or reported numbers are the same number."""
    a, b = parse_channel_number(left), parse_channel_number(right)
    return a is not None and a == b


def wire_channel_number(value: Any) -> int | float | None:
    """The number as sent in a Dispatcharr update: int when whole, else float."""
    number = parse_channel_number(value)
    if number is None:
        return None
    if number == number.to_integral_value():
        return int(number)
    return float(number)
