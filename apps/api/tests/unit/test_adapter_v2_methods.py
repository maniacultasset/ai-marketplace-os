"""Week 1 item 6 (DOC 2.11, 2.13, 2.14; M2-02; design sections 2.3, 2.7, 6): the four V2 methods
of the adapter contract, on Amazon (over the in-process fake SP-API), Flipkart (no live read, no
dry run) and the fake adapter.

- `normalise_error(raw)`: the common `NormalisedError` from the V1 error map (retryable from the
  retry class, blocking when severity is error, actor from the V1 resolution lanes, unknown ->
  staff); total on any input.
- `read_snapshot(sku)`: a typed `SnapshotResult` with per-field digests and normalised errors;
  `not_found`, `unsupported` and `unavailable` are results, never a raise or a bool.
- `validate(item)`: the contract's `FixCheck` for the `marketplace` step.
- `capabilities(source)`: the matrix, a missing cell unsupported; it gates Listing Health checks
  only, and no V1 module reads it.
"""

from __future__ import annotations

import ast
import json
import uuid
from collections.abc import Mapping
from decimal import Decimal
from pathlib import Path
from typing import Any

import httpx
import pytest
from app.adapters.base import (
    DRY_RUN_APPLIED,
    DRY_RUN_FAILED,
    DRY_RUN_INVALID,
    DRY_RUN_OFF,
    NO_DRY_RUN,
    SCHEMA_NOT_CHECKED,
    SNAPSHOT_FAILED,
    SNAPSHOT_REFUSED,
    UNKNOWN_NEXT_STEP,
    UNKNOWN_TEXT,
    MarketplaceValidation,
    RawIssue,
    RemotePreview,
    SnapshotResult,
)
from app.adapters.capabilities import (
    CHECK_CAPABILITIES,
    CapabilityMatrix,
    unsupported_checks,
)
from app.adapters.error_map import ErrorMapRow
from app.adapters.fake import FakeAdapter
from app.adapters.normalise import NEXT_STEP, NO_RAW_CODE, normalise
from app.adapters.snapshots import (
    FIELD_DIGESTS_MAX_TEXT,
    SnapshotRead,
    canonical_json,
    field_digests,
)
from hypothesis import given, settings
from hypothesis import strategies as st
from mkos_schemas.codes import ErrorCode
from mkos_schemas.enums import ErrorClass, ErrorSource, Marketplace, RetryClass, Severity
from mkos_schemas.errors import ErrorItem
from mkos_schemas.health import FixCheck, FixValidation
from mkos_schemas.marketplace_config import CapabilityRow, NormalisedError
from tests.adapters.amazon_support import SELLER, amazon_adapter
from tests.adapters.contract import item as contract_item
from tests.support.fake_marketplace import build_fake

from .test_amazon_adapter import _five

APP = Path(__file__).resolve().parents[2] / "app"
SEED = APP / "db/seed_data/marketplace_capabilities.json"


def _row(
    code: str = "90220",
    *,
    error_code: ErrorCode = ErrorCode.VALUE_NOT_ALLOWED,
    error_class: ErrorClass = ErrorClass.INVALID_VALUE,
    retry_class: RetryClass = RetryClass.USER_ACTION,
    severity: Severity = Severity.ERROR,
    field_hint: str | None = None,
    seller_action: str | None = "Change the value.",
    match_on: str = "code",
    marketplace: str = "amazon",
) -> ErrorMapRow:
    return ErrorMapRow(
        marketplace=marketplace,
        match_on=match_on,
        raw_value=code,
        version=1,
        error_code=error_code,
        error_class=error_class,
        retry_class=retry_class,
        severity=severity,
        auto_fixable=False,
        fix_action=None,
        field_hint=field_hint,
        plain_text="{field} is not accepted on {marketplace}.",
        seller_action=seller_action,
    )


def _mapper(*rows: ErrorMapRow) -> Any:
    from app.adapters.error_map import ErrorMapper

    return ErrorMapper(rows)


# ---- normalise_error (DOC 2.14; design 6) ----


def test_mapped_row_gives_the_common_shape() -> None:
    raw = RawIssue("90220", "Value 'x' is bad", "ERROR", (), "attributes.color")
    got = normalise(_mapper(_row()), "amazon", raw)
    assert isinstance(got, NormalisedError)
    assert got.marketplace is Marketplace.AMAZON
    assert (got.raw_code, got.raw_text) == ("90220", "Value 'x' is bad")  # kept as read
    assert got.error_code is ErrorCode.VALUE_NOT_ALLOWED
    assert got.error_class is ErrorClass.INVALID_VALUE
    assert got.severity is Severity.ERROR and got.blocking is True
    assert got.retryable is False  # user_action
    assert got.field_hint == "attributes.color"
    assert got.actor == "seller"  # lane_for: invalid value -> seller
    assert got.text == "attributes.color is not accepted on amazon."
    assert got.next_step == "Change the value."


@pytest.mark.parametrize(
    ("retry_class", "retryable"),
    [
        (RetryClass.AUTO_RETRY, True),
        (RetryClass.AI_CORRECT, True),
        (RetryClass.USER_ACTION, False),
        (RetryClass.SYSTEM_FAILURE, False),
    ],
)
def test_retryable_from_retry_class(retry_class: RetryClass, retryable: bool) -> None:
    got = normalise(_mapper(_row(retry_class=retry_class)), "amazon", RawIssue("90220"))
    assert got.retryable is retryable


@pytest.mark.parametrize(
    ("marketplace_severity", "row_severity", "severity"),
    [
        ("ERROR", Severity.WARNING, Severity.ERROR),
        ("WARNING", Severity.ERROR, Severity.WARNING),
        ("INFO", Severity.ERROR, Severity.WARNING),
        ("warning", Severity.ERROR, Severity.WARNING),
        (None, Severity.WARNING, Severity.WARNING),
        (None, Severity.ERROR, Severity.ERROR),
        ("BOGUS", Severity.WARNING, Severity.WARNING),
    ],
)
def test_severity_is_the_marketplace_word_else_the_row(
    marketplace_severity: str | None, row_severity: Severity, severity: Severity
) -> None:
    got = normalise(
        _mapper(_row(severity=row_severity)),
        "amazon",
        RawIssue("90220", severity=marketplace_severity),
    )
    assert got.severity is severity
    assert got.blocking is (severity is Severity.ERROR)


@pytest.mark.parametrize(
    ("error_code", "error_class", "field", "actor"),
    [
        # one case per actor value, the expected actor written out (V1 lane in the comment)
        (ErrorCode.VALUE_NOT_ALLOWED, ErrorClass.INVALID_VALUE, "attributes.color", "seller"),
        (ErrorCode.MISSING_ATTRIBUTE, ErrorClass.MISSING_DATA, "attributes.color", "seller"),
        # V1 lane `retry` (automatic): kuinn
        (ErrorCode.RATE_LIMITED, ErrorClass.MARKETPLACE_TECHNICAL, "attributes.color", "kuinn"),
        (ErrorCode.MARKETPLACE_UNAVAILABLE, ErrorClass.MARKETPLACE_TECHNICAL, "listing", "kuinn"),
        (
            ErrorCode.ACCOUNT_PERMISSION_DENIED,
            ErrorClass.ACCOUNT_PERMISSION,
            "listing",
            "marketplace",
        ),
        (ErrorCode.CATEGORY_MISMATCH, ErrorClass.CATEGORY_MISMATCH, "attributes.color", "staff"),
        (ErrorCode.VALUE_NOT_ALLOWED, ErrorClass.INVALID_VALUE, "content.title", "staff"),
    ],
)
def test_actor_follows_the_v1_resolution_lane(
    error_code: ErrorCode, error_class: ErrorClass, field: str, actor: str
) -> None:
    row = _row(error_code=error_code, error_class=error_class)
    got = normalise(_mapper(row), "amazon", RawIssue("90220", field=field))
    assert got.actor == actor


def test_a_read_leaves_info_issues_out_as_v1_does() -> None:
    from app.adapters.normalise import normalise_many

    raws = [RawIssue("90220", severity="INFO"), RawIssue("90220", severity="info "), RawIssue("90220", severity="WARNING")]  # fmt: skip
    got = normalise_many(_mapper(_row()), "amazon", raws)
    assert [(e.severity, e.blocking) for e in got] == [(Severity.WARNING, False)]
    # alone, the contract method still maps an INFO issue (total): a non-blocking warning
    assert normalise(_mapper(_row()), "amazon", raws[0]).blocking is False


def test_unknown_code_goes_to_staff_with_the_catalogue_texts() -> None:
    from app.services.resolution import catalog

    got = normalise(_mapper(_row()), "amazon", RawIssue("77777", "Something odd", "ERROR"))
    assert got.error_code is ErrorCode.MARKETPLACE_UNKNOWN_ERROR
    assert got.error_class is ErrorClass.UNKNOWN and got.actor == "staff"
    assert got.blocking is True and got.retryable is False
    assert (got.text, got.next_step) == (catalog.PLAIN_TEXT, catalog.SELLER_ACTION)
    assert (UNKNOWN_TEXT, UNKNOWN_NEXT_STEP) == (catalog.PLAIN_TEXT, catalog.SELLER_ACTION)


def test_a_category_row_matches_when_the_code_does_not() -> None:
    row = _row("INVALID_ATTRIBUTE", match_on="category")
    got = normalise(_mapper(row), "amazon", RawIssue("99999", categories=("INVALID_ATTRIBUTE",)))
    assert got.error_code is ErrorCode.VALUE_NOT_ALLOWED and got.raw_code == "99999"


def test_row_marked_unknown_still_goes_to_staff() -> None:
    row = _row(error_code=ErrorCode.MARKETPLACE_UNKNOWN_ERROR, error_class=ErrorClass.UNKNOWN)
    assert normalise(_mapper(row), "amazon", RawIssue("90220")).actor == "staff"


def test_blank_code_no_action_and_bad_field_still_valid() -> None:
    got = normalise(_mapper(_row(seller_action=None)), "amazon", RawIssue("", field="not a path"))
    assert got.raw_code == NO_RAW_CODE and got.field_hint is None
    mapped = normalise(
        _mapper(_row(seller_action=None, field_hint="content.title")), "amazon", RawIssue("90220")
    )
    assert mapped.field_hint == "content.title"
    assert mapped.next_step == NEXT_STEP[mapped.actor]


@settings(max_examples=150, deadline=None)
@given(
    code=st.one_of(st.none(), st.text(max_size=300)),
    message=st.text(max_size=4000),
    severity=st.one_of(
        st.none(), st.text(max_size=20), st.sampled_from(["ERROR", "WARNING", "INFO"])
    ),
    field=st.one_of(
        st.none(), st.text(max_size=40), st.sampled_from(["content.title", "images[0]"])
    ),
    categories=st.lists(st.text(max_size=30), max_size=4),
)
def test_normalise_is_total(
    code: str | None, message: str, severity: str | None, field: str | None, categories: list[str]
) -> None:
    raw = RawIssue(code, message, severity, tuple(categories), field)
    for rows in ((), (_row(code.strip()[:128]) if code and code.strip() else _row(),)):
        got = normalise(_mapper(*rows), "flipkart", raw)
        assert got.blocking is (got.severity is Severity.ERROR)
        NormalisedError.model_validate(got.model_dump(mode="json"))


def test_adapters_normalise_through_their_own_map() -> None:
    from tests.adapters.flipkart_support import flipkart_adapter

    raw = RawIssue("90220", "bad", "ERROR", field="attributes.color")
    amazon = amazon_adapter(build_fake(), rows=[_row()])
    assert amazon.normalise_error(raw).error_code is ErrorCode.VALUE_NOT_ALLOWED
    flipkart = flipkart_adapter(build_fake(), rows=[_row(marketplace="flipkart")])
    got = flipkart.normalise_error(raw)
    assert got.marketplace is Marketplace.FLIPKART and got.error_code is ErrorCode.VALUE_NOT_ALLOWED
    fake = FakeAdapter("amazon", error_map_rows=[_row()])
    assert fake.normalise_error(raw).actor == "seller"
    assert FakeAdapter("amazon").normalise_error(raw).actor == "staff"  # no map: unknown


# ---- per-field digests (DOC:398; design 2.3) ----


def _snapshot(**over: Any) -> SnapshotRead:
    content = {
        "title": "Navy Kurta",
        "bullets": ["Soft cotton", "Straight hem"],
        "description": "A navy kurta.",
        "backend_terms": "kurta",
        "brand": "Kuinn",
        "product_type": "KURTA",
    }
    content.update(over.pop("content", {}))
    attributes = over.pop("attributes", {"color": [{"value": "navy"}], "purchasable_offer": [1]})
    basis = {k: v for k, v in attributes.items() if k != "purchasable_offer"}
    values: dict[str, Any] = {
        "seller_sku": "SKU-1",
        "asin": "B0TEST0001",
        "product_type": "KURTA",
        "statuses": ("BUYABLE", "DISCOVERABLE"),
        "suppressed": False,
        "suppressed_signal": None,
        "attributes": attributes,
        "issues": [],
        "offers": [],
        "price": Decimal("499.00"),
        "content": content,
        "digest_basis": {"content": content, "attributes": basis},
    }
    values.update(over)
    return SnapshotRead(**values)


def test_field_digests_cover_each_field() -> None:
    digests = field_digests(_snapshot())
    assert digests is not None
    assert set(digests) == {
        "title",
        "bullets[0]",
        "bullets[1]",
        "description",
        "backend_terms",
        "brand",
        "product_type",
        "attributes.color",
        "price",
        "status",
    }
    assert all(len(v) == 64 and int(v, 16) >= 0 for v in digests.values())


def test_same_content_same_digests_and_one_change_moves_one_digest() -> None:
    base = field_digests(_snapshot())
    assert base == field_digests(_snapshot(content={"title": "  Navy Kurta "}))  # trimmed
    moved = field_digests(_snapshot(content={"bullets": ["Soft cotton", "Curved hem"]}))
    assert base is not None and moved is not None
    assert {k for k in base if base[k] != moved.get(k)} == {"bullets[1]"}
    priced = field_digests(_snapshot(price=Decimal("599.00")))
    assert priced is not None and {k for k in base if base[k] != priced[k]} == {"price"}
    hidden = field_digests(_snapshot(suppressed=True, suppressed_signal="search_suppressed"))
    assert hidden is not None and {k for k in base if base[k] != hidden[k]} == {"status"}


def test_field_digests_too_large_are_not_recorded() -> None:
    many = {f"attr_{i:05d}": [{"value": i}] for i in range(FIELD_DIGESTS_MAX_TEXT // 70)}
    assert field_digests(_snapshot(attributes=many)) is None


def test_content_digest_unchanged_by_the_shared_canonical_rule() -> None:
    import hashlib

    from app.services.listing_snapshots import content_digest

    snap = _snapshot()
    text = json.dumps(
        {
            "attributes": {"color": [{"value": "navy"}]},
            "content": dict(sorted(snap.content.items())),
        },
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
    )
    assert canonical_json(snap.digest_basis) == text
    assert content_digest(snap) == hashlib.sha256(text.encode("utf-8")).digest()


def test_snapshot_row_carries_both_new_columns() -> None:
    from datetime import UTC, datetime

    from app.services.listing_snapshots import _row as snapshot_row

    now = datetime(2026, 12, 8, tzinfo=UTC)
    plain = snapshot_row(
        _snapshot(),
        None,
        None,
        account_id=uuid.uuid4(),
        marketplace="amazon",
        origin="sync",
        now=now,
    )
    assert plain["field_digests"] == field_digests(_snapshot())
    assert plain["normalised_errors"] is None  # not normalised: SQL NULL, "not recorded"
    errors = ({"raw_code": "x"},)
    with_errors = snapshot_row(
        _snapshot(normalised_errors=errors),
        None,
        None,
        account_id=uuid.uuid4(),
        marketplace="amazon",
        origin="sync",
        now=now,
    )
    assert with_errors["normalised_errors"] == [{"raw_code": "x"}]


def test_a_failing_field_digest_never_stops_the_v1_row(monkeypatch: pytest.MonkeyPatch) -> None:
    from datetime import UTC, datetime

    from app.services import listing_snapshots as service
    from structlog.testing import capture_logs

    def broken(_snapshot: Any) -> Any:
        raise TypeError("not serialisable")

    monkeypatch.setattr(service, "field_digests", broken)
    with capture_logs() as logs:
        row = service._row(
            _snapshot(),
            None,
            None,
            account_id=uuid.uuid4(),
            marketplace="amazon",
            origin="sync",
            now=datetime(2026, 12, 8, tzinfo=UTC),
        )
    assert row["field_digests"] is None and row["content_digest"]  # the V1 row stands
    (line,) = [e for e in logs if e["event"] == "snapshot.field_digests_failed"]
    assert line["error"] == "TypeError"


# ---- read_snapshot (M2-02) ----


async def _amazon_live(issues: list[Any], rows: Any = ()) -> tuple[Any, Any, Any]:
    app = build_fake()
    adapter = amazon_adapter(app, rows=rows)
    sent = _five()
    await adapter.create_listing(sent)
    app.state.fake.spapi_items[(SELLER, sent.seller_sku)]["issues"] = issues
    return app, adapter, sent


async def test_amazon_read_snapshot_has_digests_and_normalised_errors() -> None:
    issues = [
        {
            "code": "90220",
            "message": "bad title",
            "severity": "ERROR",
            "attributeNames": ["item_name"],
        },
        {"code": "55555", "message": "odd", "severity": "WARNING", "attributeNames": []},
    ]
    _, adapter, sent = await _amazon_live(issues, rows=[_row()])
    got = await adapter.read_snapshot(sent.seller_sku, listing_id=sent.listing_id)
    assert isinstance(got, SnapshotResult) and got.outcome == "read"
    assert got.snapshot is not None and got.snapshot.seller_sku == sent.seller_sku
    assert got.snapshot.attributes  # attribute values come back (DOC 2.11)
    assert got.field_digests == field_digests(got.snapshot)
    errors = [NormalisedError.model_validate(e) for e in got.snapshot.normalised_errors or ()]
    assert [(e.raw_code, e.severity, e.blocking, e.error_class) for e in errors] == [
        ("90220", Severity.ERROR, True, ErrorClass.INVALID_VALUE),
        ("55555", Severity.WARNING, False, ErrorClass.UNKNOWN),
    ]
    assert errors[0].field_hint == "content.title"  # placed as V1's read places it
    assert errors[0].actor == "staff"  # V1 lane for VALUE_NOT_ALLOWED on content.title: staff
    assert errors[1].actor == "staff"  # unknown code


async def test_amazon_read_snapshot_same_listing_same_digests() -> None:
    _, adapter, sent = await _amazon_live([])
    first = await adapter.read_snapshot(sent.seller_sku)
    second = await adapter.read_snapshot(sent.seller_sku)
    assert first.field_digests == second.field_digests and first.field_digests is not None


async def test_amazon_get_listing_with_snapshot_carries_normalised_errors() -> None:
    """The status sync's own read (`get_listing(with_snapshot=True)`) gets them too, so every
    stored snapshot records them; the V1 read without a snapshot is unchanged."""
    issues = [{"code": "90220", "message": "bad", "severity": "ERROR", "attributeNames": ["color"]}]
    _, adapter, sent = await _amazon_live(issues, rows=[_row()])
    got = await adapter.get_listing(sent.seller_sku, with_snapshot=True)
    assert got.snapshot is not None and len(got.snapshot.normalised_errors) == 1
    plain = await adapter.get_listing(sent.seller_sku)
    assert getattr(plain, "snapshot", None) is None


async def test_amazon_read_snapshot_not_found_and_unavailable_are_results() -> None:
    app = build_fake()
    adapter = amazon_adapter(app)
    missing = await adapter.read_snapshot("NO-SUCH-SKU")
    assert missing.outcome == "not_found" and missing.snapshot is None
    _, adapter, sent = await _amazon_live([])
    adapter._client._http._transport = httpx.MockTransport(lambda _r: httpx.Response(503))
    down = await adapter.read_snapshot(sent.seller_sku)
    assert down.outcome == "unavailable" and down.error_code is not None


async def test_amazon_read_snapshot_timeout_is_unavailable() -> None:
    def slow(_request: httpx.Request) -> httpx.Response:
        raise httpx.ReadTimeout("slow")

    app = build_fake()
    adapter = amazon_adapter(app, transport=httpx.MockTransport(slow))
    got = await adapter.read_snapshot("SKU-1")
    assert got.outcome == "unavailable" and got.reason == SNAPSHOT_FAILED
    assert got.error_code is ErrorCode.MARKETPLACE_UNAVAILABLE


async def test_amazon_snapshot_keeps_reading_when_normalising_fails(monkeypatch: pytest.MonkeyPatch) -> None:  # fmt: skip
    from app.adapters.amazon import adapter as amazon_module

    def broken(*_a: Any, **_k: Any) -> Any:
        raise RuntimeError("boom")

    monkeypatch.setattr(amazon_module, "normalise_many", broken)
    _, adapter, sent = await _amazon_live([{"code": "1", "severity": "ERROR"}])
    got = await adapter.read_snapshot(sent.seller_sku)
    assert got.outcome == "read" and got.snapshot is not None
    assert got.snapshot.normalised_errors is None  # not recorded, never a wrong value


async def test_flipkart_read_snapshot_is_unsupported_without_a_call() -> None:
    from tests.adapters.flipkart_support import flipkart_adapter

    calls: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        return httpx.Response(200, json={})

    adapter = flipkart_adapter(build_fake(), transport=httpx.MockTransport(handler))
    got = await adapter.read_snapshot("SKU-1")
    assert got.outcome == "unsupported" and got.reason and calls == []


async def test_fake_read_snapshot() -> None:
    fake = FakeAdapter("amazon", error_map_rows=[_row()])
    sent = contract_item()
    await fake.create_listing(sent)
    fake.snapshot_issues[sent.seller_sku] = [
        {"code": "90220", "message": "bad", "severity": "ERROR", "field": "attributes.color"}
    ]
    got = await fake.read_snapshot(sent.seller_sku)
    assert got.outcome == "read" and got.snapshot is not None
    assert got.snapshot.content["title"] == sent.listing.content.title
    assert got.field_digests is not None and "title" in got.field_digests
    (error,) = got.snapshot.normalised_errors or ()
    assert error["actor"] == "seller" and error["field_hint"] == "attributes.color"
    assert (await fake.read_snapshot("NOPE")).outcome == "not_found"
    fake.snapshot_unsupported = True
    assert (await fake.read_snapshot(sent.seller_sku)).outcome == "unsupported"


# ---- validate (DOC 2.13 step 2) ----


def _issue(message: str = "Amazon refused the colour", severity: Severity = Severity.ERROR) -> ErrorItem:  # fmt: skip
    return ErrorItem(
        field="attributes.color",
        error_code=ErrorCode.VALUE_NOT_ALLOWED,
        message=message,
        severity=severity,
        source=ErrorSource.AMAZON_ADAPTER,
        retryable=False,
    )


def _full(check: FixCheck) -> FixValidation:
    """The marketplace check fits the contract's four-check record (fix_events.validation)."""
    done = FixCheck(check="deterministic", outcome="passed")
    stopped = check.outcome not in ("passed", "not_validated")
    rest = [
        FixCheck(check=name, outcome="not_run" if stopped else "passed")
        for name in ("rescore", "regression")
    ]
    return FixValidation(checks=[done, check, *rest], passed=not stopped)


def _cells(*usable: str, marketplace: Marketplace = Marketplace.AMAZON) -> CapabilityMatrix:
    rows = {c: CapabilityRow(capability=c, access="yes", status="api_validated") for c in usable}  # fmt: skip
    return CapabilityMatrix(marketplace, rows)


def _seeded(marketplace: str) -> CapabilityMatrix:
    cells = _seed()[marketplace]["capabilities"]
    rows = {c["capability"]: CapabilityRow.model_validate(c) for c in cells}
    return CapabilityMatrix(Marketplace(marketplace), rows)


DRY_RUN = _cells("validate_dry_run")  # a dry run and no schema source


async def test_fake_validate_clean_dry_run_passes() -> None:
    got = await FakeAdapter("amazon").validate(contract_item(), capabilities=DRY_RUN)
    assert isinstance(got, MarketplaceValidation)
    assert got.check.check == "marketplace" and got.outcome == "passed" and got.dry_run
    assert got.passed and _full(got.check).passed
    assert got.schema_checked and not got.could_not_run and got.check.reasons == []


async def test_fake_validate_issues_fail_with_reasons() -> None:
    fake = FakeAdapter("amazon")
    fake.preview_errors = [_issue()]
    got = await fake.validate(contract_item(), capabilities=DRY_RUN)
    assert got.outcome == "failed" and not got.passed and not got.could_not_run
    assert got.check.reasons == [DRY_RUN_INVALID, "Amazon refused the colour"]
    assert got.errors == (_issue(),)
    assert not _full(got.check).passed


async def test_fake_validate_warning_only_passes() -> None:
    fake = FakeAdapter("amazon")

    async def warn_only(item: Any) -> RemotePreview:
        return RemotePreview(status="issues", errors=(_issue(severity=Severity.WARNING),), per_sku={"x": "VALID"})  # fmt: skip

    fake.preview_remote = warn_only  # type: ignore[method-assign]
    assert (await fake.validate(contract_item(), capabilities=DRY_RUN)).outcome == "passed"


async def test_fake_validate_invalid_verdict_without_items_fails() -> None:
    fake = FakeAdapter("amazon")

    async def invalid(item: Any) -> RemotePreview:
        return RemotePreview(status="issues", per_sku={"x": "INVALID"})

    fake.preview_remote = invalid  # type: ignore[method-assign]
    got = await fake.validate(contract_item(), capabilities=DRY_RUN)
    assert got.outcome == "failed" and got.check.reasons == [DRY_RUN_INVALID]
    assert not got.could_not_run and got.dry_run


async def test_fake_validate_failed_dry_run_could_not_run() -> None:
    fake = FakeAdapter("amazon")
    fake.preview_status = "failed"
    got = await fake.validate(contract_item(), capabilities=DRY_RUN)
    assert got.outcome == "failed" and not got.applied and got.could_not_run
    assert got.check.reasons == [DRY_RUN_FAILED]
    assert not _full(got.check).passed  # fail closed: the contract's marketplace step


async def test_fake_validate_applied_dry_run_is_the_alarm() -> None:
    fake = FakeAdapter("amazon")
    fake.preview_status, fake.preview_applied = "failed", True
    got = await fake.validate(contract_item(), capabilities=DRY_RUN)
    assert got.outcome == "failed" and got.applied and not got.could_not_run
    assert got.check.reasons == [DRY_RUN_APPLIED]


async def test_validate_dry_run_error_is_a_failed_result_not_a_raise() -> None:
    from app.adapters.base import RateLimited, marketplace_failure

    fake = FakeAdapter("amazon")

    async def throttled(item: Any) -> RemotePreview:
        raise RateLimited(marketplace_failure("amazon", ErrorCode.RATE_LIMITED, "Throttled."))

    fake.preview_remote = throttled  # type: ignore[method-assign]
    got = await fake.validate(contract_item(), capabilities=DRY_RUN)
    assert got.outcome == "failed" and got.dry_run and got.errors[0].error_code == "RATE_LIMITED"
    assert got.could_not_run and got.check.reasons[0] == DRY_RUN_FAILED


async def test_validate_without_a_dry_run_is_not_validated() -> None:
    fake = FakeAdapter("flipkart", dry_run=False)
    got = await fake.validate(contract_item(), capabilities=_cells("validate_dry_run"))
    assert got.outcome == "not_validated" and not got.dry_run and got.passed
    assert got.check.reasons == [NO_DRY_RUN]
    assert _full(got.check).passed and fake.preview_calls == 0


async def test_validate_with_the_dry_run_capability_missing_is_not_validated() -> None:
    fake = FakeAdapter("amazon")
    got = await fake.validate(contract_item(), capabilities=CapabilityMatrix(Marketplace.AMAZON))
    assert got.outcome == "not_validated" and fake.preview_calls == 0
    assert got.check.reasons == [DRY_RUN_OFF]


def test_validate_requires_the_matrix() -> None:
    """The gate is never skipped: `capabilities` is a required keyword."""
    import inspect

    from app.adapters.base import MarketplaceAdapter

    param = inspect.signature(MarketplaceAdapter.validate).parameters["capabilities"]
    assert param.kind is inspect.Parameter.KEYWORD_ONLY
    assert param.default is inspect.Parameter.empty


async def test_amazon_validate_unmapped_category_fails_locally_without_a_call() -> None:
    app = build_fake()
    got = await amazon_adapter(app).validate(contract_item(), capabilities=_seeded("amazon"))
    assert got.outcome == "failed" and not got.dry_run
    assert any(e.error_code is ErrorCode.CATEGORY_NOT_MAPPED for e in got.errors)
    assert list(app.state.fake.calls) == []


async def test_amazon_validate_runs_the_validation_preview() -> None:
    app = build_fake()
    got = await amazon_adapter(app).validate(_five(), capabilities=_seeded("amazon"))
    assert got.outcome == "passed" and got.dry_run
    assert app.state.fake.spapi_items == {}  # a dry run stores nothing
    # Amazon has a schema source, and this item carries no stored schema: said, not hidden
    assert not got.schema_checked and got.check.reasons == [SCHEMA_NOT_CHECKED]


async def test_amazon_validate_with_a_refusing_stored_schema_fails_before_the_dry_run() -> None:
    import dataclasses

    from tests.adapters.amazon_support import amazon_item, listing

    from .test_amazon_schema_check import kurta, ready

    app = build_fake()
    sent = dataclasses.replace(amazon_item(listing(fit=None)), product_type_schema=await ready(kurta()))  # fmt: skip
    got = await amazon_adapter(app).validate(sent, capabilities=_seeded("amazon"))
    assert got.outcome == "failed" and not got.dry_run and got.schema_checked
    assert [e.error_code for e in got.errors] == [ErrorCode.MISSING_ATTRIBUTE]
    assert app.state.fake.spapi_preview_calls == 0


async def test_amazon_validate_with_a_passing_stored_schema_is_schema_checked() -> None:
    import dataclasses

    from tests.adapters.amazon_support import amazon_item

    from .test_amazon_schema_check import kurta, ready

    # the image refs stay on the item: the local schema check needs the main image, and the dry
    # run leaves images out by itself (SI11)
    app = build_fake()
    sent = dataclasses.replace(amazon_item(), product_type_schema=await ready(kurta()))
    got = await amazon_adapter(app).validate(sent, capabilities=_seeded("amazon"))
    assert got.outcome == "passed" and got.dry_run and got.schema_checked
    assert got.check.reasons == [] and app.state.fake.spapi_preview_calls == 1
    assert app.state.fake.spapi_items == {}


async def test_amazon_validate_invalid_verdict_fails() -> None:
    import dataclasses

    from tests.adapters.amazon_support import amazon_item, seed_error_rows

    sent = dataclasses.replace(amazon_item(), image_refs={})
    issue = {
        "code": "99300",
        "message": "Colour is not accepted",
        "severity": "ERROR",
        "attributeNames": ["color"],
        "categories": ["INVALID_ATTRIBUTE"],
    }
    reply = {"sku": sent.seller_sku, "status": "INVALID", "issues": [issue]}
    transport = httpx.MockTransport(lambda _r: httpx.Response(200, json=reply))
    adapter = amazon_adapter(build_fake(), rows=seed_error_rows(), transport=transport)
    got = await adapter.validate(sent, capabilities=_seeded("amazon"))
    assert got.outcome == "failed" and got.dry_run and not got.could_not_run
    assert got.check.reasons[0] == DRY_RUN_INVALID
    assert [e.error_code for e in got.errors] == [ErrorCode.VALUE_NOT_ALLOWED]


async def test_amazon_validate_unread_verdict_is_the_applied_alarm() -> None:
    import dataclasses

    from tests.adapters.amazon_support import amazon_item

    app = build_fake()
    sent = dataclasses.replace(amazon_item(), image_refs={})
    app.state.fake.spapi_preview_reply[sent.seller_sku] = "ACCEPTED"
    got = await amazon_adapter(app).validate(sent, capabilities=_seeded("amazon"))
    assert got.outcome == "failed" and got.applied and got.check.reasons[0] == DRY_RUN_APPLIED


async def test_amazon_validate_non_200_could_not_run() -> None:
    import dataclasses

    from tests.adapters.amazon_support import amazon_item

    sent = dataclasses.replace(amazon_item(), image_refs={})
    adapter = amazon_adapter(build_fake(), transport=httpx.MockTransport(lambda _r: httpx.Response(400, json={})))  # fmt: skip
    got = await adapter.validate(sent, capabilities=_seeded("amazon"))
    assert got.outcome == "failed" and not got.applied and got.could_not_run
    assert got.check.reasons[0] == DRY_RUN_FAILED


async def test_amazon_validate_with_publishing_paused_could_not_run(monkeypatch: pytest.MonkeyPatch) -> None:  # fmt: skip
    import dataclasses

    from app.adapters.amazon import client as amazon_client
    from tests.adapters.amazon_support import amazon_item

    monkeypatch.setattr(amazon_client, "publish_enabled", lambda *_a, **_k: False)
    app = build_fake()
    sent = dataclasses.replace(amazon_item(), image_refs={})
    got = await amazon_adapter(app).validate(sent, capabilities=_seeded("amazon"))  # never raises
    assert got.outcome == "failed" and got.could_not_run and not got.applied
    assert app.state.fake.spapi_preview_calls == 0  # refused before anything was sent


async def test_flipkart_validate_has_no_dry_run() -> None:
    from tests.adapters.flipkart_support import flipkart_adapter, prepare

    calls: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        return httpx.Response(200, json={})

    adapter = flipkart_adapter(build_fake(), transport=httpx.MockTransport(handler))
    sent = prepare(contract_item())
    # its seeded matrix has no dry run cell usable
    seeded = await adapter.validate(sent, capabilities=_seeded("flipkart"))
    assert seeded.outcome == "not_validated" and seeded.check.reasons == [DRY_RUN_OFF]
    # even with the cell usable, the adapter has no dry run
    got = await adapter.validate(sent, capabilities=_cells("validate_dry_run", marketplace=Marketplace.FLIPKART))  # fmt: skip
    assert got.outcome == "not_validated" and got.check.reasons == [NO_DRY_RUN]
    assert not got.dry_run and calls == []


# ---- capabilities (DOC 2.11, :335; design 2.7) ----


class _Source:
    def __init__(self, rows: Mapping[str, Mapping[str, list[dict[str, Any]]]]) -> None:
        self.rows = rows
        self.asked: list[str] = []

    async def current(self, marketplace: str) -> dict[str, CapabilityRow]:
        self.asked.append(marketplace)
        cells = self.rows.get(marketplace, {}).get("capabilities", [])
        return {c["capability"]: CapabilityRow.model_validate(c) for c in cells}


def _seed() -> dict[str, dict[str, list[dict[str, Any]]]]:
    return {m["marketplace"]: m for m in json.loads(SEED.read_text("utf-8"))}


async def test_capabilities_read_the_matrix_and_a_missing_cell_is_unsupported() -> None:
    source = _Source({"amazon": {"capabilities": [{"capability": "read_listing", "access": "yes", "status": "live_tested"}]}})  # fmt: skip
    matrix = await FakeAdapter("amazon").capabilities(source)
    assert source.asked == ["amazon"]
    assert matrix.support("read_listing") == "live_tested" and matrix.usable("read_listing")
    assert matrix.support("read_issues") == "unsupported" and not matrix.usable("read_issues")
    assert matrix.missing(["read_listing", "read_issues"]) == ("read_issues",)


def test_role_pending_or_limited_rules() -> None:
    pending = CapabilityRow(capability="read_listing", access="role_pending", status="limited")
    limited = CapabilityRow(capability="read_issues", access="yes", status="limited")
    matrix = CapabilityMatrix(Marketplace.FLIPKART, {"read_listing": pending, "read_issues": limited})  # fmt: skip
    assert not matrix.usable("read_listing")  # no access yet
    assert matrix.usable("read_issues")  # limited is still usable
    assert "pending" in unsupported_checks(matrix, ["C01"])["C01"]


async def test_seeded_matrix_gates_listing_health_checks() -> None:
    source = _Source(_seed())
    amazon = await amazon_adapter(build_fake()).capabilities(source)
    assert unsupported_checks(amazon, CHECK_CAPABILITIES) == {}
    from tests.adapters.flipkart_support import flipkart_adapter

    flipkart = await flipkart_adapter(build_fake()).capabilities(source)
    gaps = unsupported_checks(flipkart, CHECK_CAPABILITIES)
    assert set(gaps) == set(CHECK_CAPABILITIES)
    assert all(text.startswith("Not measured: Flipkart") for text in gaps.values())
    empty = CapabilityMatrix(Marketplace.MYNTRA)
    assert set(unsupported_checks(empty, ["C01", "C02", "A01"])) == {"C01", "C02"}


V1_GLOBS = (
    "workers/publish*.py",
    "services/publish*.py",
    "workers/status_sync*.py",
    "services/status_sync*.py",
    "workers/sync_jobs.py",
    "workers/readers.py",
    "workers/adapters.py",
    "workers/remote_preview.py",
    "workers/previewers.py",
    "workers/amazon_preview.py",
    "services/adapter_input.py",
    "services/tenant_create.py",
)


def _v1_modules() -> list[Path]:
    found: list[Path] = []
    for pattern in V1_GLOBS:
        matched = sorted(APP.glob(pattern))
        assert matched, f"{pattern} names no V1 module: update the guard"  # never a silent skip
        found += matched
    return found


def test_capabilities_never_gate_v1() -> None:
    """Capabilities gate V2 Listing Health only: no V1 publish, create, update, preview or status
    sync module imports the matrix module (either import form) or touches `capabilities` or
    `validate_dry_run`. It checks each listed module's own source, not what it imports."""
    offenders: dict[str, list[str]] = {}
    for path in _v1_modules():
        tree = ast.parse(path.read_text("utf-8"))
        found = []
        for node in ast.walk(tree):
            if isinstance(node, ast.ImportFrom) and node.module and "capabilities" in node.module:
                found.append(node.module)
            if isinstance(node, ast.ImportFrom) and any(
                "capabilities" in alias.name for alias in node.names
            ):
                found.append(f"{node.module}.{[a.name for a in node.names]}")
            if isinstance(node, ast.Import):
                found += [a.name for a in node.names if "capabilities" in a.name]
            if isinstance(node, ast.Attribute) and node.attr in (
                "capabilities",
                "validate_dry_run",
            ):
                found.append(node.attr)
        if found:
            offenders[str(path.relative_to(APP))] = found
    assert offenders == {}
    assert len(_v1_modules()) >= 14


def test_check_capabilities_are_pinned() -> None:
    """The check -> capability table (a decided constant): C04 is the restrictions precheck
    (DOC:241), which rides on catalog search, never the offer read."""
    assert dict(CHECK_CAPABILITIES) == {
        "C01": ("read_listing",),
        "C02": ("read_issues",),
        "C04": ("catalog_search",),
        "C05": ("schema_source",),
        "K06": ("search_terms_field",),
    }


async def test_a_refused_sku_is_a_typed_result_never_a_raise() -> None:
    adapter = amazon_adapter(build_fake())
    got = await adapter.read_snapshot("..")
    assert got.outcome == "unavailable" and got.error_code is ErrorCode.VALIDATION_FAILED

    fake = FakeAdapter("amazon")

    async def refused(item: Any) -> RemotePreview:
        raise ValueError("refused sku")

    fake.preview_remote = refused  # type: ignore[method-assign]
    checked = await fake.validate(contract_item(), capabilities=DRY_RUN)
    assert checked.outcome == "failed" and checked.check.reasons == [SNAPSHOT_REFUSED]
    assert not checked.could_not_run  # such a SKU can never be sent: not worth a retry
