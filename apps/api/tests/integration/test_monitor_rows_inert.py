"""V2 Week 2 (design 0047 6.1; v2-4 D8, AC8): a `monitor` alert row is inert. It never blocks the
V1 publish gate (0004/09_publish_gate and the publish route), never moves a listing status, never
counts as a blocking error, and never holds a clean dry run's listing in `blocked`. This is the
DB proof behind deploy.sh's MONITORING_INERT_RELEASES: the release that carries this rule is the
only safe rollback target once monitor rows exist. Modelled on
`test_health_mirror_publish_safety.py` (the same proof for `health` rows).

The rows are seeded as the monitor pass writes them (lane `test_monitor_repos_db.py` shape): a
`LISTING_SUPPRESSED` error (`compliance_error`, `ai_correct`, no version) and a `CONTENT_DRIFT`
warning, plus, for the dry-run case, a `health` mirror error.

- Approved draft: the open monitor rows leave the status, the versions, the display count and the
  resolution read as they were, and the publish route queues and runs the publish.
- Published listing: the same, and an edit, approve and publish of the next version goes through.
- Dry run: a listing blocked by a dry-run error, with open monitor and health rows, moves on after
  a clean dry run exactly as a listing without them does (never left `blocked`, never
  `needs_review` because of a monitor warning).
"""

from __future__ import annotations

import uuid
from typing import Any

import httpx
import pytest
from app.repositories.uow import tenant_uow
from app.services.resolution.read import resolution_for
from app.services.review import ReviewItem, approve_batch
from mkos_schemas.codes import ErrorCode
from mkos_schemas.enums import ErrorSource, Severity
from mkos_schemas.errors import ErrorItem

from . import factories as f
from .conftest import LOCAL_HOSTS
from .preview_support import prev, preview_jobs
from .publish_support import PubWorld, approved, pub, publish_and_run
from .review_support import REVIEWER, Made, edited, generated, run_job

pytestmark = pytest.mark.allow_hosts(LOCAL_HOSTS)
__all__ = ["prev", "pub"]

STATE = (
    "status",
    "status_reason",
    "approved_version_id",
    "current_version_id",
    "published_version_id",
    "live_version_id",
)


def _state(pw: PubWorld, listing: uuid.UUID) -> dict[str, Any]:
    row = pw.listing(listing)
    return {column: row[column] for column in STATE}


def _monitor_rows(pw: PubWorld, listing: uuid.UUID, *, health: bool = False) -> list[uuid.UUID]:
    """The monitor pass's two alert shapes on `listing` (and, with `health`, a health mirror
    error on its content), all open and with no version."""
    tenant = pw.world.tenant("acme")
    rows = [
        f.listing_issue(
            pw.conn,
            tenant,
            listing,
            source="monitor",
            field_path="listing",
            error_code="LISTING_SUPPRESSED",
            error_class="compliance_error",
            severity="error",
            dedupe_key=f"monitor|listing|LISTING_SUPPRESSED|listing:{listing}",
        ),
        f.listing_issue(
            pw.conn,
            tenant,
            listing,
            source="monitor",
            field_path="content.title",
            error_code="CONTENT_DRIFT",
            error_class="content_error",
            severity="warning",
            dedupe_key=f"monitor|content.title|CONTENT_DRIFT|listing:{listing}",
        ),
    ]
    if health:
        rows.append(f.listing_issue(pw.conn, tenant, listing, source="health"))
    return rows


def _gate_rows(pw: PubWorld, listing: uuid.UUID) -> int:
    """Open rows the publish gate refuses on (its predicate, 0004/09)."""
    return int(
        pw.scalar(
            "SELECT count(*) FROM listing_issues i JOIN listings l ON l.id = i.listing_id"
            " WHERE i.listing_id = %s AND i.status = 'open' AND i.severity = 'error'"
            " AND i.retry_class = 'user_action' AND i.listing_version_id = l.approved_version_id",
            [listing],
        )
    )


def _open_monitor(pw: PubWorld, listing: uuid.UUID) -> int:
    return int(
        pw.scalar(
            "SELECT count(*) FROM listing_issues WHERE listing_id = %s AND source = 'monitor'"
            " AND status = 'open'",
            [listing],
        )
    )


async def _reads(pw: PubWorld, listing: uuid.UUID) -> tuple[dict[uuid.UUID, int], Any, Any]:
    """The display state's error count, and the resolution read's state and next step."""
    principal = pw.world.principal(REVIEWER)
    async with tenant_uow(principal.tenant_id, user_id=principal.user_id) as uow:
        row = await uow.listings.get(listing)
        assert row is not None
        counts = await uow.listing_issues.open_error_counts([(listing, row.current_version_id)])
    read = await resolution_for(principal, listing)
    return counts, read["state"], read["next_step"]


async def test_open_monitor_rows_leave_the_approved_listing_publishable(
    api: httpx.AsyncClient, pub: PubWorld
) -> None:
    made = await approved(pub)
    before = _state(pub, made.listing_id)
    assert before["status"] == "approved"
    counts, state, step = await _reads(pub, made.listing_id)
    _monitor_rows(pub, made.listing_id)
    assert _gate_rows(pub, made.listing_id) == 0
    assert _state(pub, made.listing_id) == before
    # the display count, the resolution state and its next step are what they were without them
    assert await _reads(pub, made.listing_id) == (counts, state, step)
    assert made.listing_id not in counts
    await publish_and_run(api, pub, made)
    after = pub.listing(made.listing_id)
    assert after["status"] == "published", after["status_reason"]
    assert after["published_version_id"] == made.version_id
    assert _open_monitor(pub, made.listing_id) == 2  # no V1 path closes a monitor row


async def test_open_monitor_rows_leave_the_published_listing_alone(
    api: httpx.AsyncClient, pub: PubWorld
) -> None:
    made = await approved(pub)
    await publish_and_run(api, pub, made)
    before = _state(pub, made.listing_id)
    assert before["status"] == "published"
    counts, state, step = await _reads(pub, made.listing_id)
    _monitor_rows(pub, made.listing_id)
    assert _state(pub, made.listing_id) == before
    assert await _reads(pub, made.listing_id) == (counts, state, step)
    # the next version still goes through review and the publish gate
    mine = await edited(api, pub.world, made)
    principal = pub.world.principal(REVIEWER)
    async with tenant_uow(principal.tenant_id, user_id=principal.user_id) as uow:
        outcome = await approve_batch(
            uow,
            principal,
            [ReviewItem(made.listing_id, mine.version_id, "approve")],
            http_key=str(uuid.uuid4()),
        )
    assert outcome.items[0].http_status == 200, outcome.items[0]
    assert _gate_rows(pub, made.listing_id) == 0
    await publish_and_run(api, pub, Made(made.listing_id, mine.version_id, made.job_id))
    after = pub.listing(made.listing_id)
    assert after["status"] == "published", after["status_reason"]
    assert after["published_version_id"] == mine.version_id
    assert _open_monitor(pub, made.listing_id) == 2


def _title_error() -> ErrorItem:
    return ErrorItem(
        field="content.title",
        error_code=ErrorCode.VALUE_NOT_ALLOWED,
        severity=Severity.ERROR,
        message="The title is longer than Amazon allows.",
        source=ErrorSource.AMAZON_ADAPTER,
        retryable=False,
        raw_code="99301",
    )


async def _run_previews(pw: PubWorld, listing_id: uuid.UUID) -> None:
    for job in preview_jobs(pw, listing_id):
        if job["status"] == "queued":
            await run_job(job["id"])


async def _blocked_then_clean(
    api: httpx.AsyncClient, pw: PubWorld, *, seed: bool
) -> dict[str, Any]:
    """A dry-run ERROR blocks a generated listing; then (with `seed`, open monitor and health rows
    are added) an edit is checked clean. The listing row after the clean verdict."""
    pw.fake.preview_errors = [_title_error()]
    made = await generated(pw.world)
    await _run_previews(pw, made.listing_id)
    blocked = pw.listing(made.listing_id)
    assert (blocked["status"], blocked["status_reason"]) == ("blocked", "validation_errors")
    if seed:
        _monitor_rows(pw, made.listing_id, health=True)
    pw.fake.preview_errors = []
    await edited(api, pw.world, made)
    await _run_previews(pw, made.listing_id)
    after = pw.listing(made.listing_id)
    assert after["remote_check_status"] == "clean"
    return after


async def test_a_clean_dry_run_unblocks_a_listing_with_open_monitor_rows(
    api: httpx.AsyncClient, prev: PubWorld
) -> None:
    """`open_severities` leaves the inert sources out: an open monitor ERROR (or a health one)
    never keeps the listing `blocked`, and a monitor WARNING never turns `validated` into
    `needs_review`. The control listing, with no such rows, sets the expected status."""
    control = await _blocked_then_clean(api, prev, seed=False)
    subject = await _blocked_then_clean(api, prev, seed=True)
    assert subject["status"] != "blocked", subject["status_reason"]
    assert subject["status"] == control["status"]
    assert subject["status"] in ("validated", "needs_review")
