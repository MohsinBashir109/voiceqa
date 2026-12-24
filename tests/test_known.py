"""Known answers: case format, snapshots kept apart, sign-off, the runner's gate, and the shop."""

import asyncio
import datetime as dt
import json
import os
import socket
import subprocess
import sys
import time
import urllib.error
import urllib.request
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

import pytest
import tomli_w

from voiceqa.checks.consistency import evaluate, load_field_maps
from voiceqa.checks.known import (
    KNOWN_DIR,
    SNAPSHOTS_DIR,
    Case,
    KnownAnswerError,
    Request,
    load_cases,
    loads_case,
    run_case,
    sign,
    snapshot,
)
from voiceqa.db import ReadOnlyDatabase
from voiceqa.gate import Policy

ROOT = Path(__file__).resolve().parent.parent
SHOP = ROOT / "examples" / "shop"
SIGNED = {"signed_by": "Dana", "signed_at": dt.date(2026, 12, 1)}


def _case(**changes: Any) -> dict[str, Any]:
    case: dict[str, Any] = {
        "id": "discount",
        "description": "10% off over 100.00",
        "source": "pricing sheet v3",
        **SIGNED,
        "request": {"method": "POST", "path": "/api/orders", "body": {"items": [1, 2]}},
        "expected": [
            {"api": "data.total", "value": 204.0, "format": "currency"},
            {"api": "data.discount", "value": 22.67, "format": "currency"},
        ],
    }
    case.update(changes)
    return {k: v for k, v in case.items() if v is not None}


class FakeFetch:
    def __init__(self, body: Any = None, status: int = 201) -> None:
        self.body = body if body is not None else {"data": {"total": 204.0, "discount": 22.67}}
        self.status = status
        self.calls: list[tuple[str, str, Any]] = []

    async def __call__(self, method: str, url: str, body: Any) -> tuple[int, Any]:
        self.calls.append((method, url, body))
        return self.status, self.body


def _write(folder: Path, data: dict[str, Any]) -> Path:
    folder.mkdir(parents=True, exist_ok=True)
    path = folder / f"{data['id']}.toml"
    path.write_text(tomli_w.dumps(data), encoding="utf-8")
    return path


# --- the case format -----------------------------------------------------------------------


def test_case_round_trips_from_toml() -> None:
    case = loads_case(tomli_w.dumps(_case()))
    assert case.signed
    assert case.request is not None
    assert case.request.url("http://127.0.0.1:8077/") == "http://127.0.0.1:8077/api/orders"
    get = Request(method="GET", path="/api/products", query={"category": "books", "page": 2})
    assert get.url() == "/api/products?category=books&page=2"


@pytest.mark.parametrize(
    ("changes", "problem"),
    [
        ({"signed_at": None}, "(top level): Value error, give signed_by and signed_at together"),
        ({"request": None}, "(top level): Value error, needs a request"),
        ({"steps": ["open the cart"]}, "give a request or steps, not both"),
        ({"expected": []}, "expected: List should have at least 1 item"),
        ({"source": ""}, "source: String should have at least 1 character"),
        ({"signed_by": "  "}, "signed_by: String should match pattern"),
        ({"surprise": 1}, "surprise: Extra inputs are not permitted"),
        ({"id": "../escape"}, "id: String should match pattern"),
        (
            {"expected": [{"api": "data.items[*].qty", "value": 1, "format": "number"}]},
            "expected[0].api: Value error, an expected value names one value",
        ),
        (
            {"expected": [{"api": "data.total", "value": [1], "format": "number"}]},
            "expected[0].value: Value error, must be a number, text, a date or true/false",
        ),
        (
            {"expected": [{"api": "data.total", "value": 1}]},
            "expected[0].format: Field required",
        ),
        (
            {
                "expected": [
                    {"api": "data.total", "value": 1, "format": "number"},
                    {"api": "data.total", "value": 2, "format": "number"},
                ]
            },
            "each expected api path appears once",
        ),
        (
            {"request": {"method": "POST", "path": "//evil.example/x"}},
            "request.path: String should match pattern",
        ),
        (
            {"request": {"method": "POST", "path": "https://evil.example/x"}},
            "request.path: String should match pattern",
        ),
        (
            {"request": {"method": "GET", "path": "/x", "body": {"a": 1}}},
            "request: Value error, a GET request has no body: use query",
        ),
        (
            {"request": {"method": "GET", "path": "/x", "query": {"a": [1]}}},
            "request.query: Value error, a must be text or a number",
        ),
        (
            {"request": {"method": "POST", "path": "/x", "body": "text"}},
            "request.body: Value error, must be a table or an array",
        ),
    ],
)
def test_case_errors_name_the_key(changes: dict[str, Any], problem: str) -> None:
    with pytest.raises(KnownAnswerError) as caught:
        loads_case(tomli_w.dumps(_case(**changes)), "x.toml")
    assert any(p.startswith("x.toml: ") and problem in p for p in caught.value.problems), (
        caught.value.problems
    )


def test_bad_toml_names_the_line() -> None:
    with pytest.raises(KnownAnswerError, match=r"x\.toml: .*line 1, column 6"):
        loads_case("id = \nx = 1", "x.toml")


def test_load_cases_reads_signed_then_snapshots(tmp_path: Path) -> None:
    _write(tmp_path / KNOWN_DIR, _case())
    _write(tmp_path / SNAPSHOTS_DIR, _case(id="drift", signed_by=None, signed_at=None))
    (tmp_path / KNOWN_DIR / "README.md").write_text("not a case")
    cases = load_cases(tmp_path)
    assert [(c.id, c.signed) for c in cases] == [("discount", True), ("drift", False)]
    assert load_cases(tmp_path / "nothing-here") == []


def test_unsigned_case_in_the_signed_folder_is_refused(tmp_path: Path) -> None:
    _write(tmp_path / KNOWN_DIR, _case(signed_by=None, signed_at=None))
    _write(tmp_path / SNAPSHOTS_DIR, _case(id="hand-signed"))
    bad = _case(id="other")
    (tmp_path / KNOWN_DIR / "renamed.toml").write_text(tomli_w.dumps(bad))
    _write(tmp_path / SNAPSHOTS_DIR, _case(id="other", signed_by=None, signed_at=None))
    (tmp_path / KNOWN_DIR / "broken.toml").write_text("id = ")
    with pytest.raises(KnownAnswerError) as caught:
        load_cases(tmp_path)
    problems = "\n".join(caught.value.problems)
    assert "discount.toml: signed_by: a case in known-answers/ must be signed off" in problems
    assert "hand-signed.toml: signed_by: a snapshot is not signed by hand" in problems
    assert "renamed.toml: id: 'other' does not match the file name 'renamed'" in problems
    assert "snapshots/other.toml: id: 'other' is already used by" in problems
    assert "broken.toml: " in problems


def test_unreadable_case_is_reported(tmp_path: Path) -> None:
    (tmp_path / KNOWN_DIR / "dir.toml").mkdir(parents=True)
    with pytest.raises(KnownAnswerError, match=r"dir\.toml: cannot read"):
        load_cases(tmp_path)


def test_the_shop_case_loads() -> None:
    (case,) = load_cases(SHOP)
    assert case.id == "order-discount"
    assert case.signed
    assert [e.value for e in case.expected] == [226.67, 22.67, 204.0]


# --- the runner ----------------------------------------------------------------------------


async def test_signed_case_passes() -> None:
    fetch = FakeFetch()
    case = Case.model_validate(_case())
    (finding,) = await run_case(case, fetch, Policy(), base_url="http://shop", evidence=["a.json"])
    assert finding.check == "known"
    assert finding.status == "pass"
    assert finding.message == "discount: 2 of 2 values match (pricing sheet v3)"
    assert finding.evidence == ("a.json", "POST http://shop/api/orders -> 201")
    assert fetch.calls == [("POST", "http://shop/api/orders", {"items": [1, 2]})]
    assert finding.expected == {"data.total": 204.0, "data.discount": 22.67}


async def test_signed_case_fails_on_a_wrong_calculation() -> None:
    fetch = FakeFetch({"data": {"total": 215.34, "discount": 11.33}})
    (finding,) = await run_case(Case.model_validate(_case()), fetch, Policy())
    assert finding.status == "fail"
    assert finding.message.startswith(
        "discount: 2 of 2 values differ (data.total: expected 204.0, got 215.34)"
    )
    assert finding.message.endswith("; source: pricing sheet v3")
    assert finding.expected == {"data.total": 204.0, "data.discount": 22.67}
    assert finding.actual == {"data.total": 215.34, "data.discount": 11.33}


async def test_missing_value_and_error_status_fail() -> None:
    case = Case.model_validate(_case())
    (missing,) = await run_case(case, FakeFetch({"data": {"total": 204.0}}), Policy())
    assert missing.status == "fail"
    assert "1 of 2 values differ (the response has no data.discount)" in missing.message
    assert missing.actual == {"data.discount": None}
    (refused,) = await run_case(case, FakeFetch({"message": "no"}, status=400), Policy())
    assert refused.status == "fail"
    assert refused.message == "discount: the app answered 400"


@pytest.mark.parametrize(
    ("value", "tolerance", "status"),
    [
        (204.004, 0.0, "fail"),
        (204.004, 0.01, "pass"),
        (204.02, 0.01, "fail"),
        ("$204.00", 0, "pass"),
    ],
)
async def test_tolerance(value: Any, tolerance: float, status: str) -> None:
    expected = [{"api": "data.total", "value": 204.0, "format": "currency", "tolerance": tolerance}]
    case = Case.model_validate(_case(expected=expected))
    (finding,) = await run_case(case, FakeFetch({"data": {"total": value}}), Policy())
    assert finding.status == status


@pytest.mark.parametrize(
    ("signed", "answered", "status"),
    [
        ("₹1,25,000", 125000, "pass"),
        ("₹125", "$125", "fail"),
    ],
)
async def test_currencies_compare_like_consistency(signed: str, answered: Any, status: str) -> None:
    expected = [{"api": "data.total", "value": signed, "format": "currency"}]
    case = Case.model_validate(_case(expected=expected))
    (finding,) = await run_case(case, FakeFetch({"data": {"total": answered}}), Policy())
    assert finding.status == status


async def test_dates_and_percent_units_compare_like_consistency() -> None:
    expected = [
        {"api": "data.day", "value": dt.date(2026, 12, 1), "format": "date"},
        {"api": "data.rate", "value": "12.5%", "format": "percent", "percent_unit": "points"},
    ]
    case = Case.model_validate(_case(expected=expected))
    body = {"data": {"day": "2026-12-01", "rate": 12.5}}
    (finding,) = await run_case(case, FakeFetch(body), Policy())
    assert finding.status == "pass"
    assert finding.expected == {"data.day": "2026-12-01", "data.rate": "12.5%"}
    json.dumps(finding.expected)


async def test_snapshot_only_warns() -> None:
    case = Case.model_validate(_case(signed_by=None, signed_at=None))
    assert not case.signed
    (drift,) = await run_case(case, FakeFetch({"data": {"total": 1, "discount": 22.67}}), Policy())
    assert drift.status == "warn"
    assert drift.message.startswith(
        "discount (snapshot, not signed off): 1 of 2 values drifted (data.total: was 204.0, now 1)"
    )
    (gone,) = await run_case(case, FakeFetch({"data": {}}), Policy())
    assert gone.status == "warn"
    (error,) = await run_case(case, FakeFetch(status=500), Policy())
    assert error.status == "warn"
    (same,) = await run_case(case, FakeFetch(), Policy())
    assert same.status == "pass"
    assert "proves no drift, not correctness" in same.message


async def test_observe_skips_writes_without_calling_fetch() -> None:
    fetch = FakeFetch()
    observe = Policy(writes="observe")
    (finding,) = await run_case(Case.model_validate(_case()), fetch, observe, base_url="http://x")
    assert fetch.calls == []
    assert finding.status == "warn"
    assert finding.message == (
        "discount: POST http://x/api/orders needs writes; this environment is observe-only"
    )
    read = _case(request={"method": "GET", "path": "/api/orders/1"})
    (allowed,) = await run_case(Case.model_validate(read), fetch, observe)
    assert allowed.status == "pass"
    assert fetch.calls == [("GET", "/api/orders/1", None)]


async def test_dry_run_sends_nothing() -> None:
    fetch = FakeFetch()
    policy = Policy().narrow(dry_run=True)
    (finding,) = await run_case(Case.model_validate(_case()), fetch, policy, base_url="http://x")
    assert fetch.calls == []
    assert finding.status == "warn"
    assert finding.message == "discount: dry run, not sent: POST http://x/api/orders"
    assert finding.actual == {
        "method": "POST",
        "url": "http://x/api/orders",
        "body": {"items": [1, 2]},
    }
    assert finding.expected == {"data.total": 204.0, "data.discount": 22.67}


async def test_unreachable_app_warns_and_steps_are_not_run() -> None:
    async def down(method: str, url: str, body: Any) -> tuple[int, Any]:
        raise ConnectionRefusedError("connection refused")

    (finding,) = await run_case(Case.model_validate(_case()), down, Policy())
    assert finding.status == "warn"
    assert "could not be sent: connection refused" in finding.message
    steps = Case.model_validate(_case(request=None, steps=["open the cart"]))
    (skipped,) = await run_case(steps, FakeFetch(), Policy())
    assert skipped.status == "warn"
    assert "steps are not run yet" in skipped.message


# --- snapshots and sign-off ----------------------------------------------------------------


async def test_snapshot_writes_unsigned_case_apart(tmp_path: Path) -> None:
    body = {"data": {"total": 204.0, "items": [{"qty": 1}, {"qty": 2}], "note": None}}
    request = Request(method="POST", path="/api/orders", body={"items": [1]})
    fields = {"data.total": "currency", "data.items[*].qty": "number", "data.note": "text"}
    path = await snapshot(tmp_path, "order", request, fields, FakeFetch(body), Policy())  # type: ignore[arg-type]
    assert path == tmp_path / SNAPSHOTS_DIR / "order.toml"
    case = loads_case(path.read_text())
    assert not case.signed
    assert case.source == f"the app's own output on {dt.date.today().isoformat()}, not signed off"
    assert [(e.api, e.value) for e in case.expected] == [
        ("data.total", 204.0),
        ("data.items[0].qty", 1),
        ("data.items[1].qty", 2),
        ("data.note", ""),
    ]
    assert [c.id for c in load_cases(tmp_path)] == ["order"]
    (finding,) = await run_case(case, FakeFetch(body), Policy())
    assert finding.status == "pass"


async def test_snapshot_refusals(tmp_path: Path) -> None:
    request = Request(method="POST", path="/api/orders")
    fields: dict[str, Any] = {"data.total": "currency"}
    fetch = FakeFetch()
    with pytest.raises(KnownAnswerError, match="observe-only"):
        await snapshot(tmp_path, "x", request, fields, fetch, Policy(writes="observe"))
    with pytest.raises(KnownAnswerError, match="dry run"):
        await snapshot(tmp_path, "x", request, fields, fetch, Policy(dry_run=True))
    assert fetch.calls == []
    with pytest.raises(KnownAnswerError, match="give at least one"):
        await snapshot(tmp_path, "x", request, {}, fetch, Policy())
    with pytest.raises(KnownAnswerError, match="answered 500"):
        await snapshot(tmp_path, "x", request, fields, FakeFetch(status=500), Policy())
    with pytest.raises(KnownAnswerError, match=r"the response has no data\.nope"):
        await snapshot(tmp_path, "x", request, {"data.nope": "text"}, fetch, Policy())
    with pytest.raises(KnownAnswerError, match="not a path"):
        await snapshot(tmp_path, "x", request, {"data..x": "text"}, fetch, Policy())
    with pytest.raises(KnownAnswerError, match="data is not a plain value"):
        await snapshot(tmp_path, "x", request, {"data": "text"}, fetch, Policy())
    with pytest.raises(KnownAnswerError, match="id: String should match pattern"):
        await snapshot(tmp_path, "../x", request, fields, fetch, Policy())
    _write(tmp_path / KNOWN_DIR, _case(id="taken"))
    with pytest.raises(KnownAnswerError, match="already a signed case"):
        await snapshot(tmp_path, "taken", request, fields, fetch, Policy())


async def test_sign_moves_the_snapshot_and_sets_the_date(tmp_path: Path) -> None:
    request = Request(method="POST", path="/api/orders")
    fields: dict[str, Any] = {"data.total": "currency"}
    path = await snapshot(tmp_path, "order", request, fields, FakeFetch(), Policy())
    signed_path = sign(path, " Dana ")
    assert signed_path == tmp_path / KNOWN_DIR / "order.toml"
    assert not path.exists()
    case = loads_case(signed_path.read_text())
    assert (case.signed_by, case.signed_at) == ("Dana", dt.date.today())
    assert case.expected[0].value == 204.0
    (loaded,) = load_cases(tmp_path)
    assert loaded.signed
    (finding,) = await run_case(loaded, FakeFetch({"data": {"total": 1}}), Policy())
    assert finding.status == "fail"


def test_sign_refusals(tmp_path: Path) -> None:
    signed = _write(tmp_path / KNOWN_DIR, _case())
    with pytest.raises(KnownAnswerError, match="only a snapshot"):
        sign(signed, "Dana")
    snap = _write(tmp_path / SNAPSHOTS_DIR, _case(signed_by=None, signed_at=None))
    with pytest.raises(KnownAnswerError, match="needs the name"):
        sign(snap, " ")
    with pytest.raises(KnownAnswerError, match="already exists; not overwritten"):
        sign(snap, "Dana")
    assert snap.exists()
    hand = _write(tmp_path / "b" / SNAPSHOTS_DIR, _case())
    with pytest.raises(KnownAnswerError, match="already signed by Dana"):
        sign(hand, "Eve")
    with pytest.raises(KnownAnswerError, match="cannot read"):
        sign(tmp_path / SNAPSHOTS_DIR / "missing.toml", "Dana")


def test_symlinked_target_is_not_written(tmp_path: Path) -> None:
    snap = _write(tmp_path / SNAPSHOTS_DIR, _case(signed_by=None, signed_at=None))
    (tmp_path / KNOWN_DIR / "discount.toml").symlink_to(tmp_path / "elsewhere.toml")
    with pytest.raises(KnownAnswerError, match="symlink"):
        sign(snap, "Dana")
    assert not (tmp_path / "elsewhere.toml").exists()


# --- live: the example shop ----------------------------------------------------------------


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


@contextmanager
def _shop(tmp_path: Path, bug: str) -> Iterator[tuple[str, Path]]:
    db_path = tmp_path / f"shop-{bug or 'clean'}.db"
    port = _free_port()
    proc = subprocess.Popen(
        [sys.executable, str(SHOP / "app.py"), "--port", str(port), "--db", str(db_path)],
        env={**os.environ, "VOICEQA_SHOP_BUG": bug},
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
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


class UrllibFetch:
    """A urllib fetch that keeps the last response, so consistency can check the same order."""

    last: Any = None

    async def __call__(self, method: str, url: str, body: Any) -> tuple[int, Any]:
        status, self.last = await asyncio.to_thread(self._send, method, url, body)
        return status, self.last

    @staticmethod
    def _send(method: str, url: str, body: Any) -> tuple[int, Any]:
        data = None if body is None else json.dumps(body).encode()
        headers = {"Content-Type": "application/json"}
        request = urllib.request.Request(url, data=data, method=method, headers=headers)
        try:
            with urllib.request.urlopen(request, timeout=5) as response:
                return response.status, json.loads(response.read())
        except urllib.error.HTTPError as err:
            return err.code, json.loads(err.read() or b"null")


@pytest.mark.live
@pytest.mark.parametrize("bug", ["", "calc"])
async def test_shop_calc_bug_passes_consistency_and_fails_here(tmp_path: Path, bug: str) -> None:
    (case,) = load_cases(SHOP)
    maps = {m.name: m for m in load_field_maps(SHOP)}
    fetch = UrllibFetch()
    with _shop(tmp_path, bug) as (url, db_path):
        (finding,) = await run_case(case, fetch, Policy(), base_url=url)
        placed = fetch.last
        status, order = await fetch("GET", f"{url}/api/orders/{placed['data']['id']}", None)
        assert status == 200
        db = ReadOnlyDatabase(f"sqlite:///{db_path}")
        try:
            consistency = evaluate(maps["Place order"], placed, db=db)
            consistency += evaluate(maps["Order detail"], order, db=db)
        finally:
            db.close()

    assert [f.status for f in consistency] == ["pass"] * len(consistency)
    assert len(consistency) == 8
    if bug == "":
        assert finding.status == "pass", finding.message
        assert finding.message.startswith("order-discount: 3 of 3 values match")
        return
    assert finding.status == "fail"
    assert finding.expected == {"data.discount": 22.67, "data.total": 204.0}
    assert finding.actual == {"data.discount": 11.33, "data.total": 215.34}
    assert "2 of 3 values differ (data.discount: expected 22.67, got 11.33)" in finding.message


async def test_delete_needs_confirmation_unless_the_environment_opts_out() -> None:
    case = Case.model_validate(_case(request={"method": "DELETE", "path": "/api/orders/7"}))
    fetch = FakeFetch()
    (held,) = await run_case(case, fetch, Policy())
    assert held.status == "warn"
    assert "needs your confirmation" in held.message
    assert fetch.calls == []
    await run_case(case, fetch, Policy(), confirmed=True)
    await run_case(case, fetch, Policy(confirm=False))
    assert [c[0] for c in fetch.calls] == ["DELETE", "DELETE"]


@pytest.mark.parametrize(
    ("method", "path", "held"),
    [
        ("POST", "/api/payments/charge", True),
        ("POST", "/api/send-invoice", True),
        ("POST", "/api/checkout", True),
        ("POST", "/api/orders", False),
        ("GET", "/api/payments", False),
    ],
)
async def test_send_and_pay_requests_need_confirmation(method: str, path: str, held: bool) -> None:
    case = Case.model_validate(_case(request={"method": method, "path": path}))
    fetch = FakeFetch()
    (finding,) = await run_case(case, fetch, Policy())
    assert ("needs your confirmation" in finding.message) is held
    assert (fetch.calls == []) is held
