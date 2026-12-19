from pathlib import Path

import pytest

from voiceqa.e2e import E2EError, E2EResult, E2ETest, Totals, parse_junit, parse_lines
from voiceqa.e2e.results import artifact_paths, cap, scrub
from voiceqa.e2e.runner import PRESETS
from voiceqa.redact import REDACTED

FIXTURES = Path(__file__).parent / "fixtures" / "e2e"
SEP = "\u203a"  # Playwright joins a title path with this


def _by_name(tests: list[E2ETest]) -> dict[str, E2ETest]:
    return {t.name: t for t in tests}


def test_playwright_junit() -> None:
    tests, attachments = parse_junit([FIXTURES / "junit-playwright.xml"])
    result = E2EResult(True, 0, "playwright", "junit", "npx playwright test", tests, 1.0)
    assert result.totals == Totals(tests=4, passed=2, failures=1, errors=0, skipped=1)
    failed = _by_name(tests)[f"cart {SEP} shows the total"]
    assert failed.status == "failed"
    assert failed.file == "cart.spec.ts"
    assert failed.time == pytest.approx(2.871)
    assert failed.message.startswith("cart.spec.ts:14:5 shows the total")
    assert 'Expected: "$42.00"' in failed.message
    assert "fakefakefakefake" not in failed.output
    assert failed.output.endswith(f"Authorization: {REDACTED} {REDACTED}")
    assert _by_name(tests)[f"cart {SEP} applies a coupon"].status == "skipped"
    assert _by_name(tests)[f"login {SEP} signs in"].file == "login.spec.ts"
    assert attachments == [
        "test-results/cart-shows-the-total-chromium/test-failed-1.png",
        "test-results/cart-shows-the-total-chromium/trace.zip",
    ]
    assert result.failures == [failed]


def test_pytest_junit() -> None:
    tests, attachments = parse_junit([FIXTURES / "junit-pytest.xml"])
    named = _by_name(tests)
    assert attachments == []
    assert [t.status for t in tests] == ["passed", "failed", "error", "skipped", "passed"]
    assert named["test_adds_item"].file == "e2e/test_cart.py"
    total = named["test_total[coupon]"]
    assert total.file == "e2e/test_cart.py"
    assert total.message.startswith("AssertionError: assert '$40.00' == '$42.00'")
    assert "e2e/test_cart.py:21" in total.message
    assert total.output == f"session token={REDACTED} loaded"
    assert named["test_signs_in"].message.startswith('failed on setup with "ConnectionError')
    assert named["test_later"].message == "not built yet\ne2e/test_login.py:30: not built yet"
    assert named["test_opens"].file == "test_home.py"
    assert named["test_opens"].time is None


def test_cypress_junit_one_file_per_spec() -> None:
    tests, _ = parse_junit(
        [FIXTURES / "junit-cypress-cart.xml", FIXTURES / "junit-cypress-login.xml"]
    )
    assert [(t.name, t.status, t.file) for t in tests] == [
        ("Cart adds an item", "passed", "cypress/e2e/cart.cy.js"),
        ("Cart shows the total", "failed", "cypress/e2e/cart.cy.js"),
        ("Login signs in", "passed", "cypress/e2e/login.cy.js"),
    ]
    assert "Timed out retrying" in tests[1].message


def test_malformed_junit() -> None:
    with pytest.raises(E2EError, match=r"junit-malformed\.xml: not readable JUnit XML"):
        parse_junit([FIXTURES / "junit-malformed.xml"])


def test_missing_junit_file(tmp_path: Path) -> None:
    with pytest.raises(E2EError, match="not readable"):
        parse_junit([tmp_path / "nope.xml"])


def test_custom_runner_lines() -> None:
    lines = (FIXTURES / "output-custom.txt").read_text().splitlines()
    preset = PRESETS["custom"]
    tests = parse_lines(lines, preset.pass_pattern, preset.fail_pattern)
    assert [(t.name, t.status) for t in tests] == [
        ("cart_total", "passed"),
        ("coupon_apply", "failed"),
        ("login_redirect", "passed"),
        ("report_export", "failed"),
    ]
    assert _by_name(tests)["coupon_apply"].message == (
        "expected total 38.00, saw 40.00\n[console] TypeError: cannot read properties of undefined"
    )
    assert _by_name(tests)["report_export"].message == "download never started"
    assert _by_name(tests)["cart_total"].message == ""


def test_cypress_table_lines() -> None:
    lines = (FIXTURES / "output-cypress.txt").read_text().splitlines()
    preset = PRESETS["cypress"]
    tests = parse_lines(lines, preset.pass_pattern, preset.fail_pattern)
    assert [(t.name, t.status) for t in tests] == [
        ("cart.cy.js", "passed"),
        ("checkout.cy.js", "failed"),
    ]


def test_names_from_groups_or_whole_line() -> None:
    lines = ["ok cart", "BAD checkout here", "  All specs passed!  "]
    assert [t.name for t in parse_lines(lines, r"^ok (?P<name>\w+)", None)] == ["cart"]
    assert [t.name for t in parse_lines(lines, None, r"^BAD (\w+)")] == ["checkout"]
    assert [t.name for t in parse_lines(lines, r"All specs passed!", None)] == ["All specs passed!"]


def test_retry_keeps_last_status_and_fail_wins_on_one_line() -> None:
    lines = ["FAIL cart", "   first try timed out", "PASS cart", "1 passed 1 failed"]
    tests = parse_lines(lines, r"^PASS (\w+)|passed", r"^FAIL (\w+)|failed")
    assert [(t.name, t.status) for t in tests] == [
        ("cart", "passed"),
        ("1 passed 1 failed", "failed"),
    ]
    assert tests[0].message == ""


def test_failure_message_stops_at_blank_or_outdented_line() -> None:
    lines = ["  FAIL  cart", "      one", "", "      not part of it", "  FAIL  checkout", "  two"]
    tests = parse_lines(lines, None, r"FAIL\s+(\w+)")
    assert [t.message for t in tests] == ["one", ""]


def test_scrub() -> None:
    assert scrub("\x1b[31mFAIL\x1b[0m cart") == "FAIL cart"
    assert scrub("Authorization: Bearer fakefakefakefake") == (
        f"Authorization: {REDACTED} {REDACTED}"
    )
    assert scrub("login with password=hunter2 now") == f"login with password={REDACTED} now"
    assert scrub('{"password": "hunter2", "user": "ann"}') == (
        f'{{"password": "{REDACTED}", "user": "ann"}}'
    )
    assert scrub("Error: expected 2 got 3 at http://localhost:5173/cart") == (
        "Error: expected 2 got 3 at http://localhost:5173/cart"
    )


def test_cap() -> None:
    assert cap("short", 10) == "short"
    assert cap("x" * 15, 10) == "x" * 10 + "\n[... 5 more]"


def test_artifact_paths() -> None:
    text = (FIXTURES / "output-playwright.txt").read_text()
    assert artifact_paths(text) == [
        "test-results/cart-shows-the-total-chromium/test-failed-1.png",
        "test-results/cart-shows-the-total-chromium/trace.zip",
    ]
    custom = (FIXTURES / "output-custom.txt").read_text()
    assert artifact_paths(custom) == [
        "/work/shop/e2e/artifacts/2026-12-01T10-00-00",
        "/work/shop/e2e/artifacts/2026-12-01T10-00-00/trace.zip",
    ]
