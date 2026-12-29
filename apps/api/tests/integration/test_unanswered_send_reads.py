"""A first send with no answer [DB]: 5 and 15 minutes later Kuinn reads the marketplace by itself.
Found: accepted and published. Not found, or no answer again, twice: it stays as it is, for a person.
These reads never send."""

from __future__ import annotations

import uuid
from datetime import timedelta
from typing import Any

import httpx
import pytest
from app.adapters.base import MarketplaceAmbiguous, MarketplaceUnavailable, RateLimited

from .conftest import LOCAL_HOSTS
from .publish_support import PubWorld, approved, pub, publish_and_run, publish_one
from .review_support import Made
from .test_publish_job_paths import _report, _run_tolerant

pytestmark = pytest.mark.allow_hosts(LOCAL_HOSTS)
__all__ = ["pub"]

WRITER = "listing_publish"
READER = "listing_status_sync"


class Reads:
    """What a read of the marketplace answers: the item it holds, nothing, or no answer."""

    def __init__(self, pub: PubWorld) -> None:
        self.answer = "as it is"
        self.real = pub.fake.get_listing
        pub.fake.get_listing = self

    async def __call__(self, seller_sku: str, **kwargs: Any) -> Any:
        from app.adapters.base import ListingNotFound

        if self.answer == "down":
            raise MarketplaceUnavailable(_report())
        if self.answer == "not found":
            raise ListingNotFound(seller_sku)
        return await self.real(seller_sku, **kwargs)


def _gap(pub: PubWorld, made: Made) -> timedelta | None:
    """How long until the next read; None when none is planned."""
    return pub.scalar(  # type: ignore[no-any-return]
        "SELECT next_sync_at - now() FROM listings WHERE id = %s", [made.listing_id]
    )


def _near(gap: timedelta | None, minutes: int) -> bool:
    return gap is not None and abs(gap - timedelta(minutes=minutes)) < timedelta(seconds=45)


async def _run_waiting(pub: PubWorld, made: Made) -> list[str]:
    """Every job of the listing that waits, until none does; the kinds, in the order they ran."""
    ran: list[str] = []
    for _ in range(12):
        waiting = pub.rows(
            "SELECT id, kind FROM job_runs WHERE listing_id = %s AND status = 'queued' "
            "ORDER BY queued_at LIMIT 1",
            [made.listing_id],
        )
        if not waiting:
            return ran
        ran.append(waiting[0][1])
        await _run_tolerant(waiting[0][0])
    raise AssertionError(f"jobs never ended: {ran}")


async def _later(pub: PubWorld, made: Made) -> list[str]:
    """The next read is due: the scheduler's minute, and what it starts."""
    from app.workers.periodic import schedule_status_sync

    pub.conn.execute(
        "UPDATE listings SET next_sync_at = now() - interval '1 second' "
        "WHERE id = %s AND next_sync_at IS NOT NULL",
        [made.listing_id],
    )
    await schedule_status_sync()
    return await _run_waiting(pub, made)


async def _unanswered(
    api: httpx.AsyncClient, pub: PubWorld, *, saved: bool = True
) -> tuple[Made, Reads]:
    """The send had no answer and the marketplace stayed down for every try of the job. `saved`:
    it took the item all the same."""
    made = await approved(pub)
    reads = Reads(pub)
    if saved:
        pub.fake.raise_after_write = MarketplaceAmbiguous(_report())
    else:
        pub.fake.raise_next = [MarketplaceAmbiguous(_report())]
    item = await publish_one(api, pub, made)
    await _run_tolerant(item["job_id"])
    reads.answer = "down"
    for _ in range(2):
        await _run_tolerant(item["job_id"])
    assert pub.job(item["job_id"])["status"] == "dead_letter"
    assert _state(pub, made) == ("failed", "publish_failed", ["pending"])
    return made, reads


def _state(pub: PubWorld, made: Made) -> tuple[Any, ...]:
    row = pub.listing(made.listing_id)
    outcomes = [s["outcome"] for s in pub.submissions(made.listing_id)]
    return row["status"], row["status_reason"], outcomes


async def test_the_item_is_there_after_five_minutes(api: httpx.AsyncClient, pub: PubWorld) -> None:
    made, reads = await _unanswered(api, pub)
    assert _near(_gap(pub, made), 5)
    calls = len(pub.fake.calls)
    reads.answer = "as it is"
    assert await _later(pub, made) == [READER, WRITER]
    assert _state(pub, made) == ("published", None, ["accepted"])
    row = pub.listing(made.listing_id)
    assert row["published_version_id"] == made.version_id
    assert _near(_gap(pub, made), 2) and row["sync_poll_count"] == 0  # the reads after any send
    assert (len(pub.fake.calls), pub.fake.creates) == (calls, 1)  # nothing was sent


async def test_the_item_shows_only_after_fifteen_minutes(
    api: httpx.AsyncClient, pub: PubWorld
) -> None:
    made, reads = await _unanswered(api, pub)
    calls = len(pub.fake.calls)
    reads.answer = "not found"
    assert await _later(pub, made) == [READER]
    assert _state(pub, made) == ("failed", "publish_failed", ["pending"])
    assert _near(_gap(pub, made), 10)
    reads.answer = "as it is"
    assert await _later(pub, made) == [READER, WRITER]
    assert _state(pub, made) == ("published", None, ["accepted"])
    assert (len(pub.fake.calls), pub.fake.creates) == (calls, 1)


@pytest.mark.parametrize("answer", ["not found", "down"])
async def test_after_two_reads_it_waits_for_a_person(
    api: httpx.AsyncClient, pub: PubWorld, answer: str
) -> None:
    made, reads = await _unanswered(api, pub, saved=False)
    calls = len(pub.fake.calls)
    reads.answer = answer
    first = await _later(pub, made)
    assert set(first) == {READER}
    assert _near(_gap(pub, made), 10)
    assert set(await _later(pub, made)) == {READER}
    assert _state(pub, made) == ("failed", "publish_failed", ["pending"])
    assert _gap(pub, made) is None
    assert await _later(pub, made) == []
    assert len(pub.fake.calls) == calls  # the reads sent nothing

    # a person sends it again: read first, then one send
    reads.answer = "as it is"
    await publish_and_run(api, pub, made)
    assert _state(pub, made) == ("published", None, ["error", "accepted"])
    assert len(pub.fake.calls) == calls + 1


async def test_an_item_gone_between_two_reads_is_not_sent(
    api: httpx.AsyncClient, pub: PubWorld
) -> None:
    """The first look finds the item, the job that would settle it does not: it ends, sends
    nothing, and the second look is still made."""
    made, reads = await _unanswered(api, pub)
    calls = len(pub.fake.calls)
    reads.answer = "as it is"
    real, seen = reads.real, []

    async def once(seller_sku: str, **kwargs: Any) -> Any:
        from app.adapters.base import ListingNotFound

        seen.append(seller_sku)
        if len(seen) > 1:
            raise ListingNotFound(seller_sku)
        return await real(seller_sku, **kwargs)

    reads.real = once
    assert await _later(pub, made) == [READER, WRITER]
    assert _state(pub, made) == ("failed", "publish_failed", ["pending"])
    assert len(pub.fake.calls) == calls
    assert _near(_gap(pub, made), 10)
    reads.real = real
    assert await _later(pub, made) == [READER, WRITER]
    assert _state(pub, made) == ("published", None, ["accepted"])
    assert len(pub.fake.calls) == calls


async def test_a_person_who_sends_first_is_not_disturbed(
    api: httpx.AsyncClient, pub: PubWorld
) -> None:
    made, reads = await _unanswered(api, pub)
    reads.answer = "as it is"
    again = await publish_one(api, pub, made)
    assert again["http_status"] == 202, again
    from app.workers.periodic import schedule_status_sync

    pub.conn.execute(
        "UPDATE listings SET next_sync_at = now() - interval '1 second' WHERE id = %s",
        [made.listing_id],
    )
    await schedule_status_sync()
    assert await _run_waiting(pub, made) == [WRITER]
    assert _state(pub, made) == ("published", None, ["accepted"])
    assert pub.fake.creates == 1


async def test_with_sending_switched_off_nothing_is_started(
    api: httpx.AsyncClient, pub: PubWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    import app.services.publish_outcome as outcome

    made, reads = await _unanswered(api, pub)
    reads.answer = "as it is"
    monkeypatch.setattr(outcome, "publish_enabled", lambda *_: False)
    assert await _later(pub, made) == [READER]
    assert _state(pub, made) == ("failed", "publish_failed", ["pending"])
    assert _near(_gap(pub, made), 10)


async def test_a_send_that_was_answered_plans_no_read(
    api: httpx.AsyncClient, pub: PubWorld
) -> None:
    made = await approved(pub)
    pub.fake.raise_next = [RateLimited(_report()) for _ in range(3)]
    item = await publish_one(api, pub, made)
    for _ in range(3):
        await _run_tolerant(item["job_id"])
    assert pub.listing(made.listing_id)["status"] in ("failed", "blocked")
    assert _gap(pub, made) is None
    assert uuid.UUID(str(item["job_id"]))


async def test_an_update_with_no_answer_plans_no_read(
    api: httpx.AsyncClient, pub: PubWorld
) -> None:
    """The item was there before the update, so finding it says nothing about the update."""
    from .test_publish_identifiers import _new_version

    made = await approved(pub)
    await publish_and_run(api, pub, made)
    newer = await _new_version(pub, made)
    pub.conn.execute("UPDATE listings SET next_sync_at = NULL WHERE id = %s", [made.listing_id])
    pub.fake.raise_next = [MarketplaceAmbiguous(_report()) for _ in range(3)]
    item = await publish_one(api, pub, newer)
    for _ in range(3):
        await _run_tolerant(item["job_id"])
    assert pub.submissions(made.listing_id)[-1]["outcome"] == "pending"
    assert _gap(pub, made) is None
