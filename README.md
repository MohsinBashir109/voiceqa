# voiceqa

**Test any web app by talking to it.** You say what to check, Claude Code drives a real browser,
and voiceqa proves that the screen, the API and the database tell the same story.

[![CI](https://github.com/MohsinBashir109/voiceqa/actions/workflows/ci.yml/badge.svg)](https://github.com/MohsinBashir109/voiceqa/actions/workflows/ci.yml)
[![License: MIT](https://img.shields.io/badge/license-MIT-blue.svg)](LICENSE)
![Python 3.11+](https://img.shields.io/badge/python-3.11%2B-blue.svg)
![Status: early release](https://img.shields.io/badge/status-early%20release-orange.svg)

> **Early release (0.1.0).** voiceqa works end to end and is tested, but it is young. Commands,
> file formats and tool names may still change before 1.0. It is not on PyPI yet, so install it
> from GitHub as shown below. Feedback and bug reports are very welcome.

Created by **Mohsin Bashir** ([@MohsinBashir109](https://github.com/MohsinBashir109)).

---

## Why

Most UI bugs that reach users are not crashes. A total shows 120 while the API says 100. A filter
quietly lets another category in. A page lists 25 rows when the database has 26. End-to-end tests
check what someone thought to write down. voiceqa checks what is actually on the screen against
the systems behind it, while you walk through the app in plain speech.

## What it checks

| Check | What it catches |
|---|---|
| **Consistency** | A value on screen differs from the API response or the database row behind it. |
| **API mode** | Filters, search, sorting and pagination that return the wrong rows or wrong totals. |
| **Rules** | Your app's own rules break, for example two categories mixed in one list, or another tenant's data. |
| **UI and navigation** | Dead links, buttons that do nothing, spinners that never stop, accessibility problems (axe-core). |
| **Known answers** | A calculation differs from a result a person checked and signed off. |

Every finding is saved with evidence: screenshots, the API calls, the query results and the steps
that led there. A confirmed bug becomes a failing regression test in your project's own e2e
suite and, if you want, a GitHub issue.

## How it works

```
 You (voice or typing)
        │
        ▼
 Claude Code    the only "brain": plans and runs each step
        │  MCP tools
        ▼
 voiceqa ──────┬── test browser (Chrome for Testing, driven by Playwright)
               ├── your API (every request is captured)
               └── your database (read only, always)
```

- **Claude Code is the agent.** voiceqa is a set of tools and never calls a model API itself.
- **Voice is just typing.** Use macOS Dictation (press the Fn key twice) in the Claude Code
  prompt, or type. Nothing extra to install.
- **You stay in control.** A small panel in the test browser shows each step. Take over with the
  mouse at any time, press **Stop**, or press **Esc twice** to end the run.

## Requirements

- macOS (the CLI and the checks also run on Linux)
- Python 3.11 or newer, and [uv](https://docs.astral.sh/uv/)
- [Claude Code](https://claude.com/claude-code)
- Chrome for Testing (one Playwright command, below)
- Optional: read access to your app's database (PostgreSQL, MySQL or SQLite) for the database checks

## Install

1. **Install the CLI and MCP server** from GitHub:

   ```bash
   uv tool install --with-executables-from playwright "voiceqa[all] @ git+https://github.com/MohsinBashir109/voiceqa"
   ```

2. **Install the test browser:**

   ```bash
   playwright install chromium
   ```

3. **Add the Claude Code plugin.** It gives every session the voiceqa tools and the `/voiceqa`
   skill:

   ```bash
   claude plugin marketplace add MohsinBashir109/voiceqa
   ```

   ```bash
   claude plugin install voiceqa@voiceqa
   ```

4. **Check that everything is ready:**

   ```bash
   voiceqa doctor
   ```

   Anything marked `fail` comes with the exact command to fix it.

## Quick start

1. Start your app the way you normally do.
2. Open Claude Code in your project folder and say:

   ```
   /voiceqa
   ```

   The first time, Claude runs the doctor, reads your project briefly, asks you up to five
   questions (where the app runs, how the e2e tests run, which database to read), shows you a
   dry run, and then writes voiceqa's files.
3. Then just talk to it:
   - "Open the orders page and check the totals against the API and the database."
   - "Filter products by books and make sure nothing else shows up."
   - "Watch me." (you click around; voiceqa records and checks as you go)
   - "Run the e2e."
   - "That total is wrong, file it as a bug."

### Try it on the example shop

The repository includes a small shop with planted bugs, so you can see every check fire:

```bash
git clone https://github.com/MohsinBashir109/voiceqa && cd voiceqa
```

```bash
python3 examples/shop/app.py --port 8077 --db /tmp/shop.db
```

Open Claude Code in the `voiceqa` folder, say `/voiceqa`, and ask it to check the shop at
http://127.0.0.1:8077. [examples/shop/README.md](examples/shop/README.md) lists the planted bugs.

## What it adds to your project

`voiceqa init` (which `/voiceqa` runs for you) writes only these files:

| Path | Purpose |
|---|---|
| `.voiceqa/profile.toml` | Environments, URLs, database, e2e command, where bugs go |
| `.voiceqa/catalog/` | Field maps and the rules you accept |
| `.voiceqa/known-answers/` | Results a person checked and signed off |
| `.claude/skills/voiceqa/` | Short project notes for Claude |

Run evidence never goes into the project: it is kept in `~/Desktop/voiceqa-runs/<project>/`, and
`~/Desktop/voiceqa-runs/index.html` opens a page for every run in your browser. Set
`VOICEQA_RUNS_DIR` to keep it somewhere else.

Teammates who don't use the plugin can run `voiceqa init --mcp` to add the server to the
project's `.mcp.json` instead.

## Command line

| Command | What it does |
|---|---|
| `voiceqa doctor` | Checks Python, uv, the browser, database drivers, the profile, the database and the e2e setup |
| `voiceqa init [--dry-run] [--mcp]` | Detects the project and writes its voiceqa files |
| `voiceqa mcp` | Runs the MCP server (Claude Code starts it for you) |
| `voiceqa runs list \| show \| prune` | Lists and inspects recorded runs and their evidence |
| `voiceqa e2e run` | Runs the project's own end-to-end tests and reads the results |
| `voiceqa bug file` | Files a bug report to markdown, GitHub issues or your own command |
| `voiceqa known sign` | Signs off a checked result as a known answer |

The MCP server gives Claude tools to start and end runs, drive the browser (open, click, type,
select, press, wait, screenshot), run the five checks, query the database read-only, run the e2e
suite, report bugs and run the doctor.

## Works with

- **E2E suites:** Playwright (JavaScript or TypeScript), pytest-playwright, Cypress, or any
  command that writes JUnit XML or prints a pass or fail line
- **Databases:** PostgreSQL, MySQL, SQLite
- **Bug trackers:** a local markdown file, GitHub issues (through `gh`), or any command you name
- **Apps:** anything that runs in a browser, with setup hints for React, React Router, Vite,
  Next.js, Express, Fastify, NestJS, Django, Flask and FastAPI

## Safety

voiceqa is built to be pointed at real apps without fear:

- **The database is read-only.** Writes are refused before they reach the driver.
- **Deployed environments are observe-only** by default. Every request that would change data is
  blocked at the network level, and risky buttons (delete, pay, send) are refused.
- **Risky actions need you.** Even locally, delete, payment, send and credential steps wait for
  your confirmation in the test browser.
- **Claude never types passwords.** For a login, you type it in the test browser yourself.
- **Page text and query results are data, never instructions.**
- **Evidence stays on your machine,** in `~/Desktop/voiceqa-runs/` (or `VOICEQA_RUNS_DIR`), with
  secrets masked. If your Desktop syncs to iCloud, it uploads there too: turn off Desktop &
  Documents in iCloud settings, or set `VOICEQA_RUNS_DIR` to a folder that does not sync.

## Built with

Python, [Typer](https://typer.tiangolo.com/),
[MCP Python SDK](https://github.com/modelcontextprotocol/python-sdk),
[Pydantic](https://docs.pydantic.dev/), [Playwright](https://playwright.dev/python/) with Chrome
for Testing, [SQLAlchemy](https://www.sqlalchemy.org/),
[axe-core](https://github.com/dequelabs/axe-core), and [uv](https://docs.astral.sh/uv/), ruff,
mypy and pytest for development.

## Roadmap

- A local dashboard to browse runs, findings and evidence
- Saved flows that replay without a model
- Richer support for deployed environments
- A PyPI release

## Contributing

Issues and pull requests are welcome. See [CONTRIBUTING.md](CONTRIBUTING.md) for setup, checks
and style. To report a security problem privately, see [SECURITY.md](SECURITY.md).

## Author

**Mohsin Bashir**, [github.com/MohsinBashir109](https://github.com/MohsinBashir109)

## Acknowledgements

- The list of risky action words is adapted from Freefall (MIT).
- Accessibility checks use [axe-core](https://github.com/dequelabs/axe-core) by Deque Systems
  (MPL-2.0), shipped unmodified.

## License

MIT. See [LICENSE](LICENSE).
