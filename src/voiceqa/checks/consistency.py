"""Consistency: the screen, the API and the database show the same values.

Field maps live in `.voiceqa/catalog/fields/*.toml`, one file per screen or API response.
This module compares text the caller already read; `read_screen` is the only browser helper.
"""

from __future__ import annotations

import datetime as dt
import re
import tomllib
import unicodedata
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal
from urllib.parse import urlsplit

from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator, model_validator

from voiceqa.checks import Finding, Status
from voiceqa.db import DatabaseError
from voiceqa.profile import _key_path

if TYPE_CHECKING:
    from playwright.async_api import Page

    from voiceqa.db import QueryResult, ReadOnlyDatabase

CHECK = "consistency"
FIELDS_DIR = Path(".voiceqa") / "catalog" / "fields"

Format = Literal["number", "percent", "currency", "date", "text"]
# How the API and database hold a percent: 0.125 (fraction) or 12.5 (points).
PercentUnit = Literal["fraction", "points"]

_KEY = r"[^.\[\]\s]+"
_STEP = rf"(?:{_KEY}|\[(?:\d+|\*)\])"
_PATH = re.compile(rf"{_STEP}(?:\.{_KEY}|\[(?:\d+|\*)\])*")
_TOKEN = re.compile(rf"({_KEY})|\[(\d+|\*)\]")
# The same bind-parameter pattern SQLAlchemy's text() uses.
_BIND = re.compile(r"(?<![:\w\\]):(\w+)(?!:)")
_REQUEST = re.compile(r"([A-Z]+) (\S+)")
_NUMBER = re.compile(r"[+-]?(?:\d{1,3}(?:,\d{3})+|\d+)?(?:\.\d+)?")
_ISO_CODE = re.compile(r"^[A-Z]{3}|[A-Z]{3}$")
_EPSILON = Decimal("1e-9")
_NEXT_SIBLING = "xpath=following-sibling::*[1]"

_DAY, _MINUTE, _SECOND = 86_400, 60, 1
# Day-first and month-first both parse; an ambiguous date agrees if either reading does.
_DATE_FORMATS = (
    ("%m/%d/%Y", _DAY),
    ("%d/%m/%Y", _DAY),
    ("%d.%m.%Y", _DAY),
    ("%Y/%m/%d", _DAY),
    ("%b %d, %Y", _DAY),
    ("%B %d, %Y", _DAY),
    ("%d %b %Y", _DAY),
    ("%d %B %Y", _DAY),
    ("%m/%d/%Y, %I:%M %p", _MINUTE),
    ("%m/%d/%Y %I:%M %p", _MINUTE),
    ("%m/%d/%Y, %I:%M:%S %p", _SECOND),
    ("%d/%m/%Y, %H:%M", _MINUTE),
    ("%d/%m/%Y, %H:%M:%S", _SECOND),
    ("%b %d, %Y, %I:%M %p", _MINUTE),
    ("%b %d, %Y %I:%M %p", _MINUTE),
    ("%B %d, %Y at %I:%M %p", _MINUTE),
    ("%d %b %Y, %H:%M", _MINUTE),
    ("%d %b %Y %H:%M", _MINUTE),
)


class FieldMapError(Exception):
    """A field map that cannot be read; `problems` holds one line per problem."""

    def __init__(self, problems: list[str]) -> None:
        super().__init__("\n".join(problems))
        self.problems = problems


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid")


def _check_path(path: str) -> str:
    if not _PATH.fullmatch(path):
        raise ValueError(f"{path!r} is not a path like data.items[*].price")
    return path


def _check_regex(pattern: str) -> None:
    try:
        re.compile(pattern)
    except re.error as exc:
        raise ValueError(f"{pattern!r} is not a valid regex: {exc}") from None


class MappedField(_Strict):
    """One value as the screen shows it, the API returns it, and the database holds it."""

    name: str = Field(min_length=1)
    selector: str | None = Field(default=None, min_length=1)
    label: str | None = Field(default=None, min_length=1)
    api: str
    format: Format = "text"
    tolerance: float = Field(default=0.0, ge=0)
    percent_unit: PercentUnit = "fraction"
    sql: str | None = Field(default=None, min_length=1)
    params: dict[str, str] = {}

    @field_validator("api")
    @classmethod
    def _api_path(cls, value: str) -> str:
        return _check_path(value)

    @field_validator("params")
    @classmethod
    def _param_paths(cls, value: dict[str, str]) -> dict[str, str]:
        for path in value.values():
            _check_path(path)
        return value

    @model_validator(mode="after")
    def _consistent(self) -> MappedField:
        if self.selector is not None and self.label is not None:
            raise ValueError("give selector or label, not both")
        if self.locator is None and self.sql is None:
            raise ValueError("needs a selector, a label or sql: otherwise nothing is compared")
        if self.sql is None:
            if self.params:
                raise ValueError("params without sql")
            return self
        named, given = set(_BIND.findall(self.sql)), set(self.params)
        if named != given:
            missing, unused = sorted(named - given), sorted(given - named)
            raise ValueError(
                f"sql and params disagree: missing params {missing}, unused params {unused}"
            )
        if "[*]" not in self.api and any("[*]" in p for p in self.params.values()):
            raise ValueError("a [*] param needs a [*] api path: it runs the query once per value")
        return self

    @property
    def locator(self) -> str | None:
        """The key this field's screen text is stored under."""
        return self.selector if self.selector is not None else self.label


class FieldMap(_Strict):
    """The fields of one screen or API response; `request` is "METHOD path-regex"."""

    name: str = Field(min_length=1)
    request: str
    url: str | None = Field(default=None, min_length=1)
    fields: list[MappedField] = Field(min_length=1)

    @field_validator("request")
    @classmethod
    def _request(cls, value: str) -> str:
        match = _REQUEST.fullmatch(value)
        if not match:
            raise ValueError('must be "METHOD path-regex", like "GET /api/orders/\\d+"')
        _check_regex(match[2])
        return value

    @field_validator("url")
    @classmethod
    def _url(cls, value: str | None) -> str | None:
        if value is not None:
            _check_regex(value)
        return value

    def matches_request(self, method: str, url: str) -> bool:
        want_method, pattern = self.request.split(" ", 1)
        path = urlsplit(url).path
        return method.upper() == want_method and re.fullmatch(pattern, path) is not None

    def matches_screen(self, url: str) -> bool:
        return self.url is not None and re.search(self.url, url) is not None


def loads_field_map(text: str, source: str = "field map") -> FieldMap:
    try:
        data = tomllib.loads(text)
    except tomllib.TOMLDecodeError as exc:
        raise FieldMapError([f"{source}: {exc}"]) from None
    try:
        return FieldMap.model_validate(data)
    except ValidationError as exc:
        problems = [f"{source}: {_key_path(err['loc'])}: {err['msg']}" for err in exc.errors()]
        raise FieldMapError(problems) from None


def load_field_maps(project_dir: Path) -> list[FieldMap]:
    """Every field map in the project's catalog; all problems are reported together."""
    maps: list[FieldMap] = []
    problems: list[str] = []
    for path in sorted((project_dir / FIELDS_DIR).glob("*.toml")):
        try:
            maps.append(loads_field_map(path.read_text(encoding="utf-8"), str(path)))
        except OSError as exc:
            problems.append(f"{path}: cannot read: {exc.strerror}")
        except FieldMapError as exc:
            problems.extend(exc.problems)
    if problems:
        raise FieldMapError(problems)
    return maps


def resolve(body: Any, path: str) -> list[tuple[str, Any]]:
    """Every (concrete path, value) `path` reaches in `body`; `[*]` fans out over a list."""
    found: list[tuple[str, Any]] = [("", body)]
    for key, index in _TOKEN.findall(_check_path(path)):
        reached: list[tuple[str, Any]] = []
        for where, value in found:
            if key:
                here = f"{where}.{key}" if where else key
                if not isinstance(value, Mapping) or key not in value:
                    raise LookupError(here)
                reached.append((here, value[key]))
                continue
            if not isinstance(value, list):
                raise LookupError(f"{where or 'the response'} as a list")
            indexes = range(len(value)) if index == "*" else [int(index)]
            for i in indexes:
                if i >= len(value):
                    raise LookupError(f"{where}[{i}]")
                reached.append((f"{where}[{i}]", value[i]))
        found = reached
    return found


@dataclass(frozen=True)
class _Reading:
    value: Decimal | dt.datetime | str | None
    places: int | None = None  # decimals shown; None for an exact number
    resolution: int = _SECOND  # seconds a shown date or time can stand for


def normalize(value: Any, format: Format) -> Decimal | dt.datetime | str | None:
    """`value` as a comparable value: Decimal, datetime, folded text, or None for blank."""
    return _readings(value, format)[0].value


def agree(
    a: Any, b: Any, format: Format, tolerance: float = 0.0, unit: PercentUnit = "fraction"
) -> bool:
    """Whether `a` and `b` show the same value, to the precision either one is shown at."""
    try:
        left, right = _readings(a, format, unit), _readings(b, format, unit)
    except ValueError:
        return False
    return any(_close(x, y, tolerance) for x in left for y in right)


def _readings(value: Any, format: Format, unit: PercentUnit = "fraction") -> list[_Reading]:
    if value is None or (isinstance(value, str) and not value.strip()):
        return [_Reading(None)]
    if format == "text":
        return [_Reading(" ".join(str(value).split()).casefold())]
    if format == "date":
        return _dates(value)
    if isinstance(value, bool) or not isinstance(value, int | float | Decimal | str):
        raise ValueError(f"not a {format}: {value!r}")
    if not isinstance(value, str):
        exact = Decimal(str(value))
        if not exact.is_finite():
            raise ValueError(f"not a {format}: {value!r}")
        # One reading only: accepting both would let a 100x unit bug pass.
        if format == "percent" and unit == "points":
            return [_Reading(exact / 100)]
        return [_Reading(exact)]
    text = value.strip()
    if format == "percent" and text.endswith("%"):
        shown = _number(text[:-1])
        return [_Reading(shown / 100, _places(shown) + 2)]
    shown = _number(text, currency=format == "currency")
    readings = [_Reading(shown, _places(shown))]
    if format == "percent":
        readings.append(_Reading(shown / 100, _places(shown) + 2))
    return readings


def _number(text: str, *, currency: bool = False) -> Decimal:
    s = "".join(text.split()).replace("\u2212", "-")
    if currency:
        s = _ISO_CODE.sub("", s)
        s = "".join(ch for ch in s if unicodedata.category(ch) != "Sc")
    negative = s.startswith("(") and s.endswith(")")
    if negative:
        s = s[1:-1]
    if not any(ch.isdigit() for ch in s) or not _NUMBER.fullmatch(s):
        raise ValueError(f"not a number: {text!r}")
    try:
        number = Decimal(s.replace(",", ""))
    except InvalidOperation:
        raise ValueError(f"not a number: {text!r}") from None
    return -number if negative else number


def _places(number: Decimal) -> int:
    exponent = number.as_tuple().exponent
    return max(0, -exponent) if isinstance(exponent, int) else 0


def _dates(value: Any) -> list[_Reading]:
    if isinstance(value, dt.datetime):
        return [_Reading(value)]
    if isinstance(value, dt.date):
        return [_Reading(dt.datetime.combine(value, dt.time()), resolution=_DAY)]
    if not isinstance(value, str):
        raise ValueError(f"not a date: {value!r}")
    text = " ".join(value.split())
    try:
        return [_Reading(dt.datetime.combine(dt.date.fromisoformat(text), dt.time()), None, _DAY)]
    except ValueError:
        pass
    try:
        parsed = dt.datetime.fromisoformat(text)
        seconds = re.search(r"\d:\d\d:\d\d", text) is not None
        return [_Reading(parsed, resolution=_SECOND if seconds else _MINUTE)]
    except ValueError:
        pass
    found: list[_Reading] = []
    for pattern, resolution in _DATE_FORMATS:
        try:
            found.append(_Reading(dt.datetime.strptime(text, pattern), resolution=resolution))
        except ValueError:
            continue
    if not found:
        raise ValueError(f"not a date: {value!r}")
    return found


def _close(x: _Reading, y: _Reading, tolerance: float) -> bool:
    if x.value is None or y.value is None:
        return x.value is None and y.value is None
    if isinstance(x.value, str) or isinstance(y.value, str):
        return x.value == y.value
    if isinstance(x.value, dt.datetime) and isinstance(y.value, dt.datetime):
        resolution = max(x.resolution, y.resolution)
        return _same_time(x.value, y.value, resolution, tolerance)
    if isinstance(x.value, Decimal) and isinstance(y.value, Decimal):
        shown = [p for p in (x.places, y.places) if p is not None]
        same_precision = len(shown) == 2 and shown[0] == shown[1]
        # Either side may have rounded half up or half down to the precision it shows.
        slack = Decimal(5).scaleb(-min(shown) - 1) if shown and not same_precision else 0
        return abs(x.value - y.value) <= slack + Decimal(str(tolerance)) + _EPSILON
    return False


def _same_time(a: dt.datetime, b: dt.datetime, resolution: int, tolerance: float) -> bool:
    pairs = [(a, b)]
    if (a.tzinfo is None) != (b.tzinfo is None):
        aware, naive = (a, b) if a.tzinfo is not None else (b, a)
        # A screen without a zone shows either the stored wall time or the browser's local time.
        pairs = [
            (aware.replace(tzinfo=None), naive),
            (aware.astimezone().replace(tzinfo=None), naive),
        ]
    return any(
        abs((_floor(p, resolution) - _floor(q, resolution)).total_seconds()) <= tolerance
        for p, q in pairs
    )


def _floor(t: dt.datetime, resolution: int) -> dt.datetime:
    seconds = t.hour * 3600 + t.minute * 60 + t.second
    return t - dt.timedelta(seconds=seconds % resolution, microseconds=t.microsecond)


def evaluate(
    field_map: FieldMap,
    response: Any,
    *,
    screen: Mapping[str, str | Sequence[str]] | None = None,
    db: ReadOnlyDatabase | None = None,
    evidence: Sequence[str] = (),
) -> list[Finding]:
    """Compare each field: screen text with the API response, the API with the database.

    `screen` maps a field's locator to the text read from the page (one string per element);
    `response` is the captured JSON body; `evidence` paths are attached to every finding.
    """
    proof = tuple(evidence)
    findings: list[Finding] = []
    no_database: list[str] = []
    for spec in field_map.fields:
        label = f"{field_map.name}: {spec.name}"
        try:
            api = resolve(response, spec.api)
        except LookupError as exc:
            findings.append(_finding("fail", f"{label}: the API response has no {exc}", proof))
            continue
        layers = ["API"]
        problems: list[Finding] = []
        if spec.locator is not None and screen is not None:
            texts = screen.get(spec.locator)
            if texts is None:
                problems.append(_finding("warn", f"{label}: not read from the screen", proof))
            else:
                problem = _screen_vs_api(label, spec, api, texts, proof)
                layers.insert(0, "screen")
                problems += [problem] if problem else []
        if spec.sql is not None:
            if db is None:
                no_database.append(spec.name)
            else:
                problem = _api_vs_db(label, spec, api, response, db, proof)
                layers.append("database")
                problems += [problem] if problem else []
        if problems:
            findings += problems
        elif len(layers) > 1:
            count = f"{len(api)} value{'' if len(api) == 1 else 's'}"
            findings.append(_finding("pass", f"{label}: {' = '.join(layers)} ({count})", proof))
    if no_database:
        skipped = ", ".join(no_database)
        message = f"{field_map.name}: database not checked, none for this run ({skipped})"
        findings.append(_finding("warn", message, proof))
    return findings


def _finding(
    status: Status,
    message: str,
    evidence: tuple[str, ...],
    expected: Any = None,
    actual: Any = None,
) -> Finding:
    return Finding(CHECK, status, message, expected, actual, evidence)


def _screen_vs_api(
    label: str,
    spec: MappedField,
    api: list[tuple[str, Any]],
    texts: str | Sequence[str],
    proof: tuple[str, ...],
) -> Finding | None:
    shown = [texts] if isinstance(texts, str) else list(texts)
    if "[*]" not in spec.api and len(shown) != 1:
        if not shown:
            return _finding("fail", f"{label}: not on the screen ({spec.locator})", proof)
        message = f"{label}: {len(shown)} elements match {spec.locator!r}; one value needs one"
        return _finding("warn", message, proof)
    if len(shown) != len(api):
        message = f"{label}: the screen shows {len(shown)} values, the API has {len(api)}"
        return _finding("fail", message, proof, len(api), len(shown))
    return _differences(label, spec, "screen", api, shown, proof)


def _api_vs_db(
    label: str,
    spec: MappedField,
    api: list[tuple[str, Any]],
    response: Any,
    db: ReadOnlyDatabase,
    proof: tuple[str, ...],
) -> Finding | None:
    try:
        stored = _db_values(spec, response, db, len(api))
    except DatabaseError as exc:
        fix = f" {exc.fix}" if exc.fix else ""
        return _finding("warn", f"{label}: the database was not checked: {exc}.{fix}", proof)
    except (LookupError, ValueError) as exc:
        return _finding("warn", f"{label}: the database was not checked: {exc}", proof)
    if len(stored) != len(api):
        message = f"{label}: the database has {len(stored)} values, the API has {len(api)}"
        return _finding("fail", message, proof, len(stored), len(api))
    return _differences(label, spec, "database", api, stored, proof)


def _differences(
    label: str,
    spec: MappedField,
    other: str,
    api: list[tuple[str, Any]],
    values: list[Any],
    proof: tuple[str, ...],
) -> Finding | None:
    """A failing finding for every value `other` shows differently from the API, or None."""
    bad = [
        (path, api_value, value)
        for (path, api_value), value in zip(api, values, strict=True)
        if not agree(value, api_value, spec.format, spec.tolerance, spec.percent_unit)
    ]
    if not bad:
        return None
    path, api_value, value = bad[0]
    message = (
        f"{label}: {other} and API differ in {len(bad)} of {len(api)} "
        f"({path}: API {api_value!r}, {other} {value!r})"
    )
    api_side = {p: a for p, a, _ in bad}
    other_side = {p: v for p, _, v in bad}
    # The screen is checked against the API; the API is checked against what is stored.
    if other == "screen":
        return _finding("fail", message, proof, api_side, other_side)
    return _finding("fail", message, proof, other_side, api_side)


def _db_values(spec: MappedField, response: Any, db: ReadOnlyDatabase, count: int) -> list[Any]:
    assert spec.sql is not None
    fanned = {k: p for k, p in spec.params.items() if "[*]" in p}
    fixed = {k: _scalar(response, p) for k, p in spec.params.items() if k not in fanned}
    if not fanned:
        return _column(db.query(spec.sql, fixed))
    per_value: dict[str, list[Any]] = {}
    for key, path in fanned.items():
        per_value[key] = [_plain(v, p) for p, v in resolve(response, path)]
        if len(per_value[key]) != count:
            raise ValueError(f"{path} has {len(per_value[key])} values, {spec.api} has {count}")
    values: list[Any] = []
    for i in range(count):
        rows = _column(db.query(spec.sql, {**fixed, **{k: v[i] for k, v in per_value.items()}}))
        if len(rows) > 1:
            raise ValueError(f"the query returned {len(rows)} rows for one value; it needs one")
        values.append(rows[0] if rows else None)
    return values


def _scalar(response: Any, path: str) -> Any:
    found = resolve(response, path)
    if len(found) != 1:
        raise ValueError(f"{path} must name one value")
    return _plain(found[0][1], path)


def _plain(value: Any, path: str) -> Any:
    if isinstance(value, Mapping | list):
        raise ValueError(f"{path} is not a plain value")
    return value


def _column(result: QueryResult) -> list[Any]:
    if not result["columns"]:
        raise ValueError("the query returned no columns")
    return [row[0] for row in result["rows"]]


async def read_screen(page: Page, fields: Iterable[MappedField]) -> dict[str, list[str]]:
    """The text of each field's elements on `page`, keyed by the field's locator."""
    texts: dict[str, list[str]] = {}
    for spec in fields:
        if spec.selector is not None:
            texts[spec.selector] = await page.locator(spec.selector).all_inner_texts()
        elif spec.label is not None:
            # A label's value is the element right after it: th/td, dt/dd, span/span.
            value = page.get_by_text(spec.label, exact=True).locator(_NEXT_SIBLING)
            texts[spec.label] = await value.all_inner_texts()
    return texts
