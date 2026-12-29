"""v2-3 T17a draft half (AC2, AC3): a draft scan's inputs. `draft_scan_inputs` loads one stored
Kuinn version (tenant-scoped; another listing's version is None), maps it through the draft
builder, and computes the findings once from the rules report (as a seller check runs it) and
the marketplace check (as V1 runs it, with or without a stored PTD). A rules load failure, no
product family and a crashed check are each `no_data` ("could not run"), never a pass or a C05
fail; no PTD (or no pinned template) with a clean check is C05 `no_data` ("no schema"), but its
blocking items (a missing barcode) still fail; a
version whose content is not a listing raises `UnreadableDraftError`. A fake unit of work stands
in for the database; the rules, PTD and check loaders are patched. The gate-vs-scan spy case
waits for the creation-gate preload (M5-01)."""

from __future__ import annotations

import json
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from app.core.errors import NotFoundError
from app.repositories.evaluation_defs import CurrentDefinitions
from app.repositories.listings import PreviewSource, SourceProduct
from app.services.listing_health import inputs as inputs_module
from app.services.listing_health.inputs import UnreadableDraftError, draft_scan_inputs
from app.services.rules_loader import RuleLoadError
from mkos_schemas.codes import ErrorCode
from mkos_schemas.enums import ErrorSource
from mkos_schemas.errors import ErrorItem, ErrorReport
from mkos_schemas.health import CheckDef, DimensionDef
from tests.unit.rules_engine.test_amazon_text_rules import resolved

LISTING = uuid.UUID("00000000-0000-4000-8000-0000000000a1")
VERSION = uuid.UUID("00000000-0000-4000-8000-0000000000a2")
PRODUCT = uuid.UUID("00000000-0000-4000-8000-0000000000a3")
KURTA = "ethnic_wear_kurta_sets"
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
CONTENT: dict[str, Any] = {
    "content": {
        "title": "Navy Cotton Kurta for Women",
        "bullets": ["Soft cotton"],
        "description": "A navy kurta.",
    },
    "keywords": {"search_terms": ["kurta"], "hidden_terms": []},
    "attributes": {"color": "Navy"},
}


@dataclass
class _Version:
    id: uuid.UUID = VERSION
    version: int = 1
    content_json: Any = field(default_factory=lambda: dict(CONTENT))
    category_template_id: uuid.UUID | None = None


@dataclass
class _Listing:
    id: uuid.UUID = LISTING
    marketplace: str = "amazon"
    category: str = KURTA
    tenant_id: uuid.UUID = field(default_factory=uuid.uuid4)
    product_id: uuid.UUID = PRODUCT
    current_version_id: uuid.UUID = VERSION


# only `product_type` is read before the (patched) schema check
_PINNED: Any = SimpleNamespace(product_type="KURTA")


class _Uow:
    def __init__(
        self,
        version: _Version | None = None,
        *,
        defs: Any = DEFS,
        template: Any = "pinned",
        family: Any = ("facts",),
        product: bool = True,
    ) -> None:
        self.calls: dict[str, int] = {}
        calls = self.calls
        stored = version or _Version()

        def hit(name: str) -> None:
            calls[name] = calls.get(name, 0) + 1

        class Templates:
            async def current(self, marketplace: str, category: str) -> Any:
                assert (marketplace, category) == ("amazon", KURTA)
                hit("current_template")
                return None

        self.templates = Templates()

        class Listings:
            async def get(self, listing_id: uuid.UUID) -> Any:
                hit("listing")
                return _Listing() if listing_id == LISTING else None

            async def preview_source(self, listing_id: uuid.UUID, *, version: Any) -> Any:
                hit("preview_source")
                if not product:
                    return None
                return PreviewSource(
                    listing_id=listing_id,
                    marketplace="amazon",
                    category=KURTA,
                    status="validated",
                    product=SourceProduct(id=PRODUCT, sku="K-1", variation_theme=None),
                    version=version,
                    template=None if template is None else _PINNED,
                )

        class Versions:
            async def get(self, listing_id: uuid.UUID, version_id: uuid.UUID) -> Any:
                hit("version")
                ok = listing_id == LISTING and version_id == stored.id
                return stored if ok else None

        class Defs:
            async def current(self, marketplace: str, category: str) -> Any:
                hit("defs")
                return defs

        class Facts:
            async def resolve_family(self, product_id: uuid.UUID) -> Any:
                hit("family")
                return family

            async def resolve(self, product_id: uuid.UUID) -> Any:
                hit("facts")
                return None

        class Brand:
            async def for_prompt(self) -> dict[str, Any]:
                hit("brand")
                return {"brand_voice": None}

        self.listings = Listings()
        self.listing_versions = Versions()
        self.evaluation_defs = Defs()
        self.product_facts = Facts()
        self.brand_profile = Brand()


def _item(code: ErrorCode, path: str = "attributes.color") -> ErrorItem:
    return ErrorItem(
        field=path, error_code=code, message="x", source=ErrorSource.SCHEMA, retryable=False
    )


def _report(*items: ErrorItem) -> ErrorReport:
    return ErrorReport(status="failed" if items else "passed", errors=list(items))


@pytest.fixture
def patched(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    state: dict[str, Any] = {
        "rules": _report(),
        "schema": object(),
        "check": _report(),
        "canonicals": [],
    }

    async def fake_rules_check(uow: Any, listing: Any, canonical: Any) -> Any:
        state["canonicals"].append(canonical)
        if isinstance(state["rules"], Exception):
            raise state["rules"]
        return type("C", (), {"report": state["rules"], "ruleset": resolved(KURTA)})()

    async def fake_schemas(uow: Any, **kw: Any) -> tuple[Any, None]:
        return state["schema"], None

    def fake_check(source: Any, family: Any, schema: Any, parent: Any) -> Any:
        state.setdefault("check_schemas", []).append(schema)
        return state["check"]

    monkeypatch.setattr(inputs_module, "rules_check", fake_rules_check)
    monkeypatch.setattr(inputs_module, "current_schemas", fake_schemas)
    monkeypatch.setattr(inputs_module, "check_source", fake_check)
    return state


def _found(inputs: Any) -> dict[str, Any]:
    return {f.check_id: f for f in inputs.finding_set.findings}


async def test_a_draft_scan_leaves_out_the_rules_a_live_scan_does(patched: dict[str, Any]) -> None:
    """The new Amazon text rules stay with the draft's own checks: a scan that scored them would
    change what every stored scan of a draft sent, and ask its seller for a new paid one."""
    uow = _Uow()
    before = await draft_scan_inputs(uow, LISTING, VERSION)  # type: ignore[arg-type]
    (aim,) = [r for r in resolved(KURTA).rules if r.rule_def.pack == "title_target"]
    patched["rules"] = _report(
        _item(ErrorCode.FIELD_TOO_LONG, "content.title").model_copy(update={"rule_id": aim.id})
    )
    after = await draft_scan_inputs(uow, LISTING, VERSION)  # type: ignore[arg-type]
    assert before is not None and after is not None
    assert after.finding_set == before.finding_set


async def test_draft_inputs(patched: dict[str, Any]) -> None:
    patched["rules"] = _report(_item(ErrorCode.MISSING_ATTRIBUTE))
    uow = _Uow()
    got = await draft_scan_inputs(uow, LISTING, VERSION)  # type: ignore[arg-type]
    assert got is not None and got.defs is DEFS and got.category == KURTA
    assert got.ref.source == "kuinn_draft" and got.ref.listing_version_id == VERSION
    assert got.listing.title == "Navy Cotton Kurta for Women"
    assert got.listing.attributes == {"color": "Navy"}
    found = _found(got)
    assert found["A01"].status == "fail" and found["C03"].status == "pass"
    assert found["C05"].status == "pass"
    for check_id in ("C01", "C02", "C04"):
        assert found[check_id].result == "not_applicable"
    assert {f.check_id for f in got.finding_set.findings} == {
        "A01", "A03", "A08", "C01", "C02", "C03", "C04", "C05"
    }  # fmt: skip
    # each read once; the rules ran on the stored version with the listing's own ids
    assert uow.calls == {
        "current_template": 1,
        "listing": 1, "version": 1, "preview_source": 1, "defs": 1, "family": 1,
        "facts": 1, "brand": 1
    }  # fmt: skip
    [canonical] = patched["canonicals"]
    assert (canonical.listing_id, canonical.product_id) == (LISTING, PRODUCT)


async def test_other_listing_version_or_gone_product_is_none(patched: dict[str, Any]) -> None:
    assert await draft_scan_inputs(_Uow(), uuid.uuid4(), VERSION) is None  # type: ignore[arg-type]
    assert await draft_scan_inputs(_Uow(), LISTING, uuid.uuid4()) is None  # type: ignore[arg-type]
    gone = _Uow(product=False)
    assert await draft_scan_inputs(gone, LISTING, VERSION) is None  # type: ignore[arg-type]


async def test_no_defs_computes_no_finding(patched: dict[str, Any]) -> None:
    uow = _Uow(defs=None)
    got = await draft_scan_inputs(uow, LISTING, VERSION)  # type: ignore[arg-type]
    assert got is not None and got.defs is None and got.finding_set.findings == ()
    assert patched["canonicals"] == [] and "family" not in uow.calls


@pytest.mark.parametrize("error", [RuleLoadError("broken"), NotFoundError("product_id")])
async def test_rules_not_run_is_no_data_never_pass(
    patched: dict[str, Any], error: Exception
) -> None:
    patched["rules"] = error
    got = await draft_scan_inputs(_Uow(), LISTING, VERSION)  # type: ignore[arg-type]
    assert got is not None
    for check_id in ("A01", "A03", "A08", "C03"):
        assert _found(got)[check_id].result == "no_data", check_id


NO_SCHEMA = "No product type schema is stored"
NOT_RUN = "The marketplace check could not run"


@pytest.mark.parametrize(
    ("over", "uow_kw", "text"),
    [
        ({"schema": None}, {}, NO_SCHEMA),  # no PTD stored, a clean check
        ({}, {"template": None}, NO_SCHEMA),  # no pinned template: the check runs with no PTD
        ({}, {"family": None}, NOT_RUN),  # no product family
        ({"check": None}, {}, NOT_RUN),  # no previewer for the marketplace
        (
            {
                "check": ErrorReport(
                    status="failed",
                    error_code=ErrorCode.INTERNAL_ERROR,
                    errors=[_item(ErrorCode.INTERNAL_ERROR, "listing")],
                )
            },
            {},
            NOT_RUN,
        ),  # the check itself crashed
    ],
)
async def test_schema_check_absent_or_crashed_is_c05_no_data(
    patched: dict[str, Any], over: dict[str, Any], uow_kw: dict[str, Any], text: str
) -> None:
    patched.update(over)
    got = await draft_scan_inputs(_Uow(**uow_kw), LISTING, VERSION)  # type: ignore[arg-type]
    assert got is not None
    assert _found(got)["C05"].result == "no_data"
    assert [e.text for e in _found(got)["C05"].evidence] == [text]  # the cause, review finding 5
    assert _found(got)["C03"].status == "pass"


async def test_no_template_still_runs_the_check_and_a_barcode_fails(
    patched: dict[str, Any],
) -> None:
    """Review finding 3: V1's `adapter_check` runs the check on a version that pinned no
    template (no PTD), so the scan does too; a missing barcode then fails A08 and C05 here as it
    blocks the draft in V1."""
    patched["check"] = _report(_item(ErrorCode.IDENTIFIER_MISSING, "facts.identifier"))
    got = await draft_scan_inputs(_Uow(template=None), LISTING, VERSION)  # type: ignore[arg-type]
    assert got is not None and patched["check_schemas"] == [None]
    found = _found(got)
    assert found["A08"].status == "fail" and found["C05"].status == "fail"


async def test_no_ptd_still_runs_the_marketplace_check_as_v1_does(
    patched: dict[str, Any],
) -> None:
    """P0-1: V1 blocks a draft on the marketplace check's mapping items (a missing barcode) with
    or without a stored PTD, so the scan runs the same check and fails A08 and C05 on it."""
    patched["schema"] = None
    patched["check"] = _report(_item(ErrorCode.IDENTIFIER_MISSING, "facts.identifier"))
    got = await draft_scan_inputs(_Uow(), LISTING, VERSION)  # type: ignore[arg-type]
    assert got is not None and patched["check_schemas"] == [None]
    found = _found(got)
    assert found["A08"].status == "fail" and found["C05"].status == "fail"
    assert found["A08"].error_code is ErrorCode.IDENTIFIER_MISSING
    assert found["C03"].status == "pass"


async def test_schema_items_fail_c05(patched: dict[str, Any]) -> None:
    patched["check"] = _report(_item(ErrorCode.VALUE_NOT_ALLOWED))
    got = await draft_scan_inputs(_Uow(), LISTING, VERSION)  # type: ignore[arg-type]
    assert got is not None
    assert _found(got)["C05"].status == "fail" and _found(got)["A03"].status == "fail"


async def test_legacy_flat_content_reads_as_a_preview_reads_it(patched: dict[str, Any]) -> None:
    flat = _Version(content_json={"title": "Kurta", "bullets": ["Soft"], "description": "A kurta."})
    got = await draft_scan_inputs(_Uow(flat), LISTING, VERSION)  # type: ignore[arg-type]
    assert got is not None and got.listing.title == "Kurta"


async def test_content_that_is_not_a_listing_raises(patched: dict[str, Any]) -> None:
    broken = _Version(content_json={"title": "A title"})
    with pytest.raises(UnreadableDraftError):
        await draft_scan_inputs(_Uow(broken), LISTING, VERSION)  # type: ignore[arg-type]


async def test_w3c14_a_released_pack_of_the_category_is_recorded(
    patched: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """W3C-14: none without a pack; a released fixture pack of the listing's category is sent."""
    from tests.unit.test_health_pack_version import released

    released(monkeypatch, "tshirts")  # no pack of this category
    got = await draft_scan_inputs(_Uow(), LISTING, VERSION)  # type: ignore[arg-type]
    assert got is not None and got.listing.category_pack_version is None
    released(monkeypatch, KURTA)
    again = await draft_scan_inputs(_Uow(), LISTING, VERSION)  # type: ignore[arg-type]
    assert again is not None and again.listing.category_pack_version == 3
    exclude = {"category_pack_version"}
    assert again.listing.model_dump(exclude=exclude) == got.listing.model_dump(exclude=exclude)
