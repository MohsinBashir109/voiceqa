"""API mode: filters, pagination, sorting, data shown and cross-screen totals agree with the API.

Pure functions over captured calls: capture's NetworkCall, the dicts the store writes under
`api/` (see `load_api`), or any mapping with a `url` and a response body. No browser, no
database. These prove the API is consistent with itself and the screen, not that it is right.
"""

import json
import math
import re
import unicodedata
from collections import Counter
from collections.abc import Awaitable, Callable, Collection, Mapping, Sequence
from decimal import Decimal
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, parse_qsl, urlencode, urlsplit, urlunsplit

from voiceqa.checks import Finding
from voiceqa.checks.numbers import comma_decimal_reading, read_number

CHECK = "api"
ITEMS = ("items", "results", "data")
TOTALS = ("total", "count")
PAGES = ("pages", "total_pages", "num_pages", "page_count")
PAGE_SIZES = ("page_size", "per_page", "limit")
SEARCH = ("q", "search")
NOT_FILTERS = frozenset(
    {"page", "page_size", "per_page", "limit", "offset", "cursor", "sort", "order", "ordering"}
)
MAX_LISTED = 10

Fetch = Callable[[str], Awaitable[Any]]

_TOKEN = re.compile(r"\[([^\]]*)\]|([^.\[\]]+)")
_NUMBER = re.compile(r"-?\d(?:[\d.,]*\d)?")


class PathError(ValueError):
    """A response does not have the shape the check was told to expect."""


def load_api(run_dir: Path) -> list[dict[str, Any]]:
    """Read a run's api/NNN-*.json files in order; each gets a `file` key used as evidence."""
    calls = []
    for path in sorted((run_dir / "api").glob("*.json")):
        call = json.loads(path.read_text())
        call["file"] = f"api/{path.name}"
        calls.append(call)
    return calls


def resolve(value: Any, path: str) -> Any:
    """Follow a dotted path: keys, list indexes, `*` for every element, `[field=value]` for one."""
    return _walk(value, [a or b for a, b in _TOKEN.findall(path)], path)


def check_filter(
    calls: Sequence[Any],
    *,
    fields: Mapping[str, str] | None = None,
    search: Collection[str] = SEARCH,
    search_fields: Mapping[str, Sequence[str]] | None = None,
    skip: Collection[str] = NOT_FILTERS,
    items: str | None = None,
    id_field: str = "id",
) -> list[Finding]:
    """Every item in each response matches the filter params of its request.

    A param filters the item field of the same name, or `fields[param]`. A search param must
    appear, case insensitive, in `search_fields[param]` or in any text field of the item.
    Params in `skip`, and params no item carries, are not filters.
    """
    fields = fields or {}
    search_fields = search_fields or {}
    findings = []
    for call in calls:
        try:
            rows = _items(call, items)
        except PathError as err:
            findings.append(_shape(call, err))
            continue
        wanted: dict[str, Any] = {}
        misses: list[dict[str, Any]] = []
        for param, values in _query(call).items():
            if param in skip:
                continue
            if param in search:
                needle = values[0].strip().casefold()
                wanted[param] = values[0]
                misses += [
                    {id_field: _get(row, id_field), param: _searched(row, search_fields.get(param))}
                    for row in rows
                    if not _contains(row, needle, search_fields.get(param))
                ]
                continue
            field = fields.get(param, param)
            if not any(isinstance(row, Mapping) and field in row for row in rows):
                # A mapped filter whose field never comes back cannot be checked: say so.
                if param in fields and rows:
                    message = f"filter: {_where(call)}: no item has {field!r} to check {param}"
                    findings.append(Finding("api", "warn", message, evidence=_evidence([call])))
                continue
            wanted[param] = values if len(values) > 1 else values[0]
            misses += [
                {id_field: _get(row, id_field), field: _get(row, field)}
                for row in rows
                if _text(_get(row, field)) not in values
            ]
        if not wanted:
            continue
        rule = ", ".join(f"{k}={v}" for k, v in wanted.items())
        if misses:
            message = f"filter: {_where(call)}: {len(misses)} of {len(rows)} items break {rule}"
            findings.append(_fail(message, wanted, misses[:MAX_LISTED], [call]))
        else:
            message = f"filter: {_where(call)}: all {len(rows)} items match {rule}"
            findings.append(_pass(message, wanted, len(rows), [call]))
    return findings


def check_pagination(
    pages: Sequence[Any],
    *,
    items: str | None = None,
    total: str | None = None,
    id_field: str = "id",
) -> list[Finding]:
    """Pages 1..N, in order, repeat no item, skip none, add up to `total` and are evenly sized.

    Returns three findings: duplicates, coverage (union against total) and page sizes.
    """
    if not pages:
        return [Finding(CHECK, "warn", "pagination: no pages to check")]
    try:
        page_rows = [_items(page, items) for page in pages]
        totals = [_total(page, total) for page in pages]
        ids = [_text(_id(row, id_field)) for rows in page_rows for row in rows]
    except PathError as err:
        return [_shape(pages[0], err, pages)]
    where = _where(pages[0])
    findings = []

    dupes = sorted(key for key, n in Counter(ids).items() if n > 1)
    if dupes:
        message = f"pagination: {where}: items repeated across pages: {len(dupes)}"
        findings.append(_fail(message, "no repeats", dupes[:MAX_LISTED], pages))
    else:
        findings.append(_pass(f"pagination: {where}: no item repeats", "no repeats", 0, pages))

    unique = len(set(ids))
    known = [t for t in totals if t is not None]
    if not known:
        message = f"pagination: {where}: no total in the responses, coverage not checked"
        findings.append(Finding(CHECK, "warn", message, None, unique, _evidence(pages)))
    elif len(set(known)) > 1 or len(known) < len(totals):
        message = f"pagination: {where}: the total changes between pages"
        findings.append(_fail(message, totals[0], totals, pages))
    elif unique != known[0]:
        message = (
            f"pagination: {where}: the pages hold {unique} distinct items, total is {known[0]}"
        )
        findings.append(_fail(message, known[0], unique, pages))
    else:
        message = f"pagination: {where}: {len(pages)} pages cover all {unique} items"
        findings.append(_pass(message, known[0], unique, pages))

    sizes = [len(rows) for rows in page_rows]
    size = _page_size(pages[0]) or sizes[0]
    uneven = any(n != size for n in sizes[:-1]) or sizes[-1] > size
    if uneven or (sizes[-1] == 0 and len(sizes) > 1):
        message = f"pagination: {where}: page sizes {sizes} are not {size} per page"
        findings.append(_fail(message, size, sizes, pages))
    else:
        findings.append(_pass(f"pagination: {where}: page sizes {sizes}", size, sizes, pages))
    return findings


def check_sort(
    calls: Sequence[Any],
    *,
    param: str = "sort",
    fields: Mapping[str, str] | None = None,
    items: str | None = None,
    key: Callable[[Any], Any] | None = None,
) -> list[Finding]:
    """Items are ordered by the request's `param`: `name` ascending, `-name` descending.

    `fields` maps a sort name to the item field. Text passes in plain or case-insensitive
    order unless `key` says which; ties are allowed. Calls without the param are skipped.
    """
    findings = []
    for call in calls:
        spec = _query(call).get(param, [""])[0]
        if not spec:
            continue
        descending = spec.startswith("-")
        name = spec.lstrip("-")
        field = (fields or {}).get(name, name)
        expected = f"{field} {'descending' if descending else 'ascending'}"
        try:
            rows = _items(call, items)
        except PathError as err:
            findings.append(_shape(call, err))
            continue
        values = [_get(row, field) for row in rows]
        if any(v is None for v in values):
            message = f"sort: {_where(call)}: items without {field!r} cannot be ordered"
            findings.append(Finding(CHECK, "warn", message, expected, values, _evidence([call])))
            continue
        keys = [key] if key else [_plain, _folded]
        if any(_ordered(values, k, descending) for k in keys):
            message = f"sort: {_where(call)}: {len(values)} items ordered by {expected}"
            findings.append(_pass(message, expected, len(values), [call]))
            continue
        at = _first_break(values, keys[0], descending)
        actual = {"position": at + 1, "before": values[at], "after": values[at + 1]}
        message = f"sort: {_where(call)}: items {at + 1} and {at + 2} break {expected}"
        findings.append(_fail(message, expected, actual, [call]))
    return findings


def check_shown(
    shown: Sequence[Mapping[str, Any]],
    call: Any,
    *,
    match: str = "id",
    fields: Mapping[str, str] | None = None,
    items: str | None = None,
) -> Finding:
    """Each screen row (screen field to the text shown) agrees with the API item it shows.

    Rows meet items on `match`; with one item (or a detail response, no list) a row without
    `match` meets it. `fields` maps a screen name to the item field. Numbers agree on amount
    ("$12.50" and 12.5); other values when the screen text equals or contains the API's, case
    insensitive.
    """
    fields = fields or {}
    try:
        rows = _items(call, items)
    except PathError as err:
        detail = _payload(_body(call))
        if items or not isinstance(detail, Mapping):
            return _shape(call, err)
        rows = [detail]
    by_match = {_text(_get(row, fields.get(match, match))): row for row in rows}
    misses: list[dict[str, Any]] = []
    unclear: list[dict[str, Any]] = []
    for screen in shown:
        if match in screen:
            item = by_match.get(_text(screen[match]).strip())
        else:
            item = rows[0] if len(rows) == 1 else None
        if item is None:
            misses.append({match: screen.get(match), "problem": "not in the API response"})
            continue
        for name, text in screen.items():
            if name == match:
                continue
            api = _get(item, fields.get(name, name))
            agrees = _agrees(str(text), api)
            if not agrees:
                row = {match: screen.get(match), "field": name, "screen": text, "api": api}
                (unclear if agrees is None else misses).append(row)
    where = _where(call)
    if misses:
        message = f"shown: {where}: {len(misses)} screen values disagree with the API"
        if unclear:
            message += f", can't tell for {len(unclear)} more (dot and comma read two ways)"
        return _fail(message, "screen matches API", (misses + unclear)[:MAX_LISTED], [call])
    if unclear:
        message = (
            f"shown: {where}: can't tell for {len(unclear)} screen values: "
            "dot and comma read two ways"
        )
        return _warn(message, "screen matches API", unclear[:MAX_LISTED], [call])
    return _pass(
        f"shown: {where}: {len(shown)} screen rows match the API", None, len(shown), [call]
    )


def check_totals(
    total_call: Any,
    total_path: str,
    source_call: Any,
    source_path: str,
    *,
    label: str | None = None,
) -> Finding:
    """A total on one response equals what another response adds up to.

    Each path ends in a number, or in a list that is counted; add `|sum` to add a list of
    numbers or `|count` to count explicitly, e.g. `data[category=books].products` against
    `data.total` or `data.items.*.stock|sum`.
    """
    name = label or f"{total_path} = {source_path}"
    calls = [total_call, source_call]
    try:
        actual = _amount(total_call, total_path)
        expected = _amount(source_call, source_path)
    except PathError as err:
        return _shape(total_call, err, calls)
    if actual == expected:
        return _pass(
            f"totals: {name}: both {_number(actual)}", _number(expected), _number(actual), calls
        )
    message = f"totals: {name}: {_number(actual)} on one screen, {_number(expected)} on the other"
    return _fail(message, _number(expected), _number(actual), calls)


async def walk_pages(
    fetch: Fetch,
    url: str,
    *,
    page_param: str = "page",
    first: int = 1,
    max_pages: int = 100,
    items: str | None = None,
) -> list[Any]:
    """Request every page of `url` through `fetch` and return one call per page, in order.

    `fetch(url)` returns a captured call or the parsed response body. The last page comes from
    the first response's page count, else its total over the first page's size; without
    either, walking stops at the first short or empty page. Raises PathError if a response
    has no items list.
    """
    calls: list[Any] = []
    last: int | None = None
    first_size = 0
    for page in range(first, first + max_pages):
        page_url = _with_param(url, page_param, page)
        result = await fetch(page_url)
        call = result if _is_call(result) else _as_call(page_url, result)
        calls.append(call)
        rows = _items(call, items)
        if page == first:
            first_size = len(rows)
            last = _last_page(call, first_size, first)
        if (last is not None and page >= last) or (
            last is None and (not rows or len(rows) < first_size)
        ):
            break
    return calls


def _walk(value: Any, tokens: list[str], path: str) -> Any:
    if not tokens:
        return value
    head, rest = tokens[0], tokens[1:]
    if isinstance(value, list):
        if head == "*":
            return [_walk(v, rest, path) for v in value]
        if "=" in head:
            field, want = head.split("=", 1)
            for v in value:
                if isinstance(v, Mapping) and _text(v.get(field)) == want:
                    return _walk(v, rest, path)
            raise PathError(f"{path}: no element with {head}")
        if re.fullmatch(r"-?\d+", head) and -len(value) <= int(head) < len(value):
            return _walk(value[int(head)], rest, path)
    elif isinstance(value, Mapping) and head in value:
        return _walk(value[head], rest, path)
    raise PathError(f"{path}: nothing at {head!r}")


def _get(source: Any, name: str) -> Any:
    return source.get(name) if isinstance(source, Mapping) else getattr(source, name, None)


def _body(call: Any) -> Any:
    response = _get(call, "response")
    if isinstance(response, Mapping) and "body" in response:
        return response["body"]
    return _get(call, "response_body")


def _is_call(result: Any) -> bool:
    if isinstance(result, Mapping):
        return "url" in result and ("response" in result or "response_body" in result)
    return hasattr(result, "url") and hasattr(result, "response_body")


def _as_call(url: str, body: Any) -> dict[str, Any]:
    return {"method": "GET", "url": url, "response": {"body": body}}


def _query(call: Any) -> dict[str, list[str]]:
    return parse_qs(urlsplit(str(_get(call, "url") or "")).query)


def _where(call: Any) -> str:
    parts = urlsplit(str(_get(call, "url") or ""))
    method = str(_get(call, "method") or "GET").upper()
    return f"{method} {parts.path}" + (f"?{parts.query}" if parts.query else "")


def _evidence(calls: Sequence[Any]) -> tuple[str, ...]:
    return tuple(str(_get(c, "file") or _get(c, "url") or "") for c in calls)


def _find(body: Any, names: Sequence[str], kind: type) -> Any:
    # Envelopes such as {success, data: {...}} hold the payload one level down.
    while isinstance(body, Mapping):
        for name in names:
            value = body.get(name)
            if isinstance(value, kind) and not isinstance(value, bool):
                return value
        body = body.get("data")
    return None


def _payload(body: Any) -> Any:
    while isinstance(body, Mapping) and isinstance(body.get("data"), Mapping):
        body = body["data"]
    return body


def _items(call: Any, path: str | None) -> list[Any]:
    body = _body(call)
    found = resolve(body, path) if path else _find(body, ITEMS, list)
    if isinstance(found, Mapping):
        return [found]
    if not isinstance(found, list):
        raise PathError(f"no items list at {path or ' or '.join(ITEMS)}")
    return found


def _total(call: Any, path: str | None) -> int | None:
    found = resolve(_body(call), path) if path else _find(_body(call), TOTALS, int)
    return found if isinstance(found, int) and not isinstance(found, bool) else None


def _page_size(call: Any) -> int | None:
    for name in PAGE_SIZES:
        value = _query(call).get(name, [""])[0]
        if value.isdigit():
            return int(value)
    found = _find(_body(call), PAGE_SIZES, int)
    return found if isinstance(found, int) else None


def _last_page(call: Any, size: int, first: int) -> int | None:
    pages = _find(_body(call), PAGES, int)
    if isinstance(pages, int):
        return first + max(pages, 1) - 1
    total = _find(_body(call), TOTALS, int)
    if isinstance(total, int) and size:
        return first + max(math.ceil(total / size), 1) - 1
    return None


def _with_param(url: str, name: str, value: int) -> str:
    parts = urlsplit(url)
    query = [(k, v) for k, v in parse_qsl(parts.query, keep_blank_values=True) if k != name]
    return urlunsplit(parts._replace(query=urlencode([*query, (name, str(value))])))


def _id(row: Any, id_field: str) -> Any:
    value = _get(row, id_field)
    if value is None:
        raise PathError(f"an item has no {id_field!r}; pass id_field")
    return value


def _text(value: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, bool):
        return str(value).lower()
    if isinstance(value, float) and value.is_integer():
        return str(int(value))
    return str(value)


def _contains(row: Any, needle: str, names: Sequence[str] | None) -> bool:
    return needle in _searched(row, names).casefold()


def _searched(row: Any, names: Sequence[str] | None) -> str:
    if names:
        return " ".join(_text(_get(row, n)) for n in names)
    if isinstance(row, Mapping):
        return " ".join(v for v in row.values() if isinstance(v, str))
    return ""


def _plain(value: Any) -> Any:
    return value


def _folded(value: Any) -> Any:
    return value.casefold() if isinstance(value, str) else value


def _first_break(values: list[Any], key: Callable[[Any], Any], descending: bool) -> int:
    for i in range(len(values) - 1):
        a, b = key(values[i]), key(values[i + 1])
        try:
            if (a < b) if descending else (b < a):
                return i
        except TypeError:
            return i
    return -1


def _ordered(values: list[Any], key: Callable[[Any], Any], descending: bool) -> bool:
    return _first_break(values, key, descending) == -1


def _reads_as(text: str, amount: Decimal) -> bool:
    try:
        return read_number(text) == amount
    except ValueError:
        return False


def _agrees(screen: str, api: Any) -> bool | None:
    """Whether the screen text shows the API value; None when its number reads two ways."""
    if api is None:
        return screen.strip() in ("", "-")
    if isinstance(api, int | float) and not isinstance(api, bool):
        amount = Decimal(str(api))
        numbers = _NUMBER.findall(screen)
        usual = any(_reads_as(n, amount) for n in numbers)
        two_ways = [other for n in numbers if (other := comma_decimal_reading(n)) is not None]
        priced = any(unicodedata.category(ch) == "Sc" for ch in screen)
        if (usual and priced and two_ways) or (not usual and amount in two_ways):
            return None
        return usual
    expected = _text(api).strip().casefold()
    return expected in " ".join(screen.split()).casefold()


def _amount(call: Any, path: str) -> Decimal:
    path, _, how = path.partition("|")
    value = resolve(_body(call), path)
    how = how or ("count" if isinstance(value, list) else "value")
    if how == "count" and isinstance(value, list):
        return Decimal(len(value))
    if how == "sum" and isinstance(value, list):
        return sum((_numeric(v) for v in value), Decimal(0))
    if how == "value":
        return _numeric(value)
    raise PathError(f"{path}: |{how} does not fit a {type(value).__name__}")


def _numeric(value: Any) -> Decimal:
    if isinstance(value, bool) or not isinstance(value, int | float):
        raise PathError(f"{value!r} is not a number")
    return Decimal(str(value))


def _number(value: Decimal) -> int | float:
    return int(value) if value == value.to_integral_value() else float(value)


def _pass(message: str, expected: Any, actual: Any, calls: Sequence[Any]) -> Finding:
    return Finding(CHECK, "pass", message, expected, actual, _evidence(calls))


def _fail(message: str, expected: Any, actual: Any, calls: Sequence[Any]) -> Finding:
    return Finding(CHECK, "fail", message, expected, actual, _evidence(calls))


def _warn(message: str, expected: Any, actual: Any, calls: Sequence[Any]) -> Finding:
    return Finding(CHECK, "warn", message, expected, actual, _evidence(calls))


def _shape(call: Any, err: PathError, calls: Sequence[Any] | None = None) -> Finding:
    message = f"{_where(call)}: response shape not as expected: {err}"
    return Finding(CHECK, "warn", message, evidence=_evidence(calls or [call]))
