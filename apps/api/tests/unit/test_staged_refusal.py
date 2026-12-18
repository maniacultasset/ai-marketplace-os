"""MKT-02: a staged marketplace (in the contract, no adapter) is refused with the same 501
NOT_IMPLEMENTED answer as a switched-off one, worded "<Name> is not supported in Kuinn yet".
Flipkart's switched-off wording is unchanged and no new error code is added."""

from __future__ import annotations

import pytest
from mkos_schemas.codes import ErrorCode
from mkos_schemas.enums import ADAPTER_MARKETPLACES, ErrorSource, Marketplace

STAGED = [m for m in Marketplace if m not in ADAPTER_MARKETPLACES]
WORDING = {
    Marketplace.MYNTRA: "Myntra is not supported in Kuinn yet",
    Marketplace.MEESHO: "Meesho is not supported in Kuinn yet",
    Marketplace.NYKAA: "Nykaa is not supported in Kuinn yet",
}


def test_the_staged_marketplaces_are_the_three_without_an_adapter() -> None:
    assert set(STAGED) == set(WORDING)


@pytest.mark.parametrize("marketplace", STAGED, ids=lambda m: m.value)
def test_staged_refusal_names_the_marketplace(marketplace: Marketplace) -> None:
    from app.api.errors import marketplace_not_enabled
    from app.core.flags import (
        MarketplaceNotEnabled,
        PublishingPaused,
        not_enabled_message,
        not_enabled_report,
        publishing_paused_message,
        publishing_paused_report,
    )

    text = WORDING[marketplace]
    assert not_enabled_message(marketplace) == text
    assert not_enabled_message(marketplace.value) == text
    # a paused publish can never name a staged marketplace's own pause: it has nothing to pause
    assert publishing_paused_message(marketplace) == text
    assert MarketplaceNotEnabled(marketplace).message() == text
    assert PublishingPaused(marketplace).message() == text
    error = marketplace_not_enabled(marketplace.value)
    assert (error.status, error.code, error.message) == (501, ErrorCode.NOT_IMPLEMENTED, text)
    for report in (not_enabled_report(marketplace), publishing_paused_report(marketplace)):
        (item,) = report.errors
        assert report.error_code is ErrorCode.NOT_IMPLEMENTED and report.status == "failed"
        assert item.message == text and item.source is ErrorSource.SYSTEM
        assert item.marketplace is marketplace and item.retryable is False


def test_flipkart_and_amazon_wording_is_unchanged() -> None:
    from app.core.flags import not_enabled_message, publishing_paused_message

    assert not_enabled_message("flipkart") == "Flipkart is not enabled"
    assert not_enabled_message("amazon") == "Amazon is not enabled"
    assert publishing_paused_message("amazon") == (
        "Publishing to Amazon is paused for this workspace. Nothing was sent to Amazon."
    )
    assert publishing_paused_message("flipkart") == (
        "Publishing to Flipkart is paused for this workspace. Nothing was sent to Flipkart."
    )


def test_no_new_error_code_for_the_staged_refusal() -> None:
    assert "MARKETPLACE_NOT_SUPPORTED" not in ErrorCode.__members__
    assert not any("STAGED" in name for name in ErrorCode.__members__)
