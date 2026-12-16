"""v2-5 W2-A: the Kuinn-rooted regression pin's capture (CODE-PLAN "Prod rollout" step 1).

`capture()` runs a Kuinn listing (not adopted) through the publish planner (`_plan_new`), the
send (`_send` on the real Amazon adapter over the in-process fake SP-API) and the three approve
gates (`_image_gate`, `_adapter_gate`, `_preview_gate`), and returns what they did: the planned
operation and paths, every marketplace request (method, path, JSON body) and each gate's
refusal. The fixture `tests/fixtures/adopted_publish_inert/kuinn.json` was written by this
function on the pre-W2-A tree (01f57979); the pin test asserts the same result after W2-A.

`adopted=True` marks the listing adopted the way W2-A's read does (the guard-must-fail lever).
Write the fixture again only on purpose: `ADOPTED_PIN_WRITE=1`.
"""

from __future__ import annotations

import json
import uuid
from collections.abc import Awaitable, Callable
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from mkos_schemas.codes import ErrorCode
from mkos_schemas.enums import ErrorSource, JobKind, Severity
from mkos_schemas.errors import ErrorItem, ErrorReport

FIXTURE = Path(__file__).resolve().parents[1] / "fixtures" / "adopted_publish_inert" / "kuinn.json"
SKU = "PIN-SKU-1"
TENANT = uuid.UUID("00000000-0000-4000-8000-0000000000a1")
JOB = uuid.UUID("00000000-0000-4000-8000-0000000000b1")
VERSION = uuid.UUID("00000000-0000-4000-8000-0000000000c1")
PUBLISHED = uuid.UUID("00000000-0000-4000-8000-0000000000c0")


def _item(key: str) -> Any:
    from tests.adapters.amazon_support import amazon_item

    return amazon_item(sku=SKU, key=key)


class _Recorder:
    """Every write the Amazon adapter sends: (method, sku, body)."""

    def __init__(self, adapter: Any) -> None:
        self.sent: list[dict[str, Any]] = []
        client = adapter._client
        put, patch = client.put, client.patch

        async def put_spy(sku: str, body: dict[str, Any]) -> Any:
            self.sent.append({"method": "PUT", "sku": sku, "body": body})
            return await put(sku, body)

        async def patch_spy(sku: str, body: dict[str, Any]) -> Any:
            self.sent.append({"method": "PATCH", "sku": sku, "body": body})
            return await patch(sku, body)

        client.put, client.patch = put_spy, patch_spy


def _prepared(item: Any, *, published: bool, adopted: bool, **over: Any) -> Any:
    from app.workers.publish import Prepared

    listing = SimpleNamespace(
        id=item.listing_id,
        marketplace="amazon",
        published_version_id=PUBLISHED if published else None,
    )
    prep = Prepared(
        listing=listing,
        version_id=VERSION,
        created_by=uuid.uuid4(),
        account_id=uuid.uuid4(),
        source=None,  # type: ignore[arg-type]  # the planner never reads it
        approve_digest=None,
        facts=None,
        **over,
    )
    if adopted:
        _mark_adopted(prep, item)
    return prep


def _mark_adopted(prep: Any, item: Any) -> None:
    """The W2-A read's result for an adopted listing whose published text differs from the
    item's in the title only (absent before W2-A: then the lever does nothing)."""
    from app.services.publish_rules import adopted_patch_paths

    if not hasattr(prep, "adopted"):
        return
    published = item.listing.model_copy(
        update={
            "content": item.listing.content.model_copy(update={"title": "An older title"}),
        }
    )
    prep.adopted = True
    prep.adopted_sku = item.seller_sku
    prep.adopted_paths = adopted_patch_paths(published, item.listing)


def _ctx() -> Any:
    from app.workers.registry import JobContext

    return JobContext(
        job_run_id=JOB, tenant_id=TENANT, kind=JobKind.LISTING_PUBLISH, request_id="pin"
    )


def _payload(item: Any, mode: str = "publish") -> Any:
    from app.workers.payloads import PublishJobPayload

    return PublishJobPayload(listing_id=item.listing_id, listing_version_id=VERSION, mode=mode)


async def _publish_cases(adopted: bool) -> dict[str, Any]:
    from app.workers import publish
    from tests.adapters.amazon_support import amazon_adapter
    from tests.support.fake_marketplace import build_fake

    out: dict[str, Any] = {}
    adapter = amazon_adapter(build_fake())
    recorder = _Recorder(adapter)
    cases: list[tuple[str, bool, str, dict[str, Any]]] = [
        ("first_publish", False, "publish", {}),
        ("next_version", True, "publish", {}),
        ("field_retry", True, "retry_fields", {"retry_paths": {SKU: ("content.title",)}}),
    ]
    for name, published, mode, over in cases:
        item = _item(f"pin-{name}")
        prep = _prepared(item, published=published, adopted=adopted, **over)
        result: dict[str, Any]
        try:
            plan = publish._plan_new(_ctx(), prep, _payload(item, mode))
        except Exception as exc:  # the job's refusal is part of what is pinned
            out[name] = {"refused": _refusal(exc)}
            continue
        recorder.sent.clear()
        result = {
            "operation": plan.operation,
            "per_sku": (
                None
                if plan.per_sku is None
                else {k: list(v) for k, v in sorted(plan.per_sku.items())}
            ),
        }
        try:
            sent = await publish._send(adapter, item, plan.operation, plan.per_sku)
            result["status"] = sent.status
        except Exception as exc:
            result["send_error"] = type(exc).__name__
        result["requests"] = [json.loads(json.dumps(r, sort_keys=True)) for r in recorder.sent]
        out[name] = result
    return out


def _refusal(exc: BaseException) -> dict[str, Any]:
    report = getattr(exc, "report", None)
    if report is None:
        return {"error": type(exc).__name__}
    return {"error_code": report.error_code.value if report.error_code else None}


# ---- the approve gates ----


def _error(field: str, code: ErrorCode, source: ErrorSource = ErrorSource.SCHEMA) -> ErrorItem:
    return ErrorItem(
        field=field,
        error_code=code,
        severity=Severity.ERROR,
        message="pinned",
        source=source,
        retryable=False,
    )


def _issue_row(listing: Any, field: str) -> Any:
    return SimpleNamespace(
        listing_version_id=listing.current_version_id,
        field_path=field,
        error_code=ErrorCode.MISSING_ATTRIBUTE.value,
        plain_message=None,
        message="pinned preview error",
        marketplace_code="90220",
    )


class _Issues:
    def __init__(self, rows: list[Any]) -> None:
        self.rows = rows

    async def open_errors(self, *_a: Any, **_k: Any) -> list[Any]:
        return self.rows


class _Listings:
    def __init__(self, rooted: bool) -> None:
        self.rooted = rooted

    async def import_rooted(self, _listing_id: uuid.UUID) -> bool:
        return self.rooted


class _Versions:
    def __init__(self, rows: dict[uuid.UUID, Any]) -> None:
        self.rows = rows

    async def get(self, _listing_id: uuid.UUID, version_id: uuid.UUID) -> Any:
        return self.rows.get(version_id)


def _gate_world(adopted: bool) -> tuple[Any, Any, Any]:
    from app.services import review

    body = _item("gate").listing
    listing = SimpleNamespace(
        id=body.listing_id,
        product_id=body.product_id,
        marketplace="amazon",
        category=body.category,
        current_version_id=VERSION,
        published_version_id=PUBLISHED,
    )
    current = SimpleNamespace(
        id=VERSION,
        version=2,
        locale="en-IN",
        content_json=body.model_dump(mode="json"),
        image_reports_json=[],
    )
    older = body.model_copy(
        update={"content": body.content.model_copy(update={"title": "An older title"})}
    )
    published = SimpleNamespace(
        id=PUBLISHED,
        version=1,
        locale="en-IN",
        content_json=older.model_dump(mode="json"),
        image_reports_json=[],
    )
    uow = SimpleNamespace(
        listing_issues=_Issues(
            [_issue_row(listing, "attributes.color"), _issue_row(listing, "content.title")]
        ),
        listings=_Listings(adopted),
        listing_versions=_Versions({VERSION: current, PUBLISHED: published}),
    )
    ctx = review._Ctx(
        uow=uow,  # type: ignore[arg-type]
        principal=None,  # type: ignore[arg-type]
        http_key="pin",
        batch_id=uuid.uuid4(),
        multi=False,
        versions={VERSION: current},
        image_reports={},
    )
    return ctx, listing, current


def _refused(exc: BaseException) -> dict[str, Any]:
    report = exc.report  # type: ignore[attr-defined]
    return {
        "code": exc.code.value,  # type: ignore[attr-defined]
        "fields": sorted({e.field for e in report.blocking}),
    }


async def _gate_cases(monkeypatch: pytest.MonkeyPatch, adopted: bool) -> dict[str, Any]:
    from app.services import review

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
        errors = [
            _error("attributes.color", ErrorCode.MISSING_ATTRIBUTE),
            _error("content.title", ErrorCode.MISSING_ATTRIBUTE),
            _error("listing", ErrorCode.CATEGORY_NOT_MAPPED),
        ]
        return ErrorReport(status="failed", errors=errors, listing_id=listing_id)

    monkeypatch.setattr(review, "listing_findings", findings)
    monkeypatch.setattr(review, "adapter_check", check)
    ctx, listing, version = _gate_world(adopted)
    changed = await _changed(ctx, listing, version)
    out: dict[str, Any] = {}
    calls: dict[str, Callable[[], Awaitable[None]]] = {
        "image": lambda: review._image_gate(ctx, listing, version, *changed),
        "adapter": lambda: review._adapter_gate(ctx, listing, *changed),
        "preview": lambda: review._preview_gate(ctx, listing, *changed),
    }
    for name, call in calls.items():
        try:
            await call()
            out[name] = "passed"
        except review.Refused as exc:
            out[name] = _refused(exc)
    return out


async def _changed(ctx: Any, listing: Any, version: Any) -> tuple[Any, ...]:
    """What approve passes the gates for this listing: nothing before W2-A; after it, the
    adopted diff (None for a Kuinn listing), read the way `_approve_one` reads it."""
    from app.services import review

    reader = getattr(review, "adopted_changed", None)
    if reader is None:
        return ()
    return (await reader(ctx.uow, listing, version),)


async def capture(monkeypatch: pytest.MonkeyPatch, *, adopted: bool = False) -> dict[str, Any]:
    return {
        "publish": await _publish_cases(adopted),
        "gates": await _gate_cases(monkeypatch, adopted),
    }


def stored() -> dict[str, Any]:
    return json.loads(FIXTURE.read_text(encoding="utf-8"))  # type: ignore[no-any-return]


def write(result: dict[str, Any]) -> None:
    FIXTURE.parent.mkdir(parents=True, exist_ok=True)
    FIXTURE.write_text(json.dumps(result, indent=2, sort_keys=True) + "\n", encoding="utf-8")


__all__ = ["capture", "stored", "write"]
