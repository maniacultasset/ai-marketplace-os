"""MKT-03: the adapter registry answers a staged marketplace (in the contract, no adapter) with
the typed refusal, never a bare NotImplementedError, so no staged path reaches a 500.

- `previewer` raises `MarketplaceNotEnabled` (the one 501, "<Name> is not supported in Kuinn
  yet"); the preview route lets it reach the 501 handler and the pre-approval check skips it.
- The helpers that answer a neutral default for a marketplace with no reads of its own
  (`family_has_parent`, `snapshot_currency`, `variation_role` and the other snapshot helpers)
  keep that default for a staged marketplace: they are not refusals (pinned here)."""

from __future__ import annotations

import uuid
from typing import Any

import httpx
import pytest
from app.adapters import registry
from app.adapters.base import ProductTypeSchema
from app.core.flags import MarketplaceNotEnabled
from mkos_schemas.codes import ErrorCode
from mkos_schemas.enums import ADAPTER_MARKETPLACES, Marketplace

STAGED = [m for m in Marketplace if m not in ADAPTER_MARKETPLACES]


@pytest.mark.parametrize("marketplace", STAGED, ids=lambda m: m.value)
@pytest.mark.parametrize("as_text", [False, True])
def test_previewer_refuses_a_staged_marketplace_with_the_typed_refusal(
    marketplace: Marketplace, as_text: bool
) -> None:
    with pytest.raises(MarketplaceNotEnabled) as caught:
        registry.previewer(marketplace.value if as_text else marketplace)
    assert not isinstance(caught.value, NotImplementedError)
    assert caught.value.marketplace is marketplace
    assert (
        caught.value.message() == f"{marketplace.value.capitalize()} is not supported in Kuinn yet"
    )


@pytest.mark.parametrize("marketplace", ADAPTER_MARKETPLACES, ids=lambda m: m.value)
def test_previewer_still_answers_the_adapter_marketplaces(marketplace: Marketplace) -> None:
    assert callable(registry.previewer(marketplace))


@pytest.mark.parametrize("marketplace", STAGED, ids=lambda m: m.value)
def test_staged_defaults_are_not_refusals(marketplace: Marketplace) -> None:
    """Pinned as they are today. `family_has_parent` is True for a staged marketplace (it is
    only False for Flipkart); nothing reaches it, as no staged listing can exist (MKT-13 hazard)."""
    schema = ProductTypeSchema(uuid.uuid4(), "KURTA", "1", "LISTING", True, bytes(32))
    assert registry.family_has_parent(marketplace) is True
    assert registry.snapshot_currency(marketplace) is None
    assert registry.variation_role(marketplace, {"parentage_level": [{"value": "child"}]}) == (
        "standalone"
    )
    assert registry.readiness_warnings(marketplace) is None
    assert registry.live_url(marketplace, "B000000001") is None
    assert registry.repairer(marketplace) is None
    assert registry.snapshot_price(marketplace, [{"price": "1.00"}]) is None
    assert registry.snapshot_index(marketplace, None) == {}
    assert registry.snapshot_schema_items(marketplace, {}, schema, {}) == []


def test_no_bare_not_implemented_error_in_the_registry() -> None:
    import inspect

    assert "NotImplementedError" not in inspect.getsource(registry)


@pytest.mark.parametrize("marketplace", STAGED, ids=lambda m: m.value)
def test_adapter_check_skips_a_staged_marketplace(
    marketplace: Marketplace, monkeypatch: pytest.MonkeyPatch
) -> None:
    from app.services import adapter_check

    source: Any = type("Source", (), {"marketplace": marketplace.value, "listing_id": uuid.uuid4()})
    assert adapter_check.check_source(source, None, None) is None  # type: ignore[arg-type]


@pytest.mark.parametrize("marketplace", STAGED, ids=lambda m: m.value)
async def test_preview_route_answers_the_staged_501(
    marketplace: Marketplace, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The preview route with a staged listing source: the one 501 NOT_IMPLEMENTED with the
    staged wording, never a 500 and never the generic "not implemented yet"."""
    from app.api.errors import install_error_handlers
    from app.services import listing_preview
    from fastapi import FastAPI

    async def staged_preview(_principal: Any, _listing_id: uuid.UUID) -> Any:
        registry.previewer(marketplace)  # what preview_listing asks once the source is read
        raise AssertionError("unreachable")

    monkeypatch.setattr(listing_preview, "preview_listing", staged_preview)
    app = FastAPI()
    install_error_handlers(app)

    @app.get("/p")
    async def preview() -> Any:
        from app.api.v1.routers.listings import listings_preview

        return await listings_preview(uuid.uuid4(), object())

    transport = httpx.ASGITransport(app=app, raise_app_exceptions=False)
    async with httpx.AsyncClient(transport=transport, base_url="http://t") as client:
        response = await client.get("/p")
    assert response.status_code == 501, response.text
    error = response.json()["error"]
    assert error["type"] == ErrorCode.NOT_IMPLEMENTED.value
    assert error["message"] == f"{marketplace.value.capitalize()} is not supported in Kuinn yet"
