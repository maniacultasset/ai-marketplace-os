"""v2-5 W2-A review gap B (T6): the marketplace's dry run on an adopted listing judges only what
its PATCH would send [DB].

The listing is adopted from a sparse catalog read (`test_adopted_edit_publish._adopted_live`) in
the SI11 preview world (`prev`). A dry-run ERROR outside the edit's text diff (a seller fact, or a
text path the PATCH does not send) opens no row and does not block, so the approve and the
publish gate agree; an ERROR on the edited path still blocks.
"""

from __future__ import annotations

import uuid
from typing import Any

import httpx
import pytest
from mkos_schemas.codes import ErrorCode
from mkos_schemas.enums import ErrorSource, Severity
from mkos_schemas.errors import ErrorItem

from .conftest import LOCAL_HOSTS
from .preview_support import prev, preview_jobs, preview_rows
from .publish_support import PubWorld, publish_and_run
from .review_support import Made, run_job
from .test_adopted_edit_publish import _adopted_live, _approve, _edit_title
from .test_health_adopt_sync import adopt_on

pytestmark = pytest.mark.allow_hosts(LOCAL_HOSTS)
__all__ = ["adopt_on", "prev"]


def _error(field: str) -> ErrorItem:
    return ErrorItem(
        field=field,
        error_code=ErrorCode.VALUE_NOT_ALLOWED,
        severity=Severity.ERROR,
        message="Amazon refuses this value.",
        source=ErrorSource.AMAZON_ADAPTER,
        retryable=False,
        raw_code="99301",
    )


async def _edit_and_preview(
    api: httpx.AsyncClient, prev: PubWorld, monkeypatch: pytest.MonkeyPatch, *fields: str
) -> tuple[uuid.UUID, uuid.UUID, str, dict[str, Any]]:
    listing_id, version_id, sku = await _adopted_live(api, prev, monkeypatch)
    prev.fake.preview_errors = [_error(f) for f in fields]
    edited = await _edit_title(api, prev, listing_id, version_id, "Navy Cotton Kurta, Straight")
    new_version = uuid.UUID(edited["current_version_id"])
    jobs = [j for j in preview_jobs(prev, listing_id) if j["status"] == "queued"]
    assert jobs, "the edit asks the marketplace's dry run"
    for job in jobs:
        await run_job(job["id"])
    assert prev.listing(listing_id)["remote_check_version_id"] == new_version
    return listing_id, new_version, sku, edited


def _open(prev: PubWorld, listing_id: uuid.UUID) -> list[str]:
    return sorted(r["field_path"] for r in preview_rows(prev, listing_id) if r["status"] == "open")


async def test_t6_an_out_of_diff_preview_error_neither_blocks_nor_stops_the_publish(
    api: httpx.AsyncClient, prev: PubWorld, adopt_on: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    listing_id, version, sku, edited = await _edit_and_preview(
        api, prev, monkeypatch, "content.description", "facts.mrp"
    )
    assert _open(prev, listing_id) == []
    listing = prev.listing(listing_id)
    assert listing["remote_check_status"] == "clean"
    assert listing["status"] == edited["status"] != "blocked", listing["status"]
    approved = await _approve(api, prev, listing_id, version)
    assert approved["http_status"] == 200, approved
    before = len(prev.fake.calls)
    item = await publish_and_run(api, prev, Made(listing_id, version, None))  # type: ignore[arg-type]
    assert prev.job(item["job_id"])["status"] == "succeeded"
    ((kind, per_sku),) = prev.fake.calls[before:]
    assert kind == "update" and tuple(per_sku[sku]) == ("content.title",), per_sku
    assert prev.listing(listing_id)["published_version_id"] == version


async def test_t6_an_in_diff_preview_error_still_blocks(
    api: httpx.AsyncClient, prev: PubWorld, adopt_on: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    listing_id, version, _sku, _edited = await _edit_and_preview(
        api, prev, monkeypatch, "content.title", "facts.mrp"
    )
    assert _open(prev, listing_id) == ["content.title"]
    listing = prev.listing(listing_id)
    assert (listing["status"], listing["status_reason"]) == ("blocked", "validation_errors")
    assert listing["remote_check_status"] == "issues"
    refused = await _approve(api, prev, listing_id, version)
    assert refused["http_status"] != 200, refused
