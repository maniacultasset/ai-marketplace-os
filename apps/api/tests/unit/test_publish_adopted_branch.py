"""v2-5 W2-A T26 (AC11; PLAN D6, CD5, CD14): the publish planner's adopted branch. An adopted
listing is always one PATCH of the published -> approved text diff (a retry: the failed paths
inside it), never `create` or `update`, never images, price or facts; an empty diff fails before
any adapter call. Unit level: `Prepared` built directly, the real Amazon adapter on the
in-process fake SP-API (no network, no database)."""

from __future__ import annotations

import uuid
from types import SimpleNamespace
from typing import Any

import pytest
from app.adapters.amazon.mapping import reverse_index
from app.repositories.listings import PreviewSource, SourceProduct, SourceVersion
from app.services.publish_rules import adopted_patch_paths
from app.services.submission_store import BufferedSink
from app.workers import publish
from app.workers.errors import JobFailed
from app.workers.payloads import PublishJobPayload
from app.workers.registry import JobContext
from mkos_schemas.codes import ErrorCode
from mkos_schemas.enums import JobKind
from tests.adapters.amazon_support import amazon_adapter, amazon_item, template
from tests.support.fake_marketplace import build_fake

SKU = "ADOPTED-1"
VERSION = uuid.uuid4()
CTX = JobContext(
    job_run_id=uuid.uuid4(), tenant_id=uuid.uuid4(), kind=JobKind.LISTING_PUBLISH, request_id="t"
)


def _prep(
    paths: tuple[str, ...],
    *,
    published: bool = True,
    applied: bool = False,
    adopted: bool = True,
    **over: Any,
) -> publish.Prepared:
    prep = publish.Prepared(
        listing=SimpleNamespace(
            id=uuid.uuid4(),
            marketplace="amazon",
            published_version_id=uuid.uuid4() if published else None,
            marketplace_sku=None,
        ),
        version_id=VERSION,
        created_by=uuid.uuid4(),
        account_id=uuid.uuid4(),
        source=None,  # type: ignore[arg-type]
        approve_digest=None,
        facts=None,
        listing_applied=applied,
        applied_before=applied,
        **over,
    )
    if adopted:
        prep.adopted, prep.adopted_sku, prep.adopted_paths = True, SKU, paths
    return prep


def _payload(mode: str = "publish") -> PublishJobPayload:
    return PublishJobPayload(listing_id=uuid.uuid4(), listing_version_id=VERSION, mode=mode)


def _code(exc: pytest.ExceptionInfo[JobFailed]) -> ErrorCode | None:
    return exc.value.report.error_code


# ---- the planner ----


@pytest.mark.parametrize(("published", "applied"), [(False, False), (True, False), (True, True)])
def test_adopted_is_always_one_patch_of_the_diff(published: bool, applied: bool) -> None:
    plan = publish._plan_new(
        CTX, _prep(("content.title",), published=published, applied=applied), _payload()
    )
    assert (plan.operation, plan.per_sku) == ("patch", {SKU: ("content.title",)})


def test_guard_must_fail_without_the_branch_the_same_listing_is_a_full_update() -> None:
    plan = publish._plan_new(CTX, _prep(("content.title",), adopted=False), _payload())
    assert (plan.operation, plan.per_sku) == ("update", None)


def test_a_kuinn_listing_plans_as_before() -> None:
    first = publish._plan_new(CTX, _prep((), published=False, adopted=False), _payload())
    assert (first.operation, first.per_sku) == ("create", None)


def test_empty_diff_fails_before_any_call() -> None:
    with pytest.raises(JobFailed) as exc:
        publish._plan_new(CTX, _prep(()), _payload())
    assert _code(exc) is ErrorCode.DUPLICATE_SUBMISSION_BLOCKED
    assert exc.value.report.errors[0].message == publish.EMPTY_DIFF_MESSAGE


def test_a_retry_narrows_to_the_failed_paths_inside_the_diff() -> None:
    prep = _prep(
        ("content.bullets", "content.title"),
        retry_paths={SKU: ("content.bullets", "facts.mrp", "images[0]")},
    )
    plan = publish._plan_new(CTX, prep, _payload("retry_fields"))
    assert (plan.operation, plan.per_sku) == ("patch", {SKU: ("content.bullets",)})


@pytest.mark.parametrize("name", [SKU, "NAMED-ANOTHER-WAY"])
@pytest.mark.parametrize("beside", [(), ("facts.mrp",), ("content.title",)])
def test_a_refusal_of_the_whole_item_sends_the_whole_diff_again(
    name: str, beside: tuple[str, ...]
) -> None:
    """The approved change and nothing wider: no price, photo or fact."""
    diff = ("content.bullets", "content.title")
    prep = _prep(diff, retry_paths={name: (*beside, "listing")})
    plan = publish._plan_new(CTX, prep, _payload("retry_fields"))
    assert (plan.operation, plan.per_sku) == ("patch", {SKU: diff})


def test_a_retry_whose_failed_paths_are_all_outside_the_diff_sends_nothing() -> None:
    prep = _prep(("content.title",), retry_paths={SKU: ("facts.mrp",)})
    with pytest.raises(JobFailed) as exc:
        publish._plan_new(CTX, prep, _payload("retry_fields"))
    assert _code(exc) is ErrorCode.DUPLICATE_SUBMISSION_BLOCKED


async def test_the_send_backstop_refuses_a_whole_send_of_an_adopted_listing() -> None:
    sent: list[str] = []

    class _Adapter:
        async def update_listing(self, *_a: Any, **_k: Any) -> None:
            sent.append("update")

        async def create_listing(self, *_a: Any, **_k: Any) -> None:
            sent.append("create")

    prep = _prep(("content.title",))
    for operation, per_sku in (("update", None), ("create", None), ("patch", {})):
        with pytest.raises(JobFailed) as exc:
            await publish._call(
                CTX,
                prep,
                _Adapter(),  # type: ignore[arg-type]
                BufferedSink(),
                amazon_item(sku=SKU),
                uuid.uuid4(),
                operation,
                per_sku,
                1,
            )
        assert _code(exc) is ErrorCode.DUPLICATE_SUBMISSION_BLOCKED
    assert sent == []


# ---- the real Amazon adapter: what the PATCH carries ----


class _Spy:
    def __init__(self, adapter: Any) -> None:
        self.bodies: list[tuple[str, dict[str, Any]]] = []
        client = adapter._client
        put, patch = client.put, client.patch

        async def put_spy(sku: str, body: dict[str, Any]) -> Any:
            self.bodies.append(("PUT", body))
            return await put(sku, body)

        async def patch_spy(sku: str, body: dict[str, Any]) -> Any:
            self.bodies.append(("PATCH", body))
            return await patch(sku, body)

        client.put, client.patch = put_spy, patch_spy


_NEVER: frozenset[str] = frozenset(
    name
    for name, feeds in reverse_index(template().template).items()
    if any(p.startswith(("images", "facts.")) for p in feeds)
)


async def _adopted_send(published: Any, approved_item: Any) -> list[tuple[str, dict[str, Any]]]:
    adapter = amazon_adapter(build_fake())
    await adapter.create_listing(amazon_item(published, sku=SKU, key="first"))
    spy = _Spy(adapter)
    paths = adopted_patch_paths(published, approved_item.listing)
    plan = publish._plan_new(CTX, _prep(paths), _payload())
    result = await publish._send(adapter, approved_item, plan.operation, plan.per_sku)
    assert result.status == "published", result
    return spy.bodies


async def test_a_one_bullet_fix_is_one_patch_of_bullet_point_only() -> None:
    base = amazon_item(sku=SKU).listing
    bullets = list(base.content.bullets)
    bullets[-1] = bullets[-1] + " Machine washable."
    approved = base.model_copy(
        update={"content": base.content.model_copy(update={"bullets": bullets})}
    )
    bodies = await _adopted_send(base, amazon_item(approved, sku=SKU, key="fix"))
    ((method, body),) = bodies
    assert method == "PATCH"
    assert [p["path"] for p in body["patches"]] == ["/attributes/bullet_point"]
    assert all(p["op"] == "replace" for p in body["patches"])


async def test_an_attribute_and_title_fix_sends_no_image_price_or_fact_attribute() -> None:
    base = amazon_item(sku=SKU).listing
    approved = base.model_copy(
        update={
            "content": base.content.model_copy(update={"title": "A sharper kurta title"}),
            "attributes": {**base.attributes, "fabric_type": "linen"},
        }
    )
    bodies = await _adopted_send(base, amazon_item(approved, sku=SKU, key="fix2"))
    ((method, body),) = bodies
    names = {p["path"].removeprefix("/attributes/") for p in body["patches"]}
    assert method == "PATCH"
    assert "item_name" in names and "material" in names
    assert not names & _NEVER, names & _NEVER
    assert "purchasable_offer" not in names
    assert not any("image" in n for n in names)


async def test_per_index_bullet_paths_would_raise_so_the_diff_never_holds_one() -> None:
    adapter = amazon_adapter(build_fake())
    sent = amazon_item(sku=SKU, key="first")
    await adapter.create_listing(sent)
    with pytest.raises(ValueError, match="does not carry"):
        await adapter.update_listing(sent, fields={SKU: ["content.bullets[1]"]})


# ---- the read (step 1) ----


class _Versions:
    def __init__(self, row: Any) -> None:
        self.row = row

    async def get(self, _listing_id: uuid.UUID, _version_id: uuid.UUID) -> Any:
        return self.row


def _source(body: Any, *, theme: str | None = None) -> PreviewSource:
    return PreviewSource(
        listing_id=body.listing_id,
        marketplace="amazon",
        category=body.category,
        status="publishing",
        product=SourceProduct(body.product_id, SKU, theme),
        version=SourceVersion(VERSION, 2, body.model_dump(mode="json"), None),
    )


async def test_read_marks_an_adopted_listing_with_its_sku_and_diff() -> None:
    base = amazon_item(sku=SKU).listing
    approved = base.model_copy(
        update={"content": base.content.model_copy(update={"description": "New words."})}
    )
    row = SimpleNamespace(
        id=uuid.uuid4(),
        version=1,
        content_json=base.model_dump(mode="json"),
        category_template_id=None,
    )
    prep = _prep((), adopted=False)
    prep.source = _source(approved)
    uow = SimpleNamespace(listing_versions=_Versions(row))
    await publish._read_adopted(uow, prep, approved)  # type: ignore[arg-type]
    assert (prep.adopted, prep.adopted_sku, prep.adopted_paths) == (
        True,
        SKU,
        ("content.description",),
    )


@pytest.mark.parametrize("case", ["family", "no_published"])
async def test_read_fails_closed_for_a_family_or_no_published_version(case: str) -> None:
    base = amazon_item(sku=SKU).listing
    prep = _prep((), adopted=False, published=case != "no_published")
    prep.source = _source(base, theme="size" if case == "family" else None)
    uow = SimpleNamespace(listing_versions=_Versions(None))
    with pytest.raises(JobFailed) as exc:
        await publish._read_adopted(uow, prep, base)  # type: ignore[arg-type]
    assert _code(exc) is ErrorCode.INVALID_STATUS_TRANSITION
    assert prep.adopted is False


@pytest.mark.parametrize("stored", [None, SKU])
async def test_read_accepts_no_marketplace_sku_or_the_products_own(stored: str | None) -> None:
    base = amazon_item(sku=SKU).listing
    row = SimpleNamespace(
        id=uuid.uuid4(),
        version=1,
        content_json=base.model_dump(mode="json"),
        category_template_id=None,
    )
    prep = _prep((), adopted=False)
    prep.listing.marketplace_sku = stored
    prep.source = _source(base)
    await publish._read_adopted(SimpleNamespace(listing_versions=_Versions(row)), prep, base)  # type: ignore[arg-type]
    assert (prep.adopted, prep.adopted_sku) == (True, SKU)


async def test_read_fails_closed_when_the_marketplace_sku_is_another_items() -> None:
    """Review finding 4: the PATCH names `source.product.sku`; a listing whose stored
    marketplace SKU differs would PATCH another item (or 404), so nothing is planned."""
    base = amazon_item(sku=SKU).listing
    row = SimpleNamespace(
        id=uuid.uuid4(),
        version=1,
        content_json=base.model_dump(mode="json"),
        category_template_id=None,
    )
    prep = _prep((), adopted=False)
    prep.listing.marketplace_sku = "SELLER-OTHER-9"
    prep.source = _source(base)
    with pytest.raises(JobFailed) as exc:
        await publish._read_adopted(SimpleNamespace(listing_versions=_Versions(row)), prep, base)  # type: ignore[arg-type]
    assert _code(exc) is ErrorCode.INVALID_STATUS_TRANSITION
    assert prep.adopted is False


def test_no_amazon_attribute_mixes_text_with_a_fact_price_or_image_path() -> None:
    """The adapter widens a PATCH's scope to every path feeding the same Amazon attribute
    (`_expand`), so a text path sharing an attribute with a fact, price or image path would carry
    that value into an adopted PATCH. No seeded template maps one like that."""
    from app.db.seed_templates import seed_templates

    text = ("content.", "keywords.", "attributes.")
    mixed = {
        (seed.template.category, name): feeds
        for seed in seed_templates()
        for name, feeds in reverse_index(seed.template).items()
        if any(p.startswith(text) for p in feeds)
        and any(p.startswith(("facts.", "images")) for p in feeds)
    }
    assert mixed == {}


# ---- the whole read: an adopted listing's images and MRP are never read (review finding 1) ----


class _Repo:
    """Each named method answers its value (awaited); any other method answers None."""

    def __init__(self, **answers: Any) -> None:
        self._answers = answers
        self.calls: list[str] = []

    def __getattr__(self, name: str) -> Any:
        async def method(*_a: Any, **_k: Any) -> Any:
            self.calls.append(name)
            return self._answers.get(name)

        return method


def _rules_run(*fields: str, digest: str = "pinned") -> SimpleNamespace:
    """A stored `rules_engine` run of the approved version (`fields`: its ERROR items)."""
    from mkos_schemas.enums import ErrorSource, Severity
    from mkos_schemas.errors import ErrorItem, ErrorReport

    report = ErrorReport(
        status="failed" if fields else "passed",
        errors=[
            ErrorItem(
                field=f,
                error_code=ErrorCode.MISSING_ATTRIBUTE,
                severity=Severity.ERROR,
                message="blocked",
                source=ErrorSource.RULES_ENGINE,
                retryable=False,
            )
            for f in fields
        ],
    )
    return SimpleNamespace(
        source="rules_engine",
        passed=not fields,
        facts_digest=digest,
        error_report_json=report.model_dump(mode="json"),
    )


def _whole_read_world(
    monkeypatch: pytest.MonkeyPatch,
    *,
    adopted: bool,
    runs: list[Any] | None = None,
    published_description: str | None = None,
) -> tuple[SimpleNamespace, list[uuid.UUID]]:
    """A publishing listing whose approved version carries two images that were never checked
    (no stored copy, compliance `pending`) and whose product has no MRP."""
    from contextlib import asynccontextmanager

    base = amazon_item(sku=SKU).listing
    approved = base.model_copy(
        update={"content": base.content.model_copy(update={"title": "A sharper title"})}
    )
    published_id = uuid.uuid4()
    listing = SimpleNamespace(
        id=approved.listing_id,
        product_id=approved.product_id,
        marketplace="amazon",
        status="publishing",
        approved_version_id=VERSION,
        current_version_id=VERSION,
        published_version_id=published_id,
        marketplace_sku=SKU,
        marketplace_account_id=None,
        marketplace_state_changed_at=None,
    )
    unchecked = SimpleNamespace(
        storage_key=None,
        content_hash=None,
        compliance_status="pending",
        clean_content_hash=None,
        clean_mime_type=None,
        public_id=None,
        public_written_at=None,
    )
    published = (
        base
        if published_description is None
        else base.model_copy(
            update={
                "content": base.content.model_copy(update={"description": published_description})
            }
        )
    )
    published_row = SimpleNamespace(
        id=published_id,
        version=1,
        content_json=published.model_dump(mode="json"),
        category_template_id=None,
    )
    uow = SimpleNamespace(
        validation_runs=_Repo(for_version=[_rules_run()] if runs is None else runs),
        job_runs=_Repo(get_by_id=SimpleNamespace(created_by=uuid.uuid4(), status="running")),
        listings=_Repo(get=listing, preview_source=_source(approved), import_rooted=adopted),
        marketplace_accounts=_Repo(active_for_publish=uuid.uuid4()),
        product_facts=_Repo(resolve_family=(SimpleNamespace(), ())),
        review_decisions=_Repo(approve_digest="pinned"),
        images=_Repo(get_live=unchecked),
        submissions=_Repo(count_for_version=0, has_outcome=False, listing_has_outcome=False),
        listing_items=_Repo(for_listing=[]),
        listing_repairs=_Repo(live_for_listing=[]),
        field_results=_Repo(retry_payload={}),
        listing_versions=_Repo(get=published_row),
    )
    mrp_reads: list[uuid.UUID] = []

    async def no_mrp(_uow: Any, product_id: uuid.UUID) -> Any:
        from app.services.publish import MissingMrp

        mrp_reads.append(product_id)
        return MissingMrp(SKU, child=False)

    async def schemas(*_a: Any, **_k: Any) -> tuple[None, None]:
        return None, None

    @asynccontextmanager
    async def fake_uow(*_a: Any, **_k: Any) -> Any:
        yield uow

    monkeypatch.setattr(publish, "tenant_uow", fake_uow)
    monkeypatch.setattr(publish, "missing_mrp", no_mrp)
    monkeypatch.setattr(publish, "current_schemas", schemas)
    monkeypatch.setattr(publish, "listing_facts_digest", lambda *_a: "pinned")
    return uow, mrp_reads


def _read_payload() -> PublishJobPayload:
    base = amazon_item(sku=SKU).listing
    return PublishJobPayload(listing_id=base.listing_id, listing_version_id=VERSION, mode="publish")


async def test_an_adopted_read_skips_unchecked_images_and_a_missing_mrp(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """T24 lets an adopted version with imported, unchecked images and no MRP be approved; its
    publish still plans one text PATCH: no image is read, pinned, hosted or tagged."""
    from app.services import public_images

    uow, mrp_reads = _whole_read_world(monkeypatch, adopted=True)
    monkeypatch.setattr(public_images, "hosting_configured", lambda: False)
    prep = await publish._read(CTX, _read_payload())
    assert mrp_reads == []
    assert "get_live" not in uow.images.calls
    assert prep.images == []
    await publish._check_pins(CTX, prep)  # facts pinned, no image pin
    assert await publish._image_urls(CTX, prep) == {}
    assert publish._image_tags(prep) == {}
    plan = publish._plan_new(CTX, prep, _payload())
    assert (plan.operation, plan.per_sku) == ("patch", {SKU: ("content.title",)})


async def test_guard_must_fail_the_same_read_of_a_kuinn_listing_requires_mrp(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _uow, mrp_reads = _whole_read_world(monkeypatch, adopted=False)
    with pytest.raises(JobFailed) as exc:
        await publish._read(CTX, _read_payload())
    assert _code(exc) is ErrorCode.CRITICAL_FACT_MISSING
    assert len(mrp_reads) == 1


async def test_guard_must_fail_a_kuinn_read_with_mrp_still_pins_its_unchecked_images(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _uow, _reads = _whole_read_world(monkeypatch, adopted=False)

    async def has_mrp(*_a: Any) -> None:
        return None

    monkeypatch.setattr(publish, "missing_mrp", has_mrp)
    prep = await publish._read(CTX, _read_payload())
    assert len(prep.images) == 2 and prep.adopted is False
    with pytest.raises(JobFailed) as exc:
        await publish._check_pins(CTX, prep)
    assert _code(exc) is ErrorCode.IMAGE_NON_COMPLIANT


# ---- an ended job's pending row is resolved, never stuck (review finding 5) ----


def _open_row(attempt: int = 1) -> SimpleNamespace:
    return SimpleNamespace(
        id=uuid.uuid4(),
        listing_version_id=VERSION,
        operation="patch",
        job_id=uuid.uuid4(),  # another (ended) job
        sent_at=object(),
        idempotency_key="k",
        attempt=attempt,
    )


def _resolve_world(monkeypatch: pytest.MonkeyPatch, failed: dict[str, Any]) -> list[Any]:
    from contextlib import asynccontextmanager

    resolved: list[Any] = []

    class _Subs:
        async def resolve(self, row_id: uuid.UUID, **kw: Any) -> None:
            resolved.append((row_id, kw["error_code"]))

    class _Fields:
        async def retry_payload(self, *_a: Any) -> Any:
            return failed

    uow = SimpleNamespace(submissions=_Subs(), field_results=_Fields())

    @asynccontextmanager
    async def fake_uow(*_a: Any, **_k: Any) -> Any:
        yield uow

    monkeypatch.setattr(publish, "tenant_uow", fake_uow)
    monkeypatch.setattr(publish, "_adapter_listing", lambda *_a, **_k: amazon_item(sku=SKU))
    return resolved


async def test_an_ended_jobs_row_is_resolved_even_when_its_failed_paths_miss_the_diff(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The diff and the failed paths share nothing: the resend would refuse, but an ended job's
    row is not resent, so it still becomes SUBMISSION_NOT_APPLIED and the next attempt follows."""
    resolved = _resolve_world(monkeypatch, {SKU: ("facts.mrp",)})
    prep = _prep(("content.title",))
    prep.source = _source(amazon_item(sku=SKU).listing)
    row = _open_row()
    prep.open_row = row
    out = await publish._resolve_open(CTX, prep, None, BufferedSink(), {})  # type: ignore[arg-type]
    assert out is None
    assert resolved == [(row.id, ErrorCode.SUBMISSION_NOT_APPLIED.value)]


async def test_an_exhausted_adopted_row_records_only_its_diff_paths(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _resolve_world(monkeypatch, {SKU: ("content.title", "images[0]")})
    seen: list[Any] = []
    real = publish._ctx_for

    def spy(*a: Any, **k: Any) -> Any:
        made = real(*a, **k)
        seen.append(made.sent_paths)
        return made

    monkeypatch.setattr(publish, "_ctx_for", spy)
    prep = _prep(("content.bullets", "content.title"))
    prep.source = _source(amazon_item(sku=SKU).listing)
    prep.open_row = _open_row(attempt=publish.MAX_SUBMISSIONS)
    with pytest.raises(JobFailed):
        await publish._resolve_open(CTX, prep, None, BufferedSink(), {})  # type: ignore[arg-type]
    assert seen == [("content.title",)]


async def test_a_new_attempt_checks_its_pins(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    first, second = _prep(("content.title",)), _prep(("content.title",))
    first.open_row = _open_row()
    for prep in (first, second):
        prep.facts = prep.approve_digest = b"pinned"
        prep.images = []
    planned: list[Any] = []

    async def closed(*_a: Any, **_k: Any) -> None:
        return None

    async def no_urls(*_a: Any, **_k: Any) -> dict[Any, str]:
        return {}

    async def again(*_a: Any, **_k: Any) -> Any:
        return second

    class _PlannedError(Exception):
        pass

    def plan(_ctx: Any, prep: Any, _payload: Any) -> Any:
        planned.append(prep)
        raise _PlannedError

    monkeypatch.setattr(publish, "_image_urls", no_urls)
    monkeypatch.setattr(publish, "_resolve_open", closed)
    monkeypatch.setattr(publish, "_read", again)
    monkeypatch.setattr(publish, "_plan_new", plan)
    args: Any = (CTX, first, _payload(), None, BufferedSink())
    with pytest.raises(_PlannedError):
        await publish._publish(*args)
    assert planned == [second]  # the same facts: it goes on

    second.facts = b"other"
    with pytest.raises(JobFailed) as exc:
        await publish._publish(*args)
    assert _code(exc) is ErrorCode.FACTS_CHANGED_SINCE_APPROVAL
    assert planned == [second]


# ---- review finding 2: a removal fails the job, with its own message ----


def test_a_removal_fails_before_any_call_with_its_own_message() -> None:
    prep = _prep(())
    prep.adopted_removed = ("attributes.material",)
    with pytest.raises(JobFailed) as exc:
        publish._plan_new(CTX, prep, _payload())
    assert _code(exc) is ErrorCode.VALIDATION_FAILED
    item = exc.value.report.errors[0]
    assert item.field == "attributes.material"
    assert item.message != publish.EMPTY_DIFF_MESSAGE


def test_a_removal_beside_a_change_still_fails() -> None:
    prep = _prep(("content.title",))
    prep.adopted_removed = ("keywords.search_terms",)
    with pytest.raises(JobFailed) as exc:
        publish._plan_new(CTX, prep, _payload())
    assert _code(exc) is ErrorCode.VALIDATION_FAILED


async def test_read_records_the_removed_text() -> None:
    base = amazon_item(sku=SKU).listing
    key = sorted(base.attributes)[0]
    approved = base.model_copy(
        update={"attributes": {k: v for k, v in base.attributes.items() if k != key}}
    )
    row = SimpleNamespace(
        id=uuid.uuid4(),
        version=1,
        content_json=base.model_dump(mode="json"),
        category_template_id=None,
    )
    prep = _prep((), adopted=False)
    prep.source = _source(approved)
    await publish._read_adopted(SimpleNamespace(listing_versions=_Versions(row)), prep, approved)  # type: ignore[arg-type]
    assert prep.adopted_removed == (f"attributes.{key}",)


# ---- review gap D: the publish judges the approve's run again by its own diff ----


async def test_d_a_run_failed_only_on_unsent_facts_still_publishes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _whole_read_world(monkeypatch, adopted=True, runs=[_rules_run("facts.mrp", "facts.price")])
    prep = await publish._read(CTX, _read_payload())
    assert prep.adopted_paths == ("content.title",)


async def test_d_a_moved_published_pointer_that_brings_an_error_into_the_diff_is_refused(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The approve judged the title diff, so an error on the description did not block it. The
    published version then moved to one whose description differs: this publish would send the
    description too, so it fails before any call."""
    _whole_read_world(
        monkeypatch,
        adopted=True,
        runs=[_rules_run("facts.mrp", "content.description")],
        published_description="The marketplace's older words.",
    )
    with pytest.raises(JobFailed) as exc:
        await publish._read(CTX, _read_payload())
    assert _code(exc) is ErrorCode.VALIDATION_FAILED
    assert exc.value.report.errors[0].field == "content.description"
    # the approval is voided in the terminal transaction: a person looks again
    moves: list[dict[str, Any]] = []

    class _Listings:
        async def get_for_update(self, _listing_id: uuid.UUID) -> Any:
            return SimpleNamespace(status="publishing")

        async def move(self, _listing: Any, **kw: Any) -> None:
            moves.append(kw)

    assert exc.value.persist is not None
    await exc.value.persist(SimpleNamespace(listings=_Listings()))
    ((move,),) = [moves]
    assert (move["to"], move["event"], move["clear_approval"]) == (
        "needs_review",
        "revalidate",
        True,
    )


async def test_d_guard_must_fail_the_same_run_with_the_pointer_unmoved_publishes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _whole_read_world(
        monkeypatch, adopted=True, runs=[_rules_run("facts.mrp", "content.description")]
    )
    prep = await publish._read(CTX, _read_payload())
    assert prep.adopted_paths == ("content.title",)


@pytest.mark.parametrize(
    "runs",
    [[], [_rules_run(digest="another")]],
    ids=["no_run", "only_another_facts_digest"],
)
async def test_d_no_run_of_the_approval_is_stale(
    monkeypatch: pytest.MonkeyPatch, runs: list[Any]
) -> None:
    _whole_read_world(monkeypatch, adopted=True, runs=runs)
    with pytest.raises(JobFailed) as exc:
        await publish._read(CTX, _read_payload())
    assert _code(exc) is ErrorCode.STALE_VERSION


async def test_d_the_newest_run_of_the_approval_decides(monkeypatch: pytest.MonkeyPatch) -> None:
    _whole_read_world(monkeypatch, adopted=True, runs=[_rules_run(), _rules_run("content.title")])
    with pytest.raises(JobFailed) as exc:
        await publish._read(CTX, _read_payload())
    assert _code(exc) is ErrorCode.VALIDATION_FAILED
