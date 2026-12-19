# filemap

CLAUDE.md — commands and rules for every agent; keep under 60 lines
filemap.md — this index; update when adding or moving files
docs/SPEC.md — what voiceqa is, stack, architecture, checks, safety, definition of done
docs/PLAN.md — ordered tasks with tier, dependencies, verification and status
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
tests/test_cli.py — CLI tests via CliRunner: --version, doctor, mcp wiring
tests/test_mcp_server.py — ping via FastMCP instance; `voiceqa mcp` over stdio with the SDK client
.claude-plugin/marketplace.json — plugin marketplace "voiceqa" listing ./plugin
plugin/.claude-plugin/plugin.json — Claude Code plugin manifest
plugin/.mcp.json — registers the voiceqa MCP server (`voiceqa mcp`)
plugin/skills/voiceqa/SKILL.md — plugin skill stub, filled in by task 17
