# filemap

CLAUDE.md — commands and rules for every agent; keep under 60 lines
filemap.md — this index; update when adding or moving files
docs/SPEC.md — what voiceqa is, stack, architecture, checks, safety, definition of done
docs/PLAN.md — ordered tasks with tier, dependencies, verification and status
docs/spike-chrome.md — task 3 findings: why Chrome for Testing, launch flags, capture limits
docs/private/ — gitignored; test-bed project details (TESTBED.md)
.gitignore — Python, uv, editors, docs/private/, .voiceqa/runs/
pyproject.toml — package metadata, deps, extras, dev group, ruff/mypy/pytest/coverage config
uv.lock — locked dependency versions for uv
.python-version — dev interpreter pin (3.13)
.pre-commit-config.yaml — ruff check/format, mypy (uv run), gitleaks hooks
README.md — what voiceqa is, status, install placeholder
LICENSE — MIT license
src/voiceqa/__init__.py — package version (source for hatchling dynamic version)
src/voiceqa/py.typed — PEP 561 marker: the package ships type hints
src/voiceqa/cli.py — Typer app: --version, doctor (stub), mcp
src/voiceqa/mcp_server.py — FastMCP server "voiceqa": build() factory and stdio run(); ping tool
src/voiceqa/chrome.py — launch Chrome for Testing on ~/.voiceqa/browser-profile, find it again, loopback only
src/voiceqa/capture.py — Recorder: CDP attach; calls, console, page errors, screenshots; steps and time windows
src/voiceqa/redact.py — secret redaction for headers, URLs, JSON bodies and free text; the run's remembered credential values in any encoding
scripts/spike_capture.py — task 3 spike: record while a person clicks, write OUT_DIR/summary.json on Ctrl+C
tests/test_cli.py — CLI tests via CliRunner: --version, doctor, mcp wiring
tests/test_mcp_server.py — ping via FastMCP instance; `voiceqa mcp` over stdio with the SDK client
tests/conftest.py — forgets remembered secrets after every test; VOICEQA_RUNS_DIR set to a temp folder so no test writes to the Desktop
tests/test_redact.py — secret key names, headers, URLs, JSON and text redaction; remembered values in every encoding
tests/test_chrome.py — loopback guard, port-file discovery, launch failures (no real browser)
tests/test_capture.py — step grouping, time windows, summary, recorder handlers with fakes (no browser)
tests/test_capture_live.py — live: headless Chrome for Testing on a local page, clicks recorded end to end
.claude-plugin/marketplace.json — plugin marketplace "voiceqa" listing ./plugin
plugin/.claude-plugin/plugin.json — Claude Code plugin manifest
plugin/.mcp.json — registers the voiceqa MCP server (`voiceqa mcp`)
plugin/skills/voiceqa/SKILL.md — plugin skill: first run, watch, check, e2e, bug path, sign-off, deployed, safety
src/voiceqa/doctor.py — environment checks with fixes; run_checks() for the CLI and MCP
tests/test_doctor.py — doctor checks with fakes; CLI exit codes and --json; old runs in the project, iCloud Desktop warning
src/voiceqa/profile.py — .voiceqa/profile.toml models (strict), load with key-path errors, dump; refuses URLs with passwords; [credentials] names and project file
src/voiceqa/credentials.py — e2e credentials: environment, then Keychain (voiceqa:<project>), then the project file (this or the main checkout, read in place, .py never run); values in memory only; keychain_get/keychain_set (value on stdin)
src/voiceqa/credentials_page.py — one-time page on 127.0.0.1 (token path, Host/Origin checks, one submit, timeout) in the default browser for missing credentials; optional Keychain save
src/voiceqa/control_page.py — the run page on 127.0.0.1 (token path, Host/Origin checks): goal, plan, Start voice QA (driving waits for it), Turn off voice QA
tests/test_control_page.py — page content and escaping, Start once, Turn off once, token/Host/Origin refusals, close
tests/test_credentials_page.py — token 404s, Host/Origin refusals, no value in any page or log, one submit then gone, timeout, Keychain by name; live: real Chrome submits
tests/test_credentials.py — lookup order, file kinds, .py never imported, main-checkout lookup via git worktree, values hidden, Keychain argv and quoting
src/voiceqa/init.py — voiceqa init: detect stack, e2e, dev URL, each with its source file:line; database candidates only as a question; write .voiceqa/ and the project skill (.mcp.json only with --mcp)
src/voiceqa/templates/project-skill.md — template for the project's .claude/skills/voiceqa/SKILL.md
tests/test_profile.py — profile round trip, strictness, key-path errors, password refusal
tests/test_init.py — init on fixture projects: sources in render, database vars asked not written; tree snapshot proves no other file changes
src/voiceqa/driver.py — Driver: Claude's browser actions as recorded steps; snapshot refs, cursor moves, redacted results
tests/test_driver.py — driver result shaping, refs, URL refusal, waits with fakes (no browser)
tests/test_driver_live.py — live: driver drives a local form end to end, calls attributed to steps
docs/spike-chrome.md — task 3 findings: why Chrome for Testing, capture details, limits
docs/freefall-study.md — how Freefall is built and what voiceqa adopts with Claude as the brain
src/voiceqa/store.py — run folders (~/Desktop/voiceqa-runs/<project>/<id>/, or VOICEQA_RUNS_DIR) and each project's SQLite index; project name from the profile; redacted writes, remembered values masked again at end, symlink refusal, prune, viewer pages at run end and prune
tests/test_store.py — run folder layout, runs root and project name, nothing in the project, planted-secret scans (folder, index, pages, runs show), index, prune, symlink refusal
src/voiceqa/viewer.py — static HTML viewer: index.html of every project's runs and a page per run (steps, screenshots, checks, API calls, errors, report.md); inline CSS, no script, every value redacted and escaped
tests/test_viewer.py — every section, escaping of captured values, relative links only, prune updates the index, symlink refusal
src/voiceqa/db.py — the only app-database connection: single-read parser, read-only transactions, loopback allow-list, limits, redacted errors
tests/test_db.py — SQLite reads; writes refused by parser and database; hosts, schema, limits; live Postgres if VOICEQA_TEST_PG_URL
src/voiceqa/e2e/results.py — E2E result models; JUnit XML and pass/fail line adapters; scrub, artifact paths
src/voiceqa/e2e/runner.py — run the profile's e2e command: presets, one-test selection, {output} JUnit file outside the project (run folder or temp; old .voiceqa/runs path redirected), timeout, capped redacted output; credential env and PYTHONPATH for the subprocess only
src/voiceqa/e2e/regression.py — conventions for a new test in the project's style; prove_fails_then_passes
src/voiceqa/e2e/check.py — doctor check: the profile's e2e command can start
tests/test_e2e_*.py — JUnit and line adapters, runner selection, timeouts, redaction, conventions
tests/fixtures/e2e/ — JUnit and runner output samples
src/voiceqa/gate.py — action gate: risky names and dialog text (from Freefall, MIT), verdicts, Policy (writes/confirm/dry_run, narrow only), observe blocks every non-GET request
tests/test_gate.py — gate rules: word forms, back-out exempt, dialog text, observe on every host, confirm=false, no widening
examples/shop/app.py — example shop server (stdlib), planted bugs via VOICEQA_SHOP_BUG
examples/shop/seed.py — deterministic seed and pricing rule
examples/shop/static/ — shop UI (index.html, app.js)
examples/shop/e2e/ — shop Playwright e2e (own pytest.ini)
examples/shop/README.md — how to run the shop, its e2e and its bugs
src/voiceqa/bugs/report.py — BugReport model (strict), to_markdown, read_title, BugError
src/voiceqa/bugs/sinks.py — markdown sink (always; redacted, no overwrite, symlink refusal), gh and command sinks; post only with confirmed=True
tests/test_bugs.py — sinks with fake subprocess: redaction, no overwrite, symlinks, dry-run argv, confirmation, placeholder injection
src/voiceqa/checks/apimode.py — API mode: filter, pagination, sort, data shown, cross-screen totals over captured calls; walk_pages; load_api
tests/test_apimode.py — API mode rules offline (pass and fail); live: shop with planted filter, pagination and mixed-category bugs
src/voiceqa/checks/numbers.py — reads a number and its currency from text; number styles, shared by consistency and apimode
src/voiceqa/checks/consistency.py — field maps (.voiceqa/catalog/fields/*.toml), tolerant format comparison (percent unit explicit per field), screen/API/database evaluator, read_screen
tests/test_consistency.py — formats and tolerances, field map errors, evaluator with SQLite; live: shop clean, display, db-write
examples/shop/.voiceqa/catalog/fields/ — shop field maps: product list, order detail, place order
src/voiceqa/checks/ui.py — UI check: route crawl and React Router paths, dead links/controls, Back, refresh, loops, spinners, errors, layout widths, axe
src/voiceqa/vendor/ — axe-core 4.14.1 (MPL-2.0) with licenses and source note; only injected into the page under test
tests/test_ui.py — UI check: pure parts offline; live against the shop (dead link, dead button, stuck spinner) and a nav test page
src/voiceqa/companion/__init__.py — Companion: CDP isolated-world install per tab, run state, plan, confirm (token + one-time id), action windows, cursor, hidden()
src/voiceqa/companion/companion.js — in-page panel: closed shadow root, takeover listeners, buttons that accept only trusted clicks, the gliding cursor
src/voiceqa/companion/companion.css — panel and cursor styles (constructed stylesheet, light/dark)
tests/test_companion.py — controller with a fake CDP session
tests/test_companion_live.py — live: Allow once / Don't / timeout, driver cannot answer, takeover, Esc twice, kept out of snapshots and screenshots, strict CSP
src/voiceqa/checks/rules.py — rules catalog (.voiceqa/catalog/rules/*.toml): strict models, generic rules, evaluator over captured calls; proposed rules never fail
tests/test_rules.py — rule loading and key-path errors, each check type, proposed never fails, generic on/off; live: shop mixed-category caught
examples/shop/.voiceqa/catalog/rules/ — shop rules: categories never mix, summary counts = list totals, order totals non-negative
src/voiceqa/checks/known.py — known answers: signed cases, snapshots (drift only), sign, run_case gated by Policy (observe, dry run, DELETE needs confirmation)
tests/test_known.py — case format and errors, pass/fail/tolerance, snapshots only warn, sign, observe, dry run, DELETE hold; live: shop clean vs calc
examples/shop/.voiceqa/known-answers/order-discount.toml — signed-off discount case (POST /api/orders, total 204.00)
tests/test_mcp_tools.py — run tools in process with a fake driver and SQLite: lifecycle, one run at a time, database ask, each check recorded, db_query refusals, report_bug posts only after Allow
tests/test_mcp_live.py — live: a spoken flow on the example shop through the MCP tools, clean and with the calc bug
tests/test_skill.py — skill frontmatter; setup and safety rule wording; every tool and example call in SKILL.md matches mcp_server.build()
tests/test_skill_live.py — live: the plugin skill followed literally on a copy of the example shop
