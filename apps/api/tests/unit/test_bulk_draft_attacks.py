"""v2-2 tester attacks (AC2, AC3): item expansion invariants under random catalogues, and a
resumed driver attempt with room left sending only what an earlier attempt did not."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime
from typing import Any

from app.repositories.listings import ListingFacts
from app.services.bulk_draft.driver import drive
from app.services.bulk_draft.items import CHUNK_ITEMS, ProductFacts, chunks, expand
from hypothesis import given, settings
from hypothesis import strategies as st
from tests.unit.test_bulk_draft_loop import BATCH, CTX, OPERATOR, World, items, world  # noqa: F401

NOW = datetime(2026, 12, 5, tzinfo=UTC)
MARKETS = st.lists(st.sampled_from(["amazon", "flipkart"]), min_size=1, max_size=4)


@st.composite
def catalogues(draw: Any) -> list[ProductFacts]:
    """Styles and variants; some styles archived; some variants whose style is not in the read."""
    n_styles = draw(st.integers(1, 12))
    styles = [uuid.UUID(int=1000 + k) for k in range(n_styles)]
    out: list[ProductFacts] = []
    for sid in styles:
        if draw(st.booleans()):
            out.append(ProductFacts(sid, None, NOW if draw(st.booleans()) else None, "kurta"))
        for v in range(draw(st.integers(0, 3))):
            vid = uuid.uuid5(sid, str(v))
            out.append(ProductFacts(vid, sid, NOW if draw(st.booleans()) else None, "kurta"))
    shuffled: list[ProductFacts] = draw(st.permutations(out))
    return shuffled


@settings(max_examples=200, deadline=None)
@given(catalogues(), MARKETS)
def test_expand_invariants(products: list[ProductFacts], markets: list[str]) -> None:
    got, skipped = expand(products, markets)
    unique_markets = set(markets)
    by_id = {p.id: p for p in products}
    styles = {p.parent_product_id or p.id for p in products}
    archived = {s for s in styles if s in by_id and by_id[s].archived_at is not None}
    # one item per live style and marketplace, no duplicates, never a variant id
    assert len(got) == len(set(got))
    assert {(i.product_id, i.marketplace) for i in got} == {
        (s, m) for s in styles - archived for m in unique_markets
    }
    assert all(
        by_id.get(i.product_id) is None or by_id[i.product_id].parent_product_id is None
        for i in got
    )
    assert got == sorted(got)
    assert skipped.get("archived", 0) == len(archived) * len(unique_markets)
    # chunks cover the list in order, each at most CHUNK_ITEMS
    parts = list(chunks(got))
    assert [x for part in parts for x in part] == got
    assert all(1 <= len(part) <= CHUNK_ITEMS for part in parts)


async def test_resumed_attempt_with_room_sends_only_the_rest(world: World) -> None:  # noqa: F811
    run = items(300)
    for item in run[:200]:  # an earlier attempt sent chunks 0 and 1
        listing = uuid.uuid4()
        world.listings[(item.product_id, item.marketplace)] = ListingFacts(
            listing, "generating", False, False
        )
        world.sent.add(listing)
    tally = await drive(CTX, OPERATOR, BATCH, run)
    assert [len(r) for r in world.sent_requests] == [100]
    assert {g.product_id for g in world.sent_requests[0]} == {i.product_id for i in run[200:]}
    assert tally.sent_now == 100 and tally.not_sent == 0 and not tally.skipped
    assert world.results[-1]["sent"] == 300 and world.results[-1]["progress_pct"] == 100
