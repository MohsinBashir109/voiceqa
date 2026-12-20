"""The run viewer: `index.html` at the runs root and an `index.html` in each run folder.

Static pages with inline CSS and no script, readable from file:// without a server. Goals, steps,
page text and API bodies come from the app under test, so every value is redacted and escaped.
"""

import html
import json
from collections.abc import Iterable, Sequence
from datetime import datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any
from urllib.parse import quote

from voiceqa.redact import redact_text

if TYPE_CHECKING:
    from voiceqa.store import RunInfo

PAGE = "index.html"
MAX_BODY_CHARS = 4000
MAX_CELL_CHARS = 300
CSP = "default-src 'none'; img-src 'self' data:; style-src 'unsafe-inline'"
_FILES = ("report.md", "run.json", "checks.json", "network.har", "console.log")
_OUTCOME_CLASS = {
    "passed": "pass",
    "pass": "pass",
    "ok": "pass",
    "failed": "fail",
    "fail": "fail",
    "error": "fail",
}
_STYLE = """
body{font:14px/1.5 -apple-system,BlinkMacSystemFont,"Segoe UI",sans-serif;margin:0 auto;
max-width:1100px;padding:24px;color:#1d1d1f;background:#fff}
h1{font-size:22px;margin:0 0 4px}h2{font-size:17px;margin:32px 0 8px;border-bottom:1px solid #ddd}
h3{font-size:15px;margin:20px 0 6px}a{color:#0b63c5}
.scroll{overflow-x:auto;margin:6px 0}table{border-collapse:collapse;width:100%}
th,td{border:1px solid #ddd;padding:4px 8px;text-align:left;vertical-align:top;
word-break:normal;overflow-wrap:break-word}th{background:#f5f5f7}
table.urls td{overflow-wrap:anywhere}th.fit,td.fit{width:1%;white-space:nowrap}
td.main{min-width:16em}ul.files{list-style:none;margin:0;padding:0}ul.files li{white-space:nowrap}
pre{background:#f5f5f7;padding:8px;overflow:auto;white-space:pre-wrap;overflow-wrap:anywhere}
dl{display:grid;grid-template-columns:max-content 1fr;gap:2px 16px}dt{color:#555}dd{margin:0}
img{max-width:100%;border:1px solid #ddd;margin:6px 0;display:block}
.badge{display:inline-block;padding:0 8px;border-radius:10px;background:#eee;white-space:nowrap}
.pass{background:#d9f2de;color:#0f5323}.fail{background:#fbe0e0;color:#8a1c1c}
.warn{background:#fff1cc;color:#6b4e00}.muted{color:#666}
"""


def _e(value: Any) -> str:
    text = "" if value is None else value if isinstance(value, str) else str(value)
    return html.escape(redact_text(text), quote=True)


def _cut(text: str, limit: int) -> str:
    return (
        text if len(text) <= limit else f"{text[:limit]}\n[... {len(text) - limit} more characters]"
    )


def _json(value: Any, limit: int = MAX_BODY_CHARS) -> str:
    if value is None:
        return ""
    if isinstance(value, str):
        return _cut(value, limit)
    return _cut(json.dumps(value, indent=2, ensure_ascii=False), limit)


def _badge(status: Any) -> str:
    text = str(status or "unfinished")
    css = _OUTCOME_CLASS.get(text, "warn" if text == "warn" else "")
    return f'<span class="badge {css}">{_e(text)}</span>'


def _when(stamp: Any) -> str:
    if not stamp:
        return ""
    try:
        moment = datetime.fromisoformat(str(stamp))
    except ValueError:
        return _e(stamp)
    return _e(f"{moment:%Y-%m-%d %H:%M:%S} UTC")


def _duration(started: Any, ended: Any) -> str:
    try:
        took = datetime.fromisoformat(str(ended)) - datetime.fromisoformat(str(started))
    except (TypeError, ValueError):
        return ""
    seconds = took.total_seconds()
    if seconds < 60:
        return f"{seconds:.1f} s"
    minutes, rest = divmod(round(seconds), 60)
    return (
        f"{minutes} min {rest:02d} s"
        if minutes < 60
        else f"{minutes // 60} h {minutes % 60:02d} min"
    )


def _size(size: int) -> str:
    if size < 1024**2:
        return f"{size / 1024:.0f} KB"
    return f"{size / 1024**2:.1f} MB"


def _local(folder: Path, rel: Any) -> str | None:
    """A quoted link to a file inside the run folder, or None for anything else."""
    if not isinstance(rel, str) or not rel:
        return None
    path = folder / rel
    try:
        inside = path.resolve().is_relative_to(folder.resolve())
    except (OSError, ValueError):
        return None
    if Path(rel).is_absolute() or not inside or path.is_symlink() or not path.is_file():
        return None
    return quote(Path(rel).as_posix())


def _link(folder: Path, rel: Any) -> str:
    href = _local(folder, rel)
    return f'<a href="{_e(href)}">{_e(rel)}</a>' if href else _e(rel)


def _load(path: Path) -> Any:
    if path.is_symlink() or not path.is_file():
        return None
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


def _records(folder: Path) -> list[tuple[str, dict[str, Any]]]:
    if not folder.is_dir() or folder.is_symlink():
        return []
    found = [(p.name, _load(p)) for p in sorted(folder.glob("*.json"))]
    return [(name, record) for name, record in found if isinstance(record, dict)]


def _list(value: Any) -> list[Any]:
    return value if isinstance(value, list) else []


def _table(
    head: Sequence[str],
    rows: Iterable[Sequence[str]],
    empty: str,
    *,
    fit: Sequence[int] = (),
    main: int | None = None,
    urls: bool = False,
) -> str:
    """A table; `fit` columns shrink to their content, `main` takes the room left."""
    css = [
        ' class="fit"' if i in fit else ' class="main"' if i == main else ""
        for i in range(len(head))
    ]
    body = "".join(
        "<tr>" + "".join(f"<td{c}>{cell}</td>" for c, cell in zip(css, row, strict=True)) + "</tr>"
        for row in rows
    )
    if not body:
        return f'<p class="muted">{empty}</p>'
    cells = "".join(f"<th{c}>{h}</th>" for c, h in zip(css, head, strict=True))
    table = '<table class="urls">' if urls else "<table>"
    head_row = f"<thead><tr>{cells}</tr></thead>"
    return f'<div class="scroll">{table}{head_row}<tbody>{body}</tbody></table></div>'


def _value(value: Any) -> str:
    """A check's expected or actual value on one line; nothing at all when there is none."""
    if value is None or value == "" or value == [] or value == {}:
        return ""
    text = value if isinstance(value, str) else json.dumps(value, ensure_ascii=False)
    return _e(_cut(text, MAX_CELL_CHARS))


def _files(folder: Path, paths: Iterable[Any]) -> str:
    items = "".join(f"<li>{_link(folder, p)}</li>" for p in paths)
    return f'<ul class="files">{items}</ul>' if items else ""


def _document(title: str, body: str) -> str:
    return (
        '<!DOCTYPE html>\n<html lang="en"><head><meta charset="utf-8">'
        f'<meta http-equiv="Content-Security-Policy" content="{CSP}">'
        '<meta name="viewport" content="width=device-width, initial-scale=1">'
        f"<title>{title}</title><style>{_STYLE}</style></head>\n<body>\n{body}\n</body></html>\n"
    )


def _shot(folder: Path, rel: Any) -> str:
    href = _local(folder, rel)
    if href is None or not str(rel).endswith(".png"):
        return ""
    return f'<a href="{_e(href)}"><img src="{_e(href)}" alt="{_e(rel)}" loading="lazy"></a>'


def _checks(folder: Path) -> str:
    checks = [c for c in _list(_load(folder / "checks.json")) if isinstance(c, dict)]
    rows = [
        (
            _badge(c.get("status")),
            _e(c.get("check")),
            _value(c.get("expected")),
            _value(c.get("actual")),
            _files(folder, _list(c.get("evidence"))),
        )
        for c in checks
    ]
    head = ("Status", "Check and finding", "Expected", "Actual", "Evidence")
    return "<h2>Checks</h2>" + _table(head, rows, "No checks recorded.", fit=(0, 4), main=1)


def _step(folder: Path, step: dict[str, Any]) -> str:
    state = _badge("ok") if step.get("ok", True) else _badge("failed")
    out = [f"<h3>{_e(step.get('number'))}. {_e(step.get('name'))} {state}</h3>"]
    timing = [
        f"{label} {_when(step[key])}"
        for key, label in (("dispatched", "Sent"), ("settled", "settled"))
        if step.get(key)
    ]
    if timing:
        out.append(f'<p class="muted">{", ".join(timing)}</p>')
    if step.get("error"):
        out.append(f'<p class="fail">{_e(step["error"])}</p>')
    calls = [c for c in _list(step.get("calls")) if isinstance(c, dict)]
    out.append(
        _table(
            ("Method", "URL", "Status", "Type", "Evidence"),
            (
                (
                    _e(c.get("method")),
                    _e(c.get("url")),
                    _e(c.get("status") if c.get("failure") is None else c.get("failure")),
                    _e(c.get("resource_type")),
                    _link(folder, c.get("api")) if c.get("api") else "",
                )
                for c in calls
            ),
            "No requests.",
            fit=(0, 2, 3, 4),
            urls=True,
        )
    )
    messages = [
        (_e(c.get("level")), _e(c.get("text")), _e(c.get("source")))
        for c in _list(step.get("console"))
        if isinstance(c, dict)
    ]
    messages += [
        ("pageerror", _e(e.get("message")), _e(e.get("stack")))
        for e in _list(step.get("errors"))
        if isinstance(e, dict)
    ]
    if messages:
        out.append(_table(("Level", "Message", "Source"), messages, "", fit=(0,), urls=True))
    out += [_shot(folder, rel) for rel in _list(step.get("screenshots"))]
    return "".join(out)


def _steps(folder: Path) -> tuple[str, list[dict[str, Any]], set[str]]:
    steps = [record for _name, record in _records(folder / "steps")]
    shown = {s for step in steps for s in _list(step.get("screenshots")) if isinstance(s, str)}
    body = "".join(_step(folder, s) for s in steps) or '<p class="muted">No steps recorded.</p>'
    return "<h2>Steps</h2>" + body, steps, shown


def _other_shots(folder: Path, shown: set[str]) -> str:
    shots_dir = folder / "screenshots"
    if not shots_dir.is_dir() or shots_dir.is_symlink():
        return ""
    rest = [f"screenshots/{p.name}" for p in sorted(shots_dir.glob("*.png"))]
    rest = [rel for rel in rest if rel not in shown]
    if not rest:
        return ""
    return "<h2>Other screenshots</h2>" + "".join(_shot(folder, rel) for rel in rest)


def _api(folder: Path) -> str:
    out = []
    for name, call in _records(folder / "api"):
        status = call.get("status") if call.get("failure") is None else call.get("failure")
        took = call.get("duration_ms")
        summary = f"{_e(call.get('method'))} {_e(call.get('url'))} &rarr; {_e(status)}"
        if took is not None:
            summary += f' <span class="muted">{_e(took)} ms</span>'
        parts = [f"<p>{_link(folder, f'api/{name}')}</p>"]
        if call.get("body_error"):
            parts.append(f'<p class="fail">{_e(call["body_error"])}</p>')
        for side in ("request", "response"):
            part = call.get(side)
            body = part.get("body") if isinstance(part, dict) else None
            if body is not None:
                parts.append(f"<p>{side.capitalize()} body</p><pre>{_e(_json(body))}</pre>")
        out.append(f"<details><summary>{summary}</summary>{''.join(parts)}</details>")
    body = "".join(out) or '<p class="muted">No API calls recorded.</p>'
    return "<h2>API calls</h2>" + body


def _errors(steps: list[dict[str, Any]]) -> str:
    rows: list[tuple[str, ...]] = []
    for step in steps:
        name = _e(step.get("name"))
        for c in _list(step.get("console")):
            if isinstance(c, dict) and c.get("level") == "error":
                rows.append((_when(c.get("time")), "console", _e(c.get("text")), name))
        for e in _list(step.get("errors")):
            if isinstance(e, dict):
                message = _e(e.get("message"))
                if e.get("stack"):
                    message += f"<pre>{_e(_cut(str(e['stack']), MAX_BODY_CHARS))}</pre>"
                rows.append((_when(e.get("time")), "page error", message, name))
    head = ("Time", "Kind", "Message", "Step")
    table = _table(head, rows, "None.", fit=(0, 1), main=2, urls=True)
    return "<h2>Console errors and page errors</h2>" + table


def render_run(folder: Path) -> str:
    """The page of one run, built from the files in its folder."""
    run = _load(folder / "run.json")
    run = run if isinstance(run, dict) else {}
    run_id = run.get("id", folder.name)
    facts = [
        ("Goal", _e(run.get("goal"))),
        ("Environment", _e(run.get("environment"))),
        ("Outcome", _badge(run.get("outcome"))),
        ("Started", _when(run.get("started"))),
        ("Ended", _when(run.get("ended"))),
        ("Duration", _duration(run.get("started"), run.get("ended"))),
        ("Summary", _e(run.get("summary"))),
        ("voiceqa", _e(run.get("voiceqa_version"))),
    ]
    steps_html, steps, shown = _steps(folder)
    report = folder / "report.md"
    readable = report.is_file() and not report.is_symlink()
    report_text = report.read_text("utf-8", "replace") if readable else ""
    files = [_link(folder, name) for name in _FILES if _local(folder, name)]
    body = [
        '<p><a href="../../index.html">All runs</a></p>',
        f"<h1>Run {_e(run_id)}</h1>",
        "<dl>" + "".join(f"<dt>{k}</dt><dd>{v}</dd>" for k, v in facts) + "</dl>",
        _checks(folder),
        steps_html,
        _other_shots(folder, shown),
        _api(folder),
        _errors(steps),
        "<h2>Report</h2>",
        f"<pre>{_e(report_text)}</pre>" if report_text else '<p class="muted">No report yet.</p>',
        "<h2>Files</h2><p>" + " &middot; ".join(files) + "</p>",
    ]
    return _document(f"voiceqa run {_e(run_id)}", "\n".join(body))


def render_index(projects: Sequence[tuple[str, Sequence["RunInfo"]]]) -> str:
    """The list of every project's runs, newest first, each linking to its page."""
    body = ["<h1>voiceqa runs</h1>"]
    for name, runs in projects:
        rows = []
        for r in runs:
            started = _when(r.started)
            if (r.path / PAGE).is_file():
                href = f"{quote(name)}/{quote(r.id)}/{PAGE}"
                started = f'<a href="{_e(href)}">{started}</a>'
            rows.append(
                (
                    started,
                    _e(r.goal),
                    _e(r.environment),
                    _badge(r.outcome),
                    _duration(r.started, r.ended) if r.ended else "",
                    _size(r.size_bytes),
                )
            )
        head = ("Started", "Goal", "Environment", "Outcome", "Duration", "Size")
        table = _table(head, rows, "No runs.", fit=(0, 2, 3, 4, 5), main=1)
        body.append(f"<h2>{_e(name)}</h2>" + table)
    if not projects:
        body.append('<p class="muted">No runs yet.</p>')
    return _document("voiceqa runs", "\n".join(body))
