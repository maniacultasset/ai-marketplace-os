"""The publish asks the byte limit of the one keyword value again, before it queues anything: a
version approved before the check read both lists is refused with the approve's own report, alone
and in bulk, and only when this publish sends the keywords. Over the database in
`tests/integration/test_sent_keywords_api.py`."""

from __future__ import annotations

import uuid
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import pytest
from app.api.v1.schemas.batches import BatchAccepted
from app.core.errors import ConflictError, InputError
from app.services import publish as svc
from app.services import review
from app.services.publish_rules import resends_failed_only
from app.services.resolution import run as resolution
from app.services.rules_loader import RuleLoadError
from mkos_schemas.codes import ErrorCode
from mkos_schemas.listing import CanonicalListing
from tests.unit.test_publish_service import (
    TEMPLATE,
    VERSION,
    _listing,
    _Nested,
    _prev,
    _principal,
    _uow,
)
from tests.unit.test_sent_keywords import FULL, HIDDEN, SEARCH, _loaded, draft, terms

OVER = draft(terms("s", 14), terms("h", 13))  # 269 bytes
FITS = draft(terms("s", 12), terms("h", 13))
OTHER = uuid.UUID(int=12)


@pytest.fixture(autouse=True)
def _rules(monkeypatch: pytest.MonkeyPatch) -> None:
    async def load(*_: Any, **__: Any) -> Any:
        return _loaded()

    monkeypatch.setattr(review, "load_rules", load)


def _version(text: CanonicalListing, version_id: uuid.UUID = VERSION) -> Any:
    return SimpleNamespace(
        id=version_id,
        version=2,
        locale="en-IN",
        content_json=text.model_dump(mode="json"),
        category_template_id=TEMPLATE,
    )


def _row(text: CanonicalListing, **over: Any) -> Any:
    ids = {"tenant_id": uuid.UUID(int=2), "category": text.category, "published_version_id": None}
    return _listing(**{**ids, **over})


def _world(text: CanonicalListing, **over: Any) -> Any:
    uow = _uow(
        listing_versions__get=AsyncMock(return_value=_version(text)),
        submissions__has_outcome=AsyncMock(return_value=False),
        **over,
    )
    one = SimpleNamespace(seller_sku="SKU-1")  # a single product unless a test says otherwise
    uow.listing_items = SimpleNamespace(for_listing=AsyncMock(return_value=[one]))
    uow.templates.pinned = AsyncMock(
        return_value=SimpleNamespace(template=SimpleNamespace(category=text.category))
    )
    return uow


async def _refusal(uow: Any, listing: Any, **kw: Any) -> svc.Refused | None:
    try:
        await svc.plan_publish(uow, listing, **kw)
    except svc.Refused as refused:
        return refused
    return None


async def test_a_bulk_publish_refuses_only_the_listing_that_is_over() -> None:
    uow = _world(FITS)
    over, fits = _row(OVER), _row(FITS, id=OTHER)
    texts = {over.id: OVER, fits.id: FITS}
    uow.listing_versions.get = AsyncMock(side_effect=lambda one, _v: _version(texts[one]))
    uow.batches = SimpleNamespace(insert=AsyncMock(return_value=SimpleNamespace(id=OTHER)))
    uow.listings.lock_many = AsyncMock(return_value={over.id: over, fits.id: fits})
    uow.session = SimpleNamespace(begin_nested=_Nested)
    items = [svc.PublishItemIn(over.id), svc.PublishItemIn(fits.id)]
    batch, outcomes = await svc.publish_batch(uow, _principal(), items, http_key="k")
    refused, sent = outcomes
    assert (sent.http_status, sent.listing_status) == (202, "publishing")
    # refused where it stands: no job, no move, so the seller edits it and approves again
    assert (refused.http_status, refused.listing_status, refused.job_id) == (422, "approved", None)
    uow.job_runs.enqueue.assert_awaited_once()
    assert [call.args for call in uow.listings.move.await_args_list] == [(fits,)]
    # the approve's own words
    with pytest.raises(review.Refused) as approve:
        await review._keywords_gate(SimpleNamespace(uow=uow), over, _version(OVER))  # type: ignore[arg-type]
    assert refused.error is not None and refused.error.error_code is approve.value.report.error_code
    assert refused.error.errors == approve.value.report.errors
    (found,) = refused.error.errors
    assert (found.field, found.error_code) == (HIDDEN, FULL)
    assert "269 bytes" in found.message and "at least 19 fewer" in str(found.suggestion)
    assert refused.error.listing_id == over.id
    body = BatchAccepted.model_validate(svc.batch_body(batch, outcomes))  # the route's answer
    assert [i.http_status for i in body.items] == [422, 202]


async def test_a_full_update_of_a_live_listing_sends_the_keywords_and_is_refused() -> None:
    live = _row(OVER, published_version_id=uuid.UUID(int=6))
    refused = await _refusal(_world(OVER), live)
    assert refused is not None and refused.code is ErrorCode.VALIDATION_FAILED


async def test_an_open_attempt_is_not_sent_again_either() -> None:
    pending = SimpleNamespace(outcome="pending", job_id=uuid.UUID(int=5))
    row = _row(OVER, status="failed", status_reason="publish_failed")
    uow = _world(OVER, submissions__latest=AsyncMock(return_value=pending))
    assert await _refusal(uow, row) is not None


@pytest.mark.parametrize(
    ("failed", "refused"),
    [
        (("content.title",), False),
        ((HIDDEN,), True),
        (("content.title", SEARCH), True),
        (("listing",), True),  # the whole item goes again, its keywords with it
        (("content.title", "variants[SKU-1]"), True),
    ],
)
async def test_a_field_retry_is_refused_only_when_a_keyword_field_failed(
    failed: tuple[str, ...], refused: bool
) -> None:
    prev = _prev("partially_accepted")
    prev.operation = "update"
    row = _row(OVER, status="failed", status_reason="publish_partial")
    uow = _world(
        OVER,
        submissions__count_for_version=AsyncMock(return_value=1),
        submissions__last_for_version=AsyncMock(return_value=prev),
        field_results__retry_payload=AsyncMock(return_value={"SKU-1": failed}),
        listings__get_for_update=AsyncMock(return_value=row),
    )
    if not refused:
        await svc.retry_fields(uow, _principal(), row.id, http_key="k")
        uow.job_runs.enqueue.assert_awaited_once()
        return
    with pytest.raises(InputError) as caught:  # 422 with the words, not a bare 409
        await svc.retry_fields(uow, _principal(), row.id, http_key="k")
    assert (caught.value.code, caught.value.field) == (ErrorCode.VALIDATION_FAILED, HIDDEN)
    assert "269 bytes" in str(caught.value.detail) and caught.value.report is not None
    uow.job_runs.enqueue.assert_not_awaited()


def _family(uow: Any, accepted: set[str]) -> None:
    items = [SimpleNamespace(seller_sku=sku) for sku in ("SKU-1", "SKU-1-M")]
    uow.listing_items.for_listing = AsyncMock(return_value=items)
    uow.submissions.accepted_skus = AsyncMock(return_value=frozenset(accepted))


@pytest.mark.parametrize(
    ("accepted", "refused"), [({"SKU-1", "SKU-1-M"}, False), ({"SKU-1"}, True)]
)
async def test_a_size_that_is_added_sends_the_keywords(accepted: set[str], refused: bool) -> None:
    prev = _prev("partially_accepted")
    prev.operation = "create"
    row = _row(OVER, status="failed", status_reason="publish_partial")
    uow = _world(
        OVER,
        submissions__count_for_version=AsyncMock(return_value=1),
        submissions__last_for_version=AsyncMock(return_value=prev),
        field_results__retry_payload=AsyncMock(return_value={"SKU-1-M": ("content.title",)}),
    )
    _family(uow, accepted)
    assert (await svc.keywords_refusal(uow, row, "retry_fields") is not None) is refused


@pytest.mark.parametrize(("marketplace", "adds"), [("amazon", True), ("flipkart", False)])
async def test_only_amazon_gets_a_missing_size_beside_the_others(
    marketplace: str, adds: bool
) -> None:
    uow = _world(FITS)
    _family(uow, {"SKU-1"})
    assert await svc._adds_items(uow, _row(FITS, marketplace=marketplace)) is adds


@pytest.mark.parametrize("changed", ["content.title", SEARCH, HIDDEN])
async def test_an_adopted_listing_is_refused_only_for_keywords_it_changed(changed: str) -> None:
    """It sends its published -> approved text diff: older keywords stay where they are."""
    live = OVER.model_copy(deep=True)
    if changed == "content.title":
        live.content.title = "Another title"
    else:
        setattr(live.keywords, changed.split(".")[1], ["other term"])
    published = uuid.UUID(int=6)
    row = _row(OVER, published_version_id=published)
    uow = _world(OVER, listings__import_rooted=AsyncMock(return_value=True))
    versions = {VERSION: _version(OVER), published: _version(live, published)}
    uow.listing_versions.get = AsyncMock(side_effect=lambda _l, one: versions[one])
    assert (await _refusal(uow, row) is None) is (changed == "content.title")


async def test_rules_that_do_not_load_refuse_the_item_as_a_server_fault(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(review, "load_rules", AsyncMock(side_effect=RuleLoadError("x")))
    refused = await _refusal(_world(FITS), _row(FITS))
    assert refused is not None and refused.status == 500
    row = _row(FITS, status="failed", status_reason="publish_failed")
    uow = _world(FITS, listings__get_for_update=AsyncMock(return_value=row))
    with pytest.raises(ConflictError) as caught:
        await svc.retry_fields(uow, _principal(), row.id, http_key="k")
    assert caught.value.code is ErrorCode.INTERNAL_ERROR


@pytest.mark.parametrize(("text", "queued"), [(OVER, False), (FITS, True)])
async def test_the_automatic_resend_asks_too(
    monkeypatch: pytest.MonkeyPatch, text: CanonicalListing, queued: bool
) -> None:
    owner = SimpleNamespace(created_by=uuid.UUID(int=1))
    monkeypatch.setattr(resolution, "publish_enabled", lambda *_: True)
    monkeypatch.setattr(resolution, "_previous_publish", AsyncMock(return_value=(None, owner)))
    monkeypatch.setattr(resolution, "_on_marketplace", AsyncMock(return_value=False))
    row = _row(text, status="failed", status_reason="marketplace_rejected")
    uow = _world(text)
    uow.session = SimpleNamespace(begin_nested=_Nested)
    job: Any = SimpleNamespace(id=uuid.UUID(int=8))
    assert (await resolution._auto_resubmit(uow, row, job) is not None) is queued
    assert uow.job_runs.enqueue.await_count == uow.listings.move.await_count == int(queued)


@pytest.mark.parametrize(
    ("failed", "queued"),
    [
        (("attributes.color",), True),
        (("listing",), False),
        (("attributes.color", "listing"), False),
    ],
)
async def test_a_whole_item_never_goes_again_by_itself(
    monkeypatch: pytest.MonkeyPatch, failed: tuple[str, ...], queued: bool
) -> None:
    """A refusal that named no field: only a person sends the item again."""
    owner = SimpleNamespace(created_by=uuid.UUID(int=1))
    monkeypatch.setattr(resolution, "publish_enabled", lambda *_: True)
    monkeypatch.setattr(resolution, "_previous_publish", AsyncMock(return_value=(None, owner)))
    monkeypatch.setattr(resolution, "_on_marketplace", AsyncMock(return_value=True))
    row = _row(FITS, status="failed", status_reason="publish_partial")
    uow = _world(FITS, field_results__retry_payload=AsyncMock(return_value={"SKU-1": failed}))
    uow.session = SimpleNamespace(begin_nested=_Nested)
    job: Any = SimpleNamespace(id=uuid.UUID(int=8))
    assert (await resolution._auto_resubmit(uow, row, job) is not None) is queued
    assert uow.job_runs.enqueue.await_count == uow.listings.move.await_count == int(queued)


@pytest.mark.parametrize(
    ("mode", "operation", "outcome", "partly", "only"),
    [
        ("publish", None, None, False, False),
        ("publish", "create", "rejected", False, False),
        ("retry_fields", "update", "rejected", False, True),
        ("publish", "patch", "error", False, True),
        ("publish", "create", "partially_accepted", False, True),
        ("resume", "update", "error", True, True),
    ],
)
def test_what_the_next_attempt_resends(
    mode: Any, operation: str | None, outcome: str | None, partly: bool, only: bool
) -> None:
    assert resends_failed_only(mode, operation, outcome, partly_applied=partly) is only
