"""W3C-21 [DB]: the publish guard below `live_tested` against PostgreSQL and the real publish
request. Off (prod: `category_availability.ENFORCE_SUPPORT_LEVEL` is False and pinned so) the
request is unchanged: 202 and one queued job. On (monkeypatched, local only) the item is refused
with CATEGORY_NOT_MAPPED before anything is enqueued: no job row, no submission, the listing
stays `approved`, nothing reaches the marketplace."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

import httpx
import pytest
from mkos_schemas.codes import ErrorCode

from .conftest import LOCAL_HOSTS
from .failure_support import AmzWorld, amz
from .publish_support import approved, post_publish
from .review_support import OPERATOR

pytestmark = pytest.mark.allow_hosts(LOCAL_HOSTS)
__all__ = ["amz"]


def _jobs(amz: AmzWorld, listing_id: Any) -> list[tuple[Any, ...]]:
    return amz.pub.rows(
        "SELECT status FROM job_runs WHERE listing_id = %s AND kind = 'listing_publish'",
        [listing_id],
    )


async def test_off_the_publish_is_unchanged(api: httpx.AsyncClient, amz: AmzWorld) -> None:
    from app.services import category_availability as ca

    assert ca.ENFORCE_SUPPORT_LEVEL is False
    made = await approved(amz.pub)
    response = await post_publish(api, amz.pub, OPERATOR, [{"listing_id": str(made.listing_id)}])
    assert response.status_code == 202, response.text
    (item,) = response.json()["items"]
    assert (item["http_status"], item["listing_status"]) == (202, "publishing")
    assert item["job_id"] is not None
    assert len(_jobs(amz, made.listing_id)) == 1


async def test_on_refuses_before_enqueue(
    api: httpx.AsyncClient, amz: AmzWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    from app.services import category_availability as ca

    made = await approved(amz.pub)
    category = amz.pub.listing(made.listing_id)["category"]
    assert ca.publish_refused(category, "amazon", as_of=datetime.now(UTC))  # api_validated today
    monkeypatch.setattr(ca, "ENFORCE_SUPPORT_LEVEL", True)
    response = await post_publish(api, amz.pub, OPERATOR, [{"listing_id": str(made.listing_id)}])
    assert response.status_code == 202, response.text
    (item,) = response.json()["items"]
    assert (item["http_status"], item["job_id"], item["listing_status"]) == (409, None, "approved")
    assert item["error"]["error_code"] == ErrorCode.CATEGORY_NOT_MAPPED.value
    assert item["error"]["errors"][0]["message"] == ca.NOT_LIVE_TESTED_MESSAGE
    assert _jobs(amz, made.listing_id) == []
    assert amz.pub.submissions(made.listing_id) == []
    assert amz.pub.listing(made.listing_id)["status"] == "approved"
    assert amz.state.calls == [] and amz.writes() == 0
