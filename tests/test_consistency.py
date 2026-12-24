"""Consistency check: formats, field maps, the evaluator, and the example shop end to end."""

import asyncio
import datetime as dt
import json
import os
import re
import socket
import sqlite3
import subprocess
import sys
import time
import urllib.request
from collections.abc import AsyncIterator, Iterator
from contextlib import asynccontextmanager, contextmanager
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest
import tomli_w

from voiceqa.checks import Finding, record
from voiceqa.checks.consistency import (
    FieldMap,
    FieldMapError,
    MappedField,
    agree,
    evaluate,
    load_field_maps,
    loads_field_map,
    normalize,
    read_screen,
    resolve,
)
from voiceqa.db import ReadOnlyDatabase
from voiceqa.store import RunStore

ROOT = Path(__file__).resolve().parent.parent
SHOP = ROOT / "examples" / "shop"

# --- formats -------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("value", "fmt", "expected"),
    [
        ("1,234.50", "number", Decimal("1234.50")),
        (" 1 234 ", "text", "1 234"),
        ("\u22125", "number", Decimal(-5)),
        ("$1,234", "currency", Decimal(1234)),
        ("₹1,25,000", "currency", Decimal(125000)),
        ("₹12,34,567.50", "currency", Decimal("1234567.50")),
        ("1,25,000", "number", Decimal(125000)),
        ("CA$12.00", "currency", Decimal("12.00")),
        ("Rs. 1,250", "currency", Decimal(1250)),
        ("$.50", "currency", Decimal("0.50")),
        ("USD 12.00", "currency", Decimal("12.00")),
        ("€5", "currency", Decimal(5)),
        ("($1,234.00)", "currency", Decimal("-1234.00")),
        ("-$5.00", "currency", Decimal("-5.00")),
        ("12.5%", "percent", Decimal("0.125")),
        (0.125, "percent", Decimal("0.125")),
        (12, "number", Decimal(12)),
        (Decimal("3.10"), "number", Decimal("3.10")),
        ("  Board   of KINGS ", "text", "board of kings"),
        (7, "text", "7"),
        (None, "number", None),
        ("   ", "currency", None),
        ("", "text", None),
        ("2026-12-03", "date", dt.datetime(2026, 12, 3)),
        ("2026-12-03T11:15:00Z", "date", dt.datetime(2026, 12, 3, 11, 15, tzinfo=dt.UTC)),
        ("Dec 3, 2026", "date", dt.datetime(2026, 12, 3)),
        (dt.date(2026, 12, 3), "date", dt.datetime(2026, 12, 3)),
        (dt.datetime(2026, 12, 3, 9), "date", dt.datetime(2026, 12, 3, 9)),
    ],
)
def test_normalize(value: Any, fmt: Any, expected: Any) -> None:
    assert normalize(value, fmt) == expected


@pytest.mark.parametrize(
    ("value", "fmt"),
    [
        ("1,23", "number"),
        ("12,00 EUR", "currency"),
        ("1,2,345", "currency"),
        ("12 items", "number"),
        ("abc", "currency"),
        ("$", "currency"),
        ("1.2.3", "number"),
        (True, "number"),
        ([1], "number"),
        (float("nan"), "number"),
        ("yesterday", "date"),
        (1_700_000_000, "date"),
    ],
)
def test_normalize_refuses_what_it_cannot_read(value: Any, fmt: Any) -> None:
    with pytest.raises(ValueError, match="not a"):
        normalize(value, fmt)


@pytest.mark.parametrize(
    ("a", "b", "fmt", "tolerance", "same"),
    [
        # percent vs fraction, and vs percentage points
        ("12.5%", 0.125, "percent", 0, True),
        ("12.5%", 12.5, "percent", 0, False),
        ("0.13%", 0.125, "percent", 0, False),
        ("12.5 %", "0.125", "percent", 0, True),
        ("13%", 0.125, "percent", 0, True),
        ("12%", 0.125, "percent", 0, True),
        ("12%", 0.126, "percent", 0, False),
        ("12.5%", 0.13, "percent", 0, False),
        ("12.5%", "12.6%", "percent", 0, False),
        ("12.5%", "12.6%", "percent", 0.001, True),
        # thousands separators and rounding to the shown precision
        ("1,234.50", 1234.5, "number", 0, True),
        ("1,234.5", "1234.50", "number", 0, True),
        ("1,234", 1234.4, "number", 0, True),
        ("1,234", 1234.6, "number", 0, False),
        ("1,23", 123, "number", 0, False),
        (0.1 + 0.2, "0.3", "number", 0, True),
        (0.1 + 0.2, Decimal("0.3"), "number", 0, True),
        (12.0, 12, "number", 0, True),
        ("12", 13, "number", 0, False),
        # currency
        ("$1,234", 1234, "currency", 0, True),
        ("$1,234", 1234.4, "currency", 0, True),
        ("$1,234", 1234.6, "currency", 0, False),
        ("$12.99", 12.99, "currency", 0, True),
        ("$12.90", 12.99, "currency", 0, False),
        ("$12.99", "12.99", "currency", 0, True),
        ("-$5.00", -5, "currency", 0, True),
        ("($5.00)", -5, "currency", 0, True),
        ("$5.00", -5, "currency", 0, False),
        ("$1.01", 1.005, "currency", 0, True),
        ("$1.00", 1.005, "currency", 0, True),
        ("$10.00", "$10.02", "currency", 0, False),
        ("$10.00", "$10.02", "currency", 0.05, True),
        ("₹125", "$125", "currency", 0, False),
        ("$125", "125 CAD", "currency", 0, True),
        ("$125", "125 EUR", "currency", 0, False),
        # dates: ISO vs shown, resolution, tolerance in seconds
        ("2026-12-03T11:15:00Z", "2026-12-03", "date", 0, True),
        ("Dec 3, 2026", "2026-12-03T11:15:00Z", "date", 0, True),
        ("December 3, 2026", "2026-12-03", "date", 0, True),
        ("3 Dec 2026", "2026-12-03", "date", 0, True),
        ("12/03/2026", "2026-12-03", "date", 0, True),
        ("03/12/2026", "2026-12-03", "date", 0, True),
        ("Dec 4, 2026", "2026-12-03T11:15:00Z", "date", 0, False),
        ("12/03/2026, 11:15 AM", "2026-12-03T11:15:42", "date", 0, True),
        ("12/03/2026, 11:16 AM", "2026-12-03T11:15:42", "date", 0, False),
        ("2026-12-03 11:15", "2026-12-03T11:15:59", "date", 0, True),
        ("2026-12-03T11:15:00", "2026-12-03T11:15:30", "date", 0, False),
        ("2026-12-03T11:15:00", "2026-12-03T11:15:30", "date", 30, True),
        (dt.date(2026, 12, 3), "2026-12-03T23:59:59", "date", 0, True),
        ("2026-12-03T10:00:00+00:00", "2026-12-03T10:00:00Z", "date", 0, True),
        ("2026-12-03T10:00:00+01:00", "2026-12-03T10:00:00Z", "date", 0, False),
        ("12/03/2026, 11:15 AM", "2026-12-03T11:15:00Z", "date", 0, True),
        # text: whitespace and case only
        ("  Board  of\nKings ", "board of kings", "text", 0, True),
        ("Books", "books", "text", 0, True),
        ("books", "tools", "text", 0, False),
        # blank and unreadable values
        (None, "", "number", 0, True),
        (None, "0", "number", 0, False),
        ("n/a", 0, "number", 0, False),
        (True, 1, "number", 0, False),
        ("12.5%", "2026-12-03", "date", 0, False),
    ],
)
def test_agree(a: Any, b: Any, fmt: Any, tolerance: float, same: bool) -> None:
    assert agree(a, b, fmt, tolerance) is same
    assert agree(b, a, fmt, tolerance) is same


def test_agree_reads_a_zoneless_screen_time_as_the_browser_local_time() -> None:
    stored = dt.datetime(2026, 12, 3, 11, 15, tzinfo=dt.UTC)
    local = stored.astimezone().replace(tzinfo=None)
    assert agree(local.strftime("%m/%d/%Y, %I:%M %p"), stored.isoformat(), "date")


# --- prices on the screen ------------------------------------------------------------------


def _price(screen: str, body: dict[str, Any], **options: Any) -> Finding:
    field = MappedField(name="Total", label="Total", api="total", format="currency", **options)
    fmap = FieldMap(name="Cart", request="GET /api/cart", fields=[field])
    (finding,) = evaluate(fmap, body, screen={"Total": screen})
    return finding


@pytest.mark.parametrize(
    ("screen", "total", "code", "options", "status", "says"),
    [
        ("₹1,25,000", 125000, "INR", {}, "pass", ""),
        ("₹125", 125, "USD", {}, "fail", "wrong currency, expected USD"),
        ("$196", 218, "USD", {}, "fail", "differ"),
        ("$125", 125, None, {}, "pass", "currency not checked"),
        ("125", 125, "USD", {}, "pass", "currency not checked"),
        ("$125", 125, "CAD", {}, "pass", ""),
        ("$125", 125, "cad", {}, "pass", ""),
        ("$100", 92, "EUR", {}, "warn", "may be converted"),
        # what the user said counts only when the API sends no currency
        ("₹125", 125, None, {"currency": "USD"}, "fail", "wrong currency"),
        ("₹125", 125, "INR", {"currency": "USD"}, "pass", ""),
        # dot and comma swapped
        ("1.250 €", 1250, "EUR", {}, "warn", "number_style"),
        ("1.250 €", 1.25, "EUR", {}, "warn", "number_style"),
        ("1.250 €", 999, "EUR", {}, "fail", "differ"),
        ("1.250,00 €", 1250, "EUR", {}, "warn", "number_style"),
        ("1.250,00 €", 999, "EUR", {}, "fail", "differ"),
        ("1.250,00 €", 1250, "EUR", {"number_style": "1.234,56"}, "pass", ""),
        ("1 250,00 €", 1250, "EUR", {"number_style": "1.234,56"}, "pass", ""),
        ("1.250 €", 1250, "EUR", {"number_style": "1.234,56"}, "pass", ""),
        ("1.250 €", 1.25, "EUR", {"number_style": "1.234,56"}, "fail", "differ"),
        ("$1.250", 1.25, "USD", {"number_style": "1,234.56"}, "pass", ""),
        ("$1,250", 1.25, "USD", {}, "fail", "differ"),
        # number-like but unreadable is unclear; words where a price belongs are a bug
        ("1'250.00 CHF", 1250, "CHF", {}, "warn", "cannot read"),
        ("1.250 €", 1250, "USD", {}, "warn", "expected USD"),
        ("$NaN", 125, "USD", {}, "fail", "differ"),
    ],
)
def test_price_on_the_screen(
    screen: str, total: float, code: str | None, options: dict[str, Any], status: str, says: str
) -> None:
    found = _price(screen, {"total": total, "currency": code}, currency_api="currency", **options)
    assert found.status == status, found.message
    assert says in found.message
    if status == "warn":
        assert "can't tell" in found.message
    if not says:
        assert "currency not checked" not in found.message


def test_a_missing_api_currency_is_reported_as_not_checked() -> None:
    found = _price("$125", {"total": 125}, currency_api="currency")
    assert (found.status, "currency not checked" in found.message) == ("pass", True)


def test_a_plain_number_with_three_decimals_still_passes() -> None:
    field = MappedField(name="Weight", label="Weight", api="weight", format="number")
    fmap = FieldMap(name="Item", request="GET /api/item", fields=[field])
    assert evaluate(fmap, {"weight": 1.25}, screen={"Weight": "1.250"})[0].status == "pass"
    assert evaluate(fmap, {"weight": 1250}, screen={"Weight": "1.250"})[0].status == "warn"


def test_each_row_is_checked_against_its_own_currency() -> None:
    field = MappedField(
        name="Price",
        selector="td",
        api="items[*].price",
        format="currency",
        currency_api="items[*].currency",
    )
    fmap = FieldMap(name="List", request="GET /api/items", fields=[field])
    body = {"items": [{"price": 5, "currency": "EUR"}, {"price": 7, "currency": "USD"}]}
    assert evaluate(fmap, body, screen={"td": ["€5", "$7"]})[0].status == "pass"
    wrong = evaluate(fmap, body, screen={"td": ["€5", "€7"]})[0]
    assert wrong.status == "fail"
    assert wrong.actual == {"items[1].price": "€7"}


def test_a_clear_failure_and_an_unclear_value_are_both_reported() -> None:
    field = MappedField(name="Price", selector="td", api="items[*]", format="currency")
    fmap = FieldMap(name="List", request="GET /api/items", fields=[field])
    found = evaluate(fmap, {"items": [5, 1250]}, screen={"td": ["€6", "€1.250"]})
    assert [f.status for f in found] == ["fail", "warn"]


# --- paths and field maps ------------------------------------------------------------------

BODY = {
    "data": {
        "id": 4,
        "items": [{"id": 1, "qty": 2, "tags": ["a"]}, {"id": 22, "qty": 1, "tags": []}],
        "total": 12.5,
    }
}


def test_resolve_fans_out_over_lists() -> None:
    assert resolve(BODY, "data.items[*].qty") == [
        ("data.items[0].qty", 2),
        ("data.items[1].qty", 1),
    ]
    assert resolve(BODY, "data.items[1].id") == [("data.items[1].id", 22)]
    assert resolve(BODY, "data.total") == [("data.total", 12.5)]
    assert resolve([{"x": 1}], "[0].x") == [("[0].x", 1)]
    assert resolve({"data": {"items": []}}, "data.items[*].qty") == []


@pytest.mark.parametrize(
    ("path", "missing"),
    [
        ("data.nope", "data.nope"),
        ("data.items[5].qty", "data.items[5]"),
        ("data.total[*]", "data.total as a list"),
        ("data.items[*].tags[0]", "data.items[1].tags[0]"),
        ("data.id.x", "data.id.x"),
    ],
)
def test_resolve_names_what_is_missing(path: str, missing: str) -> None:
    with pytest.raises(LookupError) as exc:
        resolve(BODY, path)
    assert exc.value.args[0] == missing


def test_resolve_refuses_a_bad_path() -> None:
    with pytest.raises(ValueError, match="not a path"):
        resolve(BODY, "data..items")


GOOD_MAP = """
name = "Order detail"
request = 'GET /api/orders/\\d+'
url = '#/orders/\\d+$'

[[fields]]
name = "Quantity"
selector = "[data-testid=item-qty]"
api = "data.items[*].qty"
format = "number"
sql = "SELECT qty FROM order_items WHERE order_id = :order_id ORDER BY id"
params = { order_id = "data.id" }
"""


def test_loads_a_field_map() -> None:
    fmap = loads_field_map(GOOD_MAP)
    assert fmap.fields[0].locator == "[data-testid=item-qty]"
    assert fmap.matches_request("get", "http://127.0.0.1:8077/api/orders/12?x=1")
    assert not fmap.matches_request("DELETE", "http://127.0.0.1:8077/api/orders/12")
    assert not fmap.matches_request("GET", "http://127.0.0.1:8077/api/orders")
    assert fmap.matches_screen("http://127.0.0.1:8077/#/orders/12")
    assert not fmap.matches_screen("http://127.0.0.1:8077/#/orders")
    no_screen = FieldMap(name="x", request="POST /api/orders", fields=fmap.fields)
    assert not no_screen.matches_screen("http://127.0.0.1:8077/#/cart")


@pytest.mark.parametrize(
    ("change", "problem"),
    [
        ({"label": "Qty"}, "selector or label, not both"),
        ({"selector": None, "sql": None, "params": {}}, "nothing is compared"),
        ({"sql": None}, "params without sql"),
        ({"params": {}}, "missing params ['order_id']"),
        ({"params": {"order_id": "data.id", "extra": "data.x"}}, "unused params ['extra']"),
        ({"api": "data..qty"}, "not a path"),
        ({"params": {"order_id": "data[x]"}}, "not a path"),
        ({"api": "data.total", "params": {"order_id": "data.items[*].id"}}, "needs a [*] api"),
        ({"format": "money"}, "Input should be"),
        ({"tolerance": -1}, "greater than or equal to 0"),
        ({"number_style": "european"}, "Input should be"),
        ({"format": "currency", "currency": "dollars"}, "should match pattern"),
        ({"currency": "USD"}, 'needs format = "currency"'),
        ({"currency_api": "data.currency"}, 'needs format = "currency"'),
        ({"format": "currency", "currency_api": "data..x"}, "not a path"),
        ({"colour": "red"}, "Extra inputs are not permitted"),
    ],
)
def test_field_map_errors_name_the_key(change: dict[str, Any], problem: str) -> None:
    field: dict[str, Any] = {
        "name": "Quantity",
        "selector": "[data-testid=item-qty]",
        "api": "data.items[*].qty",
        "sql": "SELECT qty FROM order_items WHERE order_id = :order_id",
        "params": {"order_id": "data.id"},
    }
    field.update(change)
    field = {k: v for k, v in field.items() if v is not None}
    with pytest.raises(FieldMapError) as exc:
        _load({"name": "x", "request": "GET /api/x", "fields": [field]})
    assert "fields[0]" in str(exc.value)
    assert problem in str(exc.value)


def _load(data: dict[str, Any]) -> FieldMap:
    return loads_field_map(tomli_w.dumps(data), "probe.toml")


@pytest.mark.parametrize(
    ("top", "problem"),
    [
        ({"request": "/api/x"}, "METHOD path-regex"),
        ({"request": "GET /api/(x"}, "is not a valid regex"),
        ({"url": "#/(x"}, "is not a valid regex"),
        ({"fields": []}, "at least 1 item"),
    ],
)
def test_field_map_top_level_errors(top: dict[str, Any], problem: str) -> None:
    field = {"name": "Total", "label": "Total", "api": "data.total"}
    data: dict[str, Any] = {"name": "x", "request": "GET /api/x", "fields": [field], **top}
    with pytest.raises(FieldMapError, match=r"probe\.toml") as exc:
        _load(data)
    assert problem in str(exc.value)


def test_field_map_toml_syntax_error() -> None:
    with pytest.raises(FieldMapError, match=r"bad\.toml: .*line 2"):
        loads_field_map('name = "x"\nfields = = 1\n', "bad.toml")


def test_load_field_maps_reports_every_bad_file(tmp_path: Path) -> None:
    folder = tmp_path / ".voiceqa" / "catalog" / "fields"
    folder.mkdir(parents=True)
    (folder / "a.toml").write_text(GOOD_MAP)
    (folder / "b.toml").write_text('name = "b"\n')
    (folder / "c.toml").write_text("= nope")
    (folder / "notes.md").write_text("not a map")
    (folder / "d.toml").mkdir()
    with pytest.raises(FieldMapError) as exc:
        load_field_maps(tmp_path)
    problems = exc.value.problems
    assert any("b.toml: request: Field required" in p for p in problems)
    assert any("c.toml" in p for p in problems)
    assert any("d.toml: cannot read" in p for p in problems)
    assert not any("a.toml" in p for p in problems)
    (folder / "b.toml").unlink()
    (folder / "c.toml").unlink()
    (folder / "d.toml").rmdir()
    assert [m.name for m in load_field_maps(tmp_path)] == ["Order detail"]
    assert load_field_maps(tmp_path / "elsewhere") == []


def test_the_shop_catalog_loads() -> None:
    maps = {m.name: m for m in load_field_maps(SHOP)}
    assert set(maps) == {"Product list", "Order detail", "Place order"}
    assert maps["Product list"].matches_screen("http://127.0.0.1:1/#/products?page=2")
    assert maps["Product list"].matches_screen("http://127.0.0.1:1/#/products")
    assert not maps["Product list"].matches_screen("http://127.0.0.1:1/#/products/3")
    assert maps["Place order"].matches_request("POST", "http://127.0.0.1:1/api/orders")


# --- evaluator -----------------------------------------------------------------------------

ORDER_MAP = """
name = "Order"
request = 'GET /api/orders/\\d+'

[[fields]]
name = "Quantity"
selector = ".qty"
api = "data.items[*].qty"
format = "number"
sql = "SELECT qty FROM order_items WHERE order_id = :order_id ORDER BY id"
params = { order_id = "data.id" }

[[fields]]
name = "Unit price"
selector = ".price"
api = "data.items[*].unit_price"
format = "currency"
sql = "SELECT unit_price_cents / 100.0 FROM order_items WHERE id = :line"
params = { line = "data.items[*].line_id" }

[[fields]]
name = "Total"
label = "Total"
api = "data.total"
format = "currency"
sql = "SELECT total_cents / 100.0 FROM orders WHERE id = :id"
params = { id = "data.id" }
"""

RESPONSE = {
    "success": True,
    "data": {
        "id": 1,
        "items": [
            {"line_id": 10, "qty": 2, "unit_price": 12.99},
            {"line_id": 11, "qty": 1, "unit_price": 1234.5},
        ],
        "total": 1260.48,
    },
}
SCREEN = {".qty": ["2", "1"], ".price": ["$12.99", "$1,234.50"], "Total": ["$1,260.48"]}
EVIDENCE = ("api/003-get-api-orders-1.json", "screenshots/002.png")


@pytest.fixture
def order_map() -> FieldMap:
    return loads_field_map(ORDER_MAP)


@pytest.fixture
def shop_db(tmp_path: Path) -> Iterator[ReadOnlyDatabase]:
    path = tmp_path / "app.db"
    conn = sqlite3.connect(path)
    with conn:
        conn.executescript(
            """
            CREATE TABLE orders (id INTEGER PRIMARY KEY, total_cents INTEGER);
            CREATE TABLE order_items (id INTEGER PRIMARY KEY, order_id INTEGER, qty INTEGER,
                                      unit_price_cents INTEGER);
            INSERT INTO orders VALUES (1, 126048);
            INSERT INTO order_items VALUES (10, 1, 2, 1299), (11, 1, 1, 123450);
            """
        )
    conn.close()
    db = ReadOnlyDatabase(f"sqlite:///{path}")
    yield db
    db.close()


def statuses(findings: list[Finding]) -> list[tuple[str, str]]:
    return [(f.status, f.message.split(":")[1].strip()) for f in findings]


def test_everything_agrees(order_map: FieldMap, shop_db: ReadOnlyDatabase) -> None:
    findings = evaluate(order_map, RESPONSE, screen=SCREEN, db=shop_db, evidence=EVIDENCE)
    assert [f.status for f in findings] == ["pass", "pass", "pass"]
    assert findings[0].message == "Order: Quantity: screen = API = database (2 values)"
    assert findings[2].message == (
        "Order: Total: screen = API = database (1 value, currency not checked)"
    )
    assert all(f.check == "consistency" and f.evidence == EVIDENCE for f in findings)


def test_screen_mismatch_names_the_value(order_map: FieldMap, shop_db: ReadOnlyDatabase) -> None:
    screen = {**SCREEN, ".price": ["$12.90", "$1,234.50"]}
    findings = evaluate(order_map, RESPONSE, screen=screen, db=shop_db, evidence=EVIDENCE)
    bad = [f for f in findings if f.status == "fail"]
    assert len(bad) == 1
    assert bad[0].message == (
        "Order: Unit price: screen and API differ in 1 of 2 "
        "(data.items[0].unit_price: API 12.99, screen '$12.90')"
    )
    assert bad[0].expected == {"data.items[0].unit_price": 12.99}
    assert bad[0].actual == {"data.items[0].unit_price": "$12.90"}
    assert bad[0].evidence == EVIDENCE


def test_database_mismatch_expects_what_is_stored(
    order_map: FieldMap, shop_db: ReadOnlyDatabase
) -> None:
    response = json.loads(json.dumps(RESPONSE))
    response["data"]["items"][0]["qty"] = 3
    screen = {**SCREEN, ".qty": ["3", "1"]}
    findings = evaluate(order_map, response, screen=screen, db=shop_db)
    bad = [f for f in findings if f.status == "fail"]
    assert len(bad) == 1
    assert "database and API differ in 1 of 2" in bad[0].message
    assert bad[0].expected == {"data.items[0].qty": 2}
    assert bad[0].actual == {"data.items[0].qty": 3}


def test_counts_must_match(order_map: FieldMap, shop_db: ReadOnlyDatabase) -> None:
    screen = {**SCREEN, ".qty": ["2"]}
    findings = evaluate(order_map, RESPONSE, screen=screen, db=shop_db)
    assert findings[0].status == "fail"
    assert findings[0].message == "Order: Quantity: the screen shows 1 values, the API has 2"
    assert (findings[0].expected, findings[0].actual) == (2, 1)

    response = json.loads(json.dumps(RESPONSE))
    response["data"]["items"].append({"line_id": 99, "qty": 1, "unit_price": 1})
    screen = {".qty": ["2", "1", "1"], ".price": ["$12.99", "$1,234.50", "$1.00"]}
    findings = evaluate(order_map, response, screen=screen, db=shop_db)
    assert findings[0].message == "Order: Quantity: the database has 2 values, the API has 3"
    # A line the database does not have reads as no value.
    assert findings[1].status == "fail"
    assert findings[1].actual == {"data.items[2].unit_price": 1}
    assert findings[1].expected == {"data.items[2].unit_price": None}


def test_single_values_need_one_element(order_map: FieldMap) -> None:
    missing = evaluate(order_map, RESPONSE, screen={**SCREEN, "Total": []})
    assert ("fail", "Total") in statuses(missing)
    assert "not on the screen (Total)" in missing[2].message
    many = evaluate(order_map, RESPONSE, screen={**SCREEN, "Total": "$1,260.48"})
    assert many[2].status == "pass"
    twice = evaluate(order_map, RESPONSE, screen={**SCREEN, "Total": ["$1", "$2"]})
    assert twice[2].status == "warn"
    assert "2 elements match 'Total'" in twice[2].message


def test_unread_locator_and_missing_api_path(order_map: FieldMap) -> None:
    screen = {k: v for k, v in SCREEN.items() if k != ".qty"}
    response = json.loads(json.dumps(RESPONSE))
    del response["data"]["total"]
    findings = evaluate(order_map, response, screen=screen)
    assert findings[0].status == "warn"
    assert findings[0].message == "Order: Quantity: not read from the screen"
    assert findings[1].status == "pass"
    assert findings[2].status == "fail"
    assert findings[2].message == "Order: Total: the API response has no data.total"
    assert findings[3].status == "warn"
    assert findings[3].message == (
        "Order: database not checked, none for this run (Quantity, Unit price)"
    )


def test_nothing_to_compare_gives_no_pass(order_map: FieldMap) -> None:
    findings = evaluate(order_map, RESPONSE)
    assert [f.status for f in findings] == ["warn"]


def test_database_problems_are_warnings(shop_db: ReadOnlyDatabase) -> None:
    fmap = loads_field_map(
        """
        name = "Order"
        request = "GET /api/orders"
        [[fields]]
        name = "Total"
        api = "data.total"
        format = "currency"
        sql = "SELECT total_cents FROM nowhere WHERE id = :id"
        params = { id = "data.id" }
        [[fields]]
        name = "Lines"
        api = "data.items[*].qty"
        format = "number"
        sql = "SELECT qty FROM order_items WHERE order_id = :id"
        params = { id = "data.items" }
        [[fields]]
        name = "Refused"
        api = "data.total"
        sql = "DELETE FROM orders WHERE id = :id"
        params = { id = "data.id" }
        [[fields]]
        name = "Doubled"
        api = "data.items[*].qty"
        sql = "SELECT qty FROM order_items WHERE order_id = :id"
        params = { id = "data.items[*].missing" }
        [[fields]]
        name = "Repeated"
        api = "data.items[*].qty"
        sql = "SELECT qty FROM order_items WHERE order_id = :id AND :line > 0"
        params = { id = "data.id", line = "data.items[*].line_id" }
        """
    )
    findings = evaluate(fmap, RESPONSE, db=shop_db)
    assert [f.status for f in findings] == ["warn"] * 5
    assert "the database was not checked" in findings[0].message
    assert "data.items is not a plain value" in findings[1].message
    assert "Only SELECT, WITH, EXPLAIN or SHOW can run" in findings[2].message
    assert "data.items[0].missing" in findings[3].message
    assert "returned 2 rows for one value" in findings[4].message


def test_fanned_param_count_must_match(shop_db: ReadOnlyDatabase) -> None:
    fmap = loads_field_map(
        """
        name = "Order"
        request = "GET /api/orders"
        [[fields]]
        name = "Price"
        api = "data.items[*].unit_price"
        sql = "SELECT unit_price_cents FROM order_items WHERE id = :line"
        params = { line = "data.lines[*]" }
        """
    )
    response = {"data": {"items": [{"unit_price": 1}], "lines": [10, 11]}}
    findings = evaluate(fmap, response, db=shop_db)
    assert findings[0].status == "warn"
    assert "data.lines[*] has 2 values, data.items[*].unit_price has 1" in findings[0].message


def test_findings_record_into_a_run(
    tmp_path: Path, order_map: FieldMap, shop_db: ReadOnlyDatabase
) -> None:
    run = RunStore(tmp_path).start("check", "dev")
    screen = {**SCREEN, "Total": ["$1,260.00"]}
    record(run, evaluate(order_map, RESPONSE, screen=screen, db=shop_db, evidence=EVIDENCE))
    checks = json.loads((run.path / "checks.json").read_text())
    assert checks[2]["status"] == "fail"
    assert checks[2]["check"].startswith("consistency: Order: Total: screen and API differ")
    assert checks[2]["evidence"] == list(EVIDENCE)


class FakeLocator:
    def __init__(self, page: "FakePage", key: str) -> None:
        self.page, self.key = page, key

    def locator(self, selector: str) -> "FakeLocator":
        return FakeLocator(self.page, f"{self.key} >> {selector}")

    async def all_inner_texts(self) -> list[str]:
        return self.page.texts.get(self.key, [])


class FakePage:
    def __init__(self, texts: dict[str, list[str]]) -> None:
        self.texts = texts

    def locator(self, selector: str) -> FakeLocator:
        return FakeLocator(self, selector)

    def get_by_text(self, text: str, exact: bool = False) -> FakeLocator:
        assert exact
        return FakeLocator(self, f"text={text}")


async def test_read_screen_reads_selectors_and_labels(order_map: FieldMap) -> None:
    page = FakePage(
        {".qty": ["2", "1"], "text=Total >> xpath=following-sibling::*[1]": ["$1,260.48"]}
    )
    texts = await read_screen(page, order_map.fields)  # type: ignore[arg-type]
    assert texts == {".qty": ["2", "1"], ".price": [], "Total": ["$1,260.48"]}


def test_mapped_field_without_locator_reads_nothing() -> None:
    spec = MappedField(name="x", api="data.x", sql="SELECT 1")
    assert spec.locator is None
    assert asyncio.run(read_screen(FakePage({}), [spec])) == {}  # type: ignore[arg-type]


# --- live: the example shop ----------------------------------------------------------------


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


@contextmanager
def _shop(tmp_path: Path, bug: str) -> Iterator[tuple[str, Path]]:
    db_path = tmp_path / f"shop-{bug or 'clean'}.db"
    port = _free_port()
    env = {**os.environ, "VOICEQA_SHOP_BUG": bug}
    proc = subprocess.Popen(
        [sys.executable, str(SHOP / "app.py"), "--port", str(port), "--db", str(db_path)],
        env=env,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.PIPE,
    )
    url = f"http://127.0.0.1:{port}"
    try:
        deadline = time.monotonic() + 10
        while True:
            try:
                with urllib.request.urlopen(f"{url}/api/health", timeout=1):
                    break
            except OSError:
                if proc.poll() is not None or time.monotonic() > deadline:
                    raise RuntimeError(f"the shop did not start on {url}") from None
                time.sleep(0.1)
        yield url, db_path
    finally:
        proc.terminate()
        proc.wait(timeout=5)


@asynccontextmanager
async def _browser() -> AsyncIterator[Any]:
    from playwright.async_api import async_playwright

    async with async_playwright() as p:
        browser = await p.chromium.launch()
        try:
            yield await browser.new_page()
        finally:
            await browser.close()


async def _screen_check(page: Any, url: str, path: str, api: str, fmap: FieldMap, db: Any) -> Any:
    # A full load every time: going to the hash the page is already on would fetch nothing.
    await page.goto("about:blank")
    async with page.expect_response(lambda r: fmap.matches_request(r.request.method, r.url)) as r:
        await page.goto(f"{url}/#{path}")
    body = await (await r.value).json()
    await page.wait_for_selector("[data-testid=spinner]", state="hidden")
    screen = await read_screen(page, fmap.fields)
    return evaluate(fmap, body, screen=screen, db=db, evidence=[api])


async def _place_order(page: Any, url: str, fmap: FieldMap, db: Any) -> list[Finding]:
    await page.goto(f"{url}/#/products")
    await page.evaluate("localStorage.setItem('shop-cart', JSON.stringify({1: 1, 22: 2}))")
    await page.goto(f"{url}/#/cart")
    await page.wait_for_selector("[data-testid=place-order]")
    async with page.expect_response(lambda r: fmap.matches_request(r.request.method, r.url)) as r:
        await page.click("[data-testid=place-order]")
    body = await (await r.value).json()
    await page.wait_for_url(re.compile(r"#/orders/\d+$"))
    return evaluate(fmap, body, db=db, evidence=["api/001-post-api-orders.json"])


def _failed(findings: list[Finding]) -> list[str]:
    return [f.message for f in findings if f.status != "pass"]


@pytest.mark.live
@pytest.mark.parametrize("bug", ["", "display", "db-write"])
async def test_shop_planted_mismatches_are_caught(tmp_path: Path, bug: str) -> None:
    maps = {m.name: m for m in load_field_maps(SHOP)}
    with _shop(tmp_path, bug) as (url, db_path):
        db = ReadOnlyDatabase(f"sqlite:///{db_path}")
        try:
            async with _browser() as page:
                products = await _screen_check(
                    page, url, "/products", "api/001.json", maps["Product list"], db
                )
                placed = await _place_order(page, url, maps["Place order"], db)
                order_id = page.url.rsplit("/", 1)[1]
                order = await _screen_check(
                    page, url, f"/orders/{order_id}", "api/002.json", maps["Order detail"], db
                )
        finally:
            db.close()

    assert len(products) == 4
    assert len(placed) == 2
    assert len(order) == 6
    if bug == "":
        assert _failed(products + placed + order) == []
    elif bug == "display":
        # Every shop price ends in 9 cents, so truncating to ten cents changes all ten.
        failed = _failed(products)
        assert len(failed) == 1
        assert failed[0].startswith("Product list: Price: screen and API differ in 10 of 10 (")
        assert products[2].evidence == ("api/001.json",)
        assert _failed(order) == [m for m in _failed(order) if "Unit price: screen and API" in m]
        assert len(_failed(order)) == 1
        assert _failed(placed) == []
    else:
        assert len(_failed(placed)) == 1
        assert "Place order: Quantity: database and API differ in 2 of 2" in _failed(placed)[0]
        assert placed[0].expected == {"data.items[0].qty": 2, "data.items[1].qty": 3}
        assert placed[0].actual == {"data.items[0].qty": 1, "data.items[1].qty": 2}
        # The order screen prices the stored quantities; the API echoes the stored totals.
        assert any("Subtotal: screen and API differ" in m for m in _failed(order))


def test_percent_points_unit() -> None:
    assert agree("12.5%", 12.5, "percent", unit="points")
    assert not agree("1250%", 12.5, "percent", unit="points")
    assert not agree("12.5%", 0.125, "percent", unit="points")
