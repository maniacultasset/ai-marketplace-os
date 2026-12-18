"""[DB] W3 SPEND-02: `spend_by_tag` on real rows (run in the W3 Docker batch).

- A NULL tag is kept as the line `None`, never dropped or merged into a value.
- For each tag the lines (the folded one included) sum to the range's whole recorded spend, the
  same total as `spend_by_day`'s two parts.
- Another tenant's runs are absent.
- `sku`: past `SPEND_SKU_LIMIT` the lowest SKUs fold into `other` (with their count); the
  untagged line does not use up a place; a real SKU called "other" stays a line.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import TYPE_CHECKING

import pytest

from .ai_spend_support import run
from .conftest import LOCAL_HOSTS
from .jobs_support import JobWorld, jobs_db

if TYPE_CHECKING:
    from app.repositories.budget import SpendTag, TagSpend

pytestmark = pytest.mark.allow_hosts(LOCAL_HOSTS)
__all__ = ["jobs_db"]

NOON = datetime(2026, 12, 14, 12, 0, tzinfo=UTC)
START, END = (NOON - timedelta(days=6)).date(), NOON.date()


def _tagged_world(jobs_db: JobWorld) -> tuple[uuid.UUID, uuid.UUID]:
    conn = jobs_db.conn
    acme, bharat = jobs_db.tenant("acme"), jobs_db.tenant("bharat")
    run(conn, acme, "0.300", NOON, feature="creation", marketplace="amazon", sku="KTEST-1")
    run(conn, acme, "0.100", NOON, feature="creation", marketplace="flipkart", sku="KTEST-2")
    run(conn, acme, "0.020", NOON, agent="health", feature="health_scan", marketplace="amazon")
    run(conn, acme, "0.005", NOON)  # untagged: no feature, marketplace or sku
    run(conn, acme, "0.007", NOON - timedelta(days=2), feature="bulk", sku="other")
    run(conn, acme, "9.000", NOON - timedelta(days=8), feature="fix")  # before the range
    run(conn, bharat, "5.000", NOON, feature="fix", marketplace="myntra", sku="KTEST-1")
    return acme, bharat


async def _by(tenant: uuid.UUID, tag: SpendTag) -> TagSpend:
    from app.repositories.uow import tenant_uow

    async with tenant_uow(tenant) as uow:
        return await uow.budget.spend_by_tag(tag, START, END)


async def test_null_is_kept_and_lines_are_ordered(jobs_db: JobWorld) -> None:
    from app.repositories.budget import TagSpend, TagSpendRow

    acme, _ = _tagged_world(jobs_db)
    assert await _by(acme, "feature") == TagSpend(
        [
            TagSpendRow("creation", Decimal("0.400000"), 2),
            TagSpendRow("health_scan", Decimal("0.020000"), 1),
            TagSpendRow("bulk", Decimal("0.007000"), 1),
            TagSpendRow(None, Decimal("0.005000"), 1),
        ],
        None,
    )
    assert await _by(acme, "marketplace") == TagSpend(
        [
            TagSpendRow("amazon", Decimal("0.320000"), 2),
            TagSpendRow("flipkart", Decimal("0.100000"), 1),
            TagSpendRow(None, Decimal("0.012000"), 2),
        ],
        None,
    )
    assert await _by(acme, "sku") == TagSpend(
        [
            TagSpendRow("KTEST-1", Decimal("0.300000"), 1),
            TagSpendRow("KTEST-2", Decimal("0.100000"), 1),
            TagSpendRow(None, Decimal("0.025000"), 2),
            TagSpendRow("other", Decimal("0.007000"), 1),
        ],
        None,
    )


async def test_every_tag_sums_to_the_days_total(jobs_db: JobWorld) -> None:
    from app.repositories.uow import tenant_uow

    acme, _ = _tagged_world(jobs_db)
    async with tenant_uow(acme) as uow:
        days = await uow.budget.spend_by_day(START, END)
        whole = sum((d.drafting_spent + d.scan_spent for d in days), Decimal("0"))
        assert whole == Decimal("0.432")
        tags: tuple[SpendTag, ...] = ("feature", "marketplace", "sku")
        for tag in tags:
            assert (await uow.budget.spend_by_tag(tag, START, END)).spent == whole, tag


async def test_another_tenant_is_absent(jobs_db: JobWorld) -> None:
    from app.repositories.budget import TagSpend, TagSpendRow

    acme, bharat = _tagged_world(jobs_db)
    assert await _by(bharat, "marketplace") == TagSpend(
        [TagSpendRow("myntra", Decimal("5.000000"), 1)], None
    )
    acme_feature = await _by(acme, "feature")
    assert "fix" not in {row.key for row in acme_feature.rows}


async def test_skus_past_the_limit_fold_into_other(jobs_db: JobWorld) -> None:
    from app.core.spend_view import SPEND_SKU_LIMIT
    from app.repositories.budget import FoldedSpend

    conn = jobs_db.conn
    acme = jobs_db.tenant("acme")
    extra = 3
    # SKU-000 spends most; the last `extra` SKUs are the smallest and fold
    for i in range(SPEND_SKU_LIMIT + extra):
        cost = Decimal("1.000") - Decimal(i) / Decimal(1000)
        run(conn, acme, str(cost), NOON, sku=f"SKU-{i:03d}")
    run(conn, acme, "0.001", NOON)  # untagged, smaller than every SKU: still its own line
    run(conn, acme, "0.002", NOON, sku="other")  # a real SKU named "other", small: it folds
    got = await _by(acme, "sku")
    keys = [row.key for row in got.rows]
    assert keys == [f"SKU-{i:03d}" for i in range(SPEND_SKU_LIMIT)] + [None]
    past = range(SPEND_SKU_LIMIT, SPEND_SKU_LIMIT + extra)
    folded = [Decimal("1.000") - Decimal(i) / Decimal(1000) for i in past]
    assert got.other == FoldedSpend(extra + 1, sum(folded, Decimal("0.002")), extra + 1)
