"""A publish job that loses its lease while it reads the marketplace [DB]: the newer run of the job
sends, the older one stops, and there is one write and one accepted row.

Two runs of one job on the fake marketplace; `Gate` holds a request until the test lets it go."""

from __future__ import annotations

import asyncio
import uuid
from typing import Any

import httpx
import pytest

from .conftest import LOCAL_HOSTS
from .failure_support import AmzWorld, amz
from .publish_support import approved
from .test_first_send_existing_sku import Killed, Wire, _outcomes, _run, _start
from .test_publish_identifiers import _family

pytestmark = pytest.mark.allow_hosts(LOCAL_HOSTS)
__all__ = ["amz"]


class Gate(Wire):
    """`hold(method)`: the next request of that method waits; `(arrived, go)` are its events."""

    def __init__(self, app: Any) -> None:
        super().__init__(app)
        self.held: list[tuple[str, asyncio.Event, asyncio.Event]] = []

    def hold(self, method: str) -> tuple[asyncio.Event, asyncio.Event]:
        one = (method, asyncio.Event(), asyncio.Event())
        self.held.append(one)
        return one[1], one[2]

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        for one in self.held:
            if one[0] == request.method:
                self.held.remove(one)
                one[1].set()
                await one[2].wait()
                break
        return await super().handle_async_request(request)


@pytest.fixture
def gate(amz: AmzWorld) -> Gate:
    amz.transport = made = Gate(amz.app)
    amz.state.spapi_one_store = True
    return made


async def _reached(event: asyncio.Event) -> None:
    await asyncio.wait_for(event.wait(), 20)


async def _lose_lease(amz: AmzWorld, job_id: str) -> None:
    from app.workers.periodic import reap_once

    amz.pub.conn.execute(
        "UPDATE job_runs SET lease_expires_at = now() - interval '1 second' WHERE id = %s",
        [job_id],
    )
    assert uuid.UUID(job_id) in (await reap_once()).requeued


async def _open_row(
    amz: AmzWorld, gate: Gate, monkeypatch: pytest.MonkeyPatch, job_id: str, how: str
) -> None:
    """The first run leaves an open row: it ended before its send, or its send had no answer."""
    from app.workers import publish

    async def gone(*_a: Any, **_k: Any) -> None:
        raise Killed

    if how == "not sent":
        with monkeypatch.context() as dying:
            dying.setattr(publish, "_mark_sent", gone)
            assert await _run(job_id) == "killed"
        await _lose_lease(amz, job_id)
    elif how == "no answer":
        gate.fault = lambda r: httpx.ConnectError("x") if r.method == "PUT" else None
        assert await _run(job_id) == "retry"
        gate.fault = lambda _r: None


def _one_send(amz: AmzWorld, made: Any, job_id: str) -> None:
    assert amz.writes() == 1, [c["method"] for c in amz.state.calls]
    assert _outcomes(amz, made) == [(1, "create", "accepted", None)]
    assert amz.pub.job(job_id)["status"] == "succeeded"
    listing = amz.pub.listing(made.listing_id)
    assert (listing["status"], listing["published_version_id"]) == ("published", made.version_id)


@pytest.mark.parametrize("how", ["not sent", "no answer", "no row yet"])
@pytest.mark.parametrize("newer", ["has ended", "is sending", "is reading"])
async def test_only_the_run_that_holds_the_job_sends(
    api: httpx.AsyncClient,
    amz: AmzWorld,
    gate: Gate,
    monkeypatch: pytest.MonkeyPatch,
    how: str,
    newer: str,
) -> None:
    made = await approved(amz.pub)
    job_id = await _start(api, amz, made)
    await _open_row(amz, gate, monkeypatch, job_id, how)

    reading, read_on = gate.hold("GET")
    first = asyncio.create_task(_run(job_id))
    await _reached(reading)
    await _lose_lease(amz, job_id)

    if newer == "has ended":
        assert await _run(job_id) == "ended"
        read_on.set()
        assert await first == "ended"
    else:
        waits, go_on = gate.hold("PUT" if newer == "is sending" else "GET")
        second = asyncio.create_task(_run(job_id))
        await _reached(waits)
        read_on.set()
        assert await first == "ended"
        assert amz.writes() == 0
        go_on.set()
        assert await second == "ended"
    _one_send(amz, made, job_id)


async def test_a_job_that_keeps_its_lease_sends_once(
    api: httpx.AsyncClient, amz: AmzWorld, gate: Gate
) -> None:
    made = await approved(amz.pub)
    job_id = await _start(api, amz, made)
    assert await _run(job_id) == "ended"
    _one_send(amz, made, job_id)


async def test_a_run_that_loses_its_lease_between_two_items_writes_no_other(
    api: httpx.AsyncClient, amz: AmzWorld, gate: Gate
) -> None:
    parent, kids = _family(amz.pub)
    made = await approved(amz.pub, sku=parent)
    job_id = await _start(api, amz, made)
    third: list[tuple[asyncio.Event, asyncio.Event]] = []
    two_sent, left = asyncio.Event(), [None, None]

    def second(request: httpx.Request) -> None:
        if request.method == "PUT" and left:
            left.pop()
            if not left:
                third.append(gate.hold("PUT"))
                two_sent.set()

    gate.fault = second
    first = asyncio.create_task(_run(job_id))
    await _reached(two_sent)
    ((arrived, go_on),) = third
    await _reached(arrived)
    await _lose_lease(amz, job_id)
    go_on.set()
    assert await first == "ended"
    assert amz.writes() == 3  # the one in hand, and nothing after it
    assert await _run(job_id) == "ended"
    puts = [c["path"].rsplit("/", 1)[1] for c in amz.state.calls if c["method"] == "PUT"]
    assert sorted(puts) == sorted([parent, *kids])
    assert _outcomes(amz, made) == [(1, "create", "accepted", None)]
