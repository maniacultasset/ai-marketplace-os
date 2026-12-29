"""v2-3 T8, T17a (AC2, AC3): a snapshot scan's inputs. `registry.snapshot_schema_items` checks
raw attributes against the stored PTD (Amazon only); `snapshot_scan_inputs` loads one snapshot
(tenant-scoped), its definitions, rules view and schema items, and computes the findings once.
A fake unit of work stands in for the database; the rules and the PTD loaders are patched."""

from __future__ import annotations

import json
import uuid
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from app.adapters import registry
from app.repositories.evaluation_defs import CurrentDefinitions
from app.services.listing_health import inputs as inputs_module
from app.services.listing_health.findings import Missing
from app.services.listing_health.inputs import rules_view, snapshot_scan_inputs
from app.services.listing_health.seller_truth import SellerTruth
from app.services.rules_loader import LoadedRules, RuleLoadError
from mkos_schemas.codes import ErrorCode
from mkos_schemas.enums import ErrorSource
from mkos_schemas.errors import ErrorItem, ErrorReport
from mkos_schemas.health import CheckDef, DimensionDef, HealthListing

SNAPSHOT = uuid.UUID("00000000-0000-4000-8000-0000000000f1")
LISTING = uuid.UUID("00000000-0000-4000-8000-0000000000f2")
KURTA = "ethnic_wear_kurta_sets"
FETCHED = datetime(2026, 12, 7, tzinfo=UTC)
SEED = json.loads(
    (
        Path(__file__).resolve().parents[4] / "packages/schemas/fixtures/EvaluateRequest.json"
    ).read_text(encoding="utf-8")
)
DEFS = CurrentDefinitions(
    checks_version=SEED["checks_version"],
    dimensions=tuple(DimensionDef.model_validate(d) for d in SEED["dimensions"]),
    checks=tuple(CheckDef.model_validate(c) for c in SEED["checks"]),
)


@dataclass
class _Row:
    id: uuid.UUID = SNAPSHOT
    listing_id: uuid.UUID | None = LISTING
    seller_sku: str = "SKU-1"
    marketplace: str = "amazon"
    product_type: str | None = "KURTA"
    content: Any = field(
        default_factory=lambda: {
            "title": "Navy Kurta",
            "bullets": ["Soft cotton"],
            "description": "A navy kurta.",
            "backend_terms": "kurta",
        }
    )
    attributes: Any = field(default_factory=dict)
    offers: Any = None
    statuses: list[str] = field(default_factory=lambda: ["BUYABLE", "DISCOVERABLE"])
    suppressed: bool = False
    issues: list[dict[str, Any]] = field(default_factory=list)
    fetched_at: datetime = FETCHED
    normalised_errors: Any = None


class _Counter:
    def __init__(self) -> None:
        self.calls: dict[str, int] = {}

    def hit(self, name: str) -> None:
        self.calls[name] = self.calls.get(name, 0) + 1


class _Uow:
    def __init__(self, row: _Row | None, *, by_type: list[str] | None = None, defs: Any = DEFS):
        counter = self.counter = _Counter()
        rows = row

        class Snapshots:
            tenant_id = uuid.uuid4()

            async def get(self, snapshot_id: uuid.UUID) -> _Row | None:
                counter.hit("snapshot")
                return rows if rows is not None and rows.id == snapshot_id else None

        class Listings:
            async def get(self, listing_id: uuid.UUID) -> Any:
                counter.hit("listing")
                return type("L", (), {"category": KURTA, "product_id": None})()

        class Templates:
            async def categories_for_product_type(self, marketplace: str, pt: str) -> list[str]:
                counter.hit("categories")
                return [KURTA] if by_type is None else by_type

            async def current(self, marketplace: str, category: str) -> Any:
                counter.hit("template")
                return None

        class Defs:
            async def current(self, marketplace: str, category: str) -> Any:
                counter.hit("defs")
                return defs

        class Items:
            async def for_listing(self, listing_id: uuid.UUID) -> list[Any]:
                counter.hit("items")
                return []

        self.listing_snapshots = Snapshots()
        self.listings = Listings()
        self.listing_items = Items()
        self.templates = Templates()
        self.evaluation_defs = Defs()


def _item(code: ErrorCode, path: str = "attributes.color") -> ErrorItem:
    return ErrorItem(
        field=path, error_code=code, message="x", source=ErrorSource.SCHEMA, retryable=False
    )


@pytest.fixture
def patched(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    state: dict[str, Any] = {"schema": object(), "items": [], "rules": "ok", "calls": 0}

    async def fake_load_rules(uow: Any, **kw: Any) -> LoadedRules:
        state["calls"] += 1
        if state["rules"] == "fail":
            raise RuleLoadError("no")
        return LoadedRules(ruleset=_ANY, template=None)

    async def fake_schemas(uow: Any, **kw: Any) -> tuple[Any, None]:
        return state["schema"], None

    def fake_view(listing: HealthListing, **kw: Any) -> ErrorReport | None:
        return ErrorReport(status="passed")

    monkeypatch.setattr(inputs_module, "load_rules", fake_load_rules)
    monkeypatch.setattr(inputs_module, "current_schemas", fake_schemas)
    monkeypatch.setattr(inputs_module, "rules_view", fake_view)
    monkeypatch.setattr(
        inputs_module, "snapshot_schema_items", lambda m, a, s, i: list(state["items"])
    )
    # Week 1 item 6: the seeded capability matrix (every Amazon cell usable)
    state["capabilities"] = _seeded()
    monkeypatch.setattr(inputs_module, "_capability_source", lambda uow: _Capabilities(state))
    return state


SEED_CAPABILITIES = Path(__file__).resolve().parents[2] / "app/db/seed_data/marketplace_capabilities.json"  # fmt: skip


def _seeded() -> dict[str, list[dict[str, Any]]]:
    rows = json.loads(SEED_CAPABILITIES.read_text(encoding="utf-8"))
    return {m["marketplace"]: m["capabilities"] for m in rows}


class _Capabilities:
    def __init__(self, state: dict[str, Any]) -> None:
        self.state = state

    async def current(self, marketplace: str) -> dict[str, Any]:
        from mkos_schemas.marketplace_config import CapabilityRow

        cells = self.state["capabilities"].get(marketplace, [])
        return {c["capability"]: CapabilityRow.model_validate(c) for c in cells}


_ANY: Any = object()


async def _scan(uow: Any, snapshot_id: uuid.UUID) -> Any:
    return await snapshot_scan_inputs(uow, snapshot_id)


def _found(inputs: Any) -> dict[str, Any]:
    return {f.check_id: f for f in inputs.finding_set.findings}


async def test_live_snapshot_inputs(patched: dict[str, Any]) -> None:
    uow = _Uow(_Row(issues=[{"code": "1", "severity": "ERROR"}]))
    got = await _scan(uow, SNAPSHOT)
    assert got is not None
    assert got.ref.source == "live_snapshot" and got.category == KURTA and got.defs is DEFS
    found = _found(got)
    assert found["C01"].status == "pass" and found["C02"].status == "fail"
    assert found["C05"].status == "pass" and found["C04"].result == "no_data"
    assert uow.counter.calls == {
        "snapshot": 1,
        "listing": 1,
        "template": 1,
        "defs": 1,
        "items": 1,
    }
    assert patched["calls"] == 1


async def test_other_tenant_or_unknown_id_is_none(patched: dict[str, Any]) -> None:
    assert await _scan(_Uow(None), SNAPSHOT) is None
    assert await _scan(_Uow(_Row()), uuid.uuid4()) is None


async def test_no_ptd_gives_c05_no_data(patched: dict[str, Any]) -> None:
    patched["schema"] = None
    got = await _scan(_Uow(_Row()), SNAPSHOT)
    assert got is not None and _found(got)["C05"].result == "no_data"


async def test_schema_items_fail_c05_and_a01(patched: dict[str, Any]) -> None:
    patched["items"] = [_item(ErrorCode.MISSING_ATTRIBUTE)]
    got = await _scan(_Uow(_Row()), SNAPSHOT)
    assert got is not None
    assert _found(got)["C05"].status == "fail" and _found(got)["A01"].status == "fail"
    assert got.finding_set.items["C05"].error_code is ErrorCode.MISSING_ATTRIBUTE


async def test_ambiguous_imported_category_has_no_defs(patched: dict[str, Any]) -> None:
    uow = _Uow(_Row(listing_id=None), by_type=[KURTA, "other_cat"])
    got = await _scan(uow, SNAPSHOT)
    assert got is not None and got.category is None and got.defs is None
    assert got.finding_set.findings == ()
    assert "defs" not in uow.counter.calls


async def test_rules_unloaded_is_no_data(patched: dict[str, Any]) -> None:
    patched["rules"] = "fail"
    got = await _scan(_Uow(_Row()), SNAPSHOT)
    assert got is not None and _found(got)["C03"].result == "no_data"


def test_rules_view_needs_whole_content() -> None:
    listing = HealthListing(source="live_snapshot", marketplace="amazon", title="Kurta")
    rules = LoadedRules(ruleset=_ANY, template=None)
    assert rules_view(listing, marketplace="amazon", category=KURTA, rules=rules) is None


def test_rules_view_engine_error_is_none() -> None:
    listing = HealthListing(
        source="live_snapshot",
        marketplace="amazon",
        title="Kurta",
        bullets=["Soft"],
        description="Navy",
    )
    rules = LoadedRules(ruleset=_ANY, template=None)
    assert rules_view(listing, marketplace="amazon", category=KURTA, rules=rules) is None


def test_snapshot_schema_items_by_marketplace(monkeypatch: pytest.MonkeyPatch) -> None:
    from app.adapters.amazon import schema_check

    seen: list[Any] = []

    def fake_check(a: Any, s: Any, i: Any) -> list[ErrorItem]:
        seen.append((a, s, i))
        return [_item(ErrorCode.SCHEMA_INVALID)]

    monkeypatch.setattr(schema_check, "check_item", fake_check)
    schema: Any = object()
    assert registry.snapshot_schema_items("flipkart", {"a": 1}, schema, {}) == []
    got = registry.snapshot_schema_items("amazon", {"a": 1}, schema, {"a": ("attributes.a",)})
    assert [i.error_code for i in got] == [ErrorCode.SCHEMA_INVALID]
    assert seen == [({"a": 1}, schema, {"a": ("attributes.a",)})]


def test_rules_view_runs_the_real_engine_on_stored_content() -> None:
    """A real ruleset on a snapshot's content: a banned term in the stored title fails C03; no
    product facts are passed, so a fact-backed claim is judged on the listing alone (lenient:
    a missing fact never fails a check here)."""
    from app.services.listing_health.findings import SnapshotSignals, snapshot_findings
    from tests.rules_engine_builders import CATEGORY, rule, ruleset

    listing = HealthListing(
        source="live_snapshot",
        marketplace="amazon",
        title="Best seller cotton kurta",
        bullets=["Soft cotton"],
        description="A navy kurta.",
        attributes={"color": "navy"},
    )
    rules = LoadedRules(
        ruleset=ruleset(rule({"type": "banned_terms", "terms": ["best seller"]}, field="*")),
        template=None,
    )
    view = rules_view(listing, marketplace="amazon", category=CATEGORY, rules=rules)
    assert view is not None and view.blocking
    signals = SnapshotSignals(("BUYABLE",), False, (), FETCHED)
    found = snapshot_findings(signals, rules_view=view, schema_items=[], imported=False,
                              defs={"C03", "A01"})  # fmt: skip
    by = {f.check_id: f for f in found.findings}
    assert by["C03"].status == "fail" and by["A01"].status == "pass"
    clean = HealthListing(
        source="live_snapshot",
        marketplace="amazon",
        title="Cotton kurta",
        bullets=["Soft"],
        description="Navy.",
    )
    ok = rules_view(clean, marketplace="amazon", category=CATEGORY, rules=rules)
    assert ok is not None and not ok.blocking


def test_a_live_listing_is_not_judged_by_the_rules_added_on_28_december() -> None:
    """The rows read on 28 December (`PACKS_NOT_IN_HEALTH`) stay out of a live listing's report: it
    was published before them and nothing rewrites it. A draft with the same text is judged by
    them, and an older rule still counts on a live one."""
    from app.services.rules_engine import evaluate
    from tests.rules_engine_builders import listing as draft
    from tests.unit.rules_engine.test_amazon_text_rules import hits, resolved

    text = {
        "title": "Cotton kurta! " + "soft and airy " * 7 + "for women",
        "bullets": ["\u2705 eco-friendly and anti-bacterial, money back"],
        "description": "A navy kurta.",
    }
    assert 75 < len(text["title"]) < 200
    rules = LoadedRules(ruleset=resolved(KURTA), template=None)

    def live(**over: Any) -> ErrorReport:
        attributes = {
            "color": "navy", "fabric_type": "cotton", "style": "A-Line",
            "certifications": ["GOTS"], "performance_claims": ["anti-bacterial"],
        }  # fmt: skip
        stored = HealthListing(
            source="live_snapshot",
            marketplace="amazon",
            backend_terms=["B0ABCD1234"],
            attributes=attributes,
            **{**text, **over},
        )
        view = rules_view(stored, marketplace="amazon", category=KURTA, rules=rules)
        assert view is not None
        return view

    assert [e.message for e in live().errors] == []
    assert {pack for _field, pack, _severity in hits(content=text)} == {
        "title_target", "title_symbols", "bullet_claims", "bullet_refund", "bullet_emoji",
    }  # fmt: skip
    assert evaluate(draft(content=text), rules.ruleset).blocking
    assert [e.field for e in live(title="a" * 201).blocking] == ["content.title"]


async def test_a_missing_capability_makes_its_checks_no_data(patched: dict[str, Any]) -> None:
    """Week 1 item 6 (DOC:335): with no `read_issues` cell, C02 is not measured (no_data with
    the matrix's reason), never scored from the stored issues; C01 still scores."""
    patched["capabilities"] = {
        "amazon": [c for c in _seeded()["amazon"] if c["capability"] != "read_issues"]
    }
    got = await _scan(_Uow(_Row(issues=[{"code": "1", "severity": "ERROR"}])), SNAPSHOT)
    assert got is not None
    found = _found(got)
    assert found["C02"].result == "no_data" and found["C02"].score is None
    assert found["C02"].evidence[0].text.startswith("Not measured: Amazon reading marketplace")
    assert found["C01"].status == "pass"
    assert "C02" not in got.finding_set.items


async def test_an_empty_matrix_fails_closed(patched: dict[str, Any]) -> None:
    from structlog.testing import capture_logs

    patched["capabilities"] = {}
    with capture_logs() as logs:
        got = await _scan(_Uow(_Row(issues=[{"code": "1", "severity": "ERROR"}])), SNAPSHOT)
    assert got is not None
    found = _found(got)
    gated = {"C01", "C02", "C04", "C05"} & set(found)
    assert {k for k, f in found.items() if f.evidence and f.evidence[0].text.startswith("Not measured:")} == gated  # fmt: skip
    assert gated >= {"C01", "C02", "C05"}
    for check_id in gated:
        assert found[check_id].result == "no_data" and found[check_id].score is None
        assert found[check_id].evidence[0].text.startswith("Not measured: Amazon")
    assert not gated & set(got.finding_set.items)
    (line,) = [e for e in logs if e["event"] == "health_scan.capabilities_empty"]
    assert line["marketplace"] == "amazon" and line["log_level"] == "warning"


def _error(blocking: bool, text: str = "Colour is not accepted on Amazon.") -> dict[str, Any]:
    return {"blocking": blocking, "text": text, "severity": "error" if blocking else "warning"}


@pytest.mark.parametrize(
    ("issues", "normalised", "status"),
    [
        # DOC:120, :239: C02 reads the normalised errors
        ([], [_error(True)], "fail"),
        ([], [_error(False)], "warn"),
        ([{"code": "1", "severity": "WARNING"}], [_error(True)], "fail"),
        # INFO is dropped as in V1: stored raw, never normalised, never counted
        ([{"code": "1", "severity": "INFO"}], [], "pass"),
        # the raw severities stay a floor (a list cut to fit its column)
        ([{"code": "1", "severity": "ERROR"}], [], "fail"),
        # a row from before 0046 (NULL): the raw severities alone, as before
        ([{"code": "1", "severity": "ERROR"}], None, "fail"),
        ([{"code": "1", "severity": "INFO"}], None, "pass"),
        # an entry C02 cannot read blocks (fail closed)
        ([], ["not an object"], "fail"),
        ([], [{"blocking": "no"}], "fail"),
    ],
)
async def test_c02_reads_the_normalised_errors(
    patched: dict[str, Any], issues: list[dict[str, Any]], normalised: Any, status: str
) -> None:
    got = await _scan(_Uow(_Row(issues=issues, normalised_errors=normalised)), SNAPSHOT)
    assert got is not None
    c02 = _found(got)["C02"]
    assert c02.result == "score" and c02.status == status
    assert "C02" not in got.finding_set.items  # the Inbox mirror is unchanged


async def test_c02_evidence_carries_the_normalised_texts(patched: dict[str, Any]) -> None:
    normalised = [_error(False, "Add a size chart."), _error(True), _error(True)]
    got = await _scan(_Uow(_Row(normalised_errors=normalised)), SNAPSHOT)
    assert got is not None
    texts = [e.text for e in _found(got)["C02"].evidence]
    assert texts == [
        "The marketplace reports an error on this listing",
        "Colour is not accepted on Amazon.",  # blocking first, deduplicated
        "Add a size chart.",
    ]
    assert all(e.source_type == "marketplace_observed" and e.fetched_at == FETCHED for e in _found(got)["C02"].evidence)  # fmt: skip


@pytest.mark.parametrize(
    ("value", "want"),
    [
        (None, None),
        ({"blocking": False}, None),
        ([], ()),
        ([{"blocking": False, "text": "  x  "}], ((False, "x"),)),
        ([{"blocking": True}], ((True, None),)),
        ([{"text": 3}], ((True, None),)),
        ([7], ((True, None),)),
    ],
)
def test_normalised_issues_is_total(value: Any, want: Any) -> None:
    from app.services.listing_health.findings import normalised_issues

    got = normalised_issues(value)
    assert (None if got is None else tuple((i.blocking, i.text) for i in got)) == want


async def test_a_flipkart_snapshot_is_gated_by_its_seeded_matrix(patched: dict[str, Any]) -> None:
    """The seeded Flipkart matrix is all unsupported: the same non-Amazon path the DB test takes
    (`test_adapter_capabilities_db`) gives no_data with the Flipkart reason and never raises."""
    row = _Row(marketplace="flipkart", issues=[{"code": "1", "severity": "ERROR"}])
    got = await _scan(_Uow(row), SNAPSHOT)
    assert got is not None
    found = _found(got)
    for check_id in ("C01", "C02", "C05"):
        assert found[check_id].result == "no_data", check_id
        assert found[check_id].evidence[0].text.startswith("Not measured: Flipkart"), check_id
    assert "C02" not in got.finding_set.items


async def test_w3c14_a_released_pack_of_the_category_is_recorded(
    patched: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """W3C-14: none without a pack; a released fixture pack of the snapshot's category is sent."""
    from tests.unit.test_health_pack_version import released

    released(monkeypatch, "tshirts")  # no pack of this category
    got = await _scan(_Uow(_Row()), SNAPSHOT)
    assert got is not None and got.listing.category_pack_version is None
    released(monkeypatch, KURTA)
    again = await _scan(_Uow(_Row()), SNAPSHOT)
    assert again is not None and again.listing.category_pack_version == 3
    exclude = {"category_pack_version"}
    assert again.listing.model_dump(exclude=exclude) == got.listing.model_dump(exclude=exclude)
    released(monkeypatch, "tshirts")
    other = await _scan(_Uow(_Row()), SNAPSHOT)
    assert other is not None and other.listing.category_pack_version is None


async def test_a_live_snapshot_sends_its_products_facts(
    patched: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """The Kuinn listing behind the snapshot names the product whose facts are sent; an imported
    snapshot names none."""
    product = uuid.uuid4()
    asked: list[Any] = []

    async def truth(uow: Any, product_id: Any, *, marketplace: Any, template: Any) -> SellerTruth:
        asked.append(product_id)
        assert marketplace == "amazon"  # whose words its details are in
        return SellerTruth({"color": "Navy"} if product_id else None, None)

    class Listings:
        async def get(self, listing_id: uuid.UUID) -> Any:
            return type("L", (), {"category": KURTA, "product_id": product})()

    monkeypatch.setattr(inputs_module, "load_seller_truth", truth)
    live, imported = _Uow(_Row()), _Uow(_Row(listing_id=None))
    live.listings = imported.listings = Listings()  # type: ignore[assignment]
    got = await _scan(live, SNAPSHOT)
    assert got.listing.facts == {"color": "Navy"}
    assert (await _scan(imported, SNAPSHOT)).listing.facts is None
    assert asked == [product, None]


@pytest.mark.parametrize(("hours", "named"), [(23, True), (25, False)])
async def test_a_missing_size_is_named_only_while_the_row_is_in_date(
    patched: dict[str, Any], hours: int, named: bool
) -> None:
    """Past 24 hours the engine drops C01 and its evidence, so a named size could not be read back
    and the scan could never be built again; the whole listing gone has the read's own time."""
    at = FETCHED + timedelta(hours=hours)
    size = await snapshot_scan_inputs(_Uow(_Row()), SNAPSHOT, missing=Missing(at, "KURTA-M"))  # type: ignore[arg-type]
    plain = await _scan(_Uow(_Row()), SNAPSHOT)
    assert (_found(size)["C01"] != _found(plain)["C01"]) is named
    gone = await snapshot_scan_inputs(_Uow(_Row()), SNAPSHOT, missing=Missing(at))  # type: ignore[arg-type]
    assert (_found(gone)["C01"].status, _found(gone)["C01"].fetched_at) == ("fail", at)
