"""[DB] W3 SPEND-04/05: `get_ai_spend` on a real database (run in the W3 Docker batch).

- Every read runs in one transaction that is REPEATABLE READ (one snapshot) and READ ONLY: the
  snapshot is asked for before the transaction's first statement, which PostgreSQL requires.
- The body validates as `AiSpendOut`; each breakdown sums to the days' total; `brand` is the
  drafting day of `tenant_state`, `scans` the scan day; `total` = brand + scans.
- Off for the tenant: `AiSpendOff` and no analytics slot taken.
"""

from __future__ import annotations

import uuid
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any

import pytest

from .ai_spend_support import generate_job, run, scan_job
from .conftest import LOCAL_HOSTS
from .jobs_support import JobWorld, jobs_db

pytestmark = pytest.mark.allow_hosts(LOCAL_HOSTS)
__all__ = ["jobs_db"]

NOW = datetime.now(UTC).replace(microsecond=0)
EARLY = datetime.combine(NOW.date(), datetime.min.time(), tzinfo=UTC) + timedelta(seconds=1)


@pytest.fixture
def spend_on(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    from app.core.config import get_settings

    monkeypatch.setenv("AI_SPEND_VIEW_ENABLED", "on")
    get_settings.cache_clear()
    yield
    get_settings.cache_clear()


def _seed(jobs_db: JobWorld) -> uuid.UUID:
    conn = jobs_db.conn
    acme = jobs_db.tenant("acme")
    scan = scan_job(conn, acme, at=EARLY, reason="monitor")
    gen = generate_job(conn, acme, at=EARLY)
    run(conn, acme, "0.010", EARLY, job=scan, agent="health", feature="health_scan", sku="S-1")
    run(conn, acme, "0.100", EARLY, job=gen, feature="creation", marketplace="amazon", sku="S-1")
    run(conn, acme, "0.003", EARLY, job=gen, agent="health", feature="creation")
    run(conn, acme, "0.200", EARLY - timedelta(days=2), marketplace="flipkart")
    run(conn, jobs_db.tenant("bharat"), "7.000", EARLY, feature="fix")
    return acme


async def test_one_snapshot_and_a_valid_body(
    jobs_db: JobWorld, spend_on: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    from app.api.v1.schemas.analytics import AiSpendOut
    from app.repositories.uow import tenant_uow
    from app.services import ai_spend
    from sqlalchemy import text

    acme = _seed(jobs_db)
    seen: list[tuple[Any, ...]] = []
    original = ai_spend.read_range

    async def spying(uow: Any, period: Any) -> Any:
        row = (
            await uow.session.execute(
                text(
                    "SELECT current_setting('transaction_isolation'),"
                    " current_setting('transaction_read_only')"
                )
            )
        ).one()
        seen.append(tuple(row))
        return await original(uow, period)

    monkeypatch.setattr(ai_spend, "read_range", spying)
    monkeypatch.setattr(ai_spend, "utc_now", lambda: NOW)
    body = await ai_spend.get_ai_spend(acme, None, None, None)
    assert seen and seen[0][:2] == ("repeatable read", "on")

    out = AiSpendOut.model_validate(body)
    whole = sum(
        (Decimal(d.drafting_spent_usd) + Decimal(d.scan_spent_usd) for d in out.days), Decimal(0)
    )
    assert whole == Decimal("0.313")
    for rows in (out.by_feature, out.by_marketplace):
        assert sum((Decimal(r.spent_usd) for r in rows), Decimal(0)) == whole
    skus = sum((Decimal(r.spent_usd) for r in out.by_sku.rows), Decimal(0))
    assert skus == whole and out.by_sku.other is None
    assert "fix" not in {r.feature for r in out.by_feature}  # bharat's run

    async with tenant_uow(acme) as uow:
        state = await uow.budget.tenant_state(NOW.date(), default_cap=Decimal("3"))
        scans = await uow.budget.health_scan_spend(NOW.date())
    assert Decimal(out.brand.used_usd) == state.used
    assert Decimal(out.brand.spent_usd or "0") == state.spent == Decimal("0.103")
    assert Decimal(out.scans.used_usd) == scans == Decimal("0.010")
    assert Decimal(out.total.used_usd) == state.used + scans
    today = out.days[-1]
    assert (Decimal(today.drafting_spent_usd), Decimal(today.scan_spent_usd)) == (
        Decimal("0.103"),
        Decimal("0.010"),
    )


async def test_off_takes_no_slot(jobs_db: JobWorld, monkeypatch: pytest.MonkeyPatch) -> None:
    from app.core.config import get_settings
    from app.services import ai_spend

    acme = _seed(jobs_db)
    monkeypatch.setenv("AI_SPEND_VIEW_ENABLED", "off")
    get_settings.cache_clear()
    try:
        with pytest.raises(ai_spend.AiSpendOff):
            await ai_spend.get_ai_spend(acme, None, None, None)
    finally:
        get_settings.cache_clear()
    rows = jobs_db.conn.execute(
        "SELECT count(*) FROM rate_limit_counters WHERE bucket_key = %s", [f"an:{acme}"]
    ).fetchone()
    assert rows is not None and rows[0] == 0
