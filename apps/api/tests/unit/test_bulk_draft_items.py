"""v2-2 T12 (AC2; D5, D15, B3): the pure item rules of a bulk draft."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime

import pytest
from app.services.bulk_draft.items import (
    CHUNK_ITEMS,
    DraftItem,
    ProductFacts,
    chunks,
    classify,
    expand,
)
from hypothesis import given
from hypothesis import strategies as st
from mkos_schemas.enums import ListingStatus

STYLE = uuid.UUID(int=10)
OTHER = uuid.UUID(int=20)
NOW = datetime(2026, 12, 5, tzinfo=UTC)


def facts(pid: uuid.UUID, parent: uuid.UUID | None = None, archived: bool = False) -> ProductFacts:
    return ProductFacts(pid, parent, NOW if archived else None, "kurta")


def test_variants_collapse_to_their_style() -> None:
    products = [facts(STYLE)] + [facts(uuid.UUID(int=n), STYLE) for n in (11, 12, 13)]
    items, skipped = expand(products, ["amazon"])
    assert items == [DraftItem(STYLE, "amazon")]
    assert not skipped


def test_a_variant_alone_drafts_its_style() -> None:
    items, _ = expand([facts(uuid.UUID(int=11), STYLE)], ["amazon"])
    assert items == [DraftItem(STYLE, "amazon")]


def test_archived_style_is_skipped_with_its_reason() -> None:
    items, skipped = expand([facts(STYLE, archived=True), facts(OTHER)], ["amazon", "flipkart"])
    assert items == [DraftItem(OTHER, "amazon"), DraftItem(OTHER, "flipkart")]
    assert skipped == {"archived": 2}


def test_archived_variant_of_a_live_style_drafts_the_style() -> None:
    products = [facts(STYLE), facts(uuid.UUID(int=11), STYLE, archived=True)]
    items, skipped = expand(products, ["amazon"])
    assert items == [DraftItem(STYLE, "amazon")] and not skipped


@given(st.permutations([facts(uuid.UUID(int=n), STYLE if n % 3 else None) for n in range(1, 30)]))
def test_order_is_stable_under_shuffles(products: list[ProductFacts]) -> None:
    base = [facts(uuid.UUID(int=n), STYLE if n % 3 else None) for n in range(1, 30)]
    assert expand(products, ["flipkart", "amazon"]) == expand(base, ["amazon", "flipkart"])


STATUS_TABLE = {
    ListingStatus.CREATED: "generate",
    ListingStatus.GENERATING: "skip:busy",
    ListingStatus.VALIDATED: "skip:not_draftable",
    ListingStatus.NEEDS_REVIEW: "skip:not_draftable",
    ListingStatus.APPROVED: "skip:not_draftable",
    ListingStatus.PUBLISHING: "skip:not_draftable",
    ListingStatus.PUBLISHED: "skip:not_draftable",
    ListingStatus.BLOCKED: "skip:not_draftable",
    ListingStatus.FAILED: "regenerate",
}


def test_status_table_covers_every_status() -> None:
    assert set(STATUS_TABLE) == set(ListingStatus)


@pytest.mark.parametrize(("status", "action"), list(STATUS_TABLE.items()))
def test_every_status_maps_to_one_bucket(status: ListingStatus, action: str) -> None:
    assert classify(status.value, paused=False, archived=False) == action


def test_no_listing_is_generate_and_paused_or_archived_skip() -> None:
    assert classify(None, paused=False, archived=False) == "generate"
    for status in (None, "created", "failed"):
        assert classify(status, paused=True, archived=False) == "skip:not_draftable"
        assert classify(status, paused=False, archived=True) == "skip:not_draftable"


@pytest.mark.parametrize(
    ("count", "sizes"),
    [(0, []), (100, [100]), (101, [100, 1]), (450, [100, 100, 100, 100, 50])],
)
def test_chunks(count: int, sizes: list[int]) -> None:
    assert CHUNK_ITEMS == 100
    assert [len(c) for c in chunks(list(range(count)))] == sizes


def test_two_marketplaces_double_the_items_and_none_is_refused() -> None:
    products = [facts(STYLE), facts(OTHER)]
    one, _ = expand(products, ["amazon"])
    two, _ = expand(products, ["amazon", "flipkart"])
    assert len(two) == 2 * len(one) == 4
    with pytest.raises(ValueError, match="marketplace"):
        expand(products, [])
