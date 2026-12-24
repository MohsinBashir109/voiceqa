# Changelog

All notable changes to this project are documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/), and this
project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [Unreleased]

### Added

- Run viewer: `~/Desktop/voiceqa-runs/index.html` lists every project's runs, and each run has a
  page with its steps, screenshots, checks, API calls, console and page errors and report.
  Static HTML with inline CSS and no script; every captured value is escaped. `run_end` and
  `run_summary` return `page` and `index`; `voiceqa runs show` prints the page.
- Doctor: mentions runs an older version left in `.voiceqa/runs/` (never deletes them) and warns
  when the Desktop syncs to iCloud.
- Field maps: `number_style` ("1,234.56" or "1.234,56") says how a screen writes numbers;
  `currency_api` (a path in the response) or `currency` ("USD") says which currency to expect.

### Fixed

- Prices grouped the Indian way (₹1,25,000) are read, not reported as mismatches.
- A wrong currency (₹125 for 125 USD) fails; before, the symbol was ignored. When the currency
  cannot be checked, the passing finding says so.
- A number that reads two ways (1.250 €) is a "can't tell" warning, not a pass or a failure.

### Changed

- Run evidence moves out of the project to `~/Desktop/voiceqa-runs/<project>/<run-id>/`, with an
  index per project; `VOICEQA_RUNS_DIR` overrides the root. Nothing is written to
  `.voiceqa/runs/` any more, and existing runs there are left as they are.
- `voiceqa init` no longer writes `.voiceqa/.gitignore`. The e2e command it writes names its
  JUnit file as `{output}`: voiceqa puts it in the open run's folder, or a temporary file it
  removes after reading. Profiles that still name `.voiceqa/runs/e2e-junit.xml` are redirected the
  same way.

## [0.1.0] - 2026-12-20

First early release.

### Added

- Claude Code plugin with the `/voiceqa` skill: first run, watch, typed checks, e2e, bug path and
  sign-off flows, driven by voice or typing.
- MCP server: runs, browser driving (Chrome for Testing via Playwright), the five checks,
  read-only database queries, e2e runs, bug reports and the doctor.
- Five checks: consistency (screen, API and database agree), API mode (filters, search, sorting,
  pagination), rules, UI and navigation (including axe-core), and known answers.
- In-browser companion panel: see each step, take over, Stop, or press Esc twice to end a run.
- Safety gate: read-only database, observe mode that blocks every write request, confirmation for
  delete, payment, send and credential steps, dry runs.
- Evidence store per run under `.voiceqa/runs/`, with secrets masked.
- E2E adapters for Playwright, pytest-playwright, Cypress and any command; failing regression
  tests from confirmed bugs.
- Bug sinks: markdown, GitHub issues, or a custom command.
- CLI: `doctor`, `init`, `mcp`, `runs`, `e2e run`, `bug file`, `known sign`.
- Example shop with planted bugs that every check catches.
