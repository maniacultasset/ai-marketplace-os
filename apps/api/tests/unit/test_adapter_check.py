"""SI9 T7 (AC8; CP-D5): the pure adapter check on a `PreviewSource` built in memory, with the
hand-written KURTA definition (`tests/fixtures/amazon_ptd`), no database and no socket."""

from __future__ import annotations

import dataclasses
import json
import uuid
from collections.abc import Iterator
from typing import Any

import pytest
from app.adapters.amazon import schema_check
from app.adapters.base import AdapterPreview
from app.adapters.registry import keyword_space
from app.core.resolved_facts import (
    Commercial,
    Compliance,
    Identifier,
    Identity,
    Package,
    PartyFacts,
    ProductFacts,
    ResolvedFact,
)
from app.repositories.listings import PreviewSource, SourceProduct, SourceVersion
from app.repositories.templates import PinnedTemplate
from app.services import adapter_check as check
from mkos_schemas.codes import ErrorCode
from mkos_schemas.enums import ErrorSource, Severity
from mkos_schemas.errors import MAX_ERROR_ITEMS, ErrorItem, ErrorReport
from mkos_schemas.listing import CanonicalListing, ListingKeywords
from tests.adapters.amazon_support import listing, template
from tests.support.fake_marketplace import ptd_fixture

from .test_amazon_schema_check import ready


@pytest.fixture(autouse=True)
def _cold_cache() -> Iterator[None]:
    schema_check.clear_cache()
    yield
    schema_check.clear_cache()


def _source(body: CanonicalListing | None = None, *, marketplace: str = "amazon") -> PreviewSource:
    body = body or listing()
    pinned = template()
    return PreviewSource(
        listing_id=uuid.uuid4(),
        marketplace=marketplace,
        category="ethnic_wear_kurta_sets",
        status="validated",
        product=SourceProduct(id=uuid.uuid4(), sku="FAB-KURTA-001", variation_theme=None),
        version=SourceVersion(
            uuid.uuid4(), 1, body.model_dump(mode="json"), category_template_id=uuid.uuid4()
        ),
        template=(
            PinnedTemplate(uuid.uuid4(), 1, pinned.product_type, None, pinned.template)
            if marketplace == "amazon"
            else None
        ),
    )


BOX = Package(length_cm="30.00", breadth_cm="22.50", height_cm="4.00", weight_g=350)


def _family(source: PreviewSource, package: Package = BOX) -> Any:
    """SI2: the family facts the check builds the payload from (a standalone, no children): the
    seller gave the version's attributes, a price, the MRP, the origin, the manufacturer, (SI5
    B2: an Amazon create needs it) a valid EAN-13 barcode, (SI8: so does a brand, and a Kurta
    set an audience) the brand and the gender, and (item 15) the packed box."""
    assert source.version is not None
    attributes = CanonicalListing.model_validate(source.version.content).attributes
    main = ProductFacts(
        product_id=source.product.id,
        sku=source.product.sku,
        level="standalone",
        identity=Identity(brand_name="Test Brand", gender="women"),
        commercial=Commercial(mrp="999.00", selling_price="499.00", currency="INR"),
        identifier=Identifier(type="ean", value="4006381333931", status="provided"),
        package=package,
        compliance=Compliance(
            country_of_origin="IN",
            manufacturer=PartyFacts(
                legal_name="Test Mills Pvt Ltd", address="1 Mill Road, Surat, GJ, 395003, IN"
            ),
        ),
        attributes={
            key: ResolvedFact(key=key, value=value, source="seller")
            for key, value in attributes.items()
        },
    )
    return main, ()


def _check(source: PreviewSource, schema: Any) -> ErrorReport | None:
    return check.check_source(source, _family(source), schema)


def _kurta() -> dict[str, Any]:
    loaded: dict[str, Any] = json.loads(ptd_fixture("KURTA.schema.json"))
    return loaded


async def test_clean_listing_passes() -> None:
    report = _check(_source(), await ready(_kurta()))
    assert report is not None and report.status == "passed" and report.errors == []


async def test_missing_required_attribute_is_one_schema_error() -> None:
    report = _check(_source(listing(fit=None)), await ready(_kurta()))
    assert report is not None and report.status == "failed"
    (item,) = report.errors
    assert (item.field, item.error_code, item.source, item.severity) == (
        "attributes.fit",
        ErrorCode.MISSING_ATTRIBUTE,
        ErrorSource.SCHEMA,
        Severity.ERROR,
    )
    assert report.error_code is ErrorCode.MISSING_ATTRIBUTE


# ---- item 15: Amazon asks for the packed box ----


async def test_a_missing_package_is_two_warnings_and_the_check_passes() -> None:
    source = _source()
    report = check.check_source(source, _family(source, Package()), await ready(_kurta()))
    assert report is not None and report.status == "passed" and report.error_code is None
    assert [(i.field, i.error_code, i.severity, i.source) for i in report.errors] == [
        (
            "facts.package_dimensions",
            ErrorCode.MISSING_ATTRIBUTE,
            Severity.WARNING,
            ErrorSource.SCHEMA,
        ),
        ("facts.package_weight", ErrorCode.MISSING_ATTRIBUTE, Severity.WARNING, ErrorSource.SCHEMA),
    ]
    assert "package size" in report.errors[0].message
    assert "package weight" in report.errors[1].message


async def test_only_the_missing_part_of_the_package_warns() -> None:
    source = _source()
    report = check.check_source(
        source, _family(source, Package(weight_g=350)), await ready(_kurta())
    )
    assert report is not None and [i.field for i in report.errors] == ["facts.package_dimensions"]


async def test_a_definition_that_requires_the_package_blocks_once() -> None:
    kurta = _kurta()
    listing_props = json.loads(ptd_fixture("KURTA.listing.schema.json"))["properties"]
    kurta["properties"]["item_package_dimensions"] = listing_props["item_package_dimensions"]
    kurta["required"] = [*kurta["required"], "item_package_dimensions"]
    source = _source()
    report = check.check_source(source, _family(source, Package(weight_g=350)), await ready(kurta))
    assert report is not None and report.status == "failed"
    (item,) = report.errors
    assert (item.field, item.error_code, item.severity) == (
        "facts.package_dimensions",
        ErrorCode.MISSING_ATTRIBUTE,
        Severity.ERROR,
    )


def test_flipkart_has_no_package_warning() -> None:
    source = _source(marketplace="flipkart")
    report = check.check_source(source, _family(source, Package()), None)
    assert report is not None
    assert not [i for i in report.errors if "package" in i.field]


def test_no_schema_runs_mapping_only() -> None:
    report = _check(_source(listing(fit=None)), None)
    assert report is not None and report.status == "passed"


async def test_product_type_mismatch_is_a_warning_only() -> None:
    shirt = await ready(json.loads(ptd_fixture("SHIRT.schema.json")), product_type="SHIRT")
    report = _check(_source(), shirt)
    assert report is not None and report.status == "passed"
    (item,) = report.errors
    assert item.severity is Severity.WARNING and item.source is ErrorSource.SCHEMA


def test_flipkart_items_are_schema_items() -> None:
    report = _check(_source(marketplace="flipkart"), None)
    assert report is not None
    assert all(item.source is ErrorSource.SCHEMA for item in report.errors)


def test_previewer_raising_fails_closed(monkeypatch: pytest.MonkeyPatch) -> None:
    def boom(_: Any) -> AdapterPreview:
        raise RuntimeError("bug")

    monkeypatch.setattr(check, "previewer", lambda _m: boom)
    report = _check(_source(), None)
    assert report is not None and report.status == "failed"
    (item,) = report.errors
    assert (item.field, item.error_code, item.source, item.message) == (
        "listing",
        ErrorCode.INTERNAL_ERROR,
        ErrorSource.SCHEMA,
        "The marketplace check could not run.",
    )


def test_item_cap(monkeypatch: pytest.MonkeyPatch) -> None:
    many = [
        ErrorItem(
            field="attributes.color",
            error_code=ErrorCode.VALUE_NOT_ALLOWED,
            message=f"bad {i}",
            source=ErrorSource.AMAZON_ADAPTER,
            retryable=False,
        )
        for i in range(MAX_ERROR_ITEMS)
    ]
    report = ErrorReport.model_construct(status="failed", errors=[*many, *many[:10]])
    monkeypatch.setattr(check, "previewer", lambda _m: lambda _l: AdapterPreview(None, (), report))
    got = _check(_source(), None)
    assert got is not None and got.status == "failed" and len(got.errors) == MAX_ERROR_ITEMS


def test_no_previewer_is_none(monkeypatch: pytest.MonkeyPatch) -> None:
    """MKT-03: the registry's typed refusal for a marketplace with no adapter is skipped."""
    from app.core.flags import MarketplaceNotEnabled

    def none(_m: str) -> Any:
        raise MarketplaceNotEnabled("myntra")

    monkeypatch.setattr(check, "previewer", none)
    assert _check(_source(), None) is None


class _Uow:
    def __init__(self, source: PreviewSource | None) -> None:
        self.listings = self
        self.ptd = self
        self.product_facts = self
        self._source = source
        self.resolves = True
        self.seen: dict[str, Any] = {}

    async def preview_source(
        self, listing_id: uuid.UUID, *, version: SourceVersion | None = None
    ) -> PreviewSource | None:
        self.seen["version"] = version
        return self._source

    async def resolve_family(self, product_id: uuid.UUID) -> Any:
        if not self.resolves or self._source is None:
            return None
        return _family(self._source)

    async def current(self, **_: Any) -> Any:
        raise ValueError("an unreadable stored definition")


async def test_definition_read_failure_fails_closed() -> None:
    uow = _Uow(_source())
    report = await check.adapter_check(uow, uuid.uuid4())
    assert report is not None and report.errors[0].error_code is ErrorCode.INTERNAL_ERROR


async def test_no_listing_or_version_is_none() -> None:
    assert await check.adapter_check(_Uow(None), uuid.uuid4()) is None
    bare = _source()
    bare = PreviewSource(
        **{**{f: getattr(bare, f) for f in bare.__dataclass_fields__}, "version": None}
    )
    assert await check.adapter_check(_Uow(bare), uuid.uuid4()) is None


async def test_version_is_passed_through() -> None:
    uow = _Uow(None)
    version = SourceVersion(uuid.uuid4(), 2, {}, None)
    await check.adapter_check(uow, uuid.uuid4(), version=version)
    assert uow.seen["version"] is version


async def test_product_that_no_longer_resolves_fails_closed() -> None:
    plain = _source()
    plain = PreviewSource(
        **{**{f: getattr(plain, f) for f in plain.__dataclass_fields__}, "template": None}
    )
    uow = _Uow(plain)
    uow.resolves = False
    report = await check.adapter_check(uow, uuid.uuid4())
    assert report is not None and report.status == "failed"
    assert report.errors[0].error_code is ErrorCode.INTERNAL_ERROR


def test_no_ptd_missing_barcode_fails_a08_and_c05_in_the_draft_findings() -> None:
    """P0-1 (W1 prod audit): with no stored PTD the real check still finds what V1 blocks a draft
    on, and the draft scan's findings fail A08 and C05 on it; the same draft with its barcode
    gets the findings it got before the scan ran the check with no PTD."""
    from app.services.listing_health.findings import draft_findings

    defs = {"A01", "A03", "A08", "C01", "C02", "C03", "C04", "C05"}
    rules = ErrorReport(status="passed", errors=[])
    source = _source()
    main, children = _family(source)
    bare = main.model_copy(update={"identifier": Identifier()})
    blocked = check.check_source(source, (bare, children), None)
    assert blocked is not None and blocked.status == "failed"
    assert {(i.field, i.error_code) for i in blocked.errors if i.severity is Severity.ERROR} == {
        ("facts.identifier", ErrorCode.IDENTIFIER_MISSING)
    }
    got = {
        f.check_id: f
        for f in draft_findings(rules, blocked, defs=defs, schema_stored=False).findings
    }
    assert (got["A08"].status, got["C05"].status, got["C03"].status) == ("fail", "fail", "pass")
    clean = check.check_source(source, (main, children), None)
    assert clean is not None and clean.status == "passed"
    assert draft_findings(rules, clean, defs=defs, schema_stored=False) == draft_findings(
        rules, ErrorReport(status="passed", errors=[]), defs=defs, schema_stored=False
    )


def _bottomwear(*, mapped: bool = True) -> PreviewSource:
    """A trousers (PANTS) draft: with `mapped`, its seeded template pinned (a bottomwear type
    whose definition guard refuses it with no stored PTD); without, no template at all."""
    from app.db.seed_templates import seed_templates

    (seed,) = [s for s in seed_templates() if s.template.category == "trousers"]
    assert seed.product_type == "PANTS"
    body = listing()
    return PreviewSource(
        listing_id=uuid.uuid4(),
        marketplace="amazon",
        category="trousers",
        status="validated",
        product=SourceProduct(id=uuid.uuid4(), sku="FAB-PANTS-001", variation_theme=None),
        version=SourceVersion(
            uuid.uuid4(),
            1,
            body.model_dump(mode="json"),
            category_template_id=uuid.uuid4() if mapped else None,
        ),
        template=(
            PinnedTemplate(uuid.uuid4(), 1, seed.product_type, None, seed.template)
            if mapped
            else None
        ),
    )


@pytest.mark.parametrize("mapped", [True, False], ids=["pants_no_ptd", "no_template"])
def test_no_ptd_category_gate_is_c05_no_data_and_a_barcode_still_fails(mapped: bool) -> None:
    """Review findings 1 and 3 (P0-1): V1 refuses a bottomwear draft with no stored PTD, and a
    draft with no pinned template, on `CATEGORY_NOT_MAPPED`. That is Kuinn's own category gate,
    not a fault in the draft: the scan reads C05 `no_data` ("not checked yet"), never a C05 fail
    the seller cannot fix, and A08 passes. The same draft with no barcode still fails A08 and
    C05 on IDENTIFIER_MISSING, and the gate's text is never its evidence."""
    from app.services.listing_health.findings import draft_findings

    defs = {"A01", "A03", "A08", "C01", "C02", "C03", "C04", "C05"}
    rules = ErrorReport(status="passed", errors=[])
    source = _bottomwear(mapped=mapped)
    main, children = _family(source)
    clean = check.check_source(source, (main, children), None)
    assert clean is not None and clean.status == "failed"  # V1 blocks it
    assert {i.error_code for i in clean.errors} == {ErrorCode.CATEGORY_NOT_MAPPED}
    got = {
        f.check_id: f for f in draft_findings(rules, clean, defs=defs, schema_stored=False).findings
    }
    assert got["C05"].result == "no_data" and got["C05"].score is None
    assert [e.text for e in got["C05"].evidence] == [
        "Kuinn does not check this category against the marketplace yet"
    ]
    assert (got["A08"].status, got["C03"].status) == ("pass", "pass")

    bare = main.model_copy(update={"identifier": Identifier()})
    blocked = check.check_source(source, (bare, children), None)
    assert blocked is not None
    got = {
        f.check_id: f
        for f in draft_findings(rules, blocked, defs=defs, schema_stored=False).findings
    }
    assert (got["A08"].status, got["C05"].status) == ("fail", "fail")
    assert got["C05"].error_code is ErrorCode.IDENTIFIER_MISSING
    assert all("opens soon" not in e.text for e in got["C05"].evidence)
    assert all("mapping yet" not in e.text for e in got["C05"].evidence)


# ---- v2-6: how full the search terms are, by the rule that refuses them ----


def _limited(limit: int | None) -> dict[str, Any]:
    schema = _kurta()
    value = schema["properties"]["generic_keyword"]["items"]["properties"]["value"]
    del value["maxUtf8ByteLength"]
    if limit is not None:
        value["maxUtf8ByteLength"] = limit
    return schema


def _with_terms(search: list[str], hidden: list[str]) -> PreviewSource:
    keywords = ListingKeywords(search_terms=search, hidden_terms=hidden)
    return _source(listing().model_copy(update={"keywords": keywords}))


async def _space(source: PreviewSource, schema: Any, parent: Any = None) -> Any:
    built = check.adapter_listing_for(
        source, _family(source), schema, parent, idempotency_key="check:x"
    )
    reader = keyword_space(source.marketplace)
    return None if reader is None else reader(built)


@pytest.mark.parametrize(
    ("search", "hidden", "used"),
    [
        (["linen kurta"], ["cotton set"], 22),  # one value: a space joins the two lists
        (["Linen Kurta"], ["linen kurta"], 11),  # a repeated term is sent, and counted, once
        (["\u0932\u093f\u0928\u0928"], [], 12),  # bytes, not letters
        ([], [], 0),
    ],
)
async def test_the_space_is_what_the_check_refuses_on(
    search: list[str], hidden: list[str], used: int
) -> None:
    source = _with_terms(search, hidden)
    for limit in {max(used - 1, 0), used, used + 1}:
        schema = await ready(_limited(limit))
        assert await _space(source, schema) == (used, limit)
        report = _check(source, schema)
        assert report is not None
        refused = ErrorCode.BYTE_BUDGET_EXCEEDED in {i.error_code for i in report.blocking}
        assert refused is (used > limit)


async def test_no_limit_known_is_no_space() -> None:
    source = _with_terms(["linen"], [])
    assert await _space(source, None) is None
    assert await _space(source, await ready(_limited(None))) is None
    shirt = await ready(json.loads(ptd_fixture("SHIRT.schema.json")), product_type="SHIRT")
    assert await _space(source, shirt) is None  # that definition is not checked either
    broken = _limited(250)
    broken["properties"]["item_name"] = {"$ref": "https://schemas.example.invalid/x.json#/a"}
    assert await _space(source, await ready(broken)) is None
    assert await _space(_source(marketplace="flipkart"), None) is None


async def test_a_family_is_held_to_the_tighter_of_its_two_definitions() -> None:
    from app.adapters.amazon import mapping
    from tests.adapters.amazon_support import amazon_family

    own, parent = await ready(_limited(250)), await ready(_limited(200))
    family = dataclasses.replace(
        amazon_family(), product_type_schema=own, parent_type_schema=parent
    )
    space = mapping.keyword_space(family)
    assert space is not None and space[1] == 200
    # a listing with no parent item is not held to the parent's definition
    alone = dataclasses.replace(family, items=())
    space = mapping.keyword_space(alone)
    assert space is not None and space[1] == 250


async def test_the_space_of_a_listing_that_cannot_be_read_is_none() -> None:
    assert await check.keyword_space(_Uow(None), uuid.uuid4()) is None
    # the stored definition cannot be read: no count is shown, and the read still answers
    assert await check.keyword_space(_Uow(_source()), uuid.uuid4()) is None
