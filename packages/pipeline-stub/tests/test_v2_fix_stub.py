"""v2-5 T4 (AC2): the stub `propose_fix`.

The fixture request gives the fixture result; it is deterministic, rewrites only the request's
targets (never a locked path), and follows the `[fix-*]` title markers.
"""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import Any

import mkos_pipeline
import pytest
from mkos_pipeline import fix as stub
from mkos_schemas.health import ProposeFixRequest, ProposeFixResult, path_covers

SCHEMA_FIXTURES = Path(__file__).resolve().parents[2] / "schemas" / "fixtures"


def _raw(name: str) -> dict[str, Any]:
    raw: dict[str, Any] = json.loads((SCHEMA_FIXTURES / f"{name}.json").read_text("utf-8"))
    return raw


def _request(title: str | None = None, **changes: Any) -> ProposeFixRequest:
    raw = _raw("ProposeFixRequest")
    if title is not None:
        raw["listing"]["content"]["title"] = title
    return ProposeFixRequest.model_validate({**raw, **changes})


def _run(request: ProposeFixRequest) -> ProposeFixResult:
    return asyncio.run(stub.propose_fix(request, None))  # type: ignore[arg-type]


def test_exported() -> None:
    assert mkos_pipeline.propose_fix is stub.propose_fix
    assert "propose_fix" in mkos_pipeline.__all__


def test_default_request_gives_the_fixture_result() -> None:
    result = _run(_request())
    assert result.model_dump(mode="json") == _raw("ProposeFixResult")
    assert stub.LAST_FIX_REQUEST is not None


def test_deterministic() -> None:
    assert _run(_request()) == _run(_request())


def test_run_record_is_a_health_correct_run() -> None:
    (record,) = _run(_request()).agent_runs
    assert (record.agent_name, record.trigger, record.prompt_version) == (
        "health",
        "correct",
        "health/fix-stub",
    )
    assert record.cost_usd == 0


def test_raise_marker() -> None:
    with pytest.raises(RuntimeError):
        _run(_request("Kurta [fix-raise]"))


def test_off_target_marker_adds_a_description_change() -> None:
    result = _run(_request("Kurta [fix-off-target]"))
    paths = [c.field_path for c in result.changes]
    assert paths == ["content.title", "content.description"]


def test_noop_marker() -> None:
    result = _run(_request("Kurta [fix-noop]", target_fields=["content.title", "content.bullets"]))
    assert result.changes and all(c.after == c.before for c in result.changes)


def test_drop_claim_marker_removes_cotton_from_bullets() -> None:
    raw = _raw("ProposeFixRequest")
    bullets = raw["listing"]["content"]["bullets"]
    bullets[0] = "Soft Cotton fabric, breathable"
    raw["listing"]["content"]["bullets"] = bullets
    raw["listing"]["content"]["title"] = "Kurta [fix-drop-claim]"
    raw["target_fields"] = ["content.bullets[0]"]
    result = _run(ProposeFixRequest.model_validate(raw))
    (change,) = result.changes
    assert isinstance(change.after, str) and "cotton" not in change.after.casefold()


def test_weak_title_marker_removed() -> None:
    raw = _raw("ProposeFixRequest")
    raw["report"]["issues"] = [i for i in raw["report"]["issues"] if i["fix"] is None] + [
        {**raw["report"]["issues"][0], "fix": None}
    ]
    raw["listing"]["content"]["title"] = "Kurta  [weak-title]  set"
    result = _run(ProposeFixRequest.model_validate(raw))
    assert result.changes[0].after == "Kurta set"


def test_unicode_title_survives() -> None:
    title = "कुर्ता सेट Kurta \u2013 Indigo"
    raw = _raw("ProposeFixRequest")
    raw["report"]["issues"] = [{**i, "fix": None} for i in raw["report"]["issues"]]
    raw["listing"]["content"]["title"] = title
    result = _run(ProposeFixRequest.model_validate(raw))
    assert result.changes[0].after == title + stub.SUFFIX


def test_bullets_and_keywords() -> None:
    raw = _raw("ProposeFixRequest")
    raw["listing"]["keywords"]["search_terms"] = ["kurta", "Kurta", "set"]
    raw["target_fields"] = ["content.bullets", "keywords.search_terms"]
    raw["locked_paths"] = []
    result = _run(ProposeFixRequest.model_validate(raw))
    by_path = {c.field_path: c.after for c in result.changes}
    assert by_path["keywords.search_terms"] == ["kurta", "set"]
    bullets = by_path["content.bullets"]
    assert isinstance(bullets, list) and all(b.endswith(stub.SUFFIX) for b in bullets)


@pytest.mark.parametrize(
    "targets",
    [["content.title"], ["content.bullets[1]", "attributes.material"], ["keywords.hidden_terms"]],
)
def test_changes_stay_on_target_and_off_locks(targets: list[str]) -> None:
    result = _run(_request(target_fields=targets, locked_paths=["content.description"]))
    for change in result.changes:
        assert any(path_covers(t, change.field_path) for t in targets)
        assert not path_covers("content.description", change.field_path)
    assert len(result.fix_requests) == len(result.changes)


def _refused() -> dict[str, Any]:
    raw = _raw("FixValidation")
    names = [c["check"] for c in raw["checks"]]
    stopped = [{**raw["checks"][0], "outcome": "failed"}]
    rest = [{**raw["checks"][0], "check": name, "outcome": "not_run"} for name in names[1:]]
    return {"checks": stopped + rest, "passed": False}


@pytest.mark.parametrize("title", ["Indigo kurta", "Kurta [weak-title] set", "k" * 500])
def test_each_retry_answers_a_new_title(title: str) -> None:
    raw = _raw("ProposeFixRequest")
    raw["report"]["issues"] = [{**i, "fix": None} for i in raw["report"]["issues"]]
    raw["listing"]["content"]["title"] = title
    raw["target_fields"] = ["content.title"]
    answers = []
    for rounds in range(3):
        raw["failed_rounds"] = [_refused()] * rounds
        answers.append(_run(ProposeFixRequest.model_validate(raw)).changes[0].after)
    assert len(set(answers)) == 3
    assert all(isinstance(a, str) and len(a) <= 500 for a in answers)
    assert len({str(a).endswith(stub.SUFFIX) for a in answers}) == 1


def test_a_noop_retry_stays_a_noop() -> None:
    result = _run(_request(title="Kurta [fix-noop]", failed_rounds=[_refused()]))
    assert all(c.before == c.after for c in result.changes)
