"""Rules: app-wide invariants a person accepts, proven over the API calls captured in a run.

Rules live in `.voiceqa/catalog/rules/*.toml` as `[[rules]]` tables; any file may also name
generic rules to `disable`. Only an accepted rule can fail a run: a proposed one warns.
Paths use apimode's syntax (`data.items[*].id`, `data[category=books].products`), plus
`{param}` for a request query param and `@items` / `@total` for wherever the response keeps
its list or total.
"""

from __future__ import annotations

import re
import tomllib
from collections import Counter
from collections.abc import Iterator, Mapping, Sequence
from dataclasses import replace
from decimal import Decimal
from pathlib import Path
from typing import Annotated, Any, Literal, Self
from urllib.parse import urlsplit

from pydantic import AfterValidator, BaseModel, ConfigDict, Field, ValidationError, model_validator

from voiceqa.checks import Finding, Status
from voiceqa.checks.apimode import (
    ITEMS,
    TOTALS,
    PathError,
    _amount,
    _body,
    _evidence,
    _get,
    _number,
    _query,
    _text,
    _where,
    resolve,
)
from voiceqa.checks.consistency import _REQUEST, _check_regex
from voiceqa.profile import _key_path
from voiceqa.redact import is_secret_key

CHECK = "rules"
RULES_DIR = Path(".voiceqa") / "catalog" / "rules"
MAX_LISTED = 10

_SLUG = r"^[a-z0-9]+(?:-[a-z0-9]+)*$"
_PATH = re.compile(r"(?:@items|@total)?(?:[^\s|@{}]|\{\w+\})*")
_PLACEHOLDER = re.compile(r"\{(\w+)\}")
_AUTO = re.compile(r"@(items|total)")
_STAR = re.compile(r"\[\*\]|(?:^|\.)\*(?=[.\[]|$)")
_WORD = re.compile(r"[A-Z]?[a-z]+|[A-Z]+(?![a-z])|\d+")


class RuleError(Exception):
    """Rules that cannot be read; `problems` holds one line per problem."""

    def __init__(self, problems: list[str]) -> None:
        super().__init__("\n".join(problems))
        self.problems = problems


def _path(value: str) -> str:
    if not value or not _PATH.fullmatch(value):
        raise ValueError(f"{value!r} is not a path like data.items[*].price")
    return value


def _reduced_path(value: str) -> str:
    path, bar, how = value.partition("|")
    if not path or not _PATH.fullmatch(path) or (bar and how not in ("sum", "count")):
        raise ValueError(f"{value!r} is not a path like data.total or data.items[*].qty|sum")
    return value


def _request(value: str) -> str:
    match = _REQUEST.fullmatch(value)
    if not match:
        raise ValueError('must be "METHOD path-regex", like "GET /api/orders/\\d+"')
    _check_regex(match[2])
    return value


def _regex(value: str) -> str:
    _check_regex(value)
    return value


RulePath = Annotated[str, AfterValidator(_path)]
ReducedPath = Annotated[str, AfterValidator(_reduced_path)]
Request = Annotated[str, AfterValidator(_request)]
Regex = Annotated[str, AfterValidator(_regex)]
Scalar = str | int | float | bool


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid")


class Unique(_Strict):
    """No value at `path` (e.g. data.items[*].id) repeats within a response."""

    type: Literal["unique"]
    path: RulePath


class Equals(_Strict):
    """Every value at `path` equals `value`, or the request's query `param`."""

    type: Literal["equals"]
    path: RulePath
    value: Scalar | None = None
    param: str | None = Field(default=None, min_length=1)

    @model_validator(mode="after")
    def _one_source(self) -> Self:
        if (self.value is None) == (self.param is None):
            raise ValueError("give value or param, exactly one")
        return self


class _Members(_Strict):
    path: RulePath
    values: list[Scalar] | None = None
    other: Request | None = None
    other_path: RulePath | None = None

    @model_validator(mode="after")
    def _one_source(self) -> Self:
        if self.values is not None and (self.other or self.other_path):
            raise ValueError("give values, or other with other_path, not both")
        if self.values is None and not (self.other and self.other_path):
            raise ValueError("give values, or other with other_path")
        return self


class Subset(_Members):
    """Every value at `path` is one of `values`, or of the values another response holds."""

    type: Literal["subset"]


class SameSet(_Members):
    """The values at `path` are exactly `values`, or the values another response holds."""

    type: Literal["same_set"]


class Range(_Strict):
    """Numbers at `path`, or under keys matching `keys`, stay within min..max.

    `keys` is a regex matched against a whole key name or one of its words (line_total,
    unitPrice), case insensitive.
    """

    type: Literal["range"]
    path: RulePath | None = None
    keys: Regex | None = None
    min: float | None = None
    max: float | None = None

    @model_validator(mode="after")
    def _bounds(self) -> Self:
        if (self.path is None) == (self.keys is None):
            raise ValueError("give path or keys, exactly one")
        if self.min is None and self.max is None:
            raise ValueError("give min, max or both")
        if self.min is not None and self.max is not None and self.min > self.max:
            raise ValueError("min is above max")
        return self


class CrossTotal(_Strict):
    """A number at `path` compared with one in `other` (or the same) response.

    Each path ends in a number, or in a list that is counted; `|sum` adds a list of numbers.
    """

    type: Literal["cross_total"]
    path: ReducedPath
    op: Literal["==", ">=", "<="] = "=="
    other: Request | None = None
    other_path: ReducedPath


class Forbidden(_Strict):
    """Nothing at `path`, no key matching `key`, no value matching `pattern`, no secret key."""

    type: Literal["forbidden"]
    path: RulePath | None = None
    key: Regex | None = None
    pattern: Regex | None = None
    secret_keys: bool = False

    @model_validator(mode="after")
    def _something(self) -> Self:
        if self.path is None and self.key is None and self.pattern is None and not self.secret_keys:
            raise ValueError("give path, key, pattern or secret_keys = true")
        return self


class StatusCode(_Strict):
    """Response status codes stay within min..max, e.g. max = 499 for no server errors."""

    type: Literal["status"]
    min: int = Field(default=100, ge=100, le=599)
    max: int = Field(default=599, ge=100, le=599)


Check = Annotated[
    Unique | Equals | Subset | SameSet | Range | CrossTotal | Forbidden | StatusCode,
    Field(discriminator="type"),
]


class Rule(_Strict):
    """One invariant: what must hold (`check`) on which calls (`scope` and params)."""

    id: str = Field(pattern=_SLUG)
    statement: str = Field(min_length=1)
    status: Literal["proposed", "accepted"] = "proposed"
    scope: Request | None = None
    with_params: list[str] = []
    without_params: list[str] = []
    check: Check


class RuleFile(_Strict):
    rules: list[Rule] = []
    disable: list[str] = []


GENERIC_RULES: tuple[Rule, ...] = (
    Rule(
        id="generic-ids-unique",
        statement="Ids in a list response are unique.",
        status="accepted",
        check=Unique(type="unique", path="@items[*].id"),
    ),
    Rule(
        id="generic-non-negative",
        statement="Prices, totals, amounts, counts and quantities are never negative.",
        status="accepted",
        check=Range(type="range", keys="price|subtotal|total|amount|count|qty|quantity", min=0),
    ),
    Rule(
        id="generic-total-covers-items",
        statement="A list's total is at least the number of items it returns.",
        status="accepted",
        check=CrossTotal(type="cross_total", path="@total", op=">=", other_path="@items|count"),
    ),
    Rule(
        id="generic-no-server-errors",
        statement="No request ends in a server error (5xx).",
        status="accepted",
        check=StatusCode(type="status", max=499),
    ),
    Rule(
        id="generic-no-secrets",
        statement="No response carries a secret-looking key such as a token or a password.",
        status="accepted",
        check=Forbidden(type="forbidden", secret_keys=True),
    ),
)


def loads_rules(text: str, source: str = "rules") -> RuleFile:
    try:
        data = tomllib.loads(text)
    except tomllib.TOMLDecodeError as exc:
        raise RuleError([f"{source}: {exc}"]) from None
    try:
        return RuleFile.model_validate(data)
    except ValidationError as exc:
        problems = [f"{source}: {_key_path(err['loc'])}: {err['msg']}" for err in exc.errors()]
        raise RuleError(problems) from None


def load_rules(project_dir: Path, *, generic: bool = True) -> list[Rule]:
    """The project's rules, then the generic rules it does not disable; all problems at once."""
    problems: list[str] = []
    parsed: list[tuple[str, RuleFile]] = []
    for path in sorted((project_dir / RULES_DIR).glob("*.toml")):
        try:
            parsed.append((str(path), loads_rules(path.read_text(encoding="utf-8"), str(path))))
        except OSError as exc:
            problems.append(f"{path}: cannot read: {exc.strerror}")
        except RuleError as exc:
            problems.extend(exc.problems)
    generic_ids = {rule.id for rule in GENERIC_RULES}
    seen: dict[str, str] = {}
    disabled: set[str] = set()
    rules: list[Rule] = []
    for source, rule_file in parsed:
        for i, rule in enumerate(rule_file.rules):
            where = f"{source}: rules[{i}].id"
            if rule.id in generic_ids:
                problems.append(f"{where}: {rule.id!r} is a generic rule; disable it instead")
            elif rule.id in seen:
                problems.append(f"{where}: {rule.id!r} is already used at {seen[rule.id]}")
            else:
                seen[rule.id] = f"{source}: rules[{i}]"
                rules.append(rule)
        for i, name in enumerate(rule_file.disable):
            if name not in generic_ids:
                known = ", ".join(sorted(generic_ids))
                problems.append(f"{source}: disable[{i}]: {name!r} is not a generic rule ({known})")
        disabled.update(rule_file.disable)
    if problems:
        raise RuleError(problems)
    if generic:
        rules += [rule for rule in GENERIC_RULES if rule.id not in disabled]
    return rules


def evaluate(rules: Sequence[Rule], calls: Sequence[Any]) -> list[Finding]:
    """One finding per rule that applies to a call; a rule matching no call yields nothing.

    `calls` are captured calls or `load_api` dicts. A proposed rule never fails: what would
    fail is a warn, and its messages start with "proposed: ".
    """
    findings = []
    for rule in rules:
        finding = _evaluate(rule, calls)
        if finding is None:
            continue
        if rule.status == "proposed":
            status = "warn" if finding.status == "fail" else finding.status
            finding = replace(finding, status=status, message=f"proposed: {finding.message}")
        findings.append(finding)
    return findings


class _Skip(Exception):
    """The rule does not apply to this call."""


def _evaluate(rule: Rule, calls: Sequence[Any]) -> Finding | None:
    checked: list[Any] = []
    broken: list[tuple[Any, list[str], list[Any]]] = []
    unread: list[tuple[Any, str]] = []
    for call in calls:
        if not _in_scope(rule, call):
            continue
        try:
            problems, used = _run(rule.check, call, calls)
        except _Skip:
            continue
        except PathError as err:
            unread.append((call, str(err)))
            continue
        checked.append(call)
        if problems:
            broken.append((call, problems, used))
    if broken:
        call, problems, _ = broken[0]
        message = (
            f"{rule.id}: {len(broken)} of {len(checked)} calls break it; "
            f"{_where(call)}: {problems[0]}"
        )
        actual = [{"call": _evidence([c])[0], "problems": p[:MAX_LISTED]} for c, p, _ in broken]
        involved = [each for c, _, used in broken for each in (c, *used)]
        return _finding("fail", message, rule, actual[:MAX_LISTED], involved)
    if unread:
        call, reason = unread[0]
        message = (
            f"{rule.id}: {len(unread)} of {len(unread) + len(checked)} calls could not be "
            f"checked; {_where(call)}: {reason}"
        )
        return _finding("warn", message, rule, None, [c for c, _ in unread])
    if checked:
        count = f"{len(checked)} call{'' if len(checked) == 1 else 's'}"
        return _finding("pass", f"{rule.id}: holds on {count}", rule, len(checked), checked)
    return None


def _finding(
    status: Status,
    message: str,
    rule: Rule,
    actual: Any,
    calls: Sequence[Any],
) -> Finding:
    evidence = tuple(dict.fromkeys(_evidence(calls)))
    return Finding(CHECK, status, message, rule.statement, actual, evidence)


def _in_scope(rule: Rule, call: Any) -> bool:
    if rule.scope is not None and not _matches(rule.scope, call):
        return False
    query = _query(call)
    return all(p in query for p in rule.with_params) and not any(
        p in query for p in rule.without_params
    )


def _matches(request: str, call: Any) -> bool:
    method, pattern = request.split(" ", 1)
    path = urlsplit(str(_get(call, "url") or "")).path
    return str(_get(call, "method") or "GET").upper() == method and bool(
        re.fullmatch(pattern, path)
    )


def _run(check: Check, call: Any, calls: Sequence[Any]) -> tuple[list[str], list[Any]]:
    """The problems `check` finds on `call`, and any other call it compared against."""
    if isinstance(check, StatusCode):
        status = _get(call, "status")
        if not isinstance(status, int):
            raise _Skip
        return ([] if check.min <= status <= check.max else [f"status {status}"]), []
    body = _response(call)
    query = _query(call)
    if isinstance(check, Unique):
        values = [_text(v) for v in _values(body, check.path, query)]
        repeats = [v for v, n in Counter(values).items() if n > 1]
        return ([f"{len(repeats)} values repeat: {repeats[:MAX_LISTED]}"] if repeats else []), []
    if isinstance(check, Equals):
        want = _param(query, check.param) if check.param else check.value
        values = _values(body, check.path, query)
        off = [v for v in values if _text(v) != _text(want)]
        if not off:
            return [], []
        return [f"{len(off)} of {len(values)} values are not {want!r}: {off[:MAX_LISTED]}"], []
    if isinstance(check, Subset | SameSet):
        return _members(check, body, query, calls)
    if isinstance(check, Range):
        return _range(check, body, query), []
    if isinstance(check, CrossTotal):
        return _cross_total(check, call, query, calls)
    if isinstance(check, Forbidden):
        return _forbidden(check, body, query), []
    raise TypeError(f"unknown check {check!r}")


def _response(call: Any) -> Any:
    status = _get(call, "status")
    body = _body(call)
    # An error response describes the error, not the data a rule is about.
    if body is None or (isinstance(status, int) and not 200 <= status < 300):
        raise _Skip
    return body


def _param(query: Mapping[str, list[str]], name: str) -> str:
    if name not in query:
        raise _Skip
    return query[name][0]


def _filled(path: str, query: Mapping[str, list[str]]) -> str:
    return _PLACEHOLDER.sub(lambda m: _param(query, m[1]), path)


def _concrete(body: Any, path: str, query: Mapping[str, list[str]]) -> str:
    path = _filled(path, query)
    auto = _AUTO.match(path)
    if auto is None:
        return path
    found = _locate(body, ITEMS, list) if auto[1] == "items" else _locate(body, TOTALS, int)
    if found is None:
        raise _Skip
    return found + path[auto.end() :]


def _locate(body: Any, names: Sequence[str], kind: type) -> str | None:
    """The path to where apimode finds a list or total; envelopes keep it under `data`."""
    if kind is list and isinstance(body, list):
        return ""
    where = ""
    while isinstance(body, Mapping):
        for name in names:
            value = body.get(name)
            if isinstance(value, kind) and not isinstance(value, bool):
                return where + name
        body = body.get("data")
        where += "data."
    return None


def _values(body: Any, path: str, query: Mapping[str, list[str]]) -> list[Any]:
    try:
        return _flat(resolve(body, _concrete(body, path, query)))
    except PathError:
        # A generic rule's guessed path that does not fit just means the rule does not apply.
        if path.startswith("@"):
            raise _Skip from None
        raise


def _flat(value: Any) -> list[Any]:
    if isinstance(value, list):
        return [v for item in value for v in _flat(item)]
    return [value]


def _other(calls: Sequence[Any], request: str) -> Any:
    for call in reversed(calls):
        if not _matches(request, call):
            continue
        try:
            _response(call)
        except _Skip:
            continue
        return call
    raise PathError(f"no {request} response in the run to compare with")


def _members(
    check: Subset | SameSet, body: Any, query: Mapping[str, list[str]], calls: Sequence[Any]
) -> tuple[list[str], list[Any]]:
    got = {_text(v) for v in _values(body, check.path, query)}
    used: list[Any] = []
    if check.values is not None:
        allowed = {_text(v) for v in check.values}
    else:
        assert check.other is not None
        assert check.other_path is not None
        other = _other(calls, check.other)
        allowed = {_text(v) for v in _values(_body(other), check.other_path, query)}
        used = [other]
    extra = sorted(got - allowed)
    missing = sorted(allowed - got) if isinstance(check, SameSet) else []
    problems = [f"not allowed: {extra[:MAX_LISTED]}"] if extra else []
    problems += [f"missing: {missing[:MAX_LISTED]}"] if missing else []
    return problems, used


def _range(check: Range, body: Any, query: Mapping[str, list[str]]) -> list[str]:
    if check.path is not None:
        found = [(check.path, v) for v in _values(body, check.path, query) if v is not None]
    else:
        assert check.keys is not None
        found = [
            (where, v)
            for where, key, v in _entries(body)
            if key is not None and _number_value(v) and _key_matches(check.keys, key)
        ]
    problems = []
    for where, value in found:
        if not _number_value(value):
            problems.append(f"{where}: {value!r} is not a number")
        elif check.min is not None and value < check.min:
            problems.append(f"{where} is {value}, below {_number(Decimal(str(check.min)))}")
        elif check.max is not None and value > check.max:
            problems.append(f"{where} is {value}, above {_number(Decimal(str(check.max)))}")
    return problems[:MAX_LISTED]


def _cross_total(
    check: CrossTotal, call: Any, query: Mapping[str, list[str]], calls: Sequence[Any]
) -> tuple[list[str], list[Any]]:
    other = _other(calls, check.other) if check.other else call
    left = _amount_at(call, check.path, query)
    right = _amount_at(other, check.other_path, query)
    holds = {"==": left == right, ">=": left >= right, "<=": left <= right}[check.op]
    used = [] if other is call else [other]
    if holds:
        return [], used
    message = (
        f"{_filled(check.path, query)} is {_number(left)}, "
        f"{_filled(check.other_path, query)} is {_number(right)}; "
        f"expected {check.op}"
    )
    return [message], used


def _amount_at(call: Any, path: str, query: Mapping[str, list[str]]) -> Decimal:
    try:
        return _amount(call, _concrete(_response(call), path, query))
    except PathError:
        if path.startswith("@"):
            raise _Skip from None
        raise


def _forbidden(check: Forbidden, body: Any, query: Mapping[str, list[str]]) -> list[str]:
    problems = []
    if check.path is not None:
        hits = _present(body, _concrete(body, check.path, query))
        if hits:
            problems.append(f"{check.path} is present ({len(hits)})")
    for where, key, value in _entries(body):
        if check.key is not None and key is not None and _key_matches(check.key, key):
            problems.append(f"key {where} matches {check.key!r}")
        # A null value under a secret-looking name carries nothing.
        if check.secret_keys and key is not None and value is not None and is_secret_key(key):
            problems.append(f"secret-looking key {where}")
        if check.pattern and _scalar(value) and re.search(check.pattern, _text(value)):
            problems.append(f"{where} matches {check.pattern!r}")
    return problems[:MAX_LISTED]


def _present(value: Any, path: str) -> list[Any]:
    """Whatever `path` reaches; unlike resolve, elements without it are skipped."""
    star = _STAR.search(path)
    try:
        found = resolve(value, path[: star.start()] if star else path)
    except PathError:
        return []
    if star is None:
        return [found]
    if not isinstance(found, list):
        return []
    rest = path[star.end() :].lstrip(".")
    return [hit for item in found for hit in _present(item, rest)] if rest else list(found)


def _entries(value: Any, where: str = "") -> Iterator[tuple[str, str | None, Any]]:
    """Every value below `value` with its path and key (None for a list element)."""
    if isinstance(value, Mapping):
        for key, item in value.items():
            here = f"{where}.{key}" if where else str(key)
            yield here, str(key), item
            yield from _entries(item, here)
    elif isinstance(value, list):
        for i, item in enumerate(value):
            here = f"{where}[{i}]"
            yield here, None, item
            yield from _entries(item, here)


def _key_matches(pattern: str, key: str) -> bool:
    return any(re.fullmatch(pattern, word, re.IGNORECASE) for word in [key, *_WORD.findall(key)])


def _number_value(value: Any) -> bool:
    return isinstance(value, int | float) and not isinstance(value, bool)


def _scalar(value: Any) -> bool:
    return isinstance(value, str) or _number_value(value)
