"""One refused read says nothing about a seller's account. Two that the marketplace refused at
least an hour apart, with nothing in between that may have been answered, ask the seller to connect
again (one task) and tell us (one alert). The account itself stays as it is: no refused read starts
the clock that deletes an account's data."""

from __future__ import annotations

import uuid
from collections.abc import Callable
from typing import Any

import httpx
import pytest
from app.adapters.base import PermissionDenied, marketplace_failure
from app.repositories.uow import tenant_uow
from mkos_schemas.codes import ErrorCode
from tests.conftest import LogCapture

from . import factories as f
from .conftest import LOCAL_HOSTS
from .publish_support import PubWorld, approved, pub, publish_and_run, run_job
from .test_catalog_import import Reader, enqueue, import_on, no_poll_wait, skus, use
from .test_status_sync_job import _sync

pytestmark = pytest.mark.allow_hosts(LOCAL_HOSTS)
__all__ = ["import_on", "no_poll_wait", "pub"]
REFUSED = "ACCOUNT_PERMISSION_DENIED"


def _denied(*_a: Any, **_k: Any) -> Any:
    raise PermissionDenied(marketplace_failure("amazon", ErrorCode.ACCOUNT_PERMISSION_DENIED, "no"))


async def _session(pub: PubWorld) -> None:
    """The row a marketplace session writes before its first call (`app.workers.adapters`), under
    the request id of the job that opened it."""
    async with tenant_uow(pub.world.tenant("acme")) as uow:
        await uow.audit.write(
            tenant_id=pub.world.tenant("acme"),
            actor_type="system",
            actor_user_id=None,
            action="marketplace_account.credential_used",
            entity_type="marketplace_account",
            entity_id=_account(pub),
            reason="marketplace_call",
        )


@pytest.fixture
def amazon(pub: PubWorld, monkeypatch: pytest.MonkeyPatch) -> dict[str, bool]:
    """`refuse`: is every listing read refused for the account now?"""
    state = {"refuse": False}
    real = pub.fake.get_listing

    async def get_listing(*args: Any, **kwargs: Any) -> Any:
        await _session(pub)
        return _denied() if state["refuse"] else await real(*args, **kwargs)

    monkeypatch.setattr(pub.fake, "get_listing", get_listing)
    return state


async def _two(
    api: httpx.AsyncClient, pub: PubWorld, amazon: dict[str, bool]
) -> tuple[uuid.UUID, uuid.UUID]:
    """Two published listings of one account, everything they did hours old; from here on every
    read is refused."""
    made = [await approved(pub, sku=sku) for sku in ("KURTA-001", "KURTA-002")]
    for one in made:
        await publish_and_run(api, pub, one)
    _later(pub, 300)
    amazon["refuse"] = True
    return made[0].listing_id, made[1].listing_id


def _later(pub: PubWorld, minutes: float) -> None:
    """`minutes` pass: what is stored so far gets that much older."""
    with pub.conn.transaction():
        pub.conn.execute("SET LOCAL session_replication_role = replica")
        pub.conn.execute(
            "UPDATE job_runs SET queued_at = queued_at - make_interval(mins => %(m)s), "
            "started_at = started_at - make_interval(mins => %(m)s), "
            "finished_at = finished_at - make_interval(mins => %(m)s)",
            {"m": minutes},
        )
        pub.conn.execute(
            "UPDATE audit_log SET occurred_at = occurred_at - make_interval(mins => %s)", [minutes]
        )


def _account(pub: PubWorld) -> uuid.UUID:
    return pub.accounts["acme"]


def _row(pub: PubWorld) -> Any:
    return pub.scalar(
        "SELECT to_jsonb(a) FROM marketplace_accounts a WHERE id = %s", [_account(pub)]
    )


def _tasks(pub: PubWorld) -> list[tuple[Any, ...]]:
    return pub.rows(
        "SELECT kind, status FROM human_tasks WHERE marketplace_account_id = %s "
        "AND kind = 'reconnect_account'",
        [_account(pub)],
    )


def _alerts(capture: LogCapture) -> list[dict[str, Any]]:
    return [line for line in capture.lines() if line["message"] == "alert.token_refresh_failed"]


async def test_two_refused_reads_an_hour_apart_ask_for_one_reconnect(
    api: httpx.AsyncClient,
    pub: PubWorld,
    amazon: dict[str, bool],
    log_lines: Callable[..., LogCapture],
) -> None:
    one, two = await _two(api, pub, amazon)
    before = _row(pub)
    capture = log_lines()
    job = await _sync(pub, one)
    stored = pub.job(job)
    assert (stored["status"], stored["error_code"]) == ("failed", REFUSED)
    assert _tasks(pub) == [] and _alerts(capture) == []  # one refusal says nothing
    _later(pub, 61)
    await _sync(pub, two)
    assert _tasks(pub) == [("reconnect_account", "open")]
    (alert,) = _alerts(capture)
    assert (alert["account_id"], alert["error_code"]) == (str(_account(pub)), REFUSED)
    _later(pub, 61)
    await _sync(pub, one)
    assert len(_tasks(pub)) == 1 and len(_alerts(capture)) == 1
    assert _row(pub) == before  # still active: nothing counts down to a delete


async def test_a_refused_read_keeps_the_listing_and_its_next_look(
    api: httpx.AsyncClient, pub: PubWorld, amazon: dict[str, bool]
) -> None:
    one, _ = await _two(api, pub, amazon)
    before = pub.listing(one)
    await _sync(pub, one)
    after = pub.listing(one)
    assert after["next_sync_at"] is not None
    for name in ("status", "status_reason", "marketplace_state"):
        assert after[name] == before[name], name


async def test_two_refusals_of_one_listing_say_nothing_of_the_account(
    api: httpx.AsyncClient, pub: PubWorld, amazon: dict[str, bool]
) -> None:
    one, _ = await _two(api, pub, amazon)
    await _sync(pub, one)
    _later(pub, 61)
    await _sync(pub, one)
    assert _tasks(pub) == []


async def test_two_refusals_within_the_hour_say_nothing(
    api: httpx.AsyncClient, pub: PubWorld, amazon: dict[str, bool]
) -> None:
    one, two = await _two(api, pub, amazon)
    await _sync(pub, one)
    _later(pub, 58)
    await _sync(pub, two)
    assert _tasks(pub) == []


async def test_a_good_read_in_between_starts_again(
    api: httpx.AsyncClient, pub: PubWorld, amazon: dict[str, bool]
) -> None:
    one, two = await _two(api, pub, amazon)
    await _sync(pub, one)
    _later(pub, 40)
    amazon["refuse"] = False
    await _sync(pub, two)
    _later(pub, 40)
    amazon["refuse"] = True
    await _sync(pub, two)
    assert _tasks(pub) == []
    _later(pub, 61)
    await _sync(pub, one)  # counted from the first refusal after the good read
    assert len(_tasks(pub)) == 1


def _job(pub: PubWorld, **over: Any) -> None:
    values: dict[str, Any] = {
        "tenant_id": pub.world.tenant("acme"),
        "kind": "bulk_import",
        "entity_type": "competitor_refresh",
        "entity_id": uuid.uuid4(),
        "attempt": 1,
        "payload_json": {},
        "correlation_id": uuid.uuid4(),
        **over,
    }
    f.insert(pub.conn, "job_runs", **values)


def _audit(pub: PubWorld, action: str, reason: str | None = None) -> None:
    pub.conn.execute(
        "SELECT public.audit(%s, 'system', NULL, %s, 'marketplace_account', %s, NULL, NULL, %s, "
        "%s, NULL, NULL, NULL)",
        [pub.world.tenant("acme"), action, _account(pub), reason, str(uuid.uuid4())],
    )


@pytest.mark.parametrize(
    ("between", "asked"),
    [
        ("running", False),  # a job at work now may have had an answer
        ("other_job", False),
        ("connected_again", False),
        ("one_off", False),  # a staff command leaves only its audit row
        ("token_renewed", True),  # the login service is not the seller account
        ("skipped", True),  # nothing was read
        ("fresh_scan", False),  # a check a person starts reads the listing first
        ("stored_scan", True),  # any other check reads what is stored
    ],
)
async def test_what_may_have_been_answered_in_between(
    api: httpx.AsyncClient, pub: PubWorld, amazon: dict[str, bool], between: str, asked: bool
) -> None:
    from datetime import UTC, datetime

    one, two = await _two(api, pub, amazon)
    await _sync(pub, one)
    now = datetime.now(UTC)
    if between == "running":
        _job(pub, status="running", started_at=now, lease_expires_at=now)
    elif between == "other_job":
        _job(pub, status="succeeded", started_at=now, finished_at=now)
    elif between == "skipped":
        done = {"skipped": True}
        _job(pub, status="succeeded", started_at=now, finished_at=now, result_json=done)
    elif between in ("fresh_scan", "stored_scan"):
        _job(
            pub,
            kind="health_scan",
            entity_type="health_scan",
            payload_json={"reason": "manual" if between == "fresh_scan" else "monitor"},
            status="succeeded",
            started_at=now,
            finished_at=now,
        )
    elif between == "connected_again":
        _audit(pub, "marketplace_account.reconnected")
    elif between == "one_off":
        _audit(pub, "marketplace_account.credential_used", "marketplace_call")
    else:
        _audit(pub, "marketplace_account.credential_used", "token_refresh")
    _later(pub, 61)
    await _sync(pub, two)
    assert bool(_tasks(pub)) is asked


async def test_an_answer_for_another_size_is_no_refusal_of_the_account(
    api: httpx.AsyncClient, pub: PubWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The first size is read, the second is refused: tried again, as any failed read."""
    from app.workers.errors import RetryLater

    made = await approved(pub, sku="KURTA-FAM-01")
    await publish_and_run(api, pub, made)
    real, asked = pub.fake.get_listing, []

    async def second_refused(*args: Any, **kwargs: Any) -> Any:
        asked.append(args)
        return await real(*args, **kwargs) if len(asked) == 1 else _denied()

    monkeypatch.setattr(pub.fake, "get_listing", second_refused)
    with pytest.raises(RetryLater):
        await _sync(pub, made.listing_id)
    assert len(asked) == 2


async def test_a_refusal_while_the_token_is_not_renewed_is_no_refusal_of_the_account(
    api: httpx.AsyncClient, pub: PubWorld, amazon: dict[str, bool]
) -> None:
    """The last renewal of the token failed (our app was refused, or no answer came): the reads
    are tried again, as any failed read, and the seller is asked nothing."""
    from app.workers.errors import RetryLater

    one, two = await _two(api, pub, amazon)
    pub.conn.execute(
        "UPDATE marketplace_accounts SET last_refresh_error_code = 'MARKETPLACE_UNKNOWN_ERROR' "
        "WHERE id = %s",
        [_account(pub)],
    )
    for listing in (one, two):
        with pytest.raises(RetryLater):
            await _sync(pub, listing)
        _later(pub, 61)
    assert _tasks(pub) == []


async def test_two_refused_imports_ask_for_one_reconnect(
    pub: PubWorld, import_on: None, no_poll_wait: list[float], monkeypatch: pytest.MonkeyPatch
) -> None:
    tenant, account = pub.world.tenant("acme"), _account(pub)
    before = _row(pub)
    reader = Reader(skus(3))

    async def refused() -> str:
        await _session(pub)
        return str(_denied())

    monkeypatch.setattr(reader, "start_catalog_export", refused)
    use(reader)
    await run_job(await enqueue(tenant, account))
    assert _tasks(pub) == []
    _later(pub, 61)
    await run_job(await enqueue(tenant, account))
    assert _tasks(pub) == [("reconnect_account", "open")] and _row(pub) == before


async def test_an_import_with_an_answer_before_its_refusal_says_nothing(
    pub: PubWorld, import_on: None, no_poll_wait: list[float], monkeypatch: pytest.MonkeyPatch
) -> None:
    tenant, account = pub.world.tenant("acme"), _account(pub)
    reader = Reader(skus(3))
    monkeypatch.setattr(reader, "read_listings", _denied)
    use(reader)
    await run_job(await enqueue(tenant, account))
    _later(pub, 61)
    await run_job(await enqueue(tenant, account))
    assert _tasks(pub) == []
