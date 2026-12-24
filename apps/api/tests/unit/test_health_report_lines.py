"""A report read by a person says a sentence shared by several variants once, with the SKUs
(prod, 24 Dec: the manufacturer line five times on a family of four). Over HTTP and the database:
`tests/integration/test_listing_health_scans_api.py`."""

from __future__ import annotations

import copy
import uuid
from contextlib import asynccontextmanager
from types import SimpleNamespace
from typing import Any

import pytest
from app.services import health_scan_requests
from app.services.listing_health import report_fields
from app.services.listing_health.report_lines import one_line_each
from mkos_schemas.health import MAX_EVIDENCE_TEXT, CheckResult

MAKER = "manufacturer is required to list the item on Amazon."


def _item(text: str, path: str | None = None, **over: Any) -> dict[str, Any]:
    return {
        "text": text,
        "source_type": "kuinn_draft",
        "field_path": path,
        "finding_key": None,
        "fetched_at": None,
        "penalised": True,
        **over,
    }


def _report(*evidence: dict[str, Any]) -> dict[str, Any]:
    check = {
        "id": "A01",
        "result": "score",
        "score": 0,
        "status": "fail",
        "source": "code",
        "evidence": list(evidence),
    }
    return {"overall": "critical", "dimensions": [{"dimension": "A", "checks": [check]}]}


def _texts(report: dict[str, Any]) -> list[str]:
    [check] = report["dimensions"][0]["checks"]
    CheckResult.model_validate(check)  # still the contract's shape
    return [e["text"] for e in check["evidence"]]


def _family(*skus: str) -> list[dict[str, Any]]:
    return [_item(MAKER, f"variants[{sku}].facts.manufacturer") for sku in skus]


def test_the_style_and_its_variants_are_one_line() -> None:
    raw = _report(_item(MAKER, "facts.manufacturer"), *_family("K-1", "K-2", "K-3", "K-4"))
    kept = copy.deepcopy(raw)
    shown = one_line_each(raw)
    assert _texts(shown) == [f"{MAKER} (on the product and 4 variants: K-1, K-2, K-3, K-4)"]
    assert shown["dimensions"][0]["checks"][0]["evidence"][0]["field_path"] == "facts.manufacturer"
    assert shown["overall"] == "critical"
    assert raw == kept  # the stored report is not touched


def test_variants_alone_name_the_ones_with_the_problem() -> None:
    other = _item("gender is required to list apparel on Amazon.", "facts.gender")
    shown = one_line_each(_report(other, *_family("K-1", "K-3")))
    assert _texts(shown) == [other["text"], f"{MAKER} (on 2 variants: K-1, K-3)"]


def test_the_same_sentence_about_other_fields_stays_apart() -> None:
    """The page names each line's field: joined, the seller would correct one place of four."""
    paths = ["content.bullets[1]", "content.bullets[3]", "content.description", "content.title"]
    for text, places in (
        ("Remove the word best.", paths),
        ("Bad link.", ["images[0]", "images[1]"]),
    ):
        shown = one_line_each(_report(*(_item(text, path) for path in places)))
        assert _texts(shown) == [text] * len(places)
        lines = shown["dimensions"][0]["checks"][0]["evidence"]
        assert [line["field_path"] for line in lines] == places


def test_one_field_of_each_variant_is_one_line_per_field() -> None:
    text = "A value is missing."
    paths = [f"variants[K-{n}].facts.{key}" for n in (1, 2) for key in ("mrp", "gender")]
    shown = one_line_each(_report(*(_item(text, path) for path in paths)))
    assert _texts(shown) == [f"{text} (on 2 variants: K-1, K-2)"] * 2


def test_a_problem_of_the_whole_listing_joins_its_variants() -> None:
    """The mapping reports it at `listing` for the product and at `variants[<sku>]` for a child."""
    shown = one_line_each(_report(_item("Off.", "listing"), _item("Off.", "variants[K-1]")))
    assert _texts(shown) == ["Off. (on the product and 1 variant: K-1)"]


def test_a_repeat_at_one_field_is_counted() -> None:
    text = "Each image must be a public https link."
    shown = one_line_each(_report(_item(text, "images[0]"), _item(text, "images[0]")))
    assert _texts(shown) == [f"{text} (2 times)"]


def test_different_sentences_and_penalties_stay_apart() -> None:
    rows = [_item(MAKER), _item(MAKER, penalised=False), _item("A", "variants[K-1]"), _item("B")]
    assert _texts(one_line_each(_report(*rows))) == [MAKER, MAKER, "A", "B"]


def test_many_variants_are_cut_to_a_count() -> None:
    shown = one_line_each(_report(*_family(*(f"K-{n}" for n in range(1, 10)))))
    assert _texts(shown) == [f"{MAKER} (on 9 variants: K-1, K-2, K-3, K-4, K-5, K-6 and 3 more)"]


def test_a_full_evidence_list_never_claims_an_exact_count() -> None:
    shown = one_line_each(_report(*_family(*(f"K-{n}" for n in range(20)))))
    assert "(on at least 20 variants: " in _texts(shown)[0]


@pytest.mark.parametrize(
    ("length", "added"),
    [(MAX_EVIDENCE_TEXT, ""), (MAX_EVIDENCE_TEXT - 20, " (on 2 variants)")],
)
def test_a_long_sentence_stays_within_the_contract(length: int, added: str) -> None:
    text = "x" * length
    rows = [_item(text, f"variants[{'S' * 30}{n}]") for n in range(2)]
    assert _texts(one_line_each(_report(*rows))) == [text + added]


async def test_the_scan_read_shows_one_line(monkeypatch: pytest.MonkeyPatch) -> None:
    stored = _report(*_family("K-1", "K-2"))
    row = SimpleNamespace(status="succeeded", report=stored)
    view = SimpleNamespace(id=uuid.uuid4(), row=row, status="succeeded")

    async def get_view(_scan: uuid.UUID) -> Any:
        return view

    async def previous(_ids: Any) -> dict[Any, Any]:
        return {}

    @asynccontextmanager
    async def uow(*_a: Any, **_k: Any) -> Any:
        yield SimpleNamespace(
            health_scans=SimpleNamespace(get_view=get_view, previous_scored=previous)
        )

    monkeypatch.setattr(health_scan_requests, "tenant_uow", uow)
    monkeypatch.setattr(health_scan_requests, "_summary", lambda *_a: {})
    monkeypatch.setattr(report_fields, "readable_stored", lambda _r: True)
    principal: Any = SimpleNamespace(tenant_id=uuid.uuid4(), user_id=uuid.uuid4())
    body = await health_scan_requests.get(principal, view.id)
    assert _texts(body["report"]) == [f"{MAKER} (on 2 variants: K-1, K-2)"]
    assert len(stored["dimensions"][0]["checks"][0]["evidence"]) == 2
