"""Run a project's end-to-end tests, read their results, and support regression tests."""

from voiceqa.e2e.check import check_e2e, missing_program
from voiceqa.e2e.regression import Conventions, Proof, conventions, prove_fails_then_passes
from voiceqa.e2e.results import E2EError, E2EResult, E2ETest, Totals, parse_junit, parse_lines
from voiceqa.e2e.runner import (
    PRESETS,
    TIMEOUT,
    Preset,
    detect_runner,
    profile_e2e,
    render,
    run,
    with_test,
)

__all__ = [
    "PRESETS",
    "TIMEOUT",
    "Conventions",
    "E2EError",
    "E2EResult",
    "E2ETest",
    "Preset",
    "Proof",
    "Totals",
    "check_e2e",
    "conventions",
    "detect_runner",
    "missing_program",
    "parse_junit",
    "parse_lines",
    "profile_e2e",
    "prove_fails_then_passes",
    "render",
    "run",
    "with_test",
]
