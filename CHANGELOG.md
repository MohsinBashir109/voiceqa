# Changelog

All notable changes to this project are documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/), and this
project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [Unreleased]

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
