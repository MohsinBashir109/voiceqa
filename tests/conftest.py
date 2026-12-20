from collections.abc import Iterator
from pathlib import Path

import pytest

from voiceqa.redact import forget_secrets
from voiceqa.store import RUNS_ENV


@pytest.fixture(autouse=True)
def _forget_secrets() -> Iterator[None]:
    # Remembered values are process-wide; one test's must not mask another's output.
    yield
    forget_secrets()


@pytest.fixture(autouse=True)
def runs_dir(tmp_path_factory: pytest.TempPathFactory, monkeypatch: pytest.MonkeyPatch) -> Path:
    # No test may ever write runs to the real Desktop.
    folder = tmp_path_factory.mktemp("voiceqa-runs")
    monkeypatch.setenv(RUNS_ENV, str(folder))
    return folder
