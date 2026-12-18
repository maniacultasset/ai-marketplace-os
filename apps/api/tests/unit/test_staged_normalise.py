"""MKT-04: `normalise_error` is total for a staged marketplace (in the contract, no adapter).

An empty mapper (`ErrorMapper([])`, all a staged marketplace can have) answers every code, blank
and severity with the unknown error, actor `staff`. The two places that build an error source
from the marketplace name (`ErrorMapper.to_item`, `marketplace_failure`) answer a staged
marketplace with the `system` source, as `ErrorSource` has no staged member (a contract
change, MKT-10), instead of raising ValueError."""

from __future__ import annotations

import itertools

import pytest
from app.adapters.base import RawIssue, marketplace_failure
from app.adapters.error_map import ErrorMapper, ErrorMapRow, adapter_source
from app.adapters.normalise import normalise, normalise_many
from mkos_schemas.codes import ErrorCode
from mkos_schemas.enums import (
    ADAPTER_MARKETPLACES,
    ErrorClass,
    ErrorSource,
    Marketplace,
    RetryClass,
    Severity,
)

STAGED = [m for m in Marketplace if m not in ADAPTER_MARKETPLACES]
CODES = ["8541", "", "   ", "\t\n", "x" * 400, "FAKE-90220", "é漢字", None]
MESSAGES = ["", "  ", "Bad value", "m" * 5000, None]
SEVERITIES = ["ERROR", "WARNING", "INFO", "error", " warning ", "", "BOGUS", None]
FIELDS = [None, "", "content.title", "not a path!!", "attributes.colour"]
CATEGORIES: list[tuple[str, ...]] = [(), ("INVALID_ATTRIBUTE",), ("",)]


def _row(marketplace: str, raw_value: str = "8541") -> ErrorMapRow:
    return ErrorMapRow(
        marketplace=marketplace,
        match_on="code",
        raw_value=raw_value,
        version=1,
        error_code=ErrorCode.MISSING_ATTRIBUTE,
        error_class=ErrorClass.MISSING_DATA,
        retry_class=RetryClass.USER_ACTION,
        severity=Severity.ERROR,
        auto_fixable=False,
        fix_action=None,
        field_hint="content.title",
        plain_text="{field} is not accepted on {marketplace}.",
        seller_action=None,
    )


@pytest.mark.parametrize("marketplace", STAGED, ids=lambda m: m.value)
def test_empty_mapper_is_total_for_a_staged_marketplace(marketplace: Marketplace) -> None:
    mapper = ErrorMapper([])
    for code, message, severity, field, categories in itertools.product(
        CODES, MESSAGES, SEVERITIES, FIELDS, CATEGORIES
    ):
        raw = RawIssue(code, message, severity, categories, field)  # type: ignore[arg-type]
        got = normalise(mapper, marketplace, raw)
        assert got.marketplace is marketplace
        assert got.error_code is ErrorCode.MARKETPLACE_UNKNOWN_ERROR
        assert got.error_class is ErrorClass.UNKNOWN and got.actor == "staff"
        assert got.blocking is (got.severity is Severity.ERROR)
        assert got.raw_code  # a blank code becomes NO_RAW_CODE
    many = normalise_many(mapper, marketplace.value, [RawIssue("1", "m", "INFO")] * 3)
    assert many == []


@pytest.mark.parametrize("marketplace", STAGED, ids=lambda m: m.value)
def test_a_mapped_row_normalises_for_a_staged_marketplace(marketplace: Marketplace) -> None:
    """No staged row can be stored (the load gate), but the function stays total if one is held."""
    mapper = ErrorMapper([_row(marketplace.value)])
    for severity in SEVERITIES:
        got = normalise(mapper, marketplace, RawIssue("8541", "bad", severity))
        assert got.error_code is ErrorCode.MISSING_ATTRIBUTE
        assert got.actor in ("kuinn", "seller", "marketplace", "staff")


@pytest.mark.parametrize("marketplace", STAGED, ids=lambda m: m.value)
def test_to_item_uses_the_system_source_for_a_staged_marketplace(marketplace: Marketplace) -> None:
    for mapper in (ErrorMapper([]), ErrorMapper([_row(marketplace.value)])):
        for code in ("8541", "", "nope"):
            item = mapper.to_item(
                raw_code=code, raw_message="bad", field=None, marketplace=marketplace
            )
            assert item.source is ErrorSource.SYSTEM and item.marketplace is marketplace


@pytest.mark.parametrize("marketplace", STAGED, ids=lambda m: m.value)
def test_marketplace_failure_uses_the_system_source_for_a_staged_marketplace(
    marketplace: Marketplace,
) -> None:
    report = marketplace_failure(marketplace, ErrorCode.MARKETPLACE_UNAVAILABLE, "down")
    (item,) = report.errors
    assert item.source is ErrorSource.SYSTEM and item.marketplace is marketplace


def test_adapter_marketplaces_keep_their_adapter_source() -> None:
    assert adapter_source(Marketplace.AMAZON) is ErrorSource.AMAZON_ADAPTER
    assert adapter_source("flipkart") is ErrorSource.FLIPKART_ADAPTER
    assert {adapter_source(m) for m in STAGED} == {ErrorSource.SYSTEM}
    item = ErrorMapper([]).to_item(raw_code="1", raw_message="m", field=None, marketplace="amazon")
    assert item.source is ErrorSource.AMAZON_ADAPTER
