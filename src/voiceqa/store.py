"""Run folders under `~/Desktop/voiceqa-runs/<project>/`, each project's SQLite index, the viewer.

The root is `$VOICEQA_RUNS_DIR` when set; nothing is written inside the project. A run folder is
plain JSON, PNG, HAR and Markdown, so it can be read without voiceqa, plus the HTML pages of
`voiceqa.viewer`. Every value passes through `voiceqa.redact` before it is written.
"""

import json
import os
import re
import secrets
import shutil
import sqlite3
import tomllib
from collections.abc import Iterable, Iterator, Mapping, Sequence
from contextlib import closing, contextmanager, suppress
from dataclasses import asdict, astuple, dataclass, is_dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, Literal, get_args
from urllib.parse import parse_qsl

from voiceqa import __version__, viewer
from voiceqa.redact import (
    REDACTED,
    mask_known,
    redact_headers,
    redact_json,
    redact_text,
    redact_url,
)

RUNS_ENV = "VOICEQA_RUNS_DIR"
# Where earlier versions kept runs inside the project; only the doctor still looks there.
LEGACY_RUNS_DIR = Path(".voiceqa") / "runs"
PROFILE_FILE = Path(".voiceqa") / "profile.toml"
INDEX_NAME = "index.sqlite"
KEEP_RUNS = 30
MAX_BYTES = 2 * 1024**3
# Same as capture.API_TYPES; capture needs Playwright, the store must not.
API_TYPES = frozenset({"fetch", "xhr"})
PNG_SIGNATURE = b"\x89PNG\r\n\x1a\n"
TEXT_SUFFIXES = frozenset({".json", ".har", ".md", ".txt", ".log", ".xml"})

Outcome = Literal["passed", "failed", "needs_input", "unverified", "stopped", "error"]
CheckStatus = Literal["pass", "fail", "warn"]
OUTCOMES: tuple[str, ...] = get_args(Outcome)
CHECK_STATUSES: tuple[str, ...] = get_args(CheckStatus)

_RUN_ID = re.compile(r"^\d{8}T\d{9}Z-[0-9a-f]{6}$")
_URL_IN_TEXT = re.compile(r"https?://[^\s\"'<>]+")
_USERINFO = re.compile(r"(?<=://)[^/?#@]*@")
_ORIGIN = re.compile(r"^[a-z][a-z0-9+.-]*://[^/?#]*", re.IGNORECASE)
_UNSAFE_NAME = re.compile(r"[^\w .()+-]+")
_SCHEMA = """
CREATE TABLE IF NOT EXISTS runs (
    id TEXT PRIMARY KEY,
    started TEXT NOT NULL,
    ended TEXT,
    outcome TEXT,
    goal TEXT NOT NULL,
    environment TEXT NOT NULL,
    size_bytes INTEGER NOT NULL DEFAULT 0
)
"""


class StoreError(RuntimeError):
    pass


@dataclass(frozen=True)
class RunInfo:
    id: str
    started: str
    ended: str | None
    outcome: str | None
    goal: str
    environment: str
    size_bytes: int
    path: Path


def _iso(t: float | None) -> str | None:
    if t is None:
        return None
    stamp = datetime.fromtimestamp(t, UTC).isoformat(timespec="milliseconds")
    return stamp.replace("+00:00", "Z")


def _url(url: str) -> str:
    # Userinfo is dropped: redact_url masks it as `:[REDACTED]@`, which urlsplit then rejects.
    url = _USERINFO.sub("", url, count=1)
    try:
        return redact_url(url)
    except ValueError:  # urlsplit refused it: keep no query or fragment rather than guess
        head = re.split(r"[?#]", url, maxsplit=1)[0]
        return redact_text(head) + ("" if head == url else f"?{REDACTED}")


def _url_path(url: str) -> str:
    return re.split(r"[?#]", _ORIGIN.sub("", url), maxsplit=1)[0]


def _url_query(url: str) -> str:
    return url.partition("#")[0].partition("?")[2]


def _text(text: str) -> str:
    # Apps log request URLs in console text; their query strings carry tokens too.
    return redact_text(_URL_IN_TEXT.sub(lambda m: _url(m.group(0)), text))


def _slug(text: str, fallback: str) -> str:
    slug = re.sub(r"[^a-z0-9]+", "-", text.lower()).strip("-")[:40].strip("-")
    return slug or fallback


def _plain(event: Any) -> dict[str, Any]:
    if is_dataclass(event) and not isinstance(event, type):
        return asdict(event)
    if isinstance(event, Mapping):
        return dict(event)
    raise TypeError(f"expected a dataclass or a mapping, got {type(event).__name__}")


def _mask_tree(value: Any) -> Any:
    # Keys and strings only: redact_json would also blank structural keys such as HAR "cookies".
    if isinstance(value, Mapping):
        return {mask_known(k) if isinstance(k, str) else k: _mask_tree(v) for k, v in value.items()}
    if isinstance(value, list):
        return [_mask_tree(v) for v in value]
    return mask_known(value) if isinstance(value, str) else value


def _dumps(value: Any) -> str:
    return json.dumps(_mask_tree(value), indent=2, ensure_ascii=False) + "\n"


def _folder_size(path: Path) -> int:
    total = 0
    for root, _dirs, files in os.walk(path):
        for name in files:
            total += (Path(root) / name).lstat().st_size
    return total


def _now() -> str:
    return _iso(datetime.now(UTC).timestamp()) or ""


def runs_root() -> Path:
    """Where every project's runs are kept: `$VOICEQA_RUNS_DIR`, else `~/Desktop/voiceqa-runs`."""
    configured = os.environ.get(RUNS_ENV, "").strip()
    if configured:
        return Path(configured).expanduser().absolute()
    return Path.home() / "Desktop" / "voiceqa-runs"


def _safe_name(name: str) -> str:
    return _UNSAFE_NAME.sub("-", name).strip(" .-")[:80].strip(" .-")


def project_name(project: Path) -> str:
    """The project's folder under the runs root: the profile's [project] name, else the folder's."""
    try:
        name = tomllib.loads((project / PROFILE_FILE).read_text("utf-8"))["project"]["name"]
    except (OSError, UnicodeDecodeError, tomllib.TOMLDecodeError, KeyError, TypeError):
        name = None
    named = _safe_name(name) if isinstance(name, str) else ""
    return named or _safe_name(project.name) or "project"


_last_start = datetime.min.replace(tzinfo=UTC)


def _new_id() -> str:
    global _last_start
    # Two runs in one millisecond would sort by the random suffix, so time only moves forward.
    now = max(datetime.now(UTC), _last_start + timedelta(milliseconds=1))
    _last_start = now
    return f"{now:%Y%m%dT%H%M%S}{now.microsecond // 1000:03d}Z-{secrets.token_hex(3)}"


class Run:
    """One run being recorded. Created by `RunStore.start`."""

    def __init__(self, store: "RunStore", run_id: str, goal: str, environment: str) -> None:
        self.store = store
        self.id = run_id
        self.path = store.root / run_id
        self.goal = _text(goal)
        self.environment = _text(environment)
        self.started = _now()
        self.ended: str | None = None
        self.outcome: Outcome | None = None
        self.summary = ""
        self.steps: list[dict[str, Any]] = []
        self.checks: list[dict[str, Any]] = []
        self._har: list[dict[str, Any]] = []
        # Calls saved before their response landed: (id, start) -> (step, call, HAR entry, api file)
        self._in_flight: dict[tuple[Any, Any], tuple[int, int, int, str | None]] = {}
        self._api_count = 0
        self._shot_count = 0

    def add_step(
        self,
        name: str,
        *,
        dispatched: float,
        settled: float | None = None,
        calls: Iterable[Any] = (),
        console: Iterable[Any] = (),
        errors: Iterable[Any] = (),
        screenshots: Iterable[bytes | str | Path] = (),
        error: str | None = None,
    ) -> str:
        """Record one step; events are capture dataclasses or mappings with the same fields.

        Returns the step file's path relative to the run folder.
        """
        self._require_open()
        number = len(self.steps) + 1
        name = _text(name)
        step_file = f"steps/{number:03d}-{_slug(name, 'step')}.json"
        call_list = [_plain(c) for c in calls]
        console_list = [_plain(c) for c in console]
        error_list = [_plain(e) for e in errors]
        shots = [self.add_screenshot(s, name) for s in screenshots]

        step_calls: list[dict[str, Any]] = []
        for call in call_list:
            api_file = self._write_api(call, step_file) if self._is_api(call) else None
            if call.get("finished") is None:
                where = (number - 1, len(step_calls), len(self._har), api_file)
                self._in_flight[(call.get("id"), call.get("time"))] = where
            self._har.append(_har_entry(call))
            step_calls.append(
                {
                    "method": call.get("method"),
                    "url": _url(str(call.get("url", ""))),
                    "status": call.get("status"),
                    "resource_type": call.get("resource_type"),
                    "failure": _maybe_text(call.get("failure")),
                    "api": api_file,
                }
            )
        console_entries = [_console_entry(c) for c in console_list]
        page_errors = [
            {
                "time": _iso(e.get("time")),
                "message": _text(str(e.get("message", ""))),
                "stack": _text(str(e.get("stack", ""))),
            }
            for e in error_list
        ]
        record = {
            "number": number,
            "name": name,
            "dispatched": _iso(dispatched),
            "first_request": _iso(min((c["time"] for c in call_list), default=None)),
            "settled": _iso(settled),
            "ok": error is None,
            "error": _maybe_text(error),
            "calls": step_calls,
            "console": console_entries,
            "errors": page_errors,
            "screenshots": shots,
        }
        self._write(step_file, _dumps(record))
        self._append_console(name, console_entries, page_errors)
        self.steps.append({"file": step_file, **record})
        return step_file

    def finish_call(self, call: Any) -> None:
        """Rewrite what add_step saved for a call that was still in flight, now that it ended."""
        plain = _plain(call)
        where = self._in_flight.pop((plain.get("id"), plain.get("time")), None)
        if where is None or self.outcome is not None:
            return
        step_index, call_index, har_index, api_file = where
        step = self.steps[step_index]
        if api_file is not None:
            self._write(api_file, _dumps(self._api_record(plain, step["file"])))
        self._har[har_index] = _har_entry(plain)
        step["calls"][call_index] |= {
            "status": plain.get("status"),
            "failure": _maybe_text(plain.get("failure")),
        }
        self._write(step["file"], _dumps({k: v for k, v in step.items() if k != "file"}))

    def add_screenshot(self, image: bytes | str | Path, name: str = "screenshot") -> str:
        """Keep a PNG (bytes or a file to copy); returns its path relative to the run folder."""
        self._require_open()
        data = image if isinstance(image, bytes) else Path(image).read_bytes()
        if not data.startswith(PNG_SIGNATURE):
            raise StoreError("screenshots must be PNG images")
        self._shot_count += 1
        rel = f"screenshots/{self._shot_count:03d}-{_slug(_text(name), 'screenshot')}.png"
        self._write(rel, data)
        return rel

    def add_check(
        self,
        check: str,
        status: CheckStatus,
        *,
        expected: Any = None,
        actual: Any = None,
        evidence: Sequence[str] = (),
    ) -> None:
        """Record a check result; `evidence` holds paths relative to the run folder."""
        self._require_open()
        if status not in CHECK_STATUSES:
            raise ValueError(f"status must be one of {', '.join(CHECK_STATUSES)}")
        self.checks.append(
            {
                "check": _text(check),
                "status": status,
                "expected": redact_json(expected),
                "actual": redact_json(actual),
                "evidence": [_text(e) for e in evidence],
            }
        )
        self._write("checks.json", _dumps(self.checks))

    def end(self, outcome: Outcome, summary: str = "") -> RunInfo:
        """Close the run: write run.json, network.har and report.md, and update the index."""
        self._require_open()
        if outcome not in OUTCOMES:
            raise ValueError(f"outcome must be one of {', '.join(OUTCOMES)}")
        self.outcome = outcome
        self.summary = _text(summary)
        self.ended = _now()
        self._write_run_json()
        self._write("network.har", _dumps(_har(self._har)))
        self._write("report.md", mask_known(self._report()))
        self._mask_folder()
        self._write(viewer.PAGE, mask_known(viewer.render_run(self.path)))
        size = _folder_size(self.path)
        self.store._index_upsert(self._info(size))
        self.store.write_index_page()
        return self._info(size)

    def evidence_file(self, rel: str) -> Path:
        """A path in the run folder for another program to write, checked like every write."""
        self._require_open()
        return self._target(rel)

    @property
    def page(self) -> Path:
        """The run's HTML page, written when the run ends."""
        return self.path / viewer.PAGE

    def _write_run_json(self) -> None:
        run = {
            "id": self.id,
            "goal": self.goal,
            "environment": self.environment,
            "started": self.started,
            "ended": self.ended,
            "outcome": self.outcome,
            "summary": self.summary,
            "voiceqa_version": __version__,
        }
        self._write("run.json", _dumps(run))

    def _info(self, size: int) -> RunInfo:
        return RunInfo(
            self.id,
            self.started,
            self.ended,
            self.outcome,
            mask_known(self.goal),
            mask_known(self.environment),
            size,
            self.path,
        )

    def _mask_folder(self) -> None:
        """Rewrite text files holding a value remembered after they were written; PNGs stay."""
        for root, _dirs, files in os.walk(self.path):
            for name in files:
                path = Path(root) / name
                if path.suffix not in TEXT_SUFFIXES or path.is_symlink():
                    continue
                # surrogateescape keeps bytes that are not UTF-8 as they were.
                text = path.read_text(encoding="utf-8", errors="surrogateescape")
                masked = mask_known(text)
                # Valid JSON is masked value by value, so a match cannot split an escape.
                if path.suffix in (".json", ".har"):
                    with suppress(ValueError):
                        tree = json.loads(text)
                        masked = text if _mask_tree(tree) == tree else _dumps(tree)
                if masked != text:
                    rel = path.relative_to(self.path).as_posix()
                    self._write(rel, masked.encode("utf-8", errors="surrogateescape"))

    def _require_open(self) -> None:
        if self.outcome is not None:
            raise StoreError(f"run {self.id} has ended")

    @staticmethod
    def _is_api(call: Mapping[str, Any]) -> bool:
        return call.get("resource_type") in API_TYPES

    def _write_api(self, call: Mapping[str, Any], step_file: str) -> str:
        self._api_count += 1
        url = _url(str(call.get("url", "")))
        method = str(call.get("method", "get"))
        slug = f"{_slug(method, 'get')}-{_slug(_url_path(url), 'root')}"
        rel = f"api/{self._api_count:03d}-{slug}.json"
        self._write(rel, _dumps(self._api_record(call, step_file)))
        return rel

    @staticmethod
    def _api_record(call: Mapping[str, Any], step_file: str) -> dict[str, Any]:
        started, finished = call.get("time"), call.get("finished")
        return {
            "step": step_file,
            "method": str(call.get("method", "get")),
            "url": _url(str(call.get("url", ""))),
            "resource_type": call.get("resource_type"),
            "status": call.get("status"),
            "started": _iso(started),
            "finished": _iso(finished),
            "duration_ms": _duration_ms(started, finished),
            "failure": _maybe_text(call.get("failure")),
            "body_error": _maybe_text(call.get("body_error")),
            "request": {
                "headers": redact_headers(call.get("request_headers") or {}),
                "body": redact_json(call.get("request_body")),
            },
            "response": {
                "headers": redact_headers(call.get("response_headers") or {}),
                "body": redact_json(call.get("response_body")),
            },
        }

    def _append_console(
        self, step: str, console: list[dict[str, Any]], errors: list[dict[str, Any]]
    ) -> None:
        lines = [
            f"{c['time']} [{c['level']}] {c['text']} ({c['source']}) step={step}" for c in console
        ]
        lines += [f"{e['time']} [pageerror] {e['message']} step={step}" for e in errors]
        if not lines:
            return
        text = "".join(line.replace("\n", "\n    ") + "\n" for line in lines)
        path = self._target("console.log")
        with path.open("a", encoding="utf-8") as log:
            log.write(text)

    def _target(self, rel: str) -> Path:
        path = self.path / rel
        if path.is_symlink() or not path.resolve().is_relative_to(self.path):
            raise StoreError(f"refusing to write outside the run folder: {rel}")
        path.parent.mkdir(exist_ok=True)
        return path

    def _write(self, rel: str, content: str | bytes) -> None:
        path = self._target(rel)
        tmp = path.with_name(path.name + ".tmp")
        if isinstance(content, bytes):
            tmp.write_bytes(content)
        else:
            tmp.write_text(content, encoding="utf-8")
        tmp.replace(path)

    def _report(self) -> str:
        lines = [
            f"# voiceqa run {self.id}",
            "",
            f"- Goal: {_md(self.goal)}",
            f"- Environment: {_md(self.environment)}",
            f"- Outcome: **{self.outcome}**",
            f"- Started: {self.started}",
            f"- Ended: {self.ended}",
            f"- voiceqa {__version__}",
            "",
            "## Summary",
            "",
            self.summary or "No summary.",
            "",
            "## Checks",
            "",
        ]
        if self.checks:
            lines += ["| Check | Status | Expected | Actual | Evidence |", "|---|---|---|---|---|"]
            for c in self.checks:
                evidence = ", ".join(f"[{_md(e)}]({e})" for e in c["evidence"])
                lines.append(
                    f"| {_md(c['check'])} | {c['status']} | {_cell(c['expected'])} | "
                    f"{_cell(c['actual'])} | {evidence} |"
                )
        else:
            lines.append("No checks recorded.")
        lines += ["", "## Steps", ""]
        for s in self.steps:
            api = sum(1 for c in s["calls"] if c["api"])
            console_errors = sum(1 for c in s["console"] if c["level"] == "error")
            detail = (
                f"{api} API calls, {console_errors} console errors, {len(s['errors'])} page errors"
            )
            if s["error"]:
                detail += f", failed: {_md(s['error'])}"
            shots = "".join(f" [screenshot]({shot})" for shot in s["screenshots"])
            lines.append(f"{s['number']}. [{_md(s['name'])}]({s['file']}): {detail}{shots}")
        if not self.steps:
            lines.append("No steps recorded.")
        lines += [
            "",
            "Files: [run.json](run.json), [checks.json](checks.json), "
            "[network.har](network.har), [console.log](console.log), `api/`, `screenshots/`.",
            "",
        ]
        return "\n".join(lines)


def _maybe_text(value: Any) -> str | None:
    return None if value is None else _text(str(value))


def _duration_ms(started: Any, finished: Any) -> float | None:
    if started is None or finished is None:
        return None
    return round((float(finished) - float(started)) * 1000, 1)


def _console_entry(entry: Mapping[str, Any]) -> dict[str, Any]:
    return {
        "time": _iso(entry.get("time")),
        "level": str(entry.get("level", "log")),
        "text": _text(str(entry.get("text", ""))),
        "source": _text(str(entry.get("source", ""))),
    }


def _md(text: str) -> str:
    return text.replace("|", "\\|").replace("\n", " ")


def _cell(value: Any) -> str:
    text = "" if value is None else json.dumps(value, ensure_ascii=False)
    return _md(text if len(text) <= 80 else text[:77] + "...")


def _har_body(body: Any) -> str | None:
    return None if body is None else json.dumps(redact_json(body), ensure_ascii=False)


def _har_headers(headers: Mapping[str, str] | None) -> list[dict[str, str]]:
    return [{"name": k, "value": v} for k, v in redact_headers(headers or {}).items()]


def _har_entry(call: Mapping[str, Any]) -> dict[str, Any]:
    url = _url(str(call.get("url", "")))
    request_headers = _har_headers(call.get("request_headers"))
    response_headers = _har_headers(call.get("response_headers"))
    duration = _duration_ms(call.get("time"), call.get("finished"))
    request: dict[str, Any] = {
        "method": call.get("method", "GET"),
        "url": url,
        "httpVersion": "HTTP/1.1",
        "cookies": [],
        "headers": request_headers,
        "queryString": [
            {"name": k, "value": v} for k, v in parse_qsl(_url_query(url), keep_blank_values=True)
        ],
        "headersSize": -1,
        "bodySize": -1,
    }
    request_body = _har_body(call.get("request_body"))
    if request_body is not None:
        request["postData"] = {"mimeType": "application/json", "text": request_body}
    response_body = _har_body(call.get("response_body"))
    content_type = next(
        (h["value"] for h in response_headers if h["name"].lower() == "content-type"), ""
    )
    content: dict[str, Any] = {
        "size": len(response_body.encode()) if response_body is not None else -1,
        "mimeType": content_type,
    }
    if response_body is not None:
        content["text"] = response_body
    entry: dict[str, Any] = {
        "startedDateTime": _iso(call.get("time")),
        "time": duration if duration is not None else -1,
        "request": request,
        "response": {
            "status": call.get("status") or 0,
            "statusText": "",
            "httpVersion": "HTTP/1.1",
            "cookies": [],
            "headers": response_headers,
            "content": content,
            "redirectURL": "",
            "headersSize": -1,
            "bodySize": -1,
        },
        "cache": {},
        "timings": {"send": 0, "wait": duration if duration is not None else -1, "receive": 0},
        "_resourceType": call.get("resource_type"),
    }
    if call.get("failure") is not None:
        entry["_failure"] = _text(str(call["failure"]))
    return entry


def _har(entries: list[dict[str, Any]]) -> dict[str, Any]:
    return {
        "log": {
            "version": "1.2",
            "creator": {"name": "voiceqa", "version": __version__},
            "pages": [],
            "entries": entries,
        }
    }


class RunStore:
    """The runs of one project, in `<runs root>/<project name>/`. Writes nothing in the project."""

    def __init__(self, project_dir: Path) -> None:
        project = Path(project_dir).resolve()
        if not project.is_dir():
            raise StoreError(f"not a folder: {project}")
        top = runs_root()
        folder = top / project_name(project)
        for part in (top, folder):
            if part.is_symlink():
                raise StoreError(f"{part} is a symlink; voiceqa keeps runs only in a real folder")
            if part.exists() and not part.is_dir():
                raise StoreError(f"{part} is not a folder")
        self.project = project
        # Resolved once the last parts are known not to be links, so a linked /tmp still works.
        self.runs_root = top.resolve()
        self.root = self.runs_root / folder.name
        self.index_path = self.root / INDEX_NAME
        self.index_page = self.runs_root / viewer.PAGE

    def start(self, goal: str, environment: str) -> Run:
        self.root.mkdir(parents=True, exist_ok=True)
        run_id = _new_id()
        run = Run(self, run_id, goal, environment)
        run.path.mkdir()
        run._write_run_json()
        self._index_upsert(run._info(0))
        return run

    def get(self, run_id: str) -> RunInfo | None:
        if not _RUN_ID.match(run_id):
            return None
        return _read_run(self.root / run_id)

    def reindex(self) -> int:
        """Rebuild the index from the run folders; returns how many runs it holds."""
        if not self.root.is_dir():
            return 0
        runs = [info for path in _run_folders(self.root) if (info := _read_run(path))]
        with self._connect() as db:
            db.execute("DELETE FROM runs")
            db.executemany(
                "INSERT INTO runs VALUES (?, ?, ?, ?, ?, ?, ?)", [_row(info) for info in runs]
            )
        self.write_index_page()
        return len(runs)

    def prune(self, keep: int = KEEP_RUNS, max_bytes: int = MAX_BYTES) -> list[str]:
        """Delete the oldest runs past `keep` or `max_bytes`; the newest run always stays."""
        if keep < 1:
            raise ValueError("keep must be at least 1")
        if not self.root.is_dir():
            return []
        folders = _run_folders(self.root)  # oldest first
        sizes = {path: _folder_size(path) for path in folders}
        count, total = len(folders), sum(sizes.values())
        deleted: list[str] = []
        for path in folders[:-1]:
            if count <= keep and total <= max_bytes:
                break
            shutil.rmtree(path)  # refuses a symlink; _run_folders already left those out
            deleted.append(path.name)
            count -= 1
            total -= sizes[path]
        if deleted and self.index_path.exists():
            with self._connect() as db:
                db.executemany("DELETE FROM runs WHERE id = ?", [(i,) for i in deleted])
        if deleted:
            self.write_index_page()
        return deleted

    def write_index_page(self) -> Path:
        """Write `index.html` at the runs root: every project's runs, read from their folders."""
        projects = []
        for folder in sorted(self.runs_root.iterdir()):
            if folder.is_symlink() or not folder.is_dir():
                continue
            runs = [info for path in _run_folders(folder) if (info := _read_run(path))]
            if runs:
                projects.append((folder.name, runs[::-1]))
        page = self.index_page
        if page.is_symlink():
            raise StoreError(f"{page} is a symlink")
        tmp = page.with_name(f".{page.name}.{secrets.token_hex(4)}.tmp")
        # "x" refuses an existing file or link at the temporary name.
        with tmp.open("x", encoding="utf-8") as out:
            out.write(mask_known(viewer.render_index(projects)))
        tmp.replace(page)
        return page

    @contextmanager
    def _connect(self) -> Iterator[sqlite3.Connection]:
        """A connection that commits on success and is always closed."""
        if self.index_path.is_symlink():
            raise StoreError(f"{self.index_path} is a symlink")
        with closing(sqlite3.connect(self.index_path, timeout=5)) as db, db:
            # A replaced row's old goal could otherwise stay readable in the file's free pages.
            db.execute("PRAGMA secure_delete = ON")
            db.execute(_SCHEMA)
            yield db

    def _index_upsert(self, info: RunInfo) -> None:
        with self._connect() as db:
            db.execute("INSERT OR REPLACE INTO runs VALUES (?, ?, ?, ?, ?, ?, ?)", _row(info))

    # Last in the class: below it, `list` in an annotation would name this method.
    def list(self) -> list[RunInfo]:
        """Runs, newest first."""
        if not self.root.is_dir():
            return []
        if not self.index_path.exists():
            self.reindex()
        with self._connect() as db:
            rows = db.execute(
                "SELECT id, started, ended, outcome, goal, environment, size_bytes"
                " FROM runs ORDER BY id DESC"
            ).fetchall()
        return [
            RunInfo(run_id, started, ended, outcome, goal, env, size, self.root / run_id)
            for run_id, started, ended, outcome, goal, env, size in rows
        ]


def _row(info: RunInfo) -> tuple[Any, ...]:
    return astuple(info)[:-1]  # every column but the path


def _run_folders(folder: Path) -> list[Path]:
    """Run folders, oldest first; links and anything not named like a run are left out."""
    return sorted(
        p for p in folder.iterdir() if _RUN_ID.match(p.name) and not p.is_symlink() and p.is_dir()
    )


def legacy_runs(project: Path) -> list[Path]:
    """Run folders an older voiceqa left in the project; they are never moved or deleted."""
    old = project / LEGACY_RUNS_DIR
    return [] if old.is_symlink() or not old.is_dir() else _run_folders(old)


def _read_run(path: Path) -> RunInfo | None:
    if path.is_symlink() or not path.is_dir():
        return None
    try:
        run = json.loads((path / "run.json").read_text(encoding="utf-8"))
        return RunInfo(
            id=path.name,
            started=str(run["started"]),
            ended=run.get("ended"),
            outcome=run.get("outcome"),
            goal=str(run.get("goal", "")),
            environment=str(run.get("environment", "")),
            size_bytes=_folder_size(path),
            path=path,
        )
    except (OSError, ValueError, KeyError, TypeError):
        return None
