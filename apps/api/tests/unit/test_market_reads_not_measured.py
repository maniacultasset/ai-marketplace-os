"""MKT-09: Flipkart and the staged marketplaces read as "not measured" for the two cells the
competitor reads reuse (`read_offer`, `catalog_search`), from the committed capability seed.
Tests only: no behaviour change. Flipkart's cells are `role_pending` ("the access is still
pending"); a staged marketplace's are `no` ("it is not supported yet")."""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from app.adapters.capabilities import CapabilityMatrix, unsupported_checks, unsupported_reason
from mkos_schemas.enums import Marketplace
from mkos_schemas.marketplace_config import Capability, CapabilityRow

SEED = Path(__file__).resolve().parents[2] / "app/db/seed_data/marketplace_capabilities.json"
MARKET_READS: tuple[Capability, ...] = ("read_offer", "catalog_search")
LABEL = {"read_offer": "reading the price and offer", "catalog_search": "catalog search"}


def _seeded(marketplace: Marketplace) -> CapabilityMatrix:
    entries = json.loads(SEED.read_text(encoding="utf-8"))
    (entry,) = [e for e in entries if e["marketplace"] == marketplace.value]
    rows = {c["capability"]: CapabilityRow.model_validate(c) for c in entry["capabilities"]}
    return CapabilityMatrix(marketplace, rows)


@pytest.mark.parametrize(
    ("marketplace", "why"),
    [
        (Marketplace.FLIPKART, "the access is still pending"),
        (Marketplace.MYNTRA, "it is not supported yet"),
        (Marketplace.MEESHO, "it is not supported yet"),
        (Marketplace.NYKAA, "it is not supported yet"),
    ],
    ids=lambda v: v.value if isinstance(v, Marketplace) else "",
)
def test_market_read_cells_are_not_measured(marketplace: Marketplace, why: str) -> None:
    matrix = _seeded(marketplace)
    name = marketplace.value.capitalize()
    for capability in MARKET_READS:
        assert not matrix.usable(capability)
        assert matrix.support(capability) == "unsupported"
        assert unsupported_reason(matrix, capability) == (
            f"Not measured: {name} {LABEL[capability]} is not available ({why})"
        )
    # C04 rides on catalog_search, so it is not measured either
    assert unsupported_checks(matrix, ["C04"]) == {
        "C04": f"Not measured: {name} catalog search is not available ({why})"
    }


def test_amazon_market_read_cells_stay_usable() -> None:
    matrix = _seeded(Marketplace.AMAZON)
    assert all(matrix.usable(c) for c in MARKET_READS)
    assert unsupported_checks(matrix, ["C04"]) == {}
