"""W3CA-28 (v2-6 T27; Q13): the competitor refresh request without a database.

- 404 for a missing listing, 422 for a listing not on Amazon, 409 `AUTH_EXPIRED` for no active
  Amazon account (the listing's own account, else the tenant's), all before any lock.
- The tenant lock comes before the listing lock, and both before every read that counts.
- A live refresh is returned as it is (202), never a second job.
- A success within 6 h is 429 with the seconds left; a failure or a stop within 15 min is 429;
  past both windows the request is admitted.
- The tenant's 3rd live refresh is the last: at 3 live the request is 429.
- Admitted: one `bulk_import` job about `competitor_refresh` (entity = the listing, no
  `listing_id` on the job), the payload the refresh body takes, and one audit row.
- The SQL of the two new job reads (the failure cooldown and the tenant count).
The DB suite (`tests/integration/test_competitor_refresh_request_db.py`) proves the locks and the
429/202 answers against Postgres."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any, get_args
from unittest.mock import AsyncMock, Mock

import pytest
from app.core.errors import ConflictError, InputError, LimitError, NotFoundError
from app.core.rbac import Principal
from app.db.guard import TENANT_INFO_KEY
from app.repositories.jobs import JobRunRepository
from app.services.market_data import competitors as svc
from app.workers.market_data import Stopped
from app.workers.payloads import CompetitorRefreshPayload
from app.workers.policy import COMPETITOR_REFRESH_ENTITY
from mkos_schemas.codes import ErrorCode
from mkos_schemas.enums import JobKind
from sqlalchemy.dialects import postgresql

TENANT = uuid.UUID(int=1)
PRINCIPAL = Principal(uuid.UUID(int=2), TENANT, "operator", "o@acme.test", "jti")
LISTING = uuid.UUID(int=10)
ACCOUNT = uuid.UUID(int=20)
NOW = datetime(2026, 12, 18, 12, 0, tzinfo=UTC)
DIALECT: Any = postgresql.dialect()  # type: ignore[no-untyped-call]


def _uow(
    *,
    listing: Any = "amazon",
    account: Any = "active",
    tenant_account: uuid.UUID | None = ACCOUNT,
    live: Any = None,
    succeeded: datetime | None = None,
    ended: datetime | None = None,
    live_count: int = 0,
    created: bool = True,
) -> Any:
    order: list[str] = []
    if listing == "amazon":
        listing = SimpleNamespace(id=LISTING, marketplace="amazon", marketplace_account_id=ACCOUNT)
    if account == "active":
        account = SimpleNamespace(id=ACCOUNT, marketplace="amazon", status="active")

    def track(name: str, value: Any) -> AsyncMock:
        async def run(*_a: Any, **_k: Any) -> Any:
            order.append(name)
            return value

        return AsyncMock(side_effect=run)

    job = SimpleNamespace(id=uuid.UUID(int=99), status="queued")
    job_runs = SimpleNamespace(
        lock_entity=AsyncMock(side_effect=lambda name: order.append(f"lock {name}")),
        live_for_entity=track("live", live),
        last_succeeded_at=track("succeeded", succeeded),
        last_unsuccessful_at=track("ended", ended),
        count_live_entity_type=track("count", live_count),
        enqueue=track("enqueue", SimpleNamespace(job=job, created=created)),
    )
    return SimpleNamespace(
        session=Mock(),
        order=order,
        listings=SimpleNamespace(get=AsyncMock(return_value=listing)),
        marketplace_accounts=SimpleNamespace(
            active_by_id=AsyncMock(return_value=account),
            active_for_publish=AsyncMock(return_value=tenant_account),
        ),
        job_runs=job_runs,
    )


@pytest.fixture
def audit(monkeypatch: pytest.MonkeyPatch) -> AsyncMock:
    write = AsyncMock()
    monkeypatch.setattr(svc, "AuditRepository", lambda _s: SimpleNamespace(write=write))
    return write


async def _admit(uow: Any) -> tuple[int, dict[str, Any]]:
    return await svc.admit_refresh(uow, PRINCIPAL, LISTING, "k-1", now=NOW)


def test_the_values_are_the_q13_defaults() -> None:
    assert svc.COMPETITOR_REFRESH_COOLDOWN_S == 6 * 3600
    assert svc.COMPETITOR_REFRESH_FAIL_COOLDOWN_S == 900
    assert svc.MARKET_JOBS_LIVE_PER_TENANT == 3


def test_the_entity_and_stops_match_the_refresh_body() -> None:
    assert svc.COMPETITOR_REFRESH_ENTITY == COMPETITOR_REFRESH_ENTITY
    assert set(svc.REFRESH_STOPS) == set(get_args(Stopped))


async def test_missing_listing_is_404(audit: AsyncMock) -> None:
    uow = _uow(listing=None)
    with pytest.raises(NotFoundError):
        await _admit(uow)
    assert uow.order == []


async def test_a_flipkart_listing_is_422(audit: AsyncMock) -> None:
    uow = _uow(listing=SimpleNamespace(id=LISTING, marketplace="flipkart"))
    with pytest.raises(InputError) as caught:
        await _admit(uow)
    assert caught.value.code is ErrorCode.VALIDATION_FAILED
    assert uow.order == []


@pytest.mark.parametrize(
    "account",
    [
        None,
        SimpleNamespace(id=ACCOUNT, marketplace="amazon", status="needs_reconnect"),
        SimpleNamespace(id=ACCOUNT, marketplace="amazon", status="revoked"),
    ],
)
async def test_an_account_that_is_not_active_is_409(audit: AsyncMock, account: Any) -> None:
    uow = _uow(account=account)
    with pytest.raises(ConflictError) as caught:
        await _admit(uow)
    assert caught.value.code is ErrorCode.AUTH_EXPIRED
    assert uow.order == []


async def test_a_draft_uses_the_tenants_active_amazon_account(audit: AsyncMock) -> None:
    draft = SimpleNamespace(id=LISTING, marketplace="amazon", marketplace_account_id=None)
    uow = _uow(listing=draft)
    await _admit(uow)
    uow.marketplace_accounts.active_for_publish.assert_awaited_once_with("amazon")
    spec = uow.job_runs.enqueue.await_args.args[0]
    assert spec.payload["marketplace_account_id"] == str(ACCOUNT)


async def test_a_draft_with_no_active_amazon_account_is_409(audit: AsyncMock) -> None:
    draft = SimpleNamespace(id=LISTING, marketplace="amazon", marketplace_account_id=None)
    uow = _uow(listing=draft, tenant_account=None)
    with pytest.raises(ConflictError) as caught:
        await _admit(uow)
    assert caught.value.code is ErrorCode.AUTH_EXPIRED


async def test_the_tenant_lock_comes_first(audit: AsyncMock) -> None:
    uow = _uow()
    await _admit(uow)
    assert uow.order == [
        f"lock market_jobs:{TENANT}",
        f"lock competitor_refresh:{LISTING}",
        "live",
        "succeeded",
        "ended",
        "count",
        "enqueue",
    ]


async def test_a_live_refresh_is_returned(audit: AsyncMock) -> None:
    live = SimpleNamespace(id=uuid.UUID(int=55), status="running")
    uow = _uow(live=live)
    status, body = await _admit(uow)
    assert (status, body["job_id"], body["status"]) == (202, str(live.id), "running")
    uow.job_runs.enqueue.assert_not_awaited()
    audit.assert_not_awaited()


async def test_a_success_one_hour_ago_is_429_for_about_five_hours(audit: AsyncMock) -> None:
    uow = _uow(succeeded=NOW - timedelta(hours=1))
    with pytest.raises(LimitError) as caught:
        await _admit(uow)
    assert caught.value.code is ErrorCode.RATE_LIMITED
    assert caught.value.limit == svc.COOLDOWN_LIMIT
    assert caught.value.retry_after_s == 5 * 3600 + 1
    uow.job_runs.enqueue.assert_not_awaited()


async def test_a_success_past_six_hours_is_admitted(audit: AsyncMock) -> None:
    uow = _uow(succeeded=NOW - timedelta(hours=6))
    status, _ = await _admit(uow)
    assert status == 202
    uow.job_runs.enqueue.assert_awaited_once()


async def test_the_success_read_leaves_out_the_stops(audit: AsyncMock) -> None:
    uow = _uow()
    await _admit(uow)
    kwargs = uow.job_runs.last_succeeded_at.await_args.kwargs
    assert kwargs["free_stops"] == svc.REFRESH_STOPS
    assert uow.job_runs.last_unsuccessful_at.await_args.kwargs["stops"] == svc.REFRESH_STOPS


async def test_an_incomplete_refresh_starts_only_the_short_wait(audit: AsyncMock) -> None:
    uow = _uow()
    await _admit(uow)
    kwargs = uow.job_runs.last_succeeded_at.await_args.kwargs
    assert kwargs["free_results"] == svc.INCOMPLETE_RESULTS
    assert uow.job_runs.last_unsuccessful_at.await_args.kwargs["results"] == svc.INCOMPLETE_RESULTS


async def test_the_sql_of_an_incomplete_refresh() -> None:
    session = _Session()
    repo = JobRunRepository(session, TENANT)  # type: ignore[arg-type]
    args = (JobKind.BULK_IMPORT, COMPETITOR_REFRESH_ENTITY, LISTING)
    await repo.last_succeeded_at(*args, free_results=svc.INCOMPLETE_RESULTS)
    await repo.last_unsuccessful_at(*args, results=svc.INCOMPLETE_RESULTS)
    whole, short = (_sql(s) for s in session.statements)
    assert "coalesce((job_runs.result_json ->> 'partial'), '') NOT IN ('true')" in whole
    assert "coalesce((job_runs.result_json ->> 'pricing'), '') NOT IN ('role_missing')" in whole
    assert "(job_runs.result_json ->> 'partial') IN ('true')" in short
    assert "(job_runs.result_json ->> 'pricing') IN ('role_missing')" in short


async def test_a_failure_ten_minutes_ago_is_429(audit: AsyncMock) -> None:
    uow = _uow(ended=NOW - timedelta(minutes=10))
    with pytest.raises(LimitError) as caught:
        await _admit(uow)
    assert caught.value.limit == svc.FAIL_COOLDOWN_LIMIT
    assert caught.value.retry_after_s == 5 * 60 + 1


async def test_a_failure_sixteen_minutes_ago_is_admitted(audit: AsyncMock) -> None:
    uow = _uow(ended=NOW - timedelta(minutes=16))
    status, _ = await _admit(uow)
    assert status == 202


@pytest.mark.parametrize(("count", "refused"), [(0, False), (2, False), (3, True), (4, True)])
async def test_the_tenant_cap(audit: AsyncMock, count: int, refused: bool) -> None:
    uow = _uow(live_count=count)
    if refused:
        with pytest.raises(LimitError) as caught:
            await _admit(uow)
        assert caught.value.limit == svc.MARKET_JOBS_LIMIT
        assert caught.value.retry_after_s >= 1
        uow.job_runs.enqueue.assert_not_awaited()
    else:
        assert (await _admit(uow))[0] == 202
    uow.job_runs.count_live_entity_type.assert_awaited_once_with(
        JobKind.BULK_IMPORT, COMPETITOR_REFRESH_ENTITY
    )


async def test_admitted_enqueues_one_job_the_body_accepts(audit: AsyncMock) -> None:
    uow = _uow()
    status, body = await _admit(uow)
    assert status == 202
    assert (body["job_id"], body["status"]) == (str(uuid.UUID(int=99)), "queued")
    assert body["poll_url"] == f"/api/v1/jobs/{uuid.UUID(int=99)}"
    spec = uow.job_runs.enqueue.await_args.args[0]
    assert spec.kind is JobKind.BULK_IMPORT
    assert (spec.entity_type, spec.entity_id) == (COMPETITOR_REFRESH_ENTITY, LISTING)
    assert spec.listing_id is None
    assert spec.http_key == "k-1"
    CompetitorRefreshPayload.model_validate(spec.payload)
    audit.assert_awaited_once()
    written = audit.call_args.kwargs
    assert (written["action"], written["entity_type"]) == (
        "competitor_refresh.requested",
        "listing",
    )


async def test_a_replayed_enqueue_writes_no_second_audit(audit: AsyncMock) -> None:
    await _admit(_uow(created=False))
    audit.assert_not_awaited()


# ---- the two new job reads ----


class _Result:
    def scalar_one_or_none(self) -> Any:
        return None

    def scalar_one(self) -> Any:
        return 0


class _Session:
    def __init__(self) -> None:
        self.info: dict[str, Any] = {TENANT_INFO_KEY: TENANT}
        self.statements: list[Any] = []

    async def execute(self, stmt: Any, *args: Any, **kw: Any) -> _Result:
        self.statements.append(stmt)
        return _Result()


def _sql(stmt: Any) -> str:
    return str(stmt.compile(dialect=DIALECT, compile_kwargs={"literal_binds": True}))


async def test_the_failure_read_counts_failed_and_the_named_stops() -> None:
    session = _Session()
    repo = JobRunRepository(session, TENANT)  # type: ignore[arg-type]
    got = await repo.last_unsuccessful_at(
        JobKind.BULK_IMPORT, COMPETITOR_REFRESH_ENTITY, LISTING, stops=svc.REFRESH_STOPS
    )
    assert got is None
    sql = _sql(session.statements[0])
    assert "job_runs.status IN ('failed', 'dead_letter')" in sql
    assert "job_runs.status = 'succeeded'" in sql
    assert "(job_runs.result_json ->> 'stopped') IN ('no_item', 'switch_off')" in sql
    assert f"job_runs.tenant_id = '{TENANT}'" in sql
    assert "job_runs.entity_type = 'competitor_refresh'" in sql


async def test_without_stops_only_failures_count() -> None:
    session = _Session()
    repo = JobRunRepository(session, TENANT)  # type: ignore[arg-type]
    await repo.last_unsuccessful_at(JobKind.BULK_IMPORT, COMPETITOR_REFRESH_ENTITY, LISTING)
    assert "stopped" not in _sql(session.statements[0])


async def test_the_tenant_count_reads_live_jobs_of_the_entity_type() -> None:
    session = _Session()
    repo = JobRunRepository(session, TENANT)  # type: ignore[arg-type]
    assert await repo.count_live_entity_type(JobKind.BULK_IMPORT, COMPETITOR_REFRESH_ENTITY) == 0
    sql = _sql(session.statements[0])
    assert "count(*)" in sql
    assert "job_runs.status IN ('queued', 'running')" in sql
    assert "job_runs.entity_type = 'competitor_refresh'" in sql
    assert f"job_runs.tenant_id = '{TENANT}'" in sql


# ---- a product with no listing (V2 week 2 T15) ----

PRODUCT = uuid.UUID(int=30)
STYLE = uuid.UUID(int=31)


def _product_uow(
    *, product: Any = "single", mapped: bool = True, live_account: bool = False, **over: Any
) -> Any:
    uow = _uow(**over)
    row = SimpleNamespace(id=PRODUCT, parent_product_id=None, category="tshirts")
    rows: dict[uuid.UUID, Any] = {PRODUCT: row}
    if product == "size":
        rows = {
            PRODUCT: SimpleNamespace(id=PRODUCT, parent_product_id=STYLE, category=None),
            STYLE: SimpleNamespace(id=STYLE, parent_product_id=None, category="tshirts"),
        }
    elif product is None:
        rows = {}
    elif product == "no_category":
        row.category = None
    uow.products = SimpleNamespace(get_by_id=AsyncMock(side_effect=rows.get))
    uow.templates = SimpleNamespace(
        product_type=AsyncMock(return_value="SHIRT" if mapped else None)
    )
    uow.marketplace_accounts.any_live = AsyncMock(return_value=live_account)
    return uow


async def _admit_product(uow: Any) -> tuple[int, dict[str, Any]]:
    return await svc.admit_product_refresh(uow, PRINCIPAL, PRODUCT, "k-1", now=NOW)


async def test_a_product_enqueues_one_job_the_body_accepts(audit: AsyncMock) -> None:
    uow = _product_uow()
    status, body = await _admit_product(uow)
    assert (status, body["job_id"]) == (202, str(uuid.UUID(int=99)))
    spec = uow.job_runs.enqueue.await_args.args[0]
    assert (spec.entity_type, spec.entity_id) == (COMPETITOR_REFRESH_ENTITY, PRODUCT)
    assert spec.listing_id is None and spec.http_key == "k-1"
    # the names the account purge and the job read (0054, `CompetitorRefreshPayload`)
    assert spec.payload == {
        "op": "competitor_refresh",
        "product_id": str(PRODUCT),
        "marketplace_account_id": str(ACCOUNT),
    }
    CompetitorRefreshPayload.model_validate(spec.payload)
    written = audit.call_args.kwargs
    assert (written["entity_type"], written["entity_id"]) == ("product", PRODUCT)


async def test_a_product_takes_the_same_locks_and_reads_in_the_same_order(
    audit: AsyncMock,
) -> None:
    uow = _product_uow()
    await _admit_product(uow)
    assert uow.order == [
        f"lock market_jobs:{TENANT}",
        f"lock competitor_refresh:{PRODUCT}",
        "live",
        "succeeded",
        "ended",
        "count",
        "enqueue",
    ]


async def test_a_size_is_locked_and_queued_as_its_style(audit: AsyncMock) -> None:
    uow = _product_uow(product="size")
    await _admit_product(uow)
    assert f"lock competitor_refresh:{STYLE}" in uow.order
    assert uow.job_runs.enqueue.await_args.args[0].entity_id == STYLE


async def test_an_unknown_or_deleted_product_is_404(audit: AsyncMock) -> None:
    uow = _product_uow(product=None)
    with pytest.raises(NotFoundError):
        await _admit_product(uow)
    assert uow.order == []


@pytest.mark.parametrize(
    ("over", "code"),
    [
        ({"product": "no_category"}, ErrorCode.VALIDATION_FAILED),
        ({"mapped": False}, ErrorCode.CATEGORY_NOT_MAPPED),
    ],
)
async def test_no_amazon_type_is_refused_before_a_job(
    audit: AsyncMock, over: dict[str, Any], code: ErrorCode
) -> None:
    # also before the account: the category is what the seller can fix here
    uow = _product_uow(tenant_account=None, **over)
    with pytest.raises(InputError) as caught:
        await _admit_product(uow)
    assert (caught.value.code, caught.value.field) == (code, "category")
    assert "Choose a" in (caught.value.detail or "")
    assert uow.order == []


@pytest.mark.parametrize(
    ("live", "cause", "words"),
    [
        (False, "not_connected", "Connect Amazon first"),
        (True, "reconnect", "Connect Amazon again"),
    ],
)
async def test_no_readable_account_says_what_to_do(
    audit: AsyncMock, live: bool, cause: str, words: str
) -> None:
    uow = _product_uow(tenant_account=None, live_account=live)
    with pytest.raises(svc.AccountNeededError) as caught:
        await _admit_product(uow)
    assert caught.value.code is ErrorCode.AUTH_EXPIRED
    assert caught.value.loc == ("marketplace_account", cause) and words in caught.value.message
    assert uow.order == []


async def test_the_limits_of_a_product_are_those_of_a_listing(audit: AsyncMock) -> None:
    live = SimpleNamespace(id=uuid.UUID(int=55), status="running")
    assert (await _admit_product(_product_uow(live=live)))[1]["job_id"] == str(live.id)
    for over, limit in (
        ({"succeeded": NOW - timedelta(hours=1)}, svc.COOLDOWN_LIMIT),
        ({"ended": NOW - timedelta(minutes=10)}, svc.FAIL_COOLDOWN_LIMIT),
        ({"live_count": 3}, svc.MARKET_JOBS_LIMIT),
    ):
        uow = _product_uow(**over)
        with pytest.raises(LimitError) as caught:
            await _admit_product(uow)
        assert caught.value.limit == limit
        uow.job_runs.enqueue.assert_not_awaited()


@pytest.mark.parametrize("owners", [{}, {"listing_id": LISTING, "product_id": PRODUCT}])
def test_a_job_names_one_owner(owners: dict[str, uuid.UUID]) -> None:
    payload = {"op": "competitor_refresh", "marketplace_account_id": ACCOUNT, **owners}
    with pytest.raises(ValueError, match="a listing or a product"):
        CompetitorRefreshPayload.model_validate(payload)
