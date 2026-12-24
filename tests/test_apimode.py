import json
import os
import socket
import subprocess
import sys
import time
import urllib.request
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlsplit

import pytest

from voiceqa.capture import NetworkCall
from voiceqa.checks import Finding
from voiceqa.checks.apimode import (
    PathError,
    check_filter,
    check_pagination,
    check_shown,
    check_sort,
    check_totals,
    load_api,
    resolve,
    walk_pages,
)
from voiceqa.store import RunStore

SHOP = Path(__file__).resolve().parent.parent / "examples" / "shop" / "app.py"
BASE = "http://127.0.0.1:8077"

PRODUCTS: list[dict[str, Any]] = [
    {"id": i, "name": name, "category": cat, "price": price, "stock": stock}
    for i, (name, cat, price, stock) in enumerate(
        [
            ("Atlas", "books", 12.5, 3),
            ("Board", "games", 30.0, 1),
            ("chess", "games", 18.25, 0),
            ("Drill", "tools", 99.99, 7),
            ("Epic", "books", 8.0, 2),
        ],
        start=1,
    )
]


def env(data: Any) -> dict[str, Any]:
    return {"success": True, "statusCode": 200, "message": "ok", "data": data}


def call(path: str, data: Any, file: str | None = None) -> dict[str, Any]:
    stored: dict[str, Any] = {"method": "GET", "url": BASE + path, "response": {"body": env(data)}}
    if file:
        stored["file"] = file
    return stored


def page(path: str, rows: list[dict[str, Any]], total: int, size: int = 2) -> dict[str, Any]:
    number = int(parse_qs(urlsplit(path).query).get("page", ["1"])[0])
    body = {"items": rows, "page": number, "page_size": size, "total": total}
    return call(path, body | {"pages": -(-total // size)})


def statuses(findings: list[Finding]) -> list[str]:
    return [f.status for f in findings]


# resolve


def test_resolve_follows_keys_indexes_wildcards_and_selectors() -> None:
    body = env([{"category": "books", "n": 2}, {"category": "tools", "n": 5}])
    assert resolve(body, "data.1.n") == 5
    assert resolve(body, "data[category=tools].n") == 5
    assert resolve(body, "data.*.n") == [2, 5]
    assert resolve(body, "data.-1.category") == "tools"


@pytest.mark.parametrize("path", ["data.9.n", "data[category=games].n", "missing", "data.0.n.x"])
def test_resolve_reports_the_missing_part(path: str) -> None:
    with pytest.raises(PathError, match=r"data|missing"):
        resolve(env([{"category": "books", "n": 2}]), path)


# filter


def test_filter_passes_when_every_item_matches() -> None:
    books = [p for p in PRODUCTS if p["category"] == "books"]
    found = check_filter([call("/api/products?category=books&page=1&sort=name", {"items": books})])
    assert statuses(found) == ["pass"]
    assert found[0].expected == {"category": "books"}
    assert found[0].actual == 2


def test_filter_fails_on_items_outside_the_filter() -> None:
    found = check_filter([call("/api/products?category=books&page=2", {"items": PRODUCTS})])
    assert statuses(found) == ["fail"]
    assert "3 of 5 items break category=books" in found[0].message
    assert {"id": 2, "category": "games"} in found[0].actual


def test_filter_search_is_contains_and_case_insensitive() -> None:
    rows = [PRODUCTS[1], PRODUCTS[2]]
    assert statuses(check_filter([call("/api/products?q=AR", {"items": [rows[0]]})])) == ["pass"]
    found = check_filter([call("/api/products?q=board", {"items": rows})])
    assert statuses(found) == ["fail"]
    assert found[0].actual == [{"id": 3, "q": "chess games"}]


def test_filter_search_fields_and_field_mapping() -> None:
    narrowed = call("/api/products?search=boo&kind=books", {"items": [PRODUCTS[0]]})
    found = check_filter(
        [narrowed], search_fields={"search": ["category"]}, fields={"kind": "category"}
    )
    assert statuses(found) == ["pass"]
    assert found[0].expected == {"search": "boo", "kind": "books"}


def test_filter_repeated_param_is_a_set_and_values_are_normalised() -> None:
    rows = [{"id": 1, "category": "books", "active": True, "n": 2.0}]
    path = "/api/products?category=books&category=games&active=true&n=2"
    assert statuses(check_filter([call(path, {"items": rows})])) == ["pass"]


def test_filter_skips_calls_with_nothing_to_check() -> None:
    assert check_filter([call("/api/products?page=2&unknown=x", {"items": PRODUCTS})]) == []
    assert check_filter([call("/api/products?category=books", {"items": []})]) == []


def test_filter_reads_capture_calls_and_warns_on_shape() -> None:
    captured = NetworkCall(
        id=1,
        time=0.0,
        method="GET",
        url=f"{BASE}/api/products?category=tools",
        resource_type="fetch",
        tab=1,
        request_headers={},
        response_body=env({"items": [PRODUCTS[3]]}),
    )
    assert statuses(check_filter([captured])) == ["pass"]
    found = check_filter([call("/api/products?category=x", {"rows": []})])
    assert statuses(found) == ["warn"]
    assert "shape" in found[0].message


def test_filter_evidence_names_the_stored_api_files(tmp_path: Path) -> None:
    run = RunStore(tmp_path).start("api mode", "dev")
    fetched = {
        "id": 1,
        "time": 1.0,
        "method": "GET",
        "url": f"{BASE}/api/products?category=books",
        "resource_type": "fetch",
        "status": 200,
        "response_body": env({"items": PRODUCTS}),
    }
    run.add_step("open products", dispatched=1.0, calls=[fetched])
    calls = load_api(run.path)
    assert calls[0]["file"] == "api/001-get-api-products.json"
    found = check_filter(calls)
    assert found[0].status == "fail"
    assert found[0].evidence == ("api/001-get-api-products.json",)


# pagination


def test_pagination_passes_on_clean_pages() -> None:
    pages = [
        page("/api/products?page=1&page_size=2", PRODUCTS[0:2], 5),
        page("/api/products?page=2&page_size=2", PRODUCTS[2:4], 5),
        page("/api/products?page=3&page_size=2", PRODUCTS[4:5], 5),
    ]
    found = check_pagination(pages)
    assert statuses(found) == ["pass", "pass", "pass"]
    assert found[1].actual == 5


def test_pagination_catches_overlap_and_the_gap_it_leaves() -> None:
    pages = [
        page("/api/products?page=1&page_size=2", PRODUCTS[0:2], 5),
        page("/api/products?page=2&page_size=2", PRODUCTS[1:3], 5),
        page("/api/products?page=3&page_size=2", PRODUCTS[3:4], 5),
    ]
    dupes, coverage, sizes = check_pagination(pages)
    assert (dupes.status, dupes.actual) == ("fail", ["2"])
    assert (coverage.status, coverage.expected, coverage.actual) == ("fail", 5, 4)
    assert sizes.status == "pass"


def test_pagination_fails_when_the_total_changes_between_pages() -> None:
    pages = [page("/api/p?page=1", PRODUCTS[0:2], 4), page("/api/p?page=2", PRODUCTS[2:4], 5)]
    coverage = check_pagination(pages)[1]
    assert coverage.status == "fail"
    assert coverage.actual == [4, 5]


def test_pagination_fails_on_uneven_or_trailing_empty_pages() -> None:
    uneven = [page("/api/p?page=1", PRODUCTS[0:1], 3), page("/api/p?page=2", PRODUCTS[1:3], 3)]
    assert check_pagination(uneven)[2].status == "fail"
    empty = [page("/api/p?page=1", PRODUCTS[0:2], 2), page("/api/p?page=2", [], 2)]
    assert check_pagination(empty)[2].actual == [2, 0]


def test_pagination_without_total_or_ids_or_pages_warns() -> None:
    no_total = check_pagination([call("/api/p?page=1", {"results": PRODUCTS[:2]})])
    assert statuses(no_total) == ["pass", "warn", "pass"]
    no_ids = check_pagination([call("/api/p", {"items": [{"name": "x"}]})])
    assert statuses(no_ids) == ["warn"]
    assert "id_field" in no_ids[0].message
    assert statuses(check_pagination([])) == ["warn"]


def test_pagination_honours_custom_paths() -> None:
    pages = [call("/api/p", {"rows": [{"sku": "a"}, {"sku": "b"}], "meta": {"count": 2}})]
    found = check_pagination(pages, items="data.rows", total="data.meta.count", id_field="sku")
    assert statuses(found) == ["pass", "pass", "pass"]


# sort


def test_sort_ascending_and_descending_pass() -> None:
    by_price = sorted(PRODUCTS, key=lambda p: p["price"])
    asc = call("/api/products?sort=price", {"items": by_price})
    desc = call("/api/products?sort=-price", {"items": by_price[::-1]})
    found = check_sort([asc, desc])
    assert statuses(found) == ["pass", "pass"]
    assert found[1].expected == "price descending"


def test_sort_fails_and_names_the_first_break() -> None:
    found = check_sort([call("/api/products?sort=-price", {"items": PRODUCTS})])
    assert statuses(found) == ["fail"]
    assert found[0].actual == {"position": 1, "before": 12.5, "after": 30.0}


def test_sort_accepts_case_insensitive_text_order() -> None:
    names = [{"name": n} for n in ["Atlas", "board", "Chess"]]
    assert statuses(check_sort([call("/api/p?sort=name", {"items": names})])) == ["pass"]
    strict = check_sort([call("/api/p?sort=name", {"items": names})], key=lambda v: v)
    assert statuses(strict) == ["fail"]


def test_sort_field_mapping_skips_and_warnings() -> None:
    rows = [{"price": 1}, {"price": 2}]
    assert statuses(
        check_sort([call("/api/p?o=cost", {"items": rows})], param="o", fields={"cost": "price"})
    ) == ["pass"]
    assert check_sort([call("/api/p", {"items": rows})]) == []
    assert statuses(check_sort([call("/api/p?sort=stock", {"items": rows})])) == ["warn"]
    assert statuses(check_sort([call("/api/p?sort=x", {"nope": 1})])) == ["warn"]
    mixed = [{"v": 1}, {"v": "a"}]
    assert statuses(check_sort([call("/api/p?sort=v", {"items": mixed})])) == ["fail"]


# data shown


def test_shown_values_agree_with_the_api() -> None:
    shown = [
        {"id": "1", "name": "Atlas", "price": "$12.50", "stock": "3 in stock"},
        {"id": "4", "name": "drill", "price": "$99.99"},
    ]
    found = check_shown(shown, call("/api/products", {"items": PRODUCTS}, file="api/001-x.json"))
    assert found.status == "pass"
    assert found.evidence == ("api/001-x.json",)


def test_shown_catches_a_truncated_price_and_a_missing_row() -> None:
    shown = [{"id": "3", "price": "$18.20"}, {"id": "42", "name": "Ghost"}]
    found = check_shown(shown, call("/api/products", {"items": PRODUCTS}))
    assert found.status == "fail"
    assert found.actual == [
        {"id": "3", "field": "price", "screen": "$18.20", "api": 18.25},
        {"id": "42", "problem": "not in the API response"},
    ]


@pytest.mark.parametrize(
    ("price", "api", "status"),
    [
        ("₹1,25,000", 125000, "pass"),
        ("12 in stock", 12, "pass"),
        ("Total: $12.50.", 12.5, "pass"),
        ("1.250,00 €", 1250, "warn"),
        ("1.250 €", 1.25, "warn"),
        ("1.250 €", 1250, "warn"),
        ("1.250 kg", 1.25, "pass"),
        ("1.250,00 €", 999, "fail"),
        ("1,23", 123, "fail"),
    ],
)
def test_shown_reads_numbers_like_consistency(price: str, api: float, status: str) -> None:
    found = check_shown([{"price": price}], call("/api/products/1", {"data": {"price": api}}))
    assert found.status == status, found.message
    assert ("can't tell" in found.message) == (status == "warn")


def test_shown_detail_screen_and_field_mapping() -> None:
    detail = call("/api/products/1", PRODUCTS[0])
    mapped = {"Title": "name", "Cost": "price"}
    assert check_shown([{"Title": "Atlas", "Cost": "12.5"}], detail, fields=mapped).status == "pass"
    wrong = check_shown([{"Title": "Atlas"}], detail, items="data", fields={"Title": "category"})
    assert wrong.status == "fail"
    assert check_shown([{"colour": "red"}], detail).status == "fail"
    assert check_shown([{"colour": "-"}], detail).status == "pass"
    unknown = call("/api/p", {"rows": 1})
    assert check_shown([{"name": "x"}], unknown, items="data.items").status == "warn"
    assert check_shown([{"name": "x"}], call("/api/p", [1, 2])).status == "fail"


# cross-screen totals


SUMMARY = call("/api/summary", [{"category": "books", "products": 2, "stock": 5}], "api/002-s.json")
LISTED = call(
    "/api/products?category=books", {"items": PRODUCTS[0:5:4], "total": 2}, "api/003-p.json"
)


def test_totals_agree_across_screens() -> None:
    count = check_totals(SUMMARY, "data[category=books].products", LISTED, "data.total")
    assert (count.status, count.expected, count.actual) == ("pass", 2, 2)
    assert count.evidence == ("api/002-s.json", "api/003-p.json")
    stock = check_totals(SUMMARY, "data[category=books].stock", LISTED, "data.items.*.stock|sum")
    assert stock.status == "pass"
    counted = check_totals(SUMMARY, "data.0.products", LISTED, "data.items", label="books")
    assert counted.status == "pass"
    assert counted.message.startswith("totals: books")


def test_totals_disagree_and_bad_paths_warn() -> None:
    wrong = check_totals(SUMMARY, "data[category=books].products", LISTED, "data.items.*.price|sum")
    assert (wrong.status, wrong.expected, wrong.actual) == ("fail", 20.5, 2)
    assert check_totals(SUMMARY, "data.0.nope", LISTED, "data.total").status == "warn"
    assert check_totals(SUMMARY, "data.0.products|count", LISTED, "data.total").status == "warn"
    assert check_totals(SUMMARY, "data.0.category", LISTED, "data.total").status == "warn"


# walk_pages


def fake_api(total: int, size: int, envelope: dict[str, Any]) -> tuple[list[str], Any]:
    seen: list[str] = []

    async def fetch(url: str) -> Any:
        seen.append(url)
        number = int(parse_qs(urlsplit(url).query)["page"][0])
        rows = [{"id": i} for i in range((number - 1) * size, min(number * size, total))]
        return env({"items": rows, **envelope})

    return seen, fetch


async def test_walk_pages_uses_the_page_count() -> None:
    seen, fetch = fake_api(5, 2, {"pages": 3})
    calls = await walk_pages(fetch, f"{BASE}/api/products?category=books&page=9")
    assert [parse_qs(urlsplit(u).query) for u in seen][2] == {"category": ["books"], "page": ["3"]}
    assert len(calls) == 3
    assert statuses(check_pagination(calls)) == ["pass", "warn", "pass"]


async def test_walk_pages_uses_total_then_short_page_then_limit() -> None:
    _, fetch = fake_api(5, 2, {"total": 5})
    assert len(await walk_pages(fetch, f"{BASE}/api/p")) == 3
    _, fetch = fake_api(5, 2, {})
    assert len(await walk_pages(fetch, f"{BASE}/api/p")) == 3
    _, fetch = fake_api(4, 2, {})
    assert len(await walk_pages(fetch, f"{BASE}/api/p")) == 3
    _, fetch = fake_api(100, 2, {})
    assert len(await walk_pages(fetch, f"{BASE}/api/p", max_pages=4)) == 4


async def test_walk_pages_keeps_calls_a_fetch_returns() -> None:
    async def fetch(url: str) -> Any:
        return {"url": url, "response_body": env({"items": [{"id": 1}], "pages": 1}), "file": "f"}

    calls = await walk_pages(fetch, f"{BASE}/api/p", page_param="p", first=0)
    assert calls[0]["file"] == "f"
    assert calls[0]["url"].endswith("?p=0")


# live: the example shop with planted bugs


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


@contextmanager
def shop(tmp_path: Path, bug: str) -> Iterator[str]:
    port = free_port()
    proc = subprocess.Popen(
        [sys.executable, str(SHOP), "--port", str(port), "--db", str(tmp_path / "shop.db")],
        env=os.environ | {"VOICEQA_SHOP_BUG": bug},
    )
    base = f"http://127.0.0.1:{port}"
    try:
        deadline = time.monotonic() + 10
        while True:
            try:
                urllib.request.urlopen(f"{base}/api/health").close()
                break
            except OSError:
                if proc.poll() is not None or time.monotonic() > deadline:
                    raise RuntimeError("shop did not start") from None
                time.sleep(0.1)
        yield base
    finally:
        proc.terminate()
        proc.wait(timeout=5)


async def fetch_call(url: str) -> dict[str, Any]:
    with urllib.request.urlopen(url) as res:
        return {
            "method": "GET",
            "url": url,
            "status": res.status,
            "response": {"body": json.load(res)},
        }


async def audit(base: str) -> list[Finding]:
    found: list[Finding] = []
    summary = await fetch_call(f"{base}/api/summary")
    for category in ("books", "games", "tools"):
        listed = await walk_pages(
            fetch_call, f"{base}/api/products?category={category}&sort=-price"
        )
        found += check_filter(listed) + check_pagination(listed) + check_sort(listed)
        row = f"data[category={category}]"
        found.append(check_totals(summary, f"{row}.products", listed[0], "data.total"))
        whole = await fetch_call(f"{base}/api/products?category={category}&page_size=50")
        found.append(check_totals(summary, f"{row}.stock", whole, "data.items.*.stock|sum"))
    everything = await walk_pages(fetch_call, f"{base}/api/products?sort=name&q=e")
    found += check_filter(everything) + check_pagination(everything) + check_sort(everything)
    return found


@pytest.mark.live
@pytest.mark.parametrize(
    ("bug", "caught"),
    [
        ("", set()),
        ("filter", {"filter", "pagination"}),
        ("pagination", {"pagination"}),
        ("mixed-category", {"totals"}),
    ],
)
async def test_shop_bugs_are_caught_and_the_clean_shop_passes(
    tmp_path: Path, bug: str, caught: set[str]
) -> None:
    with shop(tmp_path, bug) as base:
        found = await audit(base)
    assert not [f for f in found if f.status == "warn"]
    assert {f.message.split(":")[0] for f in found if f.status == "fail"} == caught


def test_mapped_filter_field_missing_from_items_warns() -> None:
    found = check_filter(
        [call("/api/products?kind=books", {"items": PRODUCTS})], fields={"kind": "genre"}
    )
    assert statuses(found) == ["warn"]
    assert "genre" in found[0].message
