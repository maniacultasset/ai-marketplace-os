"""0047 (v2-4; design V2-W2-0047 2.1): `ListingIssueRepository.acknowledge` without a database.
The allow-list is `monitor` and the two adapter sources (ErrorSource values; never `health`), and
the write is one tenant-scoped, set-once compare-and-set that leaves the status `open`."""

from __future__ import annotations

from typing import Any
from uuid import UUID, uuid4

import pytest
from app.db.guard import TENANT_INFO_KEY, CrossTenantQueryError
from app.repositories.listing_issues import (
    ACKABLE_SOURCES,
    PREVIEW_KEY_LIKE,
    ListingIssueRepository,
)
from mkos_schemas.enums import ErrorSource
from sqlalchemy.dialects import postgresql

TENANT = UUID("11111111-1111-1111-1111-111111111111")
OTHER = UUID("22222222-2222-2222-2222-222222222222")
DIALECT: Any = postgresql.dialect()  # type: ignore[no-untyped-call]


class _Result:
    def scalar_one_or_none(self) -> None:
        return None


class _Session:
    def __init__(self, tenant: UUID = TENANT) -> None:
        self.info: dict[str, Any] = {TENANT_INFO_KEY: tenant}
        self.executed: list[Any] = []

    async def execute(self, stmt: Any, **_kw: Any) -> _Result:
        self.executed.append(stmt)
        return _Result()


def _sql(stmt: Any) -> tuple[str, dict[str, Any]]:
    compiled = stmt.compile(dialect=DIALECT)
    return str(compiled), dict(compiled.params)


def test_ackable_sources_are_monitor_and_the_adapters() -> None:
    assert {
        ErrorSource.MONITOR.value,
        ErrorSource.AMAZON_ADAPTER.value,
        ErrorSource.FLIPKART_ADAPTER.value,
    } == ACKABLE_SOURCES
    assert ErrorSource.HEALTH.value not in ACKABLE_SOURCES
    assert {s.value for s in ErrorSource} >= ACKABLE_SOURCES


async def test_acknowledge_is_a_tenant_scoped_set_once_compare_and_set() -> None:
    session = _Session()
    issue, user = uuid4(), uuid4()
    repo = ListingIssueRepository(session, TENANT)  # type: ignore[arg-type]
    assert await repo.acknowledge(issue, user) is None
    update, current = session.executed
    text, params = _sql(update)
    assert text.startswith("UPDATE listing_issues SET acknowledged_at=now(), ")
    assert "acknowledged_by_user_id=" in text
    assert "listing_issues.tenant_id = " in text
    assert "listing_issues.status = " in text and "open" in params.values()
    assert "listing_issues.acknowledged_at IS NULL" in text
    # once per raise: a re-raised monitor row may be acknowledged again
    assert "listing_issues.last_seen_at > listing_issues.acknowledged_at" in text
    assert "listing_issues.source IN (" in text
    # never a dry run's row (a pre-check finding, not a live alert)
    assert "listing_issues.dedupe_key NOT LIKE " in text and PREVIEW_KEY_LIKE in params.values()
    assert "status=" not in text.split(" WHERE ")[0]  # the status never moves
    scalars = [v for v in params.values() if not isinstance(v, list)]
    lists = [v for v in params.values() if isinstance(v, list)]  # the expanding IN bind
    assert {TENANT, issue, user, PREVIEW_KEY_LIKE, "monitor"} <= set(scalars)
    assert lists == [sorted(ACKABLE_SOURCES)]
    # 0 rows: the row is read back as it is, in the tenant
    read, read_params = _sql(current)
    assert read.startswith("SELECT ") and "listing_issues.tenant_id = " in read
    assert TENANT in read_params.values() and issue in read_params.values()


async def test_acknowledge_refuses_another_tenants_unit_of_work() -> None:
    session = _Session(OTHER)
    repo = ListingIssueRepository(session, TENANT)  # type: ignore[arg-type]
    with pytest.raises(CrossTenantQueryError):
        await repo.acknowledge(uuid4(), uuid4())
    assert session.executed == []


def test_only_the_monitor_row_can_be_re_raised() -> None:
    """The repository's re-acknowledge rule and the derived `reraised` agree: the adapter
    sources repeat on every sync, so only `monitor` is re-raisable."""
    from app.repositories.listing_issues import RERAISABLE_SOURCE
    from app.services.monitoring.lifecycle import REPEATING_SOURCES

    assert {RERAISABLE_SOURCE} == ACKABLE_SOURCES - REPEATING_SOURCES
