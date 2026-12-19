import json
from pathlib import Path

from voiceqa.checks import Finding, record
from voiceqa.store import RunStore


def test_record_writes_findings_into_the_run(tmp_path: Path) -> None:
    run = RunStore(tmp_path).start("check", "dev")
    kept = record(run, [Finding("ui", "fail", "dead link /help", evidence=["steps/001.json"])])
    assert kept[0].status == "fail"
    checks = json.loads((run.path / "checks.json").read_text())
    assert checks[0]["check"] == "ui: dead link /help"
    assert checks[0]["evidence"] == ["steps/001.json"]
