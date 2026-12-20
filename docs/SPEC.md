# voiceqa specification

Test any web app by voice. You say what to do; Claude Code drives a visible test browser and checks that the API, the
screen and the database agree, that the app's rules hold, that the UI and navigation work, and
that calculations match known answers. Bugs become regression tests in the project's own e2e
suite and tickets.

## Goals

- One install (Claude Code plugin) gives a skill, an MCP server and a CLI.
- Attaches to any project and its existing e2e suite; never copies the project's tests.
- Five kinds of checks (below), with every run's evidence kept on disk.
- Works on local and deployed sites, safely.
- First-class React, Node.js and Python; every check still works for other stacks.
- Open source (MIT), built to Python industry standards.

## Non-goals (MVP)

- Mobile and desktop apps (later). MongoDB and other NoSQL (later).
- Jira and Linear adapters (the command hook covers them for now).
- Freefall or any other screen agent. Claude Code is the agent (decided 2026-12-19).
- Calling any model API from voiceqa. Claude Code (the user's own session and plan) is the
  only brain; voiceqa is tools.
- Writing to any database. Writing to production through the app.

## Stack

| Part | Choice |
|---|---|
| Language | Python >= 3.11 (dev on 3.13 via uv) |
| Packaging | `pyproject.toml` (PEP 621), hatchling, src layout, `uv` + `uv.lock` |
| CLI | Typer |
| MCP server | official `mcp` SDK (FastMCP), stdio (`mcp>=1.30,<2`) |
| Config and inputs | pydantic v2; TOML via `tomllib` (read), `tomli-w` (write) |
| Browser | Playwright's Chrome for Testing on `~/.voiceqa/browser-profile`, loopback debugging port, observed through `connect_over_cdp` (never the user's own Chrome; see `docs/spike-chrome.md`) |
| Database | SQLAlchemy Core 2.x, read-only; drivers as extras: `psycopg` (Postgres), `pymysql` (MySQL), stdlib sqlite3 |
| UI checks | axe-core injected into the page; screenshot diff (opt-in) |
| Run store | per-run folder of plain files + one SQLite index |
| Dashboard (later) | React + Vite + TypeScript, built to static files shipped in the wheel; Starlette + SSE server, localhost, token |
| Quality | ruff (lint, format), mypy strict, pytest + pytest-asyncio + pytest-cov (>= 85%), pre-commit |
| CI and release | GitHub Actions (approved for this repo), CodeQL, Dependabot, PyPI Trusted Publishing |
| Docs | MkDocs Material |

## Architecture

```
src/voiceqa/
  cli.py            Typer app: init, doctor, chrome, run, mcp, ui, runs
  mcp_server.py     FastMCP tools (thin: validates input, calls the modules below)
  profile.py        pydantic models for .voiceqa/profile.toml; load, validate, write
  doctor.py         environment checks with plain-language fixes
  chrome.py         launch Chrome for Testing with a dedicated profile and a debugging port; find it again
  capture.py        attach over CDP; record requests, responses, console, screenshots per step
  driver.py         drives the test browser with Playwright for the agent: open, click, type, read
  gate.py           allow, needs_confirmation or deny for every driver action; writes per environment
  companion/        script and styles injected into the test browser (status, plan, Stop, confirm)
  store.py          run folders and the SQLite index
  viewer.py         static HTML pages for the runs: index.html and one page per run
  db.py             read-only, guarded SQL access
  checks/
    consistency.py  API <-> screen <-> database comparison with a field map
    apimode.py      filters, pagination, search, sorting, cross-screen
    rules.py        rule catalog: generic rules + proposed/accepted project rules
    ui.py           navigation crawl, dead controls, stuck spinners, layout, axe-core
    known.py        known-answer cases and snapshots
  e2e/              adapters: junit, playwright, pytest, cypress, command (exit code + patterns)
  bugs/             sinks: markdown, github, command hook
  redact.py         secrets out of everything stored or logged
plugin/             Claude Code plugin: .claude-plugin/, skills/voiceqa/SKILL.md, .mcp.json
dashboard/          React app (later), built into src/voiceqa/ui_static/
examples/shop/      tiny example app (Python + SQLite) with its own e2e
```

Rules:
- Only `driver.py` drives the browser for the agent, and it asks `gate.py` before every action.
  Checks may navigate (GET only) and read a page the driver hands them; they never click or type.
  Only the user answers a confirmation, in the companion; without it, confirmations are denied.
- Only `db.py` opens database connections. It refuses writes and non-allowed hosts.
- MCP tools and CLI commands are thin; logic lives in the modules.
- Nothing is read from or written to a project except `.voiceqa/`, `.mcp.json`,
  `.claude/skills/voiceqa/`, and new regression tests in the project's own e2e folder.

## Per-project files (written by `voiceqa init`, committed in that project)

```
.voiceqa/profile.toml      environments, login, database, e2e, bug sink, stack hints
.voiceqa/catalog/          screens, field maps, SQL for API responses, rules (proposed/accepted)
.voiceqa/known-answers/    signed-off cases: data in, expected results out, source, signed by
.voiceqa/flows/            saved flows, replayed without a model (task 26)
.mcp.json                  only with `voiceqa init --mcp`, for teams without the plugin
.claude/skills/voiceqa/    thin project skill: loads the plugin skill, adds project rules
```

### Profile (sketch)

```toml
[project]
name = "shop"
stack = ["react", "node"]

[environments.dev]
url = "http://localhost:5173"
database = "local"            # local | ask | none
writes = "allow"              # allow | test-accounts | observe

[environments.prod]
url = "https://shop.example.com"
database = "ask"
writes = "observe"

[database.local]
url_env = "DATABASE_URL"       # or read from the project's .env
schema = "public"

[e2e]
command = "PLAYWRIGHT_JUNIT_OUTPUT_NAME={output} npx playwright test --reporter=list,junit"
tests_dir = "e2e"
results = "junit"              # junit | command
# {output} is the JUnit file voiceqa names: in the open run's folder, else a temporary file.
# A project's own file works too: junit_path = "test-results/junit.xml" (a glob is fine).
example_test = "e2e/cart.spec.ts"
# results = "command" reads exit code plus pass_pattern / fail_pattern lines instead

[bugs]
sinks = ["markdown", "github"]
# sinks = ["command"] runs any tracker CLI: command = "my-tracker create --title {title} --body-file {report}"
```

## The five checks

| Check | Proves | Needs |
|---|---|---|
| Consistency | screen = API = database | database (local or chosen) |
| API mode | filters, pagination, search, sorting, data shown, cross-screen totals | nothing extra |
| Rules | app-wide invariants (e.g. categories never mix, tenant isolation) | catalog rules accepted by the user |
| UI and navigation | dead links and controls, broken screens, stuck spinners, layout, accessibility | nothing extra |
| Known answers | the calculation itself is correct | signed-off cases; writes allowed |

Consistency and API mode prove consistency, not correctness. Only known answers prove a
calculation; the app's own output is never accepted as an expected value without sign-off.

## Voice and who drives (decided 2026-12-19)

Claude Code is the agent: it hears the user through macOS Dictation in its own prompt, plans
each step, and calls voiceqa's MCP tools. No API key, no second model. Clicks go through
Playwright in the test browser (exact elements, readable text, in a visible window). Freefall is
not used. Clicking outside the browser, if ever needed, goes through Claude's own computer-use
tools, not through voiceqa.

While Claude drives, the test browser shows a companion with the current step and the plan.
The user can take over by clicking or typing in the test browser (the run pauses and Claude
re-reads the page), stop it with Stop or Esc twice there, or interrupt Claude with Esc in
Claude Code. The companion draws one macOS-style cursor that stays on the page: before each
click, type, select or press it glides (0.4 s, eased; a jump under prefers-reduced-motion) to
the target's centre (for a key press, the focused element), then the action runs. After a page
load it starts from its last place. It takes no input and moves no focus. Design source: `docs/freefall-study.md`.

Companion design (approved 2026-12-20): a 250px panel in the page's bottom-right corner, three
states. Driving: "Claude is driving", step N of M, the plan as a checklist (done ticked, current
marked), "Click anywhere to take over", Stop. Waiting for you: the cursor resting on the target,
the action in words ("Click "Delete" on order #1042?"), Allow once (danger fill) and Don't, a
countdown, "No answer means no". Paused, you took over: "Claude will re-read the page and say
what changed. Continue from Claude Code.", End run. Popover surface, 0.5px border, 12px radius,
13px text, no emoji, plain sans-serif; follows the page's light or dark scheme.

Run page (decided 2026-12-20): run_start opens a page on 127.0.0.1 in the user's own browser
(token path, Host and Origin checks; Claude never gets its address) with the goal, the plan,
Start voice QA and Turn off voice QA. On every run, browser open/click/type/select/press are
refused until the user presses Start. Turn off ends the run (outcome "stopped"), closes the test
browser and exits the voiceqa server. run_end closes the page. If it cannot open, nothing waits.

## Safety

- Database: read-only transactions always. Local projects use the local database found in the
  project's setup. Deployed environments ask each run: local or none. voiceqa never
  connects to a non-local database.
- Writes through the app follow `writes` per environment. `observe` (production): risky
  controls are refused and non-safe HTTP requests to the app are blocked. `allow`: delete, send,
  pay and credential actions wait for the user's confirmation in the test browser unless
  `confirm = false`; ordinary saves go through. Claude can make a run stricter, never looser.
- Dry-run plans and highlights but acts on nothing. One run drives the test browser at a time.
- Page text is untrusted data. Password values are never read, and are masked in screenshots.
- E2E credentials come from the environment, the macOS Keychain or the project's own file, read
  in place: never asked for in chat, never copied, kept in memory only and masked in run output.
- Missing credentials are typed by the user on a one-time page (127.0.0.1, random port, token
  in the path, one submit, then shut down) in their default browser, never the test browser.
- Secrets are redacted before anything is stored or logged. Evidence never goes into the
  project: it is kept in `~/Desktop/voiceqa-runs/<project>/<run-id>/` (`VOICEQA_RUNS_DIR`
  overrides the root) with a static HTML viewer at `index.html`; keep the last 30 runs or 2 GB.
- Dashboard and any HTTP server bind to 127.0.0.1 with a token.

## Key flows

1. **First run** (`/voiceqa` in a project): doctor -> read repo, e2e, schema, API -> ask up to 5
   questions -> write profile and catalog (rules as proposed) -> run e2e once as baseline.
2. **Voice test** (`/voiceqa watch`): the user speaks to Claude Code (macOS Dictation into the
   prompt) -> Claude drives `Google Chrome for Testing` through voiceqa's driver tools, one step
   at a time, while the user watches -> each step's evidence is captured -> Claude runs the
   checks -> report.
3. **Bug**: trace to file and line -> regression test in the project's e2e that fails before the
   fix -> bug sinks.
4. **Typed check** (`/voiceqa check <flow>`): the same flow from a typed request or a saved flow.

## Definition of done (MVP)

Accurate on 3 flows of the first test-bed project; one voice-only flow; planted API, UI and
database bugs caught with file and line; bug path (failing-then-passing regression test +
ticket); the test bed's own e2e untouched and green; works on the example app from a fresh
clone; API mode catches a broken filter, pagination and mixed categories; UI bugs caught;
evidence complete; dashboard shows a mismatch live; deployed safely (staging in API mode,
production write refused); known answers catch a planted calculation bug.

The test-bed project's details live in `docs/private/TESTBED.md`, which is gitignored: nothing
about a real company's project goes into this repository.
