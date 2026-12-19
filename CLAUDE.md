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

- Only `src/voiceqa/freefall.py` talks to Freefall (optional); only `src/voiceqa/db.py` opens
  database connections. Never add a second path.
- voiceqa never calls a model API: Claude Code is the agent, voiceqa is tools.
- Database access is read-only, always. No code path writes to any database.
- Tests run offline: no network, no real Chrome, Freefall or database unless a test is marked
  `@pytest.mark.live` (skipped by default).
- Redact secrets (`voiceqa.redact`) before anything is stored, logged or returned by MCP.
- Nothing about a real company's project goes into this repo: examples use `examples/shop/`.
- The test-bed repository (see TESTBED.md) is read only: never edit or commit there, never start
  its servers.
- Comments: one line, only where the reason is not obvious. Update `filemap.md` when adding or
  moving files.
- Never push, publish to PyPI or create the GitHub repo without the user's explicit yes.
