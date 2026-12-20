# voiceqa build plan

Ordered tasks. Each names its tier, what it waits for, and how it is verified. Status is kept
here so a resumed session can continue. Spec: `docs/SPEC.md`. Test bed: `docs/private/TESTBED.md`.

| # | Task | Tier | After | Status |
|---|---|---|---|---|
| 1 | Scaffold | Medium | - | done |
| 2 | CI, release and community files | Light | 1 | done |
| 3 | Spike: shared Chrome and capture | Heavy | 1 | done |
| 4 | Spike: Claude drives the test browser | Careful | 3 | done |
| 24 | Action gate, dry-run and writes enforcement | Careful | 4, 6 | done |
| 25 | Companion in the test browser (orchestrator designs first) | Careful | 4, 24 | done |
| 5 | Doctor | Medium | 3 | done |
| 6 | Profile and `init` | Careful | 1 | done |
| 7 | Run store and evidence folders | Careful | 3 | done |
| 8 | Read-only database access | Careful | 6 | done |
| 9 | Consistency check (API, screen, database) | Careful | 7, 8 | done |
| 10 | API mode checks | Careful | 7 | done |
| 11 | Rules catalog | Careful | 9 | done |
| 12 | UI and navigation checks | Careful | 7 | done |
| 13 | Known answers | Careful | 9 | done |
| 14 | Voice loop and MCP tools | Careful | 4, 7, 24, 25 | done |
| 15 | E2E adapters and regression test support | Heavy | 6 | done |
| 16 | Bug sinks | Medium | 7 | done |
| 17 | The skill (`SKILL.md`) and project skill | Careful | 9-16, 24, 25 | done |
| 18 | Example app with its own e2e | Medium | 1 | done |
| 19 | Test-bed acceptance | Heavy | 17 | todo |
| 20 | Dashboard (design first, by the orchestrator) | Careful | 19 | todo |
| 21 | Deployed environments | Careful | 19 | todo |
| 22 | Docs site and release prep | Medium | 21 | todo |
| 23 | Publish | orchestrator, needs the user's yes | 22 | todo |
| 26 | Saved flows: record and replay | Careful | 7, 14, 24 | todo |
| 27 | Hands-free listen spike | Heavy | 14 | parked |

## 1. Scaffold
`pyproject.toml` (PEP 621, hatchling, src layout, `requires-python >= 3.11`), `uv.lock`, ruff,
mypy strict, pytest with asyncio and coverage, pre-commit (ruff, mypy, gitleaks). Package
`src/voiceqa/` with `__init__.py` (version), `py.typed`, `cli.py` (Typer: `--version`, `doctor`
stub, `mcp`), `mcp_server.py` (FastMCP with one `ping` tool). Plugin skeleton under `plugin/`
(`.claude-plugin/plugin.json`, `.claude-plugin/marketplace.json` at repo root,
`skills/voiceqa/SKILL.md` stub, `.mcp.json` running `voiceqa mcp`). README skeleton, MIT LICENSE.
Verify: `uv run ruff check . && uv run ruff format --check . && uv run mypy && uv run pytest`
all pass; `uv run voiceqa --version`; `uv run voiceqa mcp` answers an MCP `initialize` and
lists `ping` (test with the SDK's stdio client).

## 2. CI, release and community files
GitHub Actions: lint, types, tests on 3.11-3.13 for macOS and Ubuntu; CodeQL; Dependabot (pip,
actions); release on tag via PyPI Trusted Publishing with attestations; actions pinned to commit
SHAs. CONTRIBUTING, SECURITY, CODE_OF_CONDUCT, CHANGELOG (Keep a Changelog), issue and PR
templates. Approved by the user for this repo only. Verify: `actionlint` clean; YAML parses.
Nothing is pushed.

## 3. Spike: shared Chrome and capture
`chrome.py`: launch Chrome with a dedicated `--user-data-dir` (Chrome refuses a debugging port
on the default profile) and `--remote-debugging-port`, find a running one again, refuse
non-loopback. `capture.py`: attach with Playwright `connect_over_cdp`; record every request and
response (method, URL, status, headers minus secrets, JSON body), console messages and page
errors, and a screenshot on demand, grouped into named steps; survive navigation and new tabs.
Spike script `scripts/spike_capture.py`: launch, wait while a person clicks, write what it saw.
Verify with unit tests on a local test page (offline), then on the test-bed app with a person
clicking: every `/api/` call appears with its body. Report findings that change the design.

## 4. Spike: Claude drives the test browser
`driver.py` plus MCP tools so the agent can drive the shared test browser step by step: `open`
(URL), `snapshot` (accessibility tree with stable element refs, visible text, URL), `click`
(ref or role+name), `type`, `select`, `press`, `wait_for` (text or network idle), `screenshot`.
Each tool call is one recorded step (`Recorder.start_step`/`end_step`) and returns the API calls
and console errors that step caused, so Claude sees cause and effect. Highlight the element about
to be clicked for a moment so the watching user can follow. Verify: live test on a local page (open, click, type, read result, calls attributed to
the right step); then with the user present, one spoken request on the test bed.

## 24. Action gate, dry-run and writes enforcement
Design source: `docs/freefall-study.md` (sections 1.4, 1.5, 2). `gate.py`, called by `driver.py`
before every acting tool; verdicts allow, needs_confirmation, deny, with a reason naming the
target. Risky targets (target or dialog text reads as delete, remove, send, pay, purchase,
transfer, credentials; adapted from Freefall `decide/local.py` RISKY and BACKS_OUT, attributed),
back-out buttons (Cancel, Close, Back) exempt. Decided 2026-12-19: on `writes = allow` only those
destructive targets wait for confirmation; ordinary form submits go through. `writes = observe`
(production): refuse risky targets and abort non-GET/HEAD/OPTIONS requests to the environment's
origins at the network layer; `deny` always holds. Profile gains `confirm = true|false` per
environment. Tool arguments may narrow, never widen. Dry-run resolves and highlights, reports
"would do" / "would ask", acts on nothing. One acting lock per browser profile. Without the
companion (task 25) every confirmation is denied; no tool can answer one. Also from the study:
re-check a ref's role and name before acting (stale otherwise), a `no_effect` flag on each action
result, snapshot text in a field marked untrusted, password inputs masked in screenshots.
Verify: unit tests per rule (risky names in several forms, Cancel exempt, GraphQL POST under
observe), a live test where an observe run's POST never reaches a local server, and a second
session refused while the lock is held.

## 25. Companion in the test browser
The orchestrator designs it first and shows mockups for approval. Injected by the driver into
every page in a closed shadow root: state word, current step, highlight on the target, the plan
checklist from `run_start`, Stop, and the confirm prompt (countdown; no answer means no).
Takeover (decided 2026-12-19): a user pointerdown, keydown or wheel outside the driver's action
windows PAUSES the run; Claude re-snapshots, says what changed and continues when the user says
so. Esc twice or Stop ends the run. Contract: never in snapshots, evidence screenshots, axe-core
results or DOM-change counts; pointer events only on its own buttons; the driver refuses to
target it. Verify: live tests that a driver click on the prompt is refused, a real click outside
an action window is a takeover, axe and snapshots show no companion node, and a page with a
strict CSP still shows it or reports plainly that it cannot.

## 5. Doctor
`voiceqa doctor`: Python, uv, Chrome for Testing (`playwright install chromium`),
Playwright browsers, database driver and reachability (read-only), e2e command present, profile
valid. Plain-language fix for each problem; exit code 1 when blocking. Verify: tests with fakes
for each failure. Database reachability joins doctor in task 8, the e2e command check in task 15.

## 6. Profile and `init`
pydantic models for the profile in SPEC.md; load with line-precise errors. `voiceqa init`
detects stack (package.json, React Router, Express; pyproject, Django/FastAPI/Flask), e2e
runner and results format, local database URL from `.env`/docker-compose, then writes
`.voiceqa/profile.toml`, `.voiceqa/.gitignore` (runs/), the `.mcp.json` entry (merged, never
overwriting other servers) and `.claude/skills/voiceqa/SKILL.md`. Never touches other files.
Verify: tests on fixture projects (Playwright-TS, pytest, custom command runner).

## 7. Run store and evidence folders
Run folder layout from the plan page (`run.json`, `steps/`, `video.webm`, `api/`,
`network.har`, `ui/`, `db/`, `console.log`, `checks.json`, `report.md`); SQLite index; redaction
of secrets before writing; run outcome (`passed`, `failed`, `needs_input`, `unverified`,
`stopped`, `error`), opaque run ids, per-step `dispatched`/`first_request`/`settled` times; retention (30 runs or 2 GB); `voiceqa runs list|show|prune`.
Verify: a captured run reopens without voiceqa; redaction tests.

## 8. Read-only database access
`db.py`: SQLAlchemy Core; read-only transaction per query (Postgres `SET TRANSACTION READ ONLY`,
MySQL `START TRANSACTION READ ONLY`, SQLite `mode=ro`); host allow-list (loopback unless the
environment chose deployed and the user confirmed); schema/search_path setting; row and time
limits. Verify: writes refused on each engine; non-local refused; tests with SQLite and a
Postgres service in CI.

## 9. Consistency check
Field map format (screen label or selector -> API JSON path -> format) and SQL per response in
the catalog; tolerant comparison (percent vs fraction, rounding, thousands separators, dates,
currency). Verdicts with evidence links. Verify: unit tests for formats; planted mismatch caught
on the example app.

## 10. API mode checks
Filters, pagination, search, sorting, cross-screen totals, as in the plan. Verify: example app
with planted broken filter and pagination is caught; correct app passes.

## 11. Rules catalog
Rule format (id, statement, check type, scope, status proposed/accepted), generic rules for
every app, evaluator over captured runs. Verify: mixed-category planted response caught; a
proposed rule never fails a run.

## 12. UI and navigation checks
Route list from React Router config or crawl; dead links, wrong routes, refresh on deep links,
Back, redirect loops, dead controls (no DOM change and no request), stuck spinners, React
errors, layout at three widths, axe-core. Verify: planted dead link, dead button and stuck
spinner on the example app are reported with screenshots.

## 13. Known answers
Case format (inputs, expected outputs, source, signed_by, signed_at), snapshots kept apart from
signed-off cases, runner that only writes where `writes` allows. Verify: planted calculation
bug in the example app passes consistency and is caught here.

## 14. Voice loop and MCP tools
Wire every module into the MCP server: run lifecycle (`run_start`/`run_end`), the driver tools,
`check_*` tools, `db_query`, `run_e2e`, `report_bug`, `doctor`. The skill turns one spoken
request into steps and checks after each. Verify: MCP stdio tests with fakes; one spoken flow on
the test bed.

## 15. E2E adapters and regression test support
Adapters: JUnit XML, Playwright, pytest, Cypress, command (exit code + patterns). Run the
project's suite, parse results, return failures with artifacts. For a bug, give the skill the
project's example test and conventions so the new test matches the project's style, and run it
to show it fails before the fix. Verify: fixture projects per adapter; the test bed's own suite
parsed correctly.

## 16. Bug sinks
markdown (always), GitHub Issues (`gh`), command hook with `{title}` `{report}` placeholders;
dry-run flag. Verify: tests with fakes; nothing posted without confirmation.

## 17. The skill
`plugin/skills/voiceqa/SKILL.md` and the project skill template: first run, watch, check, e2e,
bug path, deployed-database question, rule and known-answer sign-off. Written to the spec; the
orchestrator reviews wording. Verify: walk the first-run flow on the example app.

## 18. Example app
`examples/shop/`: small Python (FastAPI or Flask) + SQLite app with a React-free HTML UI or a
tiny React page, list with filters and pagination, a computed total, and its own Playwright
e2e. Switches to plant each kind of bug. Verify: its e2e passes clean and fails per planted bug.

## 19. Test-bed acceptance
Run every pass criterion against the test bed and the example app. Report each as pass or fail
with evidence. Fix by returning tasks, not by editing the test bed.

## 20. Dashboard
Orchestrator designs it first (mockups for approval), then implementation: React + Vite + TS in
`dashboard/`, built into `src/voiceqa/ui_static/`; `voiceqa ui` serves it on 127.0.0.1 with a
token and streams runs with SSE. Verify: a mismatch shows red with its cause while a run is going.

## 21. Deployed environments
Database question per run (local / deployed read-only / none), `writes` enforcement, saved
sessions per environment, deployed commit detection for code tracing. Verify: staging API-mode
run passes; a production write is refused.

## 22. Docs site and release prep
MkDocs Material: install, first run, profile reference, adapters, safety. Version 0.1.0,
changelog. Verify: `mkdocs build --strict`.

## 26. Saved flows
Record a passed run's driver steps as `.voiceqa/flows/<name>.toml`: action, role, accessible
name, and values only as `{param}` references (never typed text or secrets; refuse a flow whose
labels look secret). Replay without a model through the gate; each step must resolve to exactly
one enabled element; the first unresolved step hands back to Claude with "k of n done". Verify:
replay on the example app; a changed label hands off; a refused step ends the replay as stopped.

## 27. Hands-free listen spike (parked)
Only if the user wants hands-free loops after task 19. Voice stays macOS Dictation until then.

## 28. Setup rules (Medium) [approved 2026-12-20]
Skill and `voiceqa init`. One setup question per message; a yes approves only the decision it
answers. Every detected port and database comes with the file and line it was read from, and the
skill checks it against the project's own config before writing. `DATABASE_URL` (and any other
detected database variable) is never used without the user naming it. Never ask for a password in
chat; never copy a credentials file between worktrees. Verify: init tests for sources and for the
database question; skill test for the wording.

## 29. Local databases only (Light) [approved 2026-12-20]
Remove the confirmed-deployed path from `db.py`, the doctor and the MCP `db_query` flow; any
non-loopback host is refused, whatever the user answers. Verify: db and MCP tests.

## 30. Credential lookup (Careful) [approved 2026-12-20; after 28]
Profile `[credentials]`: the env var names a run needs and an optional project credentials file.
Lookup order: environment, macOS Keychain (service `voiceqa:<project>`), the project file in this
checkout or the main checkout (found through `git rev-parse --git-common-dir`), read in place and
never copied; a `.py` file is never executed, its folder is put on the e2e run's `PYTHONPATH`.
Values reach the e2e subprocess in memory only. Verify: unit tests for each source and order.

## 31. Credentials page (Careful) [after 30]
Before a run, if anything is missing: a page on 127.0.0.1 (random port, one-time token) in the
user's default browser, never the test browser. It shows what was found and where (names only,
never values), inputs for the rest and "Save to Keychain". One submit, then it shuts down; a
timeout shuts it too. Values live in memory for that run only. Verify: tests for token, single
submit, shutdown, no value in any response or log.

## 32. Strip credential values from evidence (Careful) [after 30]
The run's actual credential values are replaced with the redaction marker in HAR files, API logs,
console, page errors, e2e output, bug reports and anything else voiceqa stores or returns.
Verify: a planted value never appears in a run folder or a tool result.

## 33. Runs on the Desktop with an HTML viewer (Careful) [approved 2026-12-20; after 31, 32]
Run evidence moves out of the project to `~/Desktop/voiceqa-runs/<project>/<run-id>/` (project
name from the profile, else the folder), index per project; `VOICEQA_RUNS_DIR` overrides the
root. Nothing is created under `<project>/.voiceqa/runs`; old runs there are left and the doctor
mentions them; the doctor warns when the Desktop syncs to iCloud. A static `index.html` plus a
page per run (steps, screenshots, checks, API calls, console errors, report.md), inline CSS,
works from file://, every value escaped; regenerated at run end and after prune; run_end and
run_summary return the run page path. Init stops writing `.voiceqa/.gitignore`; README,
filemap, CHANGELOG updated. Verify: unit tests for root, sections, escaping; a live run on the
example shop leaves nothing in the project and shows in index.html. Own commit.

## 23. Publish
Only after the user's explicit yes at that moment: create the GitHub repo under the user's
account, push, tag, release to PyPI via Trusted Publishing.
