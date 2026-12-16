"""v2-5 W2-A T24 (AC9, AC20; PLAN D8, CD14, CD15): the approve gates on an adopted listing judge
only the published -> approved text diff, read through `adopted_changed`; a Kuinn listing keeps
every gate as before. No database: a fake unit of work and patched readers."""

from __future__ import annotations

import uuid
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any

import pytest
from app.services import review
from mkos_schemas.codes import ErrorCode
from mkos_schemas.enums import ErrorSource, Severity
from mkos_schemas.errors import ErrorItem, ErrorReport
from mkos_schemas.listing import CanonicalListing
from tests.adapters.contract import sample_listing

BASE = sample_listing().model_copy(
    update={"attributes": {**sample_listing().attributes, "material": "cotton"}}
)
V1, V2, V3 = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()


def _version(vid: uuid.UUID, n: int, body: CanonicalListing, changed: Any = None) -> Any:
    return SimpleNamespace(
        id=vid,
        version=n,
        locale="en-IN",
        content_json=body.model_dump(mode="json"),
        image_reports_json=[],
        changed_paths=changed,
    )


class _Uow:
    def __init__(self, rooted: bool, versions: dict[uuid.UUID, Any], issues: list[Any]) -> None:
        self.rooted = rooted
        self.rows = versions
        self.issue_rows = issues
        self.listings = self
        self.listing_versions = self
        self.listing_issues = self
        self.root_reads = 0

    async def import_rooted(self, _listing_id: uuid.UUID) -> bool:
        self.root_reads += 1
        return self.rooted

    async def get(self, _listing_id: uuid.UUID, version_id: uuid.UUID) -> Any:
        return self.rows.get(version_id)

    async def open_errors(self, *_a: Any, **_k: Any) -> list[Any]:
        return self.issue_rows


def _error(field: str, code: ErrorCode = ErrorCode.MISSING_ATTRIBUTE) -> ErrorItem:
    return ErrorItem(
        field=field,
        error_code=code,
        severity=Severity.ERROR,
        message="blocked",
        source=ErrorSource.SCHEMA,
        retryable=False,
    )


def _world(
    monkeypatch: pytest.MonkeyPatch,
    *,
    rooted: bool,
    adapter_fields: tuple[str, ...] = (),
    preview_fields: tuple[str, ...] = (),
    edit: CanonicalListing | None = None,
    approved: CanonicalListing | None = None,
    changed_paths: Any = ("content.title",),
) -> tuple[Any, Any, Any]:
    """Published v1 = BASE; an unpublished edit v2 (`edit`, default BASE); current v3
    (`approved`, default a new title) whose `changed_paths` names only its own change."""
    view = ErrorItem(
        field="listing",
        error_code=ErrorCode.IMAGE_NON_COMPLIANT,
        severity=Severity.ERROR,
        message="A required photo is missing.",
        source=ErrorSource.RULES_ENGINE,
        retryable=False,
        raw_code="view:back",
    )

    async def findings(_uow: Any, _canonical: Any) -> tuple[ErrorItem, ...]:
        return (view,)

    async def check(_uow: Any, listing_id: uuid.UUID) -> ErrorReport:
        errors = [_error(f) for f in adapter_fields]
        return ErrorReport(status="failed", errors=errors, listing_id=listing_id)

    monkeypatch.setattr(review, "listing_findings", findings)
    monkeypatch.setattr(review, "adapter_check", check)
    approved = approved or BASE.model_copy(
        update={"content": BASE.content.model_copy(update={"title": "A sharper title"})}
    )
    versions = {
        V1: _version(V1, 1, BASE),
        V2: _version(V2, 2, edit or BASE),
        V3: _version(V3, 3, approved, changed_paths),
    }
    listing = SimpleNamespace(
        id=BASE.listing_id,
        product_id=BASE.product_id,
        marketplace="amazon",
        category=BASE.category,
        current_version_id=V3,
        published_version_id=V1,
    )
    rows = [
        SimpleNamespace(
            listing_version_id=V3,
            field_path=f,
            error_code=ErrorCode.MISSING_ATTRIBUTE.value,
            plain_message=None,
            message="preview error",
            marketplace_code="90220",
        )
        for f in preview_fields
    ]
    uow = _Uow(rooted, versions, rows)
    ctx = review._Ctx(
        uow=uow,  # type: ignore[arg-type]
        principal=None,  # type: ignore[arg-type]
        http_key="k",
        batch_id=uuid.uuid4(),
        multi=False,
        versions={V3: versions[V3]},
        image_reports={},
    )
    return ctx, listing, versions[V3]


async def _gates(ctx: Any, listing: Any, version: Any, changed: Any = "read") -> list[str]:
    """The codes the three gates refuse with, in approve's order (each gate run alone)."""
    if changed == "read":
        changed = await review.adopted_changed(ctx.uow, listing, version)
    out: list[str] = []
    gates: list[Callable[[], Awaitable[None]]] = [
        lambda: review._image_gate(ctx, listing, version, changed),
        lambda: review._adapter_gate(ctx, listing, changed),
        lambda: review._preview_gate(ctx, listing, changed),
    ]
    for gate in gates:
        try:
            await gate()
        except review.Refused as exc:
            out.append(exc.code.value)
    return out


async def test_kuinn_listing_with_a_missing_view_is_blocked_as_before(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ctx, listing, version = _world(monkeypatch, rooted=False, adapter_fields=("attributes.color",))
    assert await review.adopted_changed(ctx.uow, listing, version) is None
    assert ctx.uow.root_reads == 1
    assert await _gates(ctx, listing, version) == ["IMAGE_NON_COMPLIANT", "VALIDATION_FAILED"]


async def test_guard_must_fail_a_diff_passed_for_a_kuinn_listing_would_unblock_it(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ctx, listing, version = _world(monkeypatch, rooted=False, adapter_fields=("attributes.color",))
    assert await _gates(ctx, listing, version, changed=frozenset({"content.title"})) == []


async def test_adopted_missing_view_and_unchanged_path_item_do_not_block(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ctx, listing, version = _world(
        monkeypatch,
        rooted=True,
        adapter_fields=("attributes.color", "images[0]"),
        preview_fields=("content.description",),
    )
    assert await review.adopted_changed(ctx.uow, listing, version) == frozenset({"content.title"})
    assert await _gates(ctx, listing, version) == []


async def test_adopted_item_on_a_changed_path_blocks(monkeypatch: pytest.MonkeyPatch) -> None:
    ctx, listing, version = _world(
        monkeypatch,
        rooted=True,
        adapter_fields=("content.title",),
        preview_fields=("content.title",),
    )
    assert await _gates(ctx, listing, version) == ["VALIDATION_FAILED", "VALIDATION_FAILED"]


async def test_adopted_whole_listing_item_keeps_blocking(monkeypatch: pytest.MonkeyPatch) -> None:
    """Provisional deviation from the T24 default (the PATCH would be refused too)."""
    ctx, listing, version = _world(monkeypatch, rooted=True, adapter_fields=("listing",))
    assert await _gates(ctx, listing, version) == ["VALIDATION_FAILED"]


async def test_adopted_seller_fact_item_does_not_block(monkeypatch: pytest.MonkeyPatch) -> None:
    """T24 default: a fact is neither managed nor sent for an adopted listing."""
    ctx, listing, version = _world(
        monkeypatch, rooted=True, adapter_fields=("facts.mrp",), preview_fields=("facts.mrp",)
    )
    assert await _gates(ctx, listing, version) == []


async def test_cd15_diff_is_published_vs_approved_never_changed_paths(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Edit v2 (unpublished) changed `attributes.material`; fix v3 changed only the title. The
    approve of v3 still sends material, so an open material item blocks it."""
    edited = BASE.model_copy(update={"attributes": {**BASE.attributes, "material": "linen"}})
    v3 = edited.model_copy(
        update={"content": edited.content.model_copy(update={"title": "A sharper title"})}
    )
    ctx, listing, version = _world(
        monkeypatch,
        rooted=True,
        adapter_fields=("attributes.material",),
        edit=edited,
        approved=v3,
    )
    changed = await review.adopted_changed(ctx.uow, listing, version)
    assert changed == frozenset({"attributes.material", "content.title"})
    assert await _gates(ctx, listing, version) == ["VALIDATION_FAILED"]
    # guard-must-fail: the diff taken from v3's own changed_paths would let it through
    wrong = frozenset(version.changed_paths)
    assert await _gates(ctx, listing, version, changed=wrong) == []


async def test_whole_regenerate_with_no_changed_paths_uses_the_same_diff(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ctx, listing, version = _world(
        monkeypatch,
        rooted=True,
        adapter_fields=("content.title", "attributes.color"),
        changed_paths=None,
    )
    assert await review.adopted_changed(ctx.uow, listing, version) == frozenset({"content.title"})
    assert await _gates(ctx, listing, version) == ["VALIDATION_FAILED"]


async def test_adopted_no_photos_approves(monkeypatch: pytest.MonkeyPatch) -> None:
    """D8 (A4): an adopted text fix with no photos at all passes every gate."""
    ctx, listing, version = _world(monkeypatch, rooted=True)
    assert await _gates(ctx, listing, version) == []


# ---- review finding 2: a removal on an adopted listing refuses the approve ----


async def _removal(ctx: Any, listing: Any, version: Any, changed: Any = "read") -> list[str]:
    if changed == "read":
        changed = await review.adopted_changed(ctx.uow, listing, version)
    try:
        await review._removal_gate(ctx, listing, version, changed)
    except review.Refused as exc:
        return [e.field for e in exc.report.errors]
    return []


async def test_adopted_version_removing_an_attribute_is_refused(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    approved = BASE.model_copy(
        update={
            "content": BASE.content.model_copy(update={"title": "A sharper title"}),
            "attributes": {k: v for k, v in BASE.attributes.items() if k != "material"},
        }
    )
    ctx, listing, version = _world(monkeypatch, rooted=True, approved=approved)
    assert await _removal(ctx, listing, version) == ["attributes.material"]


async def test_guard_must_fail_the_same_removal_on_a_kuinn_listing_is_not_judged(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    approved = BASE.model_copy(
        update={"attributes": {k: v for k, v in BASE.attributes.items() if k != "material"}}
    )
    ctx, listing, version = _world(monkeypatch, rooted=False, approved=approved)
    assert await _removal(ctx, listing, version) == []


async def test_adopted_version_with_no_removal_passes_the_removal_gate(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ctx, listing, version = _world(monkeypatch, rooted=True)
    assert await _removal(ctx, listing, version) == []


# ---- review gap T2: `_pins_digest` on an adopted listing ----

DIGEST = b"\x07" * 32
TITLE_DIFF = frozenset({"content.title"})


def _run(fields: tuple[str, ...] = (), *, passed: bool = False, report: Any = None) -> Any:
    body = (
        ErrorReport(status="failed" if fields else "passed", errors=[_error(f) for f in fields])
        if report is None
        else report
    )
    blocking = len(fields)
    return SimpleNamespace(
        id=uuid.uuid4(),
        tenant_id=uuid.uuid4(),
        listing_id=BASE.listing_id,
        listing_version_id=V3,
        marketplace="amazon",
        source="rules_engine",
        passed=passed,
        error_report_json=body if isinstance(body, dict) else body.model_dump(mode="json"),
        attempt=1,
        rules_version=1,
        duration_ms=0,
        created_at=datetime.now(UTC),
        facts_digest=DIGEST,
        blocking_count=blocking,
        warning_count=0,
    )


class _Runs:
    def __init__(self, run: Any) -> None:
        self.run = run

    async def find_equal_pins(self, *_a: Any) -> Any:
        return self.run


async def _digest(
    monkeypatch: pytest.MonkeyPatch, run: Any, changed: frozenset[str] | None
) -> bytes | str:
    async def pins(_uow: Any, _listing: Any) -> Any:
        return SimpleNamespace(
            rules_version=1, template_id=None, template_version=None, facts_digest=DIGEST
        )

    monkeypatch.setattr(review, "current_pins", pins)
    ctx = SimpleNamespace(uow=SimpleNamespace(validation_runs=_Runs(run)))
    listing = SimpleNamespace(id=BASE.listing_id)
    try:
        return await review._pins_digest(ctx, listing, SimpleNamespace(id=V3), changed)  # type: ignore[arg-type]
    except review.Refused as exc:
        return exc.code.value


@pytest.mark.parametrize(
    "fields",
    [("facts.mrp",), ("facts.mrp", "facts.price", "images[0]"), ("content.description",)],
    ids=["mrp_only", "facts_and_image", "out_of_diff_text"],
)
async def test_t2_adopted_failed_run_with_only_unsent_errors_passes(
    monkeypatch: pytest.MonkeyPatch, fields: tuple[str, ...]
) -> None:
    assert await _digest(monkeypatch, _run(fields), TITLE_DIFF) == DIGEST


@pytest.mark.parametrize(
    "fields",
    [("content.title",), ("facts.mrp", "content.title"), ("listing",)],
    ids=["in_diff", "fact_and_in_diff", "whole_listing"],
)
async def test_t2_adopted_failed_run_with_an_in_diff_error_is_stale(
    monkeypatch: pytest.MonkeyPatch, fields: tuple[str, ...]
) -> None:
    assert await _digest(monkeypatch, _run(fields), TITLE_DIFF) == "STALE_VERSION"


@pytest.mark.parametrize(
    "report",
    [
        ErrorReport(status="failed", errors=[]),
        {"status": "nonsense"},
        {},
    ],
    ids=["empty", "unreadable", "missing"],
)
async def test_t2_adopted_failed_run_with_an_empty_or_unreadable_report_is_stale(
    monkeypatch: pytest.MonkeyPatch, report: Any
) -> None:
    assert await _digest(monkeypatch, _run(report=report), TITLE_DIFF) == "STALE_VERSION"


async def test_t2_guard_must_fail_the_same_run_on_a_kuinn_listing_is_stale(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    assert await _digest(monkeypatch, _run(("facts.mrp",)), None) == "STALE_VERSION"


async def test_t2_a_passed_run_passes_either_way(monkeypatch: pytest.MonkeyPatch) -> None:
    assert await _digest(monkeypatch, _run(passed=True), None) == DIGEST
    assert await _digest(monkeypatch, _run(passed=True), TITLE_DIFF) == DIGEST


# ---- review gap E: the detail's `passed` agrees with the approve on an adopted listing ----


def test_e_adopted_summary_passes_a_run_the_approve_passes() -> None:
    from app.services.adopted_checks import adopted_summary

    run = _run(("facts.mrp", "content.description"))
    summary = adopted_summary([run], TITLE_DIFF)
    assert summary.passed is True
    assert summary.blocking_count == 2  # the stored counts are shown as they are
    assert run.passed is False and run.blocking_count == 2


@pytest.mark.parametrize(
    ("fields", "scope"),
    [
        (("facts.mrp",), None),
        (("facts.mrp", "content.title"), TITLE_DIFF),
        ((), TITLE_DIFF),
    ],
    ids=["kuinn_listing", "in_diff_error", "empty_failed_report"],
)
def test_e_adopted_summary_keeps_a_failed_run_failed(
    fields: tuple[str, ...], scope: frozenset[str] | None
) -> None:
    from app.services.adopted_checks import adopted_summary

    run = _run(fields)
    run.blocking_count = max(1, len(fields))  # stored as failed
    assert adopted_summary([run], scope).passed is False


def test_e_summary_of_alone_keeps_the_stored_verdict() -> None:
    from app.repositories.validation_runs import summary_of

    assert summary_of([_run(("facts.mrp",))]).passed is False
