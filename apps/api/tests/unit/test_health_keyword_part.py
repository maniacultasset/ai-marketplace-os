"""v2-6 (V2-W2-0047-DESIGN 6.5, 8; D17; 2.14 DOC:399): the report's keyword part.

- The real seam hands back a typed `HealthReport`, so a part that breaks `KeywordIntel` cannot
  reach the backend (the engine must send `keywords=None`; pinned below). What the backend does
  to a valid part on that path: demand values emptied, `external_demand` terms dropped (a cluster
  left empty is kept), the rest stored.
- Defence in depth: a report object built without validation (`_Engine`) has its part checked
  apart from the report; a bad part is dropped alone and the report is still trusted
  (guard-must-fail: validate the whole report first and the scan fails);
- demand values and `external_demand` terms never survive, and the counts are logged;
- a term without a `source`, an unknown `source`, six clusters or an oversized part drops it;
- it never lands in `health_scans.report` and the scan read never shows it, whatever the switches;
- a report without the part is unchanged (engine-neutral).
"""

from __future__ import annotations

import copy
import json
from pathlib import Path
from typing import Any

import pytest
from app.api.v1.schemas.listing_health import HealthReportOut, HealthScanOut
from app.services.listing_health import keyword_part as kp
from app.services.listing_health import report_fields as rf
from app.services.listing_health.trust import check_report
from mkos_schemas.health import KEYWORD_DEMAND_FIELDS, EvaluateRequest, HealthReport, KeywordIntel
from pydantic import BaseModel, ConfigDict
from structlog.testing import capture_logs

FIXTURES = Path(__file__).resolve().parents[4] / "packages" / "schemas" / "fixtures"
REQUEST = EvaluateRequest.model_validate(
    json.loads((FIXTURES / "EvaluateRequest.json").read_text(encoding="utf-8"))
)
REPORT: dict[str, Any] = json.loads((FIXTURES / "HealthReport.json").read_text(encoding="utf-8"))
HARD = frozenset(c.check_id for c in REQUEST.checks if c.hard_gate)


def term(text: str, relevance: str = "high", source: str = "facts", **extra: Any) -> dict[str, Any]:
    return {"term": text, "source": source, "relevance": relevance, **extra}


def intel(*terms: dict[str, Any]) -> dict[str, Any]:
    return {
        "clusters": [{"kind": "primary", "terms": list(terms) or [term("linen shirt")]}],
        "coverage": [{"kind": "primary", "covered_in": ["title"]}],
    }


class _Engine(BaseModel):
    """Defence in depth only: a report object whose keyword part was never validated. The real
    seam returns a typed `HealthReport`, which cannot hold a bad part (see the seam tests)."""

    model_config = ConfigDict(extra="allow")


def engine_report(part: Any) -> _Engine:
    return _Engine(**{**copy.deepcopy(REPORT), "keywords": part})


def trusted(part: Any) -> HealthReport:
    checked = check_report(engine_report(part), REQUEST, defs_hard_gates=HARD, keywords=True)
    assert isinstance(checked, HealthReport), checked
    return checked


def test_the_golden_report_without_the_part_is_trusted_unchanged() -> None:
    checked = check_report(HealthReport.model_validate(REPORT), REQUEST, defs_hard_gates=HARD)
    assert isinstance(checked, HealthReport)
    assert checked.keywords is None
    assert checked.model_dump(mode="json") == REPORT


def test_a_good_part_is_kept() -> None:
    checked = trusted(intel(term("linen shirt", placements=["title"], covered=True)))
    assert checked.keywords is not None
    assert checked.keywords.clusters[0].terms[0].term == "linen shirt"
    assert checked.keywords.clusters[0].terms[0].source == "facts"


@pytest.mark.parametrize(
    ("part", "reason"),
    [
        ({"clusters": [{"kind": "primary", "terms": [{"term": "x", "relevance": "high"}]}]}, "schema"),
        (intel(term("linen shirt", source="search_volume_db")), "schema"),
        ({"clusters": [{"kind": k} for k in ("primary", "material", "fit", "style", "wrong_intent", "primary")]}, "clusters"),
        (intel(*[term(f"t{i}") for i in range(31)]), "schema"),
        ("not an object", "schema"),
        ({"clusters": 5}, "schema"),
        ({"clusters": True, "coverage": []}, "schema"),
        ({"clusters": [{"kind": "primary", "terms": 7}]}, "schema"),
    ],
    ids=["no_source", "unknown_source", "six_clusters", "31_terms", "not_an_object",
         "clusters_a_number", "clusters_a_bool", "terms_a_number"],
)  # fmt: skip
def test_a_bad_part_is_dropped_alone_and_the_report_is_trusted(part: Any, reason: str) -> None:
    with capture_logs() as logs:
        checked = trusted(part)
    assert checked.keywords is None
    dropped = [e for e in logs if e["event"] == "health_scan.keywords_dropped"]
    assert [e["reason"] for e in dropped] == [reason]


def test_guard_validating_the_whole_report_first_would_fail_the_scan() -> None:
    # what `_revalidate` must not do: one bad term would cost the whole paid scan
    raw = {**copy.deepcopy(REPORT), "keywords": intel(term("x", source="nope"))}
    with pytest.raises(ValueError):
        HealthReport.model_validate(raw)


def test_demand_values_are_emptied_and_counted() -> None:
    part = intel(
        term("linen shirt", volume=10),
        term("pure linen", provider="x"),
        term("summer shirt", trend="0.2", fetched_at="2026-12-01T00:00:00Z"),
    )
    with capture_logs() as logs:
        checked = trusted(part)
    assert checked.keywords is not None
    for kept in checked.keywords.clusters[0].terms:
        assert all(getattr(kept, f) is None for f in KEYWORD_DEMAND_FIELDS)
    trimmed = [e for e in logs if e["event"] == "health_scan.keywords_trimmed"]
    assert trimmed == [
        {"event": "health_scan.keywords_trimmed", "demand_values": 4, "external_terms": 0,
         "log_level": "info"}
    ]  # fmt: skip


def test_an_external_demand_term_is_dropped_and_counted() -> None:
    part = intel(term("linen shirt"), term("trend shirt", source="external_demand"))
    with capture_logs() as logs:
        checked = trusted(part)
    assert checked.keywords is not None
    assert [t.term for t in checked.keywords.clusters[0].terms] == ["linen shirt"]
    assert any(
        e["event"] == "health_scan.keywords_trimmed" and e["external_terms"] == 1 for e in logs
    )


def test_an_oversized_part_is_dropped(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(kp, "MAX_KEYWORD_PART_BYTES", 64)
    with capture_logs() as logs:
        assert kp.trusted_keywords(intel(term("linen shirt"), term("pure linen"))) is None
    assert [e["reason"] for e in logs if e["event"] == "health_scan.keywords_dropped"] == ["size"]


def test_the_lane_caps_fit_the_size_bound() -> None:
    kinds = ("primary", "material", "fit", "style", "wrong_intent")
    biggest = {
        "clusters": [
            {
                "kind": k,
                "terms": [
                    term(f"{k} {i} " + "क" * 80, placements=["title", "bullets", "description", "backend"])
                    for i in range(30)
                ],
            }
            for k in kinds
        ],
        "coverage": [{"kind": k, "covered_in": ["title"]} for k in kinds],
    }  # fmt: skip
    found = kp.trusted_keywords(biggest)
    assert found is not None


def test_absent_part_gives_nothing_and_logs_nothing() -> None:
    with capture_logs() as logs:
        assert kp.trusted_keywords(None) is None
    assert logs == []


def test_split_keeps_the_core_byte_for_byte() -> None:
    core, part = kp.split_keywords({**REPORT, "keywords": intel()})
    assert part == intel()
    assert core == {k: v for k, v in REPORT.items() if k != "keywords"}


def test_stored_part_uses_the_contract_key_names() -> None:
    clusters, coverage = kp.stored_part(KeywordIntel.model_validate(intel()))
    assert set(clusters[0]["terms"][0]) == {
        "term", "source", "relevance", "placements", "covered", *KEYWORD_DEMAND_FIELDS,
    }  # fmt: skip
    assert coverage == [{"kind": "primary", "covered_in": ["title"]}]


def test_stored_report_drops_keywords_set_or_not() -> None:
    assert frozenset({"agent_runs", "keywords"}) == rf.STORED_EXCLUDE
    with_part = trusted(intel())
    plain = HealthReport.model_validate(REPORT)
    for report in (plain, with_part):
        stored = rf.stored_report(report)
        assert "keywords" not in stored and "agent_runs" not in stored
    # guard-must-fail: with `keywords` out of STORED_EXCLUDE a stored report gains a key
    assert rf.stored_report(with_part) == rf.stored_report(plain)


def test_the_scan_read_never_shows_keywords() -> None:
    shown = HealthReportOut.model_validate(trusted(intel()).model_dump(mode="json"))
    assert shown.keywords is not None  # parsed, then left out of the body
    assert "keywords" not in shown.model_dump(mode="json")
    assert "keywords" not in json.loads(shown.model_dump_json())


def test_the_scan_read_schema_is_unchanged() -> None:
    props = HealthReportOut.model_json_schema()["properties"]
    assert "keywords" not in props and "agent_runs" not in props
    nested = json.dumps(HealthScanOut.model_json_schema(mode="serialization"))
    assert "KeywordIntel" not in nested and "KeywordTerm" not in nested


# ---- the real seam: a typed HealthReport (what `health_seam.call_evaluate_listing` returns) ----


@pytest.mark.parametrize(
    "part",
    [
        {"clusters": [{"kind": "primary", "terms": [{"term": "x", "relevance": "high"}]}]},
        intel(*[term(f"t{i}") for i in range(31)]),
        intel(term("linen shirt"), term("Linen Shirt")),
        {"clusters": [], "coverage": [{"kind": "primary", "covered_in": []}]},
    ],
    ids=["no_source", "31_terms", "duplicate_term", "coverage_without_cluster"],
)
def test_a_bad_part_cannot_be_built_into_a_typed_report(part: dict[str, Any]) -> None:
    # the CHANGELOG AI notice: the engine validates its part and sends None, else the scan fails
    with pytest.raises(ValueError):
        HealthReport.model_validate({**copy.deepcopy(REPORT), "keywords": part})


def test_a_typed_report_with_demand_and_external_terms_is_trimmed_and_stored() -> None:
    demand: dict[str, Any] = {
        "volume": 1200,
        "trend": "0.2",
        "provider": "p1",
        "fetched_at": "2026-12-01T00:00:00Z",
    }
    part = {
        "clusters": [
            {"kind": "primary", "terms": [term("linen shirt", **demand), term("x", source="external_demand", **demand)]},
            {"kind": "material", "terms": [term("trend linen", source="external_demand")]},
        ],
        "coverage": [
            {"kind": "primary", "covered_in": ["title"]},
            {"kind": "material", "covered_in": []},
        ],
    }  # fmt: skip
    report = HealthReport.model_validate({**copy.deepcopy(REPORT), "keywords": part})
    assert report.keywords is not None and report.keywords.clusters[0].terms[0].volume == 1200
    with capture_logs() as logs:
        checked = check_report(report, REQUEST, defs_hard_gates=HARD, keywords=True)
    assert isinstance(checked, HealthReport) and checked.keywords is not None
    clusters, coverage = kp.stored_part(checked.keywords)
    assert [[t["term"] for t in c["terms"]] for c in clusters] == [["linen shirt"], []]
    assert all(t[f] is None for c in clusters for t in c["terms"] for f in KEYWORD_DEMAND_FIELDS)
    assert [c["kind"] for c in coverage] == ["primary", "material"]
    trimmed = [e for e in logs if e["event"] == "health_scan.keywords_trimmed"]
    assert [(e["demand_values"], e["external_terms"]) for e in trimmed] == [(4, 2)]
    assert not [e for e in logs if e["event"] == "health_scan.keywords_dropped"]


@pytest.mark.parametrize("part", [intel(term("x", volume=5)), {"clusters": 5}])
def test_without_a_set_to_store_the_part_is_dropped_unchecked_and_unlogged(part: Any) -> None:
    # KEYWORDS_ENABLED off, or a scan that stores no set (creation gate, fix rescore)
    with capture_logs() as logs:
        checked = check_report(engine_report(part), REQUEST, defs_hard_gates=HARD)
    assert isinstance(checked, HealthReport) and checked.keywords is None
    assert not [e for e in logs if str(e["event"]).startswith("health_scan.keywords_")]
