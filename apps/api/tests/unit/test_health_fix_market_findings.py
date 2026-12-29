"""P0-1 review finding 2: a fix's re-score sends the findings a draft scan of the merged version
would send. `health_fix_job.market_findings` runs the same marketplace check as the scan
(`inputs.draft_market_report`, with its stored-PTD flag) on the unsaved fix version, so a
barcode-blocked draft never reads A08 pass or C05 `no_data` after a fix while its scan read
them failed. A read that fails gives C05 `no_data` ("could not run"), never a pass."""

from __future__ import annotations

import types
import uuid
from typing import Any

import pytest
from app.services.rules_engine import evaluate
from app.workers import health_fix_job as job
from app.workers.registry import JobContext
from mkos_schemas.codes import ErrorCode
from mkos_schemas.enums import ErrorSource, JobKind
from mkos_schemas.errors import ErrorItem, ErrorReport
from mkos_schemas.listing import CanonicalListing
from tests.adapters.amazon_support import listing
from tests.rules_engine_builders import listing as draft
from tests.unit.rules_engine.test_amazon_text_rules import resolved

TEMPLATE = uuid.uuid4()
DEFS = ("A01", "A03", "A08", "C01", "C02", "C03", "C04", "C05")
BARCODE = ErrorItem(
    field="facts.identifier",
    error_code=ErrorCode.IDENTIFIER_MISSING,
    message="Amazon needs a barcode (EAN, UPC or GTIN) for K-1",
    source=ErrorSource.SCHEMA,
    retryable=False,
)


def _ctx() -> JobContext:
    return JobContext(uuid.uuid4(), uuid.uuid4(), JobKind.LISTING_GENERATE, "req", {})


def _loaded() -> Any:
    return types.SimpleNamespace(
        listing=types.SimpleNamespace(id=uuid.uuid4()),
        base=types.SimpleNamespace(version=3),
        rules=types.SimpleNamespace(
            template_id=TEMPLATE, ruleset=resolved("ethnic_wear_kurta_sets")
        ),
        defs=types.SimpleNamespace(checks=[types.SimpleNamespace(check_id=c) for c in DEFS]),
    )


class _Uow:
    def __init__(self, seen: list[Any]) -> None:
        async def preview_source(listing_id: Any, *, version: Any) -> Any:
            seen.append(version)
            return types.SimpleNamespace(listing_id=listing_id)

        self.listings = types.SimpleNamespace(preview_source=preview_source)

    async def __aenter__(self) -> _Uow:
        return self

    async def __aexit__(self, *_a: Any) -> None:
        return None


@pytest.fixture
def world(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    state: dict[str, Any] = {"seen": [], "market": (ErrorReport(status="passed", errors=[]), True)}

    async def market(_uow: Any, _source: Any) -> Any:
        if isinstance(state["market"], Exception):
            raise state["market"]
        return state["market"]

    monkeypatch.setattr(job, "tenant_uow", lambda _t: _Uow(state["seen"]))
    monkeypatch.setattr(job, "draft_market_report", market)
    return state


def _by_id(found: Any) -> dict[str, Any]:
    return {f.check_id: f for f in found.findings}


async def _found(merged: CanonicalListing) -> dict[str, Any]:
    rules = ErrorReport(status="passed", errors=[])
    version_id = uuid.uuid4()
    got = await job.market_findings(_ctx(), _loaded(), merged, version_id, rules)
    return _by_id(got)


async def test_no_ptd_barcode_blocker_fails_a08_and_c05_after_the_fix(
    world: dict[str, Any],
) -> None:
    world["market"] = (ErrorReport(status="failed", errors=[BARCODE]), False)
    merged = listing()
    got = await _found(merged)
    assert (got["A08"].status, got["C05"].status) == ("fail", "fail")
    [version] = world["seen"]  # the unsaved fix version, as the marketplace check reads it
    assert version.version == 4 and version.category_template_id == TEMPLATE
    assert version.content == merged.model_dump(mode="json")


async def test_no_ptd_clean_check_is_c05_no_data_as_in_the_scan(world: dict[str, Any]) -> None:
    world["market"] = (ErrorReport(status="passed", errors=[]), False)
    got = await _found(listing())
    assert got["C05"].result == "no_data" and got["A08"].status == "pass"
    assert [e.text for e in got["C05"].evidence] == ["No product type schema is stored"]


async def test_a_fix_is_not_scored_by_the_rules_its_scan_left_out(world: dict[str, Any]) -> None:
    """A title that was over 75 characters before the fix is no new problem of the fix: the scan
    never scored it, so the re-score does not. An older rule still counts."""
    ruleset = _loaded().rules.ruleset
    merged = draft()
    long = merged.model_copy(
        update={"content": merged.content.model_copy(update={"title": "Cotton kurta " * 7})}
    )
    report = evaluate(long, ruleset)
    assert "title longer than the 75 characters Amazon asks for" in [
        e.message for e in report.errors
    ]
    got = _by_id(await job.market_findings(_ctx(), _loaded(), long, uuid.uuid4(), report))
    assert got["C03"].status == "pass"
    worse = long.model_copy(
        update={"content": long.content.model_copy(update={"title": "Cotton kurta " * 20})}
    )
    report = evaluate(worse, ruleset)
    got = _by_id(await job.market_findings(_ctx(), _loaded(), worse, uuid.uuid4(), report))
    assert got["C03"].status == "fail"


async def test_a_stored_ptd_check_scores_c05(world: dict[str, Any]) -> None:
    got = await _found(listing())
    assert got["C05"].status == "pass"


async def test_a_failed_read_is_c05_no_data_never_a_pass(world: dict[str, Any]) -> None:
    world["market"] = RuntimeError("db down")
    got = await _found(listing())
    assert got["C05"].result == "no_data"
    assert [e.text for e in got["C05"].evidence] == ["The marketplace check could not run"]
