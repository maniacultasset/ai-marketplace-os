"""M5-01: the stub `creation_gate_plan` names the issues of its own title markers, nothing else."""

from __future__ import annotations

from pathlib import Path

from mkos_pipeline import creation_gate_plan
from mkos_schemas.health import HealthReport

REPORT = HealthReport.model_validate_json(
    (Path(__file__).resolve().parents[2] / "schemas/fixtures/HealthReport.json").read_text(
        encoding="utf-8"
    )
)


def test_an_ordinary_draft_is_not_rewritten() -> None:
    assert not creation_gate_plan(REPORT, attempt=0).should_regenerate


def test_a_marked_title_is_named_until_the_attempts_are_used() -> None:
    weak = REPORT.issues[0].model_copy(update={"issue_key": "t02:weak_title", "check_ids": ["T02"]})
    failing = REPORT.model_copy(update={"issues": [weak]})
    plan = creation_gate_plan(failing, attempt=0)
    assert (plan.target_fields, plan.issue_keys) == (("content.title",), ("t02:weak_title",))
    assert plan.should_regenerate and creation_gate_plan(failing, attempt=1).should_regenerate
    assert not creation_gate_plan(failing, attempt=2).should_regenerate
