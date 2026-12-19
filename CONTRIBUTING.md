# Contributing to voiceqa

Thanks for helping. Issues and pull requests are welcome.

## Setup

voiceqa uses [uv](https://docs.astral.sh/uv/) and Python 3.11 or newer.

```bash
uv sync --all-extras
```

## Checks

Run these before opening a pull request. CI runs the same commands.

```bash
uv run ruff check . && uv run ruff format --check .
uv run mypy                           # strict
uv run pytest                         # offline; coverage gate 85%
uv run voiceqa --help
```

## Tests run offline

The default test run must not touch the network, a real Chrome, Freefall or any database. A test
that needs one of those is marked `@pytest.mark.live` and is skipped by default.

## Pull requests

- Keep each pull request focused on one change.
- Add or update tests for behaviour you change.
- Add a line under `[Unreleased]` in `CHANGELOG.md` for user-visible changes.
- Fill in the pull request template: Summary, What changed, Testing, Important notes.
- Never commit secrets, and never include details of a real company's project. Examples use
  `examples/shop/`.

By contributing you agree that your work is licensed under the project's license.
