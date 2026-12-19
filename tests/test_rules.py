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

import pytest

from voiceqa.checks import Finding
from voiceqa.checks.apimode import load_api
from voiceqa.checks.rules import (
    GENERIC_RULES,
    RULES_DIR,
    Rule,
    RuleError,
    evaluate,
    load_rules,
    loads_rules,
)
from voiceqa.store import RunStore

ROOT = Path(__file__).resolve().parent.parent
SHOP_DIR = ROOT / "examples" / "shop"
BASE = "http://127.0.0.1:8077"

PRODUCTS: list[dict[str, Any]] = [
    {"id": 1, "name": "Atlas", "category": "books", "price": 12.5},
    {"id": 2, "name": "Epic", "category": "books", "price": 8.0},
]


def env(data: Any) -> dict[str, Any]:
    return {"success": True, "statusCode": 200, "message": "ok", "data": data}


def call(path: str, data: Any, status: int = 200, method: str = "GET") -> dict[str, Any]:
    return {
        "method": method,
        "url": BASE + path,
        "status": status,
        "response": {"body": env(data)},
        "file": f"api/{path.strip('/').replace('/', '-').split('?')[0]}.json",
    }


def listing(path: str, items: list[dict[str, Any]], total: int | None = None) -> dict[str, Any]:
    return call(path, {"items": items, "total": len(items) if total is None else total})


def rule(text: str) -> Rule:
    return loads_rules(text).rules[0]


def accepted(check: str, scope: str = "GET /api/products", extra: str = "") -> Rule:
    return rule(
        f"""
[[rules]]
id = "r"
statement = "s"
status = "accepted"
scope = '{scope}'
{extra}
[rules.check]
{check}
"""
    )


def statuses(findings: list[Finding]) -> list[str]:
    return [f.status for f in findings]


# loading


def test_loads_a_rule_with_defaults() -> None:
    parsed = rule('[[rules]]\nid = "ids"\nstatement = "s"\ncheck = {type = "unique", path = "x"}')
    assert parsed.status == "proposed"
    assert parsed.scope is None
    assert parsed.check.type == "unique"


UNIQUE_CHECK = 'check = {type = "unique", path = "x"}'


@pytest.mark.parametrize(
    ("text", "where"),
    [
        (f'id = "Bad Id"\nstatement = "s"\n{UNIQUE_CHECK}', "rules[0].id"),
        (f'id = "a"\nstatement = ""\n{UNIQUE_CHECK}', "rules[0].statement"),
        (f'id = "a"\nstatement = "s"\nstatus = "maybe"\n{UNIQUE_CHECK}', "rules[0].status"),
        (f'id = "a"\nstatement = "s"\nscope = "products"\n{UNIQUE_CHECK}', "rules[0].scope"),
        (f'id = "a"\nstatement = "s"\nscope = "GET /api/(["\n{UNIQUE_CHECK}', "rules[0].scope"),
        ('check = {type = "unique", path = "a b"}', "rules[0].check.unique.path"),
        ('check = {type = "nope", path = "x"}', "rules[0].check"),
        ('check = {type = "equals", path = "x"}', "rules[0].check.equals"),
        ('check = {type = "subset", path = "x"}', "rules[0].check.subset"),
        ('check = {type = "range", path = "x"}', "rules[0].check.range"),
        ('check = {type = "range", keys = "(", min = 0}', "rules[0].check.range.keys"),
        (
            'check = {type = "cross_total", path = "x|avg", other_path = "y"}',
            "rules[0].check.cross_total.path",
        ),
        ('check = {type = "forbidden"}', "rules[0].check.forbidden"),
        ('check = {type = "unique", path = "x", extra = 1}', "rules[0].check.unique.extra"),
    ],
)
def test_loading_errors_name_the_key_path(text: str, where: str) -> None:
    if not text.startswith("id"):
        text = f'id = "a"\nstatement = "s"\n{text}'
    with pytest.raises(RuleError) as caught:
        loads_rules(f"[[rules]]\n{text}", "shop.toml")
    assert any(p.startswith(f"shop.toml: {where}") for p in caught.value.problems), caught.value


def test_toml_syntax_error_names_the_file() -> None:
    with pytest.raises(RuleError, match=r"^bad.toml: "):
        loads_rules("[[rules]\n", "bad.toml")


def write_rules(project: Path, name: str, text: str) -> None:
    folder = project / RULES_DIR
    folder.mkdir(parents=True, exist_ok=True)
    (folder / name).write_text(text)


UNIQUE = 'statement = "s"\ncheck = {{type = "unique", path = "x"}}\nid = "{}"\n'


def test_duplicate_ids_across_files_are_refused(tmp_path: Path) -> None:
    write_rules(tmp_path, "a.toml", "[[rules]]\n" + UNIQUE.format("ids"))
    write_rules(tmp_path, "b.toml", "[[rules]]\n" + UNIQUE.format("ids"))
    with pytest.raises(RuleError) as caught:
        load_rules(tmp_path)
    [problem] = caught.value.problems
    assert problem.endswith(
        "b.toml: rules[0].id: 'ids' is already used at "
        + f"{tmp_path / RULES_DIR / 'a.toml'}: rules[0]"
    )


def test_duplicate_ids_in_one_file_and_generic_ids_are_refused(tmp_path: Path) -> None:
    text = "".join(f"[[rules]]\n{UNIQUE.format(i)}" for i in ("ids", "ids", "generic-ids-unique"))
    write_rules(tmp_path, "a.toml", text)
    with pytest.raises(RuleError) as caught:
        load_rules(tmp_path)
    assert [p.split(": ", 1)[1] for p in caught.value.problems] == [
        "rules[1].id: 'ids' is already used at " + f"{tmp_path / RULES_DIR / 'a.toml'}: rules[0]",
        "rules[2].id: 'generic-ids-unique' is a generic rule; disable it instead",
    ]


def test_all_files_report_together(tmp_path: Path) -> None:
    write_rules(tmp_path, "a.toml", "[[rules]\n")
    write_rules(tmp_path, "b.toml", 'disable = ["nope"]\n')
    with pytest.raises(RuleError) as caught:
        load_rules(tmp_path)
    assert len(caught.value.problems) == 2
    assert "disable[0]: 'nope' is not a generic rule" in caught.value.problems[1]


def test_generic_rules_on_by_default_and_disabled_per_project(tmp_path: Path) -> None:
    assert [r.id for r in load_rules(tmp_path)] == [r.id for r in GENERIC_RULES]
    assert load_rules(tmp_path, generic=False) == []
    write_rules(
        tmp_path, "a.toml", 'disable = ["generic-no-secrets"]\n[[rules]]\n' + UNIQUE.format("mine")
    )
    ids = [r.id for r in load_rules(tmp_path)]
    assert ids[0] == "mine"
    assert "generic-no-secrets" not in ids
    assert len(ids) == len(GENERIC_RULES)


def test_generic_rules_start_accepted() -> None:
    assert {r.status for r in GENERIC_RULES} == {"accepted"}


def test_shop_rules_load_and_are_accepted() -> None:
    shop = load_rules(SHOP_DIR, generic=False)
    assert [r.id for r in shop] == [
        "categories-never-mix",
        "summary-counts-match-list",
        "order-totals-non-negative",
    ]
    assert {r.status for r in shop} == {"accepted"}


# scope


def test_rule_matching_no_call_yields_nothing() -> None:
    r = accepted('type = "unique"\npath = "data.items[*].id"', scope="GET /api/orders")
    assert evaluate([r], [listing("/api/products", PRODUCTS)]) == []


def test_scope_params_and_method() -> None:
    r = accepted(
        'type = "equals"\npath = "data.items[*].category"\nvalue = "tools"',
        extra='with_params = ["category"]\nwithout_params = ["q"]',
    )
    calls = [
        listing("/api/products", PRODUCTS),
        listing("/api/products?category=books&q=a", PRODUCTS),
        call("/api/products?category=books", PRODUCTS, method="POST"),
    ]
    assert evaluate([r], calls) == []


def test_error_responses_are_not_checked_for_data() -> None:
    r = accepted('type = "unique"\npath = "data.items[*].id"')
    assert evaluate([r], [call("/api/products", None, status=400)]) == []


# unique


def test_unique_passes_and_fails() -> None:
    r = accepted('type = "unique"\npath = "data.items[*].id"')
    [ok] = evaluate([r], [listing("/api/products", PRODUCTS)])
    assert ok.status == "pass"
    assert ok.check == "rules"
    assert ok.expected == "s"
    assert ok.evidence == ("api/api-products.json",)
    [bad] = evaluate([r], [listing("/api/products", [*PRODUCTS, PRODUCTS[0]])])
    assert bad.status == "fail"
    assert "1 values repeat: ['1']" in bad.message


# equals


def test_equals_param_pass_and_fail() -> None:
    r = accepted('type = "equals"\npath = "data.items[*].category"\nparam = "category"')
    clean = listing("/api/products?category=books", PRODUCTS)
    mixed = listing("/api/products?category=books", [*PRODUCTS, {"id": 3, "category": "tools"}])
    assert statuses(evaluate([r], [clean])) == ["pass"]
    [bad] = evaluate([r], [clean, mixed])
    assert bad.status == "fail"
    assert "1 of 2 calls break it" in bad.message
    assert "1 of 3 values are not 'books': ['tools']" in bad.message


def test_equals_skips_calls_without_the_param() -> None:
    r = accepted('type = "equals"\npath = "data.items[*].category"\nparam = "category"')
    assert evaluate([r], [listing("/api/products", PRODUCTS)]) == []


def test_equals_constant() -> None:
    r = accepted('type = "equals"\npath = "success"\nvalue = true')
    assert statuses(evaluate([r], [listing("/api/products", PRODUCTS)])) == ["pass"]


def test_missing_path_warns() -> None:
    r = accepted('type = "equals"\npath = "data.rows[*].category"\nvalue = "books"')
    [found] = evaluate([r], [listing("/api/products", PRODUCTS)])
    assert found.status == "warn"
    assert "could not be checked" in found.message


# subset and same_set


def test_subset_against_values() -> None:
    r = accepted('type = "subset"\npath = "data.items[*].category"\nvalues = ["books", "games"]')
    assert statuses(evaluate([r], [listing("/api/products", PRODUCTS)])) == ["pass"]
    tools = listing("/api/products", [{"id": 9, "category": "tools"}])
    [bad] = evaluate([r], [tools])
    assert bad.status == "fail"
    assert "not allowed: ['tools']" in bad.message


SAME_SET = """type = "same_set"
path = "data[*].category"
other = 'GET /api/config'
other_path = "data.categories"
"""


def test_same_set_against_another_response() -> None:
    r = accepted(SAME_SET, scope="GET /api/summary")
    config = call("/api/config", {"categories": ["books", "games"]})
    good = call("/api/summary", [{"category": "books"}, {"category": "games"}])
    [ok] = evaluate([r], [config, good])
    assert ok.status == "pass"
    short = call("/api/summary", [{"category": "books"}, {"category": "toys"}])
    [bad] = evaluate([r], [config, short])
    assert bad.status == "fail"
    assert "not allowed: ['toys']" in str(bad.actual)
    assert "missing: ['games']" in str(bad.actual)
    assert bad.evidence == ("api/api-summary.json", "api/api-config.json")


def test_other_response_missing_warns() -> None:
    r = accepted(SAME_SET, scope="GET /api/summary")
    [found] = evaluate([r], [call("/api/summary", [{"category": "books"}])])
    assert found.status == "warn"
    assert "no GET /api/config response in the run" in found.message


# range


def test_range_on_a_path() -> None:
    r = accepted('type = "range"\npath = "data.items[*].price"\nmin = 0\nmax = 100')
    assert statuses(evaluate([r], [listing("/api/products", PRODUCTS)])) == ["pass"]
    pricey: list[dict[str, Any]] = [
        {"id": 1, "price": -1},
        {"id": 2, "price": 101},
        {"id": 3, "price": "x"},
    ]
    [bad] = evaluate([r], [listing("/api/products", pricey)])
    assert bad.actual[0]["problems"] == [
        "data.items[*].price is -1, below 0",
        "data.items[*].price is 101, above 100",
        "data.items[*].price: 'x' is not a number",
    ]


def test_range_on_key_names_matches_words() -> None:
    r = accepted('type = "range"\nkeys = "total|price"\nmin = 0', scope="GET /api/orders/\\d+")
    order = {"subtotal": 5, "lineTotal": -2, "items": [{"unit_price": -1.5, "account": -3}]}
    [bad] = evaluate([r], [call("/api/orders/1", order)])
    assert bad.actual[0]["problems"] == [
        "data.lineTotal is -2, below 0",
        "data.items[0].unit_price is -1.5, below 0",
    ]


# cross_total


SUMMARY_RULE = """type = "cross_total"
path = "data.total"
other = 'GET /api/summary'
other_path = "data[category={category}].products"
"""


def test_cross_total_between_responses() -> None:
    r = accepted(SUMMARY_RULE)
    summary = call("/api/summary", [{"category": "books", "products": 2}])
    [ok] = evaluate([r], [summary, listing("/api/products?category=books", PRODUCTS)])
    assert ok.status == "pass"
    mixed = call("/api/summary", [{"category": "books", "products": 3}])
    [bad] = evaluate([r], [mixed, listing("/api/products?category=books", PRODUCTS)])
    assert bad.status == "fail"
    assert "data.total is 2, data[category=books].products is 3; expected ==" in bad.message


def test_cross_total_same_response_with_sum_and_op() -> None:
    r = accepted(
        'type = "cross_total"\npath = "data.total"\nop = "<="\n'
        'other_path = "data.items[*].price|sum"'
    )
    assert statuses(evaluate([r], [listing("/api/products", PRODUCTS, total=20)])) == ["pass"]
    assert statuses(evaluate([r], [listing("/api/products", PRODUCTS, total=21)])) == ["fail"]


# forbidden


def test_forbidden_path_key_and_pattern() -> None:
    r = accepted('type = "forbidden"\npath = "data.items[*].tenant_id"')
    assert statuses(evaluate([r], [listing("/api/products", PRODUCTS)])) == ["pass"]
    leaked: list[dict[str, Any]] = [*PRODUCTS, {"id": 3, "tenant_id": "t-other"}]
    assert statuses(evaluate([r], [listing("/api/products", leaked)])) == ["fail"]

    by_key = accepted('type = "forbidden"\nkey = "tenant"')
    [bad] = evaluate([by_key], [listing("/api/products", leaked)])
    assert bad.actual[0]["problems"] == ["key data.items[2].tenant_id matches 'tenant'"]

    by_value = accepted('type = "forbidden"\npattern = "^t-other$"')
    [bad] = evaluate([by_value], [listing("/api/products", leaked)])
    assert bad.actual[0]["problems"] == ["data.items[2].tenant_id matches '^t-other$'"]


# proposed rules


@pytest.mark.parametrize("bad", [True, False])
def test_proposed_rule_never_fails(bad: bool) -> None:
    r = rule(
        '[[rules]]\nid = "r"\nstatement = "s"\n'
        'check = {type = "equals", path = "data.items[*].category", value = "tools"}'
    )
    items = PRODUCTS if bad else [{"id": 1, "category": "tools"}]
    [found] = evaluate([r], [listing("/api/products", items)])
    assert found.status == ("warn" if bad else "pass")
    assert found.message.startswith("proposed: r: ")


def test_proposed_generic_variants_never_fail() -> None:
    proposed = [g.model_copy(update={"status": "proposed"}) for g in GENERIC_RULES]
    calls = [
        listing("/api/products", [*PRODUCTS, PRODUCTS[0]], total=1),
        call("/api/orders/1", {"total": -1, "token": "[REDACTED]"}),
        call("/api/boom", None, status=500),
    ]
    found = evaluate(proposed, calls)
    assert len(found) == len(GENERIC_RULES)
    assert "fail" not in statuses(found)
    assert all(f.message.startswith("proposed: ") for f in found)


# generic rules


def test_generic_rules_on_a_clean_run() -> None:
    calls = [
        listing("/api/products", PRODUCTS),
        call("/api/summary", [{"category": "books", "products": 2}]),
        call("/api/orders/1", {"items": [{"product_id": 1}], "total": 12.5, "token": None}),
        call("/api/products?category=x", None, status=400),
    ]
    found = {f.message.split(":")[0]: f for f in evaluate(GENERIC_RULES, calls)}
    assert {k: f.status for k, f in found.items()} == {
        "generic-ids-unique": "pass",
        "generic-non-negative": "pass",
        "generic-total-covers-items": "pass",
        "generic-no-server-errors": "pass",
        "generic-no-secrets": "pass",
    }
    # The summary rows have no ids and no total: those rules do not apply there.
    assert found["generic-ids-unique"].evidence == ("api/api-products.json",)
    assert found["generic-total-covers-items"].evidence == ("api/api-products.json",)
    assert found["generic-no-server-errors"].actual == 4


def test_generic_rules_catch_planted_problems() -> None:
    calls = [
        listing("/api/products", [*PRODUCTS, PRODUCTS[0]], total=2),
        call("/api/orders/1", {"total": -1, "refresh_token": "[REDACTED]"}),
        call("/api/boom", None, status=502),
    ]
    found = {f.message.split(":")[0]: f for f in evaluate(GENERIC_RULES, calls)}
    assert {k: f.status for k, f in found.items()} == {
        "generic-ids-unique": "fail",
        "generic-non-negative": "fail",
        "generic-total-covers-items": "fail",
        "generic-no-server-errors": "fail",
        "generic-no-secrets": "fail",
    }
    assert "status 502" in found["generic-no-server-errors"].message
    assert "secret-looking key data.refresh_token" in found["generic-no-secrets"].message


def test_top_level_list_responses_use_the_list_itself() -> None:
    bare = {"method": "GET", "url": BASE + "/api/x", "response": {"body": [{"id": 1}, {"id": 1}]}}
    [found] = evaluate([GENERIC_RULES[0]], [bare])
    assert found.status == "fail"
    assert found.evidence == (BASE + "/api/x",)


# a stored run


def test_evaluates_a_stored_run_and_cites_its_files(tmp_path: Path) -> None:
    run = RunStore(tmp_path).start("rules", "dev")
    fetched = {
        "id": 1,
        "time": 1.0,
        "method": "GET",
        "url": f"{BASE}/api/products?category=books",
        "resource_type": "fetch",
        "status": 200,
        "response_body": env({"items": [*PRODUCTS, {"id": 3, "category": "tools"}], "total": 3}),
    }
    run.add_step("open books", dispatched=1.0, calls=[fetched])
    rules = load_rules(SHOP_DIR, generic=False)
    found, no_summary = evaluate(rules, load_api(run.path))
    assert found.status == "fail"
    assert found.message.startswith("categories-never-mix: ")
    assert found.evidence == ("api/001-get-api-products.json",)
    assert no_summary.status == "warn"
    assert "no GET /api/summary response in the run" in no_summary.message


# live: the example shop


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


@contextmanager
def shop(tmp_path: Path, bug: str) -> Iterator[str]:
    port = free_port()
    proc = subprocess.Popen(
        [
            sys.executable,
            str(SHOP_DIR / "app.py"),
            "--port",
            str(port),
            "--db",
            str(tmp_path / "shop.db"),
        ],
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


def fetch(url: str) -> dict[str, Any]:
    with urllib.request.urlopen(url) as res:
        body = json.load(res)
        return {"method": "GET", "url": url, "status": res.status, "response": {"body": body}}


@pytest.mark.live
@pytest.mark.parametrize(
    ("bug", "failing"), [("", set()), ("mixed-category", {"summary-counts-match-list"})]
)
def test_shop_mixed_category_is_caught_and_clean_shop_passes(
    tmp_path: Path, bug: str, failing: set[str]
) -> None:
    with shop(tmp_path, bug) as base:
        calls = [fetch(f"{base}/api/summary")]
        calls += [fetch(f"{base}/api/products?category={c}") for c in ("books", "games", "tools")]
        calls.append(fetch(f"{base}/api/products?category=books&page=2"))
        order_ids = [o["id"] for o in fetch(f"{base}/api/orders")["response"]["body"]["data"]]
        calls += [fetch(f"{base}/api/orders/{i}") for i in order_ids[:3]]
    found = evaluate(load_rules(SHOP_DIR), calls)
    by_rule = {f.message.split(":")[0]: f.status for f in found}
    assert {r for r, s in by_rule.items() if s == "fail"} == failing
    assert "warn" not in by_rule.values()
    assert by_rule["categories-never-mix"] == "pass"
    if order_ids:
        assert by_rule["order-totals-non-negative"] == "pass"
