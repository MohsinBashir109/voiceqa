"""Known answers: signed-off cases prove a calculation; snapshots only notice drift.

A case in `.voiceqa/known-answers/*.toml` sends one API request and compares the response with
values a person signed off, from a source outside the app. A case without `signed_by` and
`signed_at` is a snapshot of the app's own output: it lives in `known-answers/snapshots/`, can
warn but never fail, and becomes a known answer only through a deliberate `sign`.
"""

from __future__ import annotations

import datetime as dt
import re
import tomllib
from collections.abc import Awaitable, Callable, Mapping, Sequence
from pathlib import Path
from typing import Any
from urllib.parse import urlencode, urlsplit

import tomli_w
from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator, model_validator

from voiceqa.checks import Finding, Status
from voiceqa.checks.consistency import Format, PercentUnit, _check_path, agree, resolve
from voiceqa.gate import SAFE_METHODS, Policy, Target, risky_word
from voiceqa.profile import _key_path
from voiceqa.redact import redact_json, redact_text, redact_url

CHECK = "known"
KNOWN_DIR = Path(".voiceqa") / "known-answers"
SNAPSHOTS_DIR = KNOWN_DIR / "snapshots"
OBSERVE_ONLY = "needs writes; this environment is observe-only"
_PAYMENTS = re.compile(r"\bpayments?\b", re.I)

# fetch(method, url, JSON body or None) -> (HTTP status, parsed JSON body)
Fetch = Callable[[str, str, Any], Awaitable[tuple[int, Any]]]

_SCALARS = (bool, int, float, str, dt.date)  # dt.datetime is a dt.date


class KnownAnswerError(Exception):
    """A case that cannot be read, written or signed; `problems` holds one line per problem."""

    def __init__(self, problems: list[str]) -> None:
        super().__init__("\n".join(problems))
        self.problems = problems


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid")


class Request(_Strict):
    """One API request, relative to the environment's url so a case cannot reach another host."""

    method: str = Field(pattern=r"^[A-Z]+$")
    path: str = Field(pattern=r"^/(?:[^/?#\s][^?#\s]*)?$")
    query: dict[str, Any] = {}
    body: Any = None

    @field_validator("query")
    @classmethod
    def _plain_query(cls, value: dict[str, Any]) -> dict[str, Any]:
        for key, item in value.items():
            if isinstance(item, bool) or not isinstance(item, str | int | float):
                raise ValueError(f"{key} must be text or a number")
        return value

    @field_validator("body")
    @classmethod
    def _json_body(cls, value: Any) -> Any:
        if value is not None and not isinstance(value, dict | list):
            raise ValueError("must be a table or an array (a JSON object or array)")
        return value

    @model_validator(mode="after")
    def _no_body_on_reads(self) -> Request:
        if self.body is not None and self.method in SAFE_METHODS:
            raise ValueError(f"a {self.method} request has no body: use query")
        return self

    def url(self, base_url: str = "") -> str:
        query = f"?{urlencode(self.query)}" if self.query else ""
        return f"{base_url.rstrip('/')}{self.path}{query}"


class Expected(_Strict):
    """One value the response must hold at `api`, compared the way consistency compares."""

    api: str
    value: Any
    format: Format
    tolerance: float = Field(default=0.0, ge=0)
    percent_unit: PercentUnit = "fraction"

    @field_validator("api")
    @classmethod
    def _one_value(cls, value: str) -> str:
        if "[*]" in _check_path(value):
            raise ValueError("an expected value names one value: use an index like [0], not [*]")
        return value

    @field_validator("value")
    @classmethod
    def _scalar(cls, value: Any) -> Any:
        if not isinstance(value, _SCALARS):
            raise ValueError("must be a number, text, a date or true/false")
        return value


class Case(_Strict):
    id: str = Field(pattern=r"^[A-Za-z0-9][A-Za-z0-9_.-]*$")
    description: str = Field(min_length=1)
    source: str = Field(min_length=1)
    signed_by: str | None = Field(default=None, pattern=r"\S")
    signed_at: dt.date | None = None
    request: Request | None = None
    # A hook for cases driven through screens; only API requests run today.
    steps: list[str] = []
    expected: list[Expected] = Field(min_length=1)

    @model_validator(mode="after")
    def _shape(self) -> Case:
        if (self.signed_by is None) != (self.signed_at is None):
            raise ValueError(
                "give signed_by and signed_at together: signed off by someone on a date, "
                "or neither for a snapshot"
            )
        if self.request is None and not self.steps:
            raise ValueError("needs a request")
        if self.request is not None and self.steps:
            raise ValueError("give a request or steps, not both")
        paths = [spec.api for spec in self.expected]
        if len(paths) != len(set(paths)):
            raise ValueError("each expected api path appears once")
        return self

    @property
    def signed(self) -> bool:
        return self.signed_by is not None


def loads_case(text: str, source: str = "case") -> Case:
    try:
        data = tomllib.loads(text)
    except tomllib.TOMLDecodeError as exc:
        raise KnownAnswerError([f"{source}: {exc}"]) from None
    return _validate(data, source)


def _validate(data: Mapping[str, Any], source: str) -> Case:
    try:
        return Case.model_validate(data)
    except ValidationError as exc:
        problems = [f"{source}: {_key_path(err['loc'])}: {err['msg']}" for err in exc.errors()]
        raise KnownAnswerError(problems) from None


def load_cases(project_dir: Path) -> list[Case]:
    """Signed cases, then snapshots; all problems are reported together."""
    cases: list[Case] = []
    problems: list[str] = []
    seen: dict[str, Path] = {}
    for folder, signed in ((KNOWN_DIR, True), (SNAPSHOTS_DIR, False)):
        for path in sorted((project_dir / folder).glob("*.toml")):
            try:
                case = loads_case(path.read_text(encoding="utf-8"), str(path))
            except OSError as exc:
                problems.append(f"{path}: cannot read: {exc.strerror}")
                continue
            except KnownAnswerError as exc:
                problems.extend(exc.problems)
                continue
            found = _misplaced(case, path, signed)
            if case.id in seen:
                found.append(f"{path}: id: {case.id!r} is already used by {seen[case.id]}")
            seen.setdefault(case.id, path)
            problems += found
            if not found:
                cases.append(case)
    if problems:
        raise KnownAnswerError(problems)
    return cases


def _misplaced(case: Case, path: Path, in_signed_folder: bool) -> list[str]:
    found: list[str] = []
    if case.id != path.stem:
        found.append(f"{path}: id: {case.id!r} does not match the file name {path.stem!r}")
    if in_signed_folder and not case.signed:
        found.append(
            f"{path}: signed_by: a case in known-answers/ must be signed off (signed_by and "
            "signed_at); the app's own output is a snapshot and belongs in known-answers/snapshots/"
        )
    if not in_signed_folder and case.signed:
        found.append(
            f"{path}: signed_by: a snapshot is not signed by hand; sign() moves it into "
            "known-answers/"
        )
    return found


def _risky(method: str, path: str) -> bool:
    if method.upper() in SAFE_METHODS:
        return False
    words = re.sub(r"[/_.\-]+", " ", urlsplit(path).path)
    # The method is the verb here: a write to a payments endpoint pays.
    if method.upper() == "DELETE" or _PAYMENTS.search(words):
        return True
    return risky_word(Target(path, words)) is not None


async def run_case(
    case: Case,
    fetch: Fetch,
    policy: Policy,
    *,
    base_url: str = "",
    evidence: Sequence[str] = (),
    confirmed: bool = False,
) -> list[Finding]:
    """Send the case's request and compare the response with its expected values.

    A signed case passes or fails; a snapshot passes or warns. Nothing is sent when the policy
    blocks the request (`observe`) or only plans (`dry_run`): a dry run returns the request it
    would send as the finding's `actual`.
    """
    proof = tuple(evidence)
    label = case.id if case.signed else f"{case.id} (snapshot, not signed off)"
    if case.request is None:
        return [_finding("warn", f"{label}: steps are not run yet; give the case a request", proof)]
    request = case.request
    url = request.url(base_url)
    shown = f"{request.method} {redact_url(url)}"
    if policy.blocks(request.method, url):
        return [_finding("warn", f"{label}: {shown} {OBSERVE_ONLY}", proof)]
    # Same rule as the gate: delete, send and pay need the user's own yes unless the env opts out.
    if _risky(request.method, request.path) and policy.confirm and not confirmed:
        return [_finding("warn", f"{label}: {shown} needs your confirmation; not sent", proof)]
    if policy.dry_run:
        plan = {"method": request.method, "url": redact_url(url), "body": redact_json(request.body)}
        expected = {spec.api: _plain(spec.value) for spec in case.expected}
        return [_finding("warn", f"{label}: dry run, not sent: {shown}", proof, expected, plan)]
    try:
        status, body = await fetch(request.method, url, request.body)
    except OSError as exc:
        message = f"{label}: {shown} could not be sent: {redact_text(str(exc))}"
        return [_finding("warn", message, proof)]
    return [_compare(case, label, status, body, (*proof, f"{shown} -> {status}"))]


def _compare(case: Case, label: str, status: int, body: Any, proof: tuple[str, ...]) -> Finding:
    # A snapshot is the app's own output: drift is worth a look, never a failure.
    worst: Status = "fail" if case.signed else "warn"
    if not 200 <= status < 300:
        return _finding(worst, f"{label}: the app answered {status}", proof, actual=body)
    was, now = ("expected", "got") if case.signed else ("was", "now")
    expected: dict[str, Any] = {}
    actual: dict[str, Any] = {}
    differences: dict[str, str] = {}
    for spec in case.expected:
        expected[spec.api] = _plain(spec.value)
        try:
            actual[spec.api] = resolve(body, spec.api)[0][1]
        except LookupError as exc:
            actual[spec.api] = None
            differences[spec.api] = f"the response has no {exc}"
            continue
        if not agree(spec.value, actual[spec.api], spec.format, spec.tolerance, spec.percent_unit):
            got = actual[spec.api]
            differences[spec.api] = f"{spec.api}: {was} {expected[spec.api]!r}, {now} {got!r}"
    count = len(case.expected)
    if not differences:
        if case.signed:
            message = f"{label}: {count} of {count} values match ({case.source})"
        else:
            message = f"{label}: unchanged, {count} values (proves no drift, not correctness)"
        return _finding("pass", message, proof, expected, actual)
    first = next(iter(differences.values()))
    what = "differ" if case.signed else "drifted"
    message = f"{label}: {len(differences)} of {count} values {what} ({first})"
    if case.signed:
        message += f"; source: {case.source}"
    return _finding(
        worst,
        message,
        proof,
        {p: expected[p] for p in differences},
        {p: actual[p] for p in differences},
    )


def _plain(value: Any) -> Any:
    return value.isoformat() if isinstance(value, dt.date) else value


def _finding(
    status: Status,
    message: str,
    evidence: tuple[str, ...],
    expected: Any = None,
    actual: Any = None,
) -> Finding:
    return Finding(CHECK, status, message, expected, actual, evidence)


async def snapshot(
    project_dir: Path,
    case_id: str,
    request: Request,
    fields: Mapping[str, Format],
    fetch: Fetch,
    policy: Policy,
    *,
    base_url: str = "",
    description: str = "",
) -> Path:
    """Save the app's current output for `request` as a snapshot and return its path.

    `fields` maps api paths (`[*]` fans out) to their format. A snapshot only ever notices
    drift; it proves nothing until a person signs it off with `sign`.
    """
    if not fields:
        raise KnownAnswerError(["give at least one api path to keep"])
    url = request.url(base_url)
    shown = f"{request.method} {redact_url(url)}"
    if policy.blocks(request.method, url):
        raise KnownAnswerError([f"{shown} {OBSERVE_ONLY}"])
    if policy.dry_run:
        raise KnownAnswerError([f"dry run: {shown} not sent, so there is nothing to snapshot"])
    status, body = await fetch(request.method, url, request.body)
    if not 200 <= status < 300:
        raise KnownAnswerError([f"{shown}: the app answered {status}; nothing to snapshot"])
    body = redact_json(body)
    expected: list[dict[str, Any]] = []
    for path, format in fields.items():
        try:
            found = resolve(body, path)
        except LookupError as exc:
            raise KnownAnswerError([f"{path}: the response has no {exc}"]) from None
        except ValueError as exc:
            raise KnownAnswerError([str(exc)]) from None
        for where, value in found:
            if value is not None and not isinstance(value, _SCALARS):
                raise KnownAnswerError([f"{where} is not a plain value"])
            # A blank expected value agrees with null, as consistency reads it.
            kept = "" if value is None else value
            expected.append({"api": where, "value": kept, "format": format})
    today = dt.date.today().isoformat()
    case = _validate(
        {
            "id": case_id,
            "description": description or f"Snapshot of {request.method} {request.path}",
            "source": f"the app's own output on {today}, not signed off",
            "request": request.model_dump(exclude_none=True),
            "expected": expected,
        },
        "snapshot",
    )
    if (project_dir / KNOWN_DIR / f"{case.id}.toml").exists():
        raise KnownAnswerError([f"{case.id} is already a signed case; a snapshot would shadow it"])
    target = project_dir / SNAPSHOTS_DIR / f"{case.id}.toml"
    _write(target, case, overwrite=True)
    return target


def sign(case_path: Path, signed_by: str) -> Path:
    """Sign off a snapshot: its values become a known answer in `known-answers/`.

    A deliberate call by the person who checked the values; nothing signs automatically.
    """
    if case_path.parent.name != "snapshots" or case_path.parent.parent.name != "known-answers":
        raise KnownAnswerError([f"{case_path}: only a snapshot in known-answers/snapshots/ signs"])
    if not signed_by.strip():
        raise KnownAnswerError(["signed_by needs the name of the person signing off"])
    try:
        case = loads_case(case_path.read_text(encoding="utf-8"), str(case_path))
    except OSError as exc:
        raise KnownAnswerError([f"{case_path}: cannot read: {exc.strerror}"]) from None
    if case.signed:
        raise KnownAnswerError([f"{case_path}: already signed by {case.signed_by}"])
    data = case.model_dump(exclude_none=True)
    signed = _validate(
        {**data, "signed_by": signed_by.strip(), "signed_at": dt.date.today()}, str(case_path)
    )
    target = case_path.parent.parent / case_path.name
    if target.exists():
        raise KnownAnswerError([f"{target} already exists; not overwritten"])
    _write(target, signed, overwrite=False)
    case_path.unlink()
    return target


def _write(path: Path, case: Case, *, overwrite: bool) -> None:
    if path.is_symlink():
        raise KnownAnswerError([f"{path} is a symlink; not written"])
    path.parent.mkdir(parents=True, exist_ok=True)
    text = tomli_w.dumps(case.model_dump(exclude_none=True, exclude_defaults=True))
    with path.open("w" if overwrite else "x", encoding="utf-8") as out:
        out.write(text)
