"""Read a number and its currency from text, in the style it was written in."""

from __future__ import annotations

import re
import unicodedata
from decimal import Decimal
from typing import Literal

# Named by example: which of dot and comma groups thousands, and which starts the decimals.
NumberStyle = Literal["1,234.56", "1.234,56"]
DOT_DECIMAL: NumberStyle = "1,234.56"
COMMA_DECIMAL: NumberStyle = "1.234,56"

_STYLES = {
    # Thousands in threes, or Indian lakh and crore groups: 1,25,000.
    DOT_DECIMAL: re.compile(r"[+-]?(?:\d{1,3}(?:,\d{3})+|\d{1,2}(?:,\d{2})+,\d{3}|\d+)?(?:\.\d+)?"),
    COMMA_DECIMAL: re.compile(r"[+-]?(?:[1-9]\d{0,2}(?:\.\d{3})+|\d+)?(?:,\d+)?"),
}
_NUMBER_LIKE = re.compile(r"[\d.,'\u2019+\-()]*\d[\d.,'\u2019+\-()]*")
_MARK = re.compile(r"(?:Rs|kr)\.|[^\d.,'\u2019+\-()]")
_ISO_CODE = re.compile(r"^[A-Z]{3}|[A-Z]{3}$")

_DOLLARS = frozenset({"USD", "CAD", "AUD", "NZD", "SGD", "HKD", "TWD", "MXN", "ARS", "CLP", "COP"})
_CURRENCIES = {
    "$": _DOLLARS,
    "US$": frozenset({"USD"}),
    "CA$": frozenset({"CAD"}),
    "C$": frozenset({"CAD"}),
    "A$": frozenset({"AUD"}),
    "NZ$": frozenset({"NZD"}),
    "S$": frozenset({"SGD"}),
    "HK$": frozenset({"HKD"}),
    "NT$": frozenset({"TWD"}),
    "MX$": frozenset({"MXN"}),
    "R$": frozenset({"BRL"}),
    "€": frozenset({"EUR"}),
    "£": frozenset({"GBP", "EGP"}),
    "₹": frozenset({"INR"}),
    "Rs": frozenset({"INR", "PKR", "LKR", "NPR", "MUR"}),
    "¥": frozenset({"JPY", "CNY"}),
    "CN¥": frozenset({"CNY"}),
    "₩": frozenset({"KRW"}),
    "₺": frozenset({"TRY"}),
    "₽": frozenset({"RUB"}),
    "₫": frozenset({"VND"}),
    "₦": frozenset({"NGN"}),
    "₱": frozenset({"PHP"}),
    "₪": frozenset({"ILS"}),
    "₴": frozenset({"UAH"}),
    "฿": frozenset({"THB"}),
    "kr": frozenset({"SEK", "NOK", "DKK", "ISK"}),
    "zł": frozenset({"PLN"}),
    "Kč": frozenset({"CZK"}),
}


def currencies(mark: str) -> frozenset[str] | None:
    """The ISO codes a code or symbol can stand for, or None when it is not known."""
    mark = mark.strip().rstrip(".")
    if mark in _CURRENCIES:
        return _CURRENCIES[mark]
    code = _ISO_CODE.search(mark)
    return frozenset({code[0]}) if code else None


def split_currency(text: str) -> tuple[str, str]:
    """`text` as (the number, its currency mark); a word that is no currency raises ValueError."""
    compact = "".join(text.split()).replace("\u2212", "-")
    mark = "".join(_MARK.findall(compact)).rstrip(".")
    unknown = _ISO_CODE.sub("", mark) if mark not in _CURRENCIES else ""
    if any(unicodedata.category(ch) != "Sc" for ch in unknown):
        raise ValueError(f"not a number: {text!r}")
    return _MARK.sub("", compact), mark


def read_number(text: str, style: NumberStyle = DOT_DECIMAL) -> Decimal:
    s = "".join(text.split()).replace("\u2212", "-")
    negative = s.startswith("(") and s.endswith(")")
    if negative:
        s = s[1:-1]
    if not any(ch.isdigit() for ch in s) or not _STYLES[style].fullmatch(s):
        raise ValueError(f"not a number: {text!r}")
    group, point = (",", ".") if style == DOT_DECIMAL else (".", ",")
    number = Decimal(s.replace(group, "").replace(point, "."))
    return -number if negative else number


def is_number_like(text: str) -> bool:
    """Whether `text` is only digits and separators, even in a style nobody reads."""
    return _NUMBER_LIKE.fullmatch("".join(text.split()).replace("\u2212", "-")) is not None


def comma_decimal_reading(text: str) -> Decimal | None:
    """The other value `text` may mean when its style is unknown: 1.250 can be 1250."""
    try:
        other = read_number(text, COMMA_DECIMAL)
    except ValueError:
        return None
    try:
        usual = read_number(text)
    except ValueError:
        return other
    # Without a set style, a comma that groups thousands is taken at its word.
    return None if "," in text or usual == other else other
