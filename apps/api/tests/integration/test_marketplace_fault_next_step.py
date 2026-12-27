"""Amazon had a fault of its own (4000000): the same version is not sent again, by Kuinn or by
hand, and the step the error map names (change the listing, approve it, send it) does work."""

from __future__ import annotations

from typing import Any

import httpx
import pytest

from . import failure_support
from .conftest import LOCAL_HOSTS
from .failure_support import AmzWorld, amz
from .publish_support import approved, publish_and_run, publish_one
from .review_support import OWNER, Made, edited
from .test_publish_attacks import _approve
from .test_status_sync_not_buyable import _sync

pytestmark = pytest.mark.allow_hosts(LOCAL_HOSTS)
__all__ = ["amz"]

FAULT = {"code": "4000000", "message": "Internal error.", "severity": "ERROR", "attributeNames": []}


def _committed_rows() -> tuple[Any, ...]:
    from app.adapters.error_map import ErrorMapRow
    from app.cli import ERROR_MAP_AMAZON_PATH
    from app.db.platform_loads import load_error_map_file

    names = (
        "match_on", "raw_value", "version", "error_code", "error_class", "retry_class",
        "severity", "auto_fixable", "fix_action", "field_hint", "plain_text", "seller_action",
        "enabled",
    )  # fmt: skip
    return tuple(
        ErrorMapRow(marketplace=r.marketplace.value, **{n: getattr(r, n) for n in names})
        for r in load_error_map_file(ERROR_MAP_AMAZON_PATH)
    )


def _publish_jobs(amz: AmzWorld, made: Made) -> int:
    return int(
        amz.pub.scalar(
            "SELECT count(*) FROM job_runs WHERE listing_id = %s AND kind LIKE '%%publish%%'",
            [made.listing_id],
        )
    )


@pytest.mark.parametrize("found", ["at the send", "at a later read"])
async def test_a_changed_and_approved_version_goes_out_after_an_amazon_fault(
    api: httpx.AsyncClient, amz: AmzWorld, monkeypatch: pytest.MonkeyPatch, found: str
) -> None:
    monkeypatch.setattr(failure_support, "ERROR_MAP", _committed_rows())
    made = await approved(amz.pub)
    sku = str(
        amz.pub.scalar(
            "SELECT p.sku FROM listings l JOIN products p ON p.id = l.product_id WHERE l.id = %s",
            [made.listing_id],
        )
    )
    if found == "at the send":
        amz.state.spapi_issues[sku] = [FAULT]
        amz.state.spapi_invalid.add(sku)
        await publish_and_run(api, amz.pub, made)
        amz.state.spapi_invalid.clear()
    else:
        await publish_and_run(api, amz.pub, made)
        (stored,) = [v for (_, s), v in amz.state.spapi_items.items() if s == sku]
        stored["issues"] = [FAULT]
        await _sync(amz.pub, made.listing_id)
    assert amz.pub.scalar(
        "SELECT count(*) FROM listing_issues WHERE listing_id = %s AND status = 'open' "
        "AND marketplace_code = '4000000'",
        [made.listing_id],
    )
    assert _publish_jobs(amz, made) == 1
    assert (await publish_one(api, amz.pub, made))["http_status"] == 409

    amz.state.spapi_issues.clear()
    changed = await edited(api, amz.world, made, email=OWNER)
    await _approve(amz.pub, changed)
    await publish_and_run(api, amz.pub, changed)
    assert amz.writes(sku) == 2
    assert amz.pub.submissions(made.listing_id)[-1]["outcome"] == "accepted"
    assert amz.pub.listing(made.listing_id)["status"] == "published"


def test_the_words_name_that_step_and_promise_no_send() -> None:
    row = max(
        (r for r in _committed_rows() if r.raw_value == FAULT["code"]), key=lambda r: r.version
    )
    words = f"{row.plain_text} {row.seller_action}"
    assert "make a small change to the listing, approve it and send it" in words
    assert "Kuinn does not send it again by itself" in words
    # The marketplace names a fault in the request as one possible cause, so no cause is ruled out.
    assert "not wrong" not in words
