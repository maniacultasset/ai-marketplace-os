"""V2 week 2 T66: a send again of chosen fields is one PATCH of these fields on every way through
the job: the first try, a retry, and a row that is taken up again. Unit level, the real Amazon
adapter on the in-process fake (no network, no database)."""

from __future__ import annotations

import uuid
from types import SimpleNamespace
from typing import Any

import pytest
from app.adapters.registry import sent_record
from app.services.publish_rules import resend_marks, resend_only
from app.services.submission_store import BufferedSink
from app.workers import publish
from app.workers.errors import JobFailed
from mkos_schemas.codes import ErrorCode
from tests.adapters.amazon_support import amazon_adapter, amazon_family, amazon_item
from tests.support.fake_marketplace import build_fake

from .test_publish_adopted_branch import (
    CTX,
    SKU,
    VERSION,
    _code,
    _open_row,
    _payload,
    _prep,
    _read_payload,
    _resolve_world,
    _Spy,
    _whole_read_world,
)

TITLE: dict[str, tuple[str, ...]] = {SKU: ("content.title",)}


def _again(only: dict[str, tuple[str, ...]] | None = None, **over: Any) -> publish.Prepared:
    prep = _prep((), adopted=False, **over)
    prep.resend = TITLE if only is None else only
    return prep


# ---- what a version says ----


def test_the_fields_are_kept_per_item() -> None:
    marks = resend_marks({"A|1": ["content.title", "attributes.color"], "B": ["content.title"]})
    assert all(mark.startswith("resend|") for mark in marks)
    assert resend_only(marks) == {
        "A|1": ("attributes.color", "content.title"),
        "B": ("content.title",),
    }
    assert resend_only(["content", "attributes"]) == {} == resend_only(None)


# ---- the planner ----


@pytest.mark.parametrize("mode", ["publish", "resume", "retry_fields"])
@pytest.mark.parametrize("applied", [False, True])
def test_every_first_try_is_one_patch_of_the_chosen_fields(mode: str, applied: bool) -> None:
    plan = publish._plan_new(CTX, _again(applied=applied), _payload(mode))
    assert (plan.operation, plan.per_sku) == ("patch", TITLE)


@pytest.mark.parametrize(
    ("failed", "sent"),
    [
        ({}, ("content.bullets", "content.title")),  # no word on any field
        ({SKU: ("content.bullets", "facts.mrp")}, ("content.bullets",)),
        ({SKU: ("listing",)}, ("content.bullets", "content.title")),  # the item, no field named
    ],
)
@pytest.mark.parametrize("outcome", ["rejected", "partially_accepted", "error"])
def test_a_retry_stays_inside_the_chosen_fields(
    failed: dict[str, Any], sent: tuple[str, ...], outcome: str
) -> None:
    prep = _again(
        {SKU: ("content.bullets", "content.title")},
        count=1,
        justification="retryable_condition",
        retry_paths=failed,
    )
    prep.prev = SimpleNamespace(id=uuid.uuid4(), operation="patch", outcome=outcome)
    plan = publish._plan_new(CTX, prep, _payload("retry_fields"))
    assert (plan.attempt, plan.operation, plan.per_sku) == (2, "patch", {SKU: sent})


def test_a_refusal_of_one_whole_size_sends_nothing_of_the_others() -> None:
    prep = _again(
        {SKU: ("content.title",), "OTHER": ("content.title",)},
        count=1,
        justification="retryable_condition",
        retry_paths={"OTHER": ("variants[OTHER]",)},
    )
    prep.prev = SimpleNamespace(id=uuid.uuid4(), operation="patch", outcome="rejected")
    plan = publish._plan_new(CTX, prep, _payload("retry_fields"))
    assert plan.per_sku == {"OTHER": ("content.title",)}


def test_a_retry_of_another_field_sends_nothing() -> None:
    prep = _again(count=1, justification="retryable_condition", retry_paths={SKU: ("facts.mrp",)})
    prep.prev = SimpleNamespace(id=uuid.uuid4(), operation="patch", outcome="rejected")
    with pytest.raises(JobFailed) as exc:
        publish._plan_new(CTX, prep, _payload("retry_fields"))
    assert _code(exc) is ErrorCode.DUPLICATE_SUBMISSION_BLOCKED


# ---- the last check before the call ----


class _Silent:
    def __init__(self) -> None:
        self.calls = 0

    async def update_listing(self, *_a: Any, **_k: Any) -> None:
        self.calls += 1

    create_listing = update_listing


@pytest.mark.parametrize(
    ("operation", "per_sku"),
    [
        ("update", None),
        ("create", None),
        ("patch", {}),
        ("patch", None),
        ("patch", {SKU: ("content.title", "facts.mrp")}),
        ("patch", {"OTHER": ("content.title",)}),
    ],
)
async def test_nothing_wider_than_the_chosen_fields_is_called(operation: str, per_sku: Any) -> None:
    adapter = _Silent()
    with pytest.raises(JobFailed) as exc:
        await publish._call(
            CTX, _again(), adapter, BufferedSink(), amazon_item(sku=SKU),  # type: ignore[arg-type]
            uuid.uuid4(), operation, per_sku, 1,
        )  # fmt: skip
    assert _code(exc) is ErrorCode.DUPLICATE_SUBMISSION_BLOCKED
    assert adapter.calls == 0


# ---- a row that is taken up again ----


@pytest.mark.parametrize("failed", [{}, {SKU: ("content.title", "facts.mrp")}])
async def test_the_same_row_carries_the_same_fields(
    monkeypatch: pytest.MonkeyPatch, failed: dict[str, Any]
) -> None:
    _resolve_world(monkeypatch, failed)
    called: list[Any] = []

    async def call(*a: Any, **_k: Any) -> str:
        called.append((a[5], a[6], a[7]))
        return "sent"

    async def looked(*a: Any, **_k: Any) -> tuple[str, ...]:
        called.append(("looked", a[4]))  # one read of the SKU just before the send
        return ()

    monkeypatch.setattr(publish, "_call", call)
    monkeypatch.setattr(publish, "_require_skus", looked)
    prep = _again()
    prep.open_row = _open_row()
    prep.open_row.job_id = CTX.job_run_id
    prep.source = SimpleNamespace(product=SimpleNamespace(variation_theme=None))  # type: ignore[assignment]
    await publish._resolve_open(CTX, prep, None, BufferedSink(), {})  # type: ignore[arg-type]
    assert called == [("looked", TITLE), (prep.open_row.id, "patch", TITLE)]


async def test_an_exhausted_row_answers_for_the_chosen_fields(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _resolve_world(monkeypatch, {})
    seen: list[Any] = []
    real = publish._ctx_for

    def spy(*a: Any, **k: Any) -> Any:
        made = real(*a, **k)
        seen.append(made.sent_paths)
        return made

    monkeypatch.setattr(publish, "_ctx_for", spy)
    prep = _again()
    prep.source = SimpleNamespace(product=SimpleNamespace(variation_theme=None))  # type: ignore[assignment]
    prep.open_row = _open_row(attempt=publish.MAX_SUBMISSIONS)
    with pytest.raises(JobFailed):
        await publish._resolve_open(CTX, prep, None, BufferedSink(), {})  # type: ignore[arg-type]
    assert seen == [("content.title",)]


# ---- what the marketplace gets ----


async def test_the_patch_carries_the_chosen_attributes_only() -> None:
    adapter = amazon_adapter(build_fake())
    await adapter.create_listing(amazon_item(sku=SKU, key="first"))
    spy = _Spy(adapter)
    item = amazon_item(sku=SKU, key="again")
    plan = publish._plan_new(CTX, _again(), _payload())
    await publish._send(adapter, item, plan.operation, plan.per_sku)
    ((method, body),) = spy.bodies
    assert method == "PATCH"
    assert [p["path"] for p in body["patches"]] == ["/attributes/item_name"]
    record = sent_record("amazon", item, operation="patch", fields=plan.per_sku)
    assert record is not None and set(record["items"][SKU]["attributes"]) == {"item_name"}


async def test_only_the_chosen_item_of_a_family_is_sent() -> None:
    family = amazon_family()
    _parent, first, *_rest = family.units()
    prep = _again({first.seller_sku: ("content.title",)})
    record = publish._sent_record("amazon", family, "patch", prep.resend)
    publish._require_resend(prep, prep.resend, record)
    assert record is not None and set(record["items"]) == {first.seller_sku}


@pytest.mark.parametrize(
    "record",
    [
        None,
        {"items": {}},
        {"items": {"OTHER": {"paths": {"item_name": ["content.title"]}}}},
        {"items": {SKU: {"paths": {"purchasable_offer": ["facts.mrp", "facts.selling_price"]}}}},
        {"items": {SKU: {"paths": {}}}},
    ],
)
def test_a_record_that_is_not_the_chosen_fields_stops_the_job(record: Any) -> None:
    with pytest.raises(JobFailed) as exc:
        publish._require_resend(_again(), TITLE, record)
    assert _code(exc) is ErrorCode.INVALID_STATUS_TRANSITION


def test_any_other_publish_needs_no_record() -> None:
    publish._require_resend(_prep((), adopted=False), None, None)


# ---- the read ----


async def test_the_read_takes_the_fields_from_the_approved_version(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A brought-in listing: the copy has the published text, so its own difference is empty."""
    uow, _reads = _whole_read_world(monkeypatch, adopted=True)
    row = uow.listing_versions._answers["get"]
    row.changed_paths = resend_marks({SKU: ["content.title"]})
    prep = await publish._read(CTX, _read_payload())
    assert (prep.adopted, prep.resend) == (True, TITLE)
    plan = publish._plan_new(CTX, prep, _payload())
    assert (plan.operation, plan.per_sku) == ("patch", TITLE)
    assert prep.version_id == VERSION
