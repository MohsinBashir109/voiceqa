# voiceqa

Python >= 3.11 package (src layout, uv, Typer CLI, FastMCP server) plus a Claude Code plugin in
`plugin/`. Spec: `docs/SPEC.md`. Tasks and status: `docs/PLAN.md`. Navigation: `filemap.md`.
Test-bed details (private, gitignored): `docs/private/TESTBED.md`.

## Commands

```bash
uv sync --all-extras                  # install
uv run ruff check . && uv run ruff format --check .
uv run mypy                           # strict
uv run pytest                         # offline; coverage gate 85%
uv run pytest -m live --no-cov       # real browser on a local page
uv run voiceqa --help
```

## Rules

- Only `src/voiceqa/db.py` opens database connections; only `src/voiceqa/driver.py` drives the
  browser (checks may navigate with GET and read a page it hands them, never click or type).
  Never add a second path.
- voiceqa never calls a model API: Claude Code is the agent, voiceqa is tools.
- The app's database is read-only, always: no code path writes to it. (voiceqa's own run index,
  `~/Desktop/voiceqa-runs/<project>/index.sqlite` (or under `$VOICEQA_RUNS_DIR`), is the only database voiceqa writes.)
- Tests run offline: no network, no real browser or database unless a test is marked
  `@pytest.mark.live` (skipped by default).
- Redact secrets (`voiceqa.redact`) before anything is stored, logged or returned by MCP.
- Nothing about a real company's project goes into this repo: examples use `examples/shop/`.
- The test-bed repository (see TESTBED.md) is read only: never edit or commit there, never start
  its servers.
- Comments: one line, only where the reason is not obvious. Update `filemap.md` when adding or
  moving files.
- Never push, publish to PyPI or create the GitHub repo without the user's explicit yes.
