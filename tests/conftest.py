from collections.abc import Iterator

import pytest

from voiceqa.redact import forget_secrets


@pytest.fixture(autouse=True)
def _forget_secrets() -> Iterator[None]:
    # Remembered values are process-wide; one test's must not mask another's output.
    yield
    forget_secrets()
