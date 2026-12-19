"""The five checks. Each returns Findings; `record` writes them into a run."""

from collections.abc import Iterable, Sequence
from dataclasses import dataclass, field
from typing import Any, Literal

from voiceqa.store import Run

Status = Literal["pass", "fail", "warn"]


@dataclass(frozen=True)
class Finding:
    check: str
    status: Status
    message: str
    expected: Any = None
    actual: Any = None
    evidence: Sequence[str] = field(default_factory=tuple)


def record(run: Run, findings: Iterable[Finding]) -> list[Finding]:
    """Write each finding into the run's checks.json and return them."""
    kept = list(findings)
    for f in kept:
        run.add_check(
            f"{f.check}: {f.message}",
            f.status,
            expected=f.expected,
            actual=f.actual,
            evidence=f.evidence,
        )
    return kept
