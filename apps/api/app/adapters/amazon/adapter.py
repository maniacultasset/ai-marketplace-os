"""`AmazonAdapter`: the `MarketplaceAdapter` over SP-API Listings Items (spec L5272, L10529-10561;
invariants 1, 4, 8, 9, 10; S20 T11, T12).

- `create_listing`: `check()` errors block the whole listing (a `failed` result, nothing sent).
  Otherwise one PUT per item, sequentially, never concurrently (D11): a standalone item, or the
  parent then each child (a family is one unit, ADR-0007 §3). A parent that comes back INVALID
  sends no child (children `skipped`).
- Results per field and per item (D5): an ERROR issue fails the paths that feed its attributes
  (`reverse_index`); an issue naming no attribute fails `listing` or the error-map row's
  `field_hint`; a WARNING issue leaves the field `succeeded` with a warning item (C7); INFO is
  dropped. INVALID fails the named paths and skips the rest. ACCEPTED is not "live" (open
  decision 27, DW1): an accepted item is `processing`.
- C2: a known failure (429 past the budget, auth, connect, a failed GET) is raised only when
  nothing was applied. After at least one applied item the result is `partially_published`:
  the applied items keep their results, the failing item is `failed` with that code, the rest
  `skipped`, and `error` carries the code. An ambiguous failure after a write is always raised
  (`MarketplaceAmbiguous`) with the applied items in `completed`, so S21 reads before retrying.
- `update_listing(item, fields={sku: paths})`: one PATCH per named SKU, `replace` ops for exactly
  the attributes those paths feed; a path that shares its attribute (`generic_keyword`) expands
  to every path feeding it, so the full value is sent and each path is reported (C6).
- `publish_listing` is `create_listing`: Listings Items PUT is create-or-replace (C11, DW1).
- `get_listing` (S21 CP6): BUYABLE -> live; an item-level ERROR issue and no BUYABLE -> rejected;
  attribute ERROR issues and no BUYABLE -> partially live (S20) with `not_buyable` (Amazon does
  not sell it until the field is fixed, with or without an ASIN); a summary with an ASIN and none
  of those -> inactive with `not_buyable` (SI9 B3: Amazon has the product page, the offer or stock
  is missing; DISCOVERABLE-only and an empty status alike); else (no summary yet, or one with no
  ASIN yet) processing; 404 -> `ListingNotFound`.
- Reply shape (audit JOBS-3): a 200 reply whose structure cannot be read (not an object, `status`
  not a string, `issues`/`summaries`/`summaries[].status` not lists, a summary not an object,
  `attributes` not an object) is `MarketplaceAmbiguous` after a write (read before any resend)
  and `MarketplaceUnavailable` on a GET, never a raw TypeError/KeyError. An issue whose
  `attributeNames` or `categories` is not a list names no attribute.
- The adapter never checks approval (invariant 1: S21 calls it only after approval), never runs
  a `fix_action`, and passes `attempt` through unchanged (invariant 9).
- `preview_remote` (SI11): Amazon's dry run of what a create would send (`put_preview`, one per
  item, parent first), with no images (CP-D23: the caller passes no `image_refs`, and an issue on
  an image attribute is dropped). A local ERROR or an unmapped category sends nothing (`failed`).
  VALID everywhere -> `clean`, and so is an item that is INVALID for the photo alone; any other
  INVALID -> `issues`, mapped and scrubbed as a write's issues; a reply with no status, an unreadable body or any other status -> `failed` with `applied` True
  and one ERROR log `preview.applied` (Amazon may have stored it; the caller opens the account
  breaker). A transport failure propagates (the job's retry). Nothing of the reply is kept.
"""

from __future__ import annotations

import dataclasses
import hashlib
import re
from collections import Counter
from collections.abc import Iterable, Mapping, Sequence
from datetime import date
from typing import Any, Final
from uuid import UUID

import httpx
from mkos_schemas.codes import ErrorCode
from mkos_schemas.enums import (
    ErrorSource,
    ItemMarketplaceState,
    Marketplace,
    MarketplaceState,
    Severity,
)
from mkos_schemas.errors import MAX_ERROR_ITEMS, ErrorItem, ErrorReport
from mkos_schemas.marketplace_config import NormalisedError
from mkos_schemas.publish import FieldResult, ItemResult, ListingResult

from app.adapters.amazon import constants as c
from app.adapters.amazon import precheck, reports
from app.adapters.amazon.client import (
    TIMEOUT,
    ReplyTooLarge,
    SpApiClient,
    SpApiResponse,
    failure,
    validate_sku,
)
from app.adapters.amazon.mapping import (
    DEFAULT_MARKETPLACE_ID,
    IMAGE_NAMES,
    MappedItem,
    PatchChoice,
    asked_paths,
    build,
    error,
    expand_paths,
    fact_path,
    is_mapped,
    issue_index,
    item_errors,
    item_index,
    listing_errors,
    patch_choice,
    preview,
    reverse_index,
    seller_paths,
)
from app.adapters.amazon.market import (
    parse_catalog_item,
    parse_competitive_pricing,
    parse_keyword_results,
)
from app.adapters.amazon.precheck import PrecheckResult
from app.adapters.amazon.sent import COUNTRY
from app.adapters.amazon.snapshot import judged, judged_severity, normalise_item
from app.adapters.base import (
    MARKET_ACCESS_PENDING,
    PRICE_PATHS,
    PRICING_ROLE_MISSING,
    AdapterError,
    AdapterItem,
    AdapterListing,
    AdapterPreview,
    AuthExpired,
    CatalogExportUnreadable,
    CatalogItemNotFound,
    ListingNotFound,
    MarketplaceAdapter,
    MarketplaceAmbiguous,
    MarketplaceUnavailable,
    NullSink,
    PerformanceDay,
    PermissionDenied,
    RateLimited,
    RawIssue,
    RawResponseSink,
    RemotePreview,
    RemoteStatus,
    SnapshotResult,
    UpdateFields,
    fields_by_sku,
    issue_text,
    market_gate,
    party_secrets,
    whole_item,
)
from app.adapters.capabilities import CapabilityMatrix
from app.adapters.error_map import ErrorMapper, ListingRead, fold_read_issue, read_issue
from app.adapters.family import (
    CLOSED_MESSAGE,
    NOT_FOUND_MESSAGE,
    NOT_SENT_MESSAGE,
    Plan,
    Steps,
    failed_item,
    names,
    not_applied,
    refused_part,
    taken,
    told,
)
from app.adapters.market import CatalogItemRead, MarketRead, PriceRead
from app.adapters.normalise import normalise, normalise_many
from app.adapters.snapshots import (
    CatalogExport,
    ExportStatus,
    ListingsBatch,
    ReadBudget,
    SnapshotRead,
    fit_normalised_errors,
)
from app.core.logging import get_logger

log = get_logger(__name__)
PRODUCT_TYPE_READ: Final = re.compile(r"[A-Z0-9_]{1,64}", re.ASCII)

NAME: Final = "Amazon"
NO_LISTING_ID: Final = UUID(int=0)
PREVIEW_VERDICTS: Final = frozenset({"VALID", "INVALID"})
TAKEN: Final = frozenset({c.ACCEPTED, "VALID"})
IMAGE_ATTRIBUTES: Final = frozenset({c.MAIN_IMAGE, *c.OTHER_IMAGES})
MAX_PERFORMANCE_DAYS: Final = 366
_ORDER: Final = {"failed": 0, "succeeded": 1, "skipped": 2}


class _UnreadableReplyError(Exception):
    """A 200 reply whose structure the adapter cannot read (audit JOBS-3)."""


def _names(value: Any) -> list[str]:
    """An issue's `attributeNames`/`categories`: a list of names, or none at all."""
    return [str(n) for n in value] if isinstance(value, list) else []


def _write_reply(response: SpApiResponse) -> dict[str, Any]:
    """The body of a PUT/PATCH reply; a 200 whose structure cannot be read is `_UnreadableReplyError`."""
    body = response.json
    if not isinstance(body, dict):
        if response.status == 200:
            raise _UnreadableReplyError
        return {}
    if response.status == 200:
        status = body.get("status")
        if status is not None and not isinstance(status, str):
            raise _UnreadableReplyError
        for key in ("issues", "errors"):
            if body.get(key) is not None and not isinstance(body[key], list):
                raise _UnreadableReplyError
    return body


def _unconfirmed(results: Sequence[ItemResult]) -> MarketplaceAmbiguous:
    return MarketplaceAmbiguous(
        failure(
            ErrorCode.MARKETPLACE_UNCONFIRMED, "Amazon answered with a reply it could not read."
        ),
        completed=results,
    )


class _Outcome:
    """What one item's call produced."""

    def __init__(self, item: ItemResult, *, applied: bool, invalid: bool, ref: str | None) -> None:
        self.item = item
        self.applied = applied
        self.invalid = invalid
        self.ref = ref


@dataclasses.dataclass(frozen=True, slots=True)
class _Planned:
    """One item of a family's send."""

    mapped: MappedItem
    paths: Sequence[str]
    """What it answers for: the asked paths of a change, every path of a whole item."""
    choice: PatchChoice | None
    """None: the whole item goes."""
    problems: Sequence[ErrorItem]
    """The errors that stop this item."""


class AmazonAdapter(MarketplaceAdapter):
    one_by_one = True
    keeps_outside = True

    def __init__(
        self,
        client: SpApiClient,
        error_map: ErrorMapper,
        sink: RawResponseSink | None = None,
        *,
        marketplace_id: str = DEFAULT_MARKETPLACE_ID,
        report_transport: httpx.AsyncBaseTransport | None = None,
        report_resolver: reports.Resolver | None = None,
        report_app_env: str = "production",
        report_endpoint: str = "",
    ) -> None:
        self._client = client
        self._map = error_map
        self._sink = sink or NullSink()
        self._marketplace_id = marketplace_id
        self.marketplace = Marketplace.AMAZON
        # v2-1 T17: the report document download's transport and resolver (tests inject them),
        # and the APP_ENV and SP-API endpoint its local-only exception compares against (the
        # worker passes them: this adapter reads no setting; the default allows no exception)
        self._report_transport = report_transport
        self._report_resolver = report_resolver
        self._report_app_env = report_app_env
        self._report_endpoint = report_endpoint

    def __repr__(self) -> str:
        return "AmazonAdapter()"

    async def aclose(self) -> None:
        await self._client.aclose()

    # ---- preview ----

    def preview(self, item: AdapterListing) -> AdapterPreview:
        return preview(item, marketplace_id=self._marketplace_id)

    async def preview_remote(self, item: AdapterListing) -> RemotePreview:
        """SI11: Amazon's VALIDATION_PREVIEW of every item (module docstring)."""
        # The stored-definition check is the local pre-approval check's job (SI9); this asks
        # Amazon itself. A live listing's next send is an update: no barcode refusal (CP-D14).
        mapped, errors = build(
            item,
            marketplace_id=self._marketplace_id,
            schema=False,
            require_identifier=not item.live,
            # Feedback 17 Nov: a bottomwear type with no stored definition is not sent at all;
            # W3C-20: a dry run sends a `guarded` type with its stored definition
            definition_guard=True,
            dry_run=True,
        )
        local = tuple(e for e in errors if e.severity is Severity.ERROR)
        if local:
            return RemotePreview(status="failed", errors=local[:MAX_ERROR_ITEMS])
        index = issue_index(item)
        parties = party_secrets(item)
        found: list[ErrorItem] = []
        unexplained = False
        per_sku: dict[str, str] = {}
        scope: set[str] = set()
        for position, one in enumerate(mapped):
            paths = tuple(p for p in one.paths if not p.startswith("images"))
            scope.update(paths)
            response = await self._client.put_preview(one.unit.seller_sku, one.payload)
            if response.status != 200:
                per_sku[one.unit.seller_sku] = str(response.status)
                return RemotePreview(
                    status="failed",
                    errors=(_preview_refused(response.status),),
                    per_sku=per_sku,
                    scope=tuple(sorted(scope)),
                )
            try:
                body = _write_reply(response)
            except _UnreadableReplyError:
                body = {}
            verdict = body.get("status")
            if not isinstance(verdict, str) or verdict.upper() not in PREVIEW_VERDICTS:
                log.error("preview.applied", listing_id=str(item.listing_id), sku_index=position)
                per_sku[one.unit.seller_sku] = "unexpected"
                return RemotePreview(
                    status="failed",
                    applied=True,
                    errors=(_preview_unread(),),
                    per_sku=per_sku,
                    scope=tuple(sorted(scope)),
                )
            per_sku[one.unit.seller_sku] = verdict.upper()
            kept = _without_images(response, body)
            # this session's tokens are known only once a call has gone out
            secrets = (*parties, *self._client.used_secrets())
            failed, _, loose = self._issue_items(
                kept, one, index, paths, dict.fromkeys(paths), secrets
            )
            mine = [failed[p] for p in sorted(failed)] + loose
            found += mine
            if verdict.upper() == "INVALID" and not mine and not _photo_refused(body):
                unexplained = True
        status: RemoteStatus = "issues" if found or unexplained else "clean"
        if status == "issues" and not found:
            found.append(
                error(
                    "listing",
                    ErrorCode.MARKETPLACE_UNKNOWN_ERROR,
                    "Amazon's check refused the item without naming an attribute.",
                )
            )
        return RemotePreview(
            status=status,
            errors=tuple(found[:MAX_ERROR_ITEMS]),
            per_sku=per_sku,
            scope=tuple(sorted(scope)),
        )

    # ---- issues -> field results ----

    def _named(self, issue: Mapping[str, Any]) -> list[str]:
        """The attributes an issue names. An issue Kuinn knows only by its price group (a group row
        with a price as its field) is about the price: any other attribute it names is left out,
        so no repair of a colour or a text starts, and no new send, for a refused price."""
        names = _names(issue.get("attributeNames"))
        row = self._map.lookup(str(issue.get("code", "")).strip(), _names(issue.get("categories")))
        if row is None or row.match_on != "category" or row.field_hint not in PRICE_PATHS:
            return names
        return [n for n in names if n == c.OFFER_ATTRIBUTE]

    def _issue_items(
        self,
        response: SpApiResponse,
        mapped: MappedItem,
        index: Mapping[str, tuple[str, ...]],
        scope: Iterable[str],
        values: Mapping[str, str | None],
        secrets: Sequence[str] = (),
    ) -> tuple[dict[str, ErrorItem], dict[str, ErrorItem], list[ErrorItem]]:
        """(failed path -> error, warned path -> warning, item-level errors). `secrets` (SI2:
        the manufacturer strings, `party_secrets`) are scrubbed from every issue text. In a reply
        Amazon took (ACCEPTED, or VALID of a dry run) an issue is judged as in a read (`judged`);
        in any other every ERROR is a reason of the refusal, exempt or not."""
        body = _write_reply(response)
        issues = body.get("issues") or body.get("errors") or []
        taken = response.status == 200 and str(body.get("status", "")).upper() in TAKEN
        in_scope = set(scope)
        failed: dict[str, ErrorItem] = {}
        warned: dict[str, ErrorItem] = {}
        loose: list[ErrorItem] = []
        for issue in issues if isinstance(issues, list) else []:
            if not isinstance(issue, dict):
                continue
            if taken:
                issue = judged(issue)
            severity = str(issue.get("severity", "ERROR")).upper()
            if severity == "INFO":
                continue
            names, said = self._named(issue), _names(issue.get("attributeNames"))
            categories = _names(issue.get("categories"))
            found: Sequence[str | None] = sorted(
                {p for n in names for p in index.get(n, ()) if p in in_scope}
            )
            # 18 Nov: an attribute the item did not send, fed by a seller attribute (Amazon
            # `style` with no value): the issue lands on that attribute, which the seller answers
            carried = set(mapped.paths)
            unsent = (
                []
                if found
                else seller_paths([n for n in names if not carried & set(index.get(n, ()))], index)
            )
            for unsent_path in unsent:
                if severity == "WARNING":
                    continue
                kept = self._map.to_item(
                    raw_code=str(issue.get("code", "")),
                    raw_message=issue_text(str(issue.get("message", "")), said, index, secrets),
                    field=unsent_path,
                    value=None,
                    categories=categories,
                    secrets=secrets,
                )
                loose.append(kept.model_copy(update={"severity": Severity.ERROR}))
            if unsent:
                continue
            for path in found or [None]:
                one = self._map.to_item(
                    raw_code=str(issue.get("code", "")),
                    raw_message=issue_text(str(issue.get("message", "")), said, index, secrets),
                    field=path,
                    value=values.get(path) if path else None,
                    categories=categories,
                    secrets=secrets,
                )
                if severity == "WARNING":
                    one = one.model_copy(update={"severity": Severity.WARNING})
                    if path is not None:
                        warned.setdefault(path, one)
                    continue
                one = one.model_copy(update={"severity": Severity.ERROR})
                if path is None:
                    loose.append(one)
                else:
                    failed.setdefault(path, one)
        return failed, warned, loose

    def _outcome(
        self,
        response: SpApiResponse,
        mapped: MappedItem,
        index: Mapping[str, tuple[str, ...]],
        scope: Sequence[str],
        sent: Sequence[str],
        secrets: Sequence[str] = (),
    ) -> _Outcome:
        unit = mapped.unit
        values: dict[str, str | None] = dict.fromkeys(scope)  # never a party value (SI2)
        failed, warned, loose = self._issue_items(response, mapped, index, scope, values, secrets)
        body = _write_reply(response)
        status = str(body.get("status", "")).upper()
        invalid = response.status != 200 or status != c.ACCEPTED
        results: list[FieldResult] = []
        for path in scope:
            if path in failed:
                results.append(FieldResult(field=path, status="failed", error=failed[path]))
            elif path not in sent or invalid:
                results.append(FieldResult(field=path, status="skipped"))
            else:
                results.append(FieldResult(field=path, status="succeeded", error=warned.get(path)))
        for one in loose:
            # an item-level refusal whose row names a field in the scope fails that field: left as
            # skipped or succeeded there, the refusal would be lost
            if all(r.field != one.field or r.status != "failed" for r in results):
                results = [r for r in results if r.field != one.field]
                results.append(FieldResult(field=one.field, status="failed", error=one))
        if invalid and not any(r.status == "failed" for r in results):
            fallback = (
                loose[0]
                if loose
                else error(
                    "listing",
                    ErrorCode.MARKETPLACE_UNKNOWN_ERROR,
                    "Amazon refused the item without naming an attribute.",
                )
            )
            results.append(FieldResult(field=fallback.field, status="failed", error=fallback))
        results.sort(key=lambda r: r.field)
        state = ItemMarketplaceState.REJECTED if invalid else ItemMarketplaceState.PROCESSING
        submission = body.get("submissionId")
        return _Outcome(
            ItemResult(
                product_id=unit.product_id,
                seller_sku=unit.seller_sku,
                marketplace_state=state,
                fields=_dedupe(results),
            ),
            applied=not invalid,
            invalid=invalid,
            ref=str(submission)[:128] if submission else None,
        )

    # ---- results ----

    def _failed_item(
        self, unit: AdapterItem, paths: Sequence[str], report: ErrorReport
    ) -> ItemResult:
        base = report.errors[0] if report.errors else None
        fields = []
        for path in paths:
            one = base.model_copy(update={"field": path}) if base else None
            fields.append(FieldResult(field=path, status="failed", error=one))
        return ItemResult(
            product_id=unit.product_id,
            seller_sku=unit.seller_sku,
            marketplace_state=ItemMarketplaceState.NOT_SUBMITTED,
            fields=fields,
        )

    @staticmethod
    def _skipped_item(unit: AdapterItem, paths: Sequence[str]) -> ItemResult:
        return ItemResult(
            product_id=unit.product_id,
            seller_sku=unit.seller_sku,
            marketplace_state=ItemMarketplaceState.NOT_SUBMITTED,
            fields=[FieldResult(field=p, status="skipped") for p in paths],
        )

    def _result(
        self,
        item: AdapterListing,
        items: list[ItemResult],
        *,
        ref: str | None,
        bodies: list[bytes],
        transport_error: ErrorReport | None = None,
        told: Sequence[ErrorItem] | None = None,
    ) -> ListingResult:
        """`told`: the errors of the report, where they are not one for each failed path."""
        top = _aggregate(items)
        failed = [f.error for f in top if f.status == "failed" and f.error is not None]
        # by item: a path that failed on one of them hides that another took it
        succeeded = any(taken(one) for one in items)
        report: ErrorReport | None = None
        state: MarketplaceState
        errors = failed if told is None else told
        if transport_error is not None:
            status, state = "partially_published", MarketplaceState.PARTIALLY_LIVE
            code = transport_error.error_code or ErrorCode.MARKETPLACE_UNAVAILABLE
            report = _report("partial", code, errors, item, retryable=transport_error.retryable)
        elif failed and not succeeded:
            status, state = "failed", MarketplaceState.REJECTED
            report = _report("failed", ErrorCode.PUBLISH_FAILED, errors, item)
        elif failed:
            status, state = "partially_published", MarketplaceState.PARTIALLY_LIVE
            report = _report("partial", ErrorCode.API_REJECTED_PARTIAL, errors, item)
        else:
            status, state = "published", MarketplaceState.PROCESSING
        digest = hashlib.sha256(b"\n".join(bodies)).hexdigest() if bodies else None
        return ListingResult(
            listing_id=item.listing_id,
            marketplace=Marketplace.AMAZON,
            status=status,
            idempotency_key=item.idempotency_key,
            fields=top,
            submission_ref=ref,
            marketplace_state=state,
            items=items,
            raw_response_digest=digest,
            error=report,
            attempt=item.attempt,
        )

    def _blocked(
        self, item: AdapterListing, mapped: list[MappedItem], errors: list[ErrorItem]
    ) -> ListingResult:
        """`check()` refused the listing: nothing is sent, every item is reported."""
        by_path: dict[str, ErrorItem] = {}
        for one in errors:
            by_path.setdefault(one.field, one)
        items: list[ItemResult] = []
        for m in mapped:
            fields = [
                (
                    FieldResult(field=p, status="failed", error=by_path[p])
                    if p in by_path
                    else FieldResult(field=p, status="skipped")
                )
                for p in m.paths
            ]
            item_level = [
                e for e in errors if e.field not in m.paths and e.severity is Severity.ERROR
            ]
            for one in item_level:
                if all(f.field != one.field for f in fields):
                    fields.append(FieldResult(field=one.field, status="failed", error=one))
            items.append(
                ItemResult(
                    product_id=m.unit.product_id,
                    seller_sku=m.unit.seller_sku,
                    marketplace_state=ItemMarketplaceState.NOT_SUBMITTED,
                    fields=sorted(fields, key=lambda f: f.field),
                )
            )
        top = _aggregate(items)
        return ListingResult(
            listing_id=item.listing_id,
            marketplace=Marketplace.AMAZON,
            status="failed",
            idempotency_key=item.idempotency_key,
            fields=top,
            marketplace_state=MarketplaceState.NOT_SUBMITTED,
            items=items,
            error=_report("failed", ErrorCode.PUBLISH_FAILED, errors, item),
            attempt=item.attempt,
        )

    # ---- one item ----

    async def _put_item(
        self, item: AdapterListing, one: MappedItem, index: Mapping[str, tuple[str, ...]]
    ) -> tuple[_Outcome, bytes]:
        """The whole of one item, once; `_UnreadableReplyError` for a reply nobody can read."""
        response = await self._client.put(one.unit.seller_sku, one.payload)
        self._sink.put(one.unit.seller_sku, "put", response.raw)
        own = item_index(index, one)
        outcome = self._outcome(response, one, own, one.paths, one.submitted, party_secrets(item))
        return outcome, response.raw

    async def _patch_item(
        self,
        item: AdapterListing,
        one: MappedItem,
        index: Mapping[str, tuple[str, ...]],
        choice: PatchChoice,
        asked: Sequence[str],
    ) -> tuple[_Outcome, bytes]:
        """The attributes of `choice`, once; `ListingNotFound` when Amazon has no such item."""
        sku, scope, blocked = one.unit.seller_sku, choice.scope, choice.blocked
        patches = [
            {"op": "replace", "path": f"/attributes/{n}", "value": one.payload["attributes"][n]}
            for n in choice.names
        ]
        body = {"productType": one.payload["productType"], "patches": patches}
        response = await self._client.patch(sku, body)
        if response.status == 404:
            raise ListingNotFound(sku)
        self._sink.put(sku, "patch", response.raw)
        own = item_index(index, one)  # SI8 CP-D4: this item's own image slots
        sent = _sent_paths(one, choice)
        outcome = self._outcome(response, one, own, scope, sent, party_secrets(item))
        merged = {f.field: f for f in outcome.item.fields}
        for path, problem in blocked.items():
            merged[path] = FieldResult(field=path, status="failed", error=problem)
        if outcome.applied and "listing" not in merged:
            # the item was taken: its older refusal is over, so no later retry sends it again
            over = [p for p in asked if p not in scope and p not in choice.left]
            merged.update({p: FieldResult(field=p, status="succeeded") for p in over})
        outcome.item = outcome.item.model_copy(
            update={"fields": sorted(merged.values(), key=lambda f: f.field)}
        )
        return outcome, response.raw

    # ---- the interface ----

    async def create_listing(self, item: AdapterListing) -> ListingResult:
        mapped, errors = build(item, marketplace_id=self._marketplace_id)
        if any(e.severity is Severity.ERROR for e in errors):
            return self._blocked(item, mapped, errors)
        index = issue_index(item)
        results: list[ItemResult] = []
        bodies: list[bytes] = []
        ref: str | None = None
        applied = 0
        for position, one in enumerate(mapped):
            try:
                outcome, raw = await self._put_item(item, one, index)
            except MarketplaceAmbiguous as exc:
                raise MarketplaceAmbiguous(exc.report, completed=results) from None
            except AdapterError as exc:
                if applied == 0:
                    raise type(exc)(exc.report, completed=()) from None
                results.append(self._failed_item(one.unit, one.submitted, exc.report))
                results += [self._skipped_item(m.unit, m.paths) for m in mapped[position + 1 :]]
                return self._result(
                    item, results, ref=ref, bodies=bodies, transport_error=exc.report
                )
            except _UnreadableReplyError:
                raise _unconfirmed(results) from None
            bodies.append(raw)
            results.append(outcome.item)
            if position == 0:
                ref = outcome.ref
            if outcome.applied:
                applied += 1
            if outcome.invalid and one.unit.item_role == "parent":
                results += [self._skipped_item(m.unit, m.paths) for m in mapped[position + 1 :]]
                break
        return self._result(item, results, ref=ref, bodies=bodies)

    async def publish_listing(self, item: AdapterListing) -> ListingResult:
        return await self.create_listing(item)

    async def update_listing(self, item: AdapterListing, *, fields: UpdateFields) -> ListingResult:
        per_sku = fields_by_sku(item, fields)
        # DW2 D5/AC9: schema errors show in preview and the snapshot, never block a PATCH.
        # SI5 CP-D14: a live item is never refused for a missing barcode (a create is).
        # Feedback 17 Nov: a bottomwear type is never sent, create or update, without its stored
        # definition (publish loads it for every send).
        mapped, errors = build(
            item,
            marketplace_id=self._marketplace_id,
            schema=False,
            require_identifier=False,
            definition_guard=True,
        )
        index = issue_index(item)
        by_sku = {m.unit.seller_sku: m for m in mapped}
        _require_carried(by_sku, per_sku)
        unmapped = any(e.error_code is ErrorCode.CATEGORY_NOT_MAPPED for e in errors)
        if not is_mapped(item.template) or unmapped:
            return self._blocked(item, [by_sku[s] for s in per_sku], errors)
        results: list[ItemResult] = []
        bodies: list[bytes] = []
        ref: str | None = None
        applied = 0
        ordered = [m for m in mapped if m.unit.seller_sku in per_sku]
        for position, one in enumerate(ordered):
            asked = per_sku[one.unit.seller_sku]
            choice = patch_choice(item, one, index, errors, asked)
            if not choice.names:
                results.append(_local_item(one.unit, choice.scope, choice.blocked))
                continue
            try:
                outcome, raw = await self._patch_item(item, one, index, choice, asked)
            except MarketplaceAmbiguous as exc:
                raise MarketplaceAmbiguous(exc.report, completed=results) from None
            except AdapterError as exc:
                if applied == 0:
                    raise type(exc)(exc.report, completed=()) from None
                results.append(self._failed_item(one.unit, _sent_paths(one, choice), exc.report))
                results += [
                    self._skipped_item(
                        m.unit,
                        expand_paths(
                            asked_paths(m, per_sku[m.unit.seller_sku]),
                            item_index(index, m),
                            m.paths,
                        ),
                    )
                    for m in ordered[position + 1 :]
                ]
                return self._result(
                    item, results, ref=ref, bodies=bodies, transport_error=exc.report
                )
            except _UnreadableReplyError:
                raise _unconfirmed(results) from None
            bodies.append(raw)
            results.append(outcome.item)
            ref = ref or outcome.ref
            applied += int(outcome.applied)
        return self._result(item, results, ref=ref, bodies=bodies)

    async def send_family(self, item: AdapterListing, plan: Plan, steps: Steps) -> ListingResult:
        """The items of `plan`, parent first, one write each, with `steps` asked in front of a
        write and told after it (`adapters.family`).

        - A whole item is checked as a create checks it, a changed one as an update does. Before
          anything went out one error stops the whole send; later, and beside changed items, it
          stops only its own item.
        - A parent refused as a whole item: no whole size goes. The same for a changed parent that
          is not found; each of those sizes fails with the parent's name.
        - "Not found" on a change is about that item only; the others go on. All of them not
          found is `ListingNotFound`, as for one item.
        - A rate limit or a refused account ends the send: this item and the later ones fail on
          exactly their planned paths, so the next send takes them. With nothing taken it raises.
        - An unknown answer, or no connection after the tries `steps` allows, raises."""
        index = issue_index(item)
        family, wrong = self._family_items(item, plan, index)
        if wrong and not steps.started:
            return self._blocked(item, [one.mapped for one in family.values()], wrong)
        results: dict[str, ItemResult] = {}
        said: dict[str, list[str]] = {
            CLOSED_MESSAGE: [],
            NOT_SENT_MESSAGE: [],
            NOT_FOUND_MESSAGE: [],
        }
        bodies: list[bytes] = []
        ref: str | None = None
        stopped: tuple[str, AdapterError] | None = None
        no_parent = False
        lost_parent: str | None = None  # changed, and Amazon does not find it
        orphans: set[str] = set()

        def refused_some() -> bool:
            # a refused account is no refused part: its own step comes first, then the same send
            items = {**steps.answered, **results}
            return refused_part(
                one for sku, one in items.items() if not stopped or sku != stopped[0]
            )

        def left(sku: str, text: str, paths: Sequence[str]) -> ItemResult:
            said[text].append(sku)
            message = told([(text, sku)], NAME, item.attempt, refused=refused_some())
            problem = not_applied(message, ErrorSource.AMAZON_ADAPTER)
            return failed_item(family[sku].mapped.unit, paths, problem)

        async def send(sku: str, one: _Planned) -> ItemResult:
            nonlocal ref, stopped
            try:
                step = await steps.before(sku)
                if isinstance(step, ItemResult):
                    return step
                if step == "not_shown":
                    return left(sku, CLOSED_MESSAGE, one.paths)
                outcome, raw = await self._write(item, one, index, steps)
            except (RateLimited, AuthExpired, PermissionDenied) as exc:
                stopped = (sku, exc)
                if sku in steps.later:  # its earlier write is still the one with no answer
                    return left(sku, CLOSED_MESSAGE, one.paths)
                return failed_item(one.mapped.unit, one.paths, exc.report.errors[0])
            except ListingNotFound:
                result = left(sku, NOT_FOUND_MESSAGE, ["listing"])
            except MarketplaceAmbiguous as exc:
                done = [r for r in results.values() if taken(r)]
                raise MarketplaceAmbiguous(exc.report, completed=done) from None
            except _UnreadableReplyError:
                raise _unconfirmed([r for r in results.values() if taken(r)]) from None
            else:
                bodies.append(raw)
                ref = ref or outcome.ref
                result = outcome.item
            await steps.after(result)
            return result

        for sku in sorted(family, key=lambda s: s in steps.later):
            one = family[sku]
            whole = one.choice is None
            if sku in steps.answered:
                results[sku] = steps.answered[sku]
            elif no_parent and whole:
                results[sku] = self._skipped_item(one.mapped.unit, one.mapped.paths)
            elif lost_parent is not None and whole:
                orphans.add(sku)
                text = NOT_FOUND_MESSAGE.format(name=NAME, skus=lost_parent)
                problem = not_applied(text, ErrorSource.AMAZON_ADAPTER)
                results[sku] = failed_item(one.mapped.unit, ["listing"], problem)
            elif stopped is not None:
                text = CLOSED_MESSAGE if sku in steps.later else NOT_SENT_MESSAGE
                results[sku] = left(sku, text, one.paths)
            elif one.problems and sku not in steps.later:
                results[sku] = _refused_here(one.mapped, one.problems)
            elif one.choice is not None and not one.choice.names:
                results[sku] = _local_item(one.mapped.unit, one.choice.scope, one.choice.blocked)
            else:
                results[sku] = await send(sku, one)
            if one.mapped.unit.item_role == "parent" and whole and not taken(results[sku]):
                no_parent = True
            elif one.mapped.unit.item_role == "parent" and _not_found(results[sku]):
                lost_parent = sku
                if sku not in said[NOT_FOUND_MESSAGE]:  # an earlier run was told
                    said[NOT_FOUND_MESSAGE].append(sku)
        if stopped is not None and not any(taken(r) for r in results.values()):
            raise type(stopped[1])(stopped[1].report, completed=())
        if len(said[NOT_FOUND_MESSAGE]) == len(results):  # nothing of the listing is there
            raise ListingNotFound(item.seller_sku)
        listed = [] if stopped is None else [stopped[1].report.errors[0]]
        parts = [(text, names(skus)) for text, skus in said.items() if skus]
        if parts:
            message = told(parts, NAME, item.attempt, refused=refused_some())
            listed.append(not_applied(message, ErrorSource.AMAZON_ADAPTER))
        apart = {sku for skus in said.values() for sku in skus} | (
            {stopped[0]} if stopped else set()
        )
        apart |= orphans
        refused = _aggregate(r for sku, r in results.items() if sku not in apart)
        listed += [f.error for f in refused if f.status == "failed" and f.error is not None]
        return self._result(
            item,
            [results[sku] for sku in family],
            ref=ref,
            bodies=bodies,
            transport_error=None if stopped is None else stopped[1].report,
            told=listed,
        )

    def _family_items(
        self, item: AdapterListing, plan: Plan, index: Mapping[str, tuple[str, ...]]
    ) -> tuple[dict[str, _Planned], list[ErrorItem]]:
        """(the planned items, parent first; the errors that stop a send nothing of which went
        out yet). A new family is checked as one create: any error stops all of it."""
        changed = {sku: list(paths) for sku, paths in plan.items() if paths is not None}
        shared = listing_errors(item, definition_guard=True)
        family: dict[str, _Planned] = {}
        wrong: list[ErrorItem] = shared
        full: dict[str, MappedItem] = {}
        parts: dict[str, MappedItem] = {}
        errors: list[ErrorItem] = []
        if len(changed) < len(plan):
            mapped, errors = build(item, marketplace_id=self._marketplace_id)
            full = {m.unit.seller_sku: m for m in mapped}
            if not changed:
                wrong = errors if any(e.severity is Severity.ERROR for e in errors) else []
        if changed:
            mapped, errors = build(
                item,
                marketplace_id=self._marketplace_id,
                schema=False,
                require_identifier=False,
                definition_guard=True,
            )
            parts = {m.unit.seller_sku: m for m in mapped}
            _require_carried(parts, changed)
            if len(changed) == len(plan):  # as `update_listing`: a theme never stops a change
                shared = [e for e in shared if e.error_code is ErrorCode.CATEGORY_NOT_MAPPED]
                wrong = errors if shared else []
        for sku in (u.seller_sku for u in item.units() if u.seller_sku in plan):
            if sku in changed:
                choice = patch_choice(item, parts[sku], index, errors, changed[sku])
                family[sku] = _Planned(parts[sku], changed[sku], choice, shared)
            else:
                problems = [*shared, *item_errors(item, full[sku])]
                family[sku] = _Planned(full[sku], full[sku].paths, None, problems)
        return family, wrong

    async def _write(
        self,
        item: AdapterListing,
        one: _Planned,
        index: Mapping[str, tuple[str, ...]],
        steps: Steps,
    ) -> tuple[_Outcome, bytes]:
        """One item's write, tried again only while nothing left Kuinn and `steps` allows it."""
        tries = 0
        while True:
            try:
                if one.choice is None:
                    return await self._put_item(item, one.mapped, index)
                return await self._patch_item(item, one.mapped, index, one.choice, one.paths)
            except MarketplaceUnavailable:
                tries += 1
                if not await steps.again(one.mapped.unit.seller_sku, tries):
                    raise

    async def precheck_catalog(self, item: AdapterListing, *, restrictions: bool) -> PrecheckResult:
        """SI13: the read-only catalog and brand-restriction pre-check (`precheck` module). One
        search per 20 barcodes in SKU order; restrictions once per distinct matched or
        other-brand ASIN when `restrictions`. A failed call puts its SKUs in `failed` and the
        check goes on; a partial search (a `nextToken` left) puts the chunk's unflagged SKUs in
        `failed`. It never raises an adapter error and never writes."""
        units = sorted(
            (u for u in item.units() if precheck.barcode_of(item, u) is not None),
            key=lambda u: u.seller_sku,
        )
        parties = party_secrets(item)
        items: list[ErrorItem] = []
        matched: list[tuple[str, str]] = []
        failed: list[str] = []
        asin_skus: dict[str, list[str]] = {}
        size = c.CATALOG_MAX_IDENTIFIERS
        for start in range(0, len(units), size):
            chunk = units[start : start + size]
            kinds = {precheck.identifier_type_of(item, u) for u in chunk}
            id_type = kinds.pop() if len(kinds) == 1 else "EAN"
            barcodes = list(dict.fromkeys(str(precheck.barcode_of(item, u)) for u in chunk))
            try:
                response = await self._client.search_catalog(barcodes, id_type)
                body = response.json if isinstance(response.json, dict) else {}
                found, same, others = precheck.from_catalog(item, chunk, body.get("items"))
            except (AdapterError, ValueError):
                failed += [u.seller_sku for u in chunk]
                continue
            pagination = body.get("pagination")
            if isinstance(pagination, dict) and pagination.get("nextToken"):
                # a partial search: an unflagged unit may match on a page never read, so it is
                # not checked and stays out of `scope` (its open row is kept, never closed)
                flagged = {i.field for i in found}
                failed += [u.seller_sku for u in chunk if fact_path(u, "identifier") not in flagged]
            items += found
            matched += same
            for sku, asin in same:
                asin_skus.setdefault(asin, []).append(sku)
            for asin in others:
                asin_skus.setdefault(asin, [])
        if restrictions:
            for asin in sorted(asin_skus):
                try:
                    response = await self._client.get_restrictions(asin)
                except (AdapterError, ValueError):
                    failed += asin_skus[asin]
                    continue
                secrets = (*parties, *self._client.used_secrets())
                items += precheck.from_restrictions(response.json, secrets)
        lost = set(failed)
        return precheck.PrecheckResult(
            items=tuple(items[:MAX_ERROR_ITEMS]),
            matched=tuple(matched),
            failed=tuple(dict.fromkeys(failed)),
            checked=len(units),
            scope=tuple(
                sorted(
                    {fact_path(u, "identifier") for u in units if u.seller_sku not in lost}
                    | ({"listing"} if restrictions and not lost else set())
                )
            ),
        )

    async def get_listing(
        self, seller_sku: str, *, listing_id: UUID | None = None, with_snapshot: bool = False
    ) -> ListingResult:
        """The V1 read. `with_snapshot` (v2-1 T16; D3) is the worker's decision (this adapter reads
        no setting): the GET then asks for offers too, and the reply's snapshot rides on the
        result (None when the normaliser cannot read it). The status mapping is the same either
        way; without it the request and the result are exactly today's."""
        if with_snapshot:
            response = await self._client.get(seller_sku, offers=True)
        else:
            response = await self._client.get(seller_sku)
        if response.status == 404:
            raise ListingNotFound(seller_sku)
        if response.status != 200:
            raise _unavailable("Amazon did not return the listing.")
        try:
            _, summary, states, attributes, issues = _read_listing(response.json)
        except _UnreadableReplyError:
            raise _unavailable("Amazon returned a listing it could not read.") from None
        issues = [judged(i) for i in issues]  # an exempt error neither refuses nor asks
        index = _read_index(attributes)
        paths = sorted({p for name in attributes for p in index.get(name, ()) if p != "variants"})
        open_errors = [
            i
            for i in issues
            if isinstance(i, dict) and str(i.get("severity", "")).upper() == "ERROR"
        ]
        # S21 CP6: BUYABLE -> live; an ERROR issue and no BUYABLE -> rejected; an ASIN and no
        # BUYABLE -> inactive; no ASIN and no error -> processing: Amazon is still working on it
        # an ERROR issue naming attributes is a partial item (S20 contract: a partial create reads
        # back partially live), not buyable until it is fixed; one naming none refuses the item as
        # a whole
        item_errors = [i for i in open_errors if not _names(i.get("attributeNames"))]
        asin = summary.get("asin")
        status = "published"
        not_buyable = False
        if c.BUYABLE in states:
            state = MarketplaceState.LIVE
        elif item_errors:
            status, state = "failed", MarketplaceState.REJECTED
        elif open_errors:
            status, state = "partially_published", MarketplaceState.PARTIALLY_LIVE
            not_buyable = True
        elif asin:
            # SI9 B3: the product page exists, the offer or stock does not
            state, not_buyable = MarketplaceState.INACTIVE, True
        else:
            state = MarketplaceState.PROCESSING
        read_fields, read_errors = self._read_fields(paths, issues, index)
        return ListingRead(
            listing_id=listing_id or NO_LISTING_ID,
            marketplace=Marketplace.AMAZON,
            external_id=str(asin)[:64] if asin else None,
            status=status,
            idempotency_key=f"get:{seller_sku}"[:255],
            fields=read_fields,
            errors=read_errors,
            marketplace_state=state,
            raw_response_digest=hashlib.sha256(response.raw).hexdigest(),
            not_buyable=not_buyable,
            product_type=_read_product_type(summary),
            snapshot=self._snapshot(response.json, listing_id) if with_snapshot else None,
        )

    def _snapshot(self, body: Any, listing_id: UUID | None) -> SnapshotRead | None:
        """The reply's snapshot (v2-1 T16), with each issue normalised (Week 1 item 6). The
        normaliser is total; should it raise anyway, the snapshot is None and one warning names
        the listing id and the error class (never the SKU, and never the error text, which can
        carry the body), so no snapshot error changes the V1 read (R1-1). A normalisation
        failure alone leaves `normalised_errors` None (not recorded), the snapshot kept.
        """
        try:
            snapshot = normalise_item(
                body, marketplace_id=self._marketplace_id, secrets=self._client.used_secrets()
            )
        except Exception as exc:  # logged; the V1 read must stand (R1-1)
            log.warning(
                "snapshot.normalise_failed",
                listing_id=str(listing_id) if listing_id else None,
                error=type(exc).__name__,
            )
            return None
        if snapshot is None:
            return None
        try:
            errors = self._normalised(snapshot)
        except Exception as exc:  # logged; the snapshot stands without them
            log.warning(
                "snapshot.errors_unnormalised",
                listing_id=str(listing_id) if listing_id else None,
                error=type(exc).__name__,
            )
            return snapshot
        return dataclasses.replace(snapshot, normalised_errors=errors)

    def _normalised(self, snapshot: SnapshotRead) -> tuple[dict[str, Any], ...]:
        """Each stored (scrubbed, capped) issue of `snapshot` as a `NormalisedError` JSON object,
        placed on the first Kuinn path its attributes feed (else the listing)."""
        index = _read_index(snapshot.attributes)
        raws = []
        for issue in snapshot.issues:
            names = self._named(issue)
            paths = sorted({p for n in names for p in index.get(n, ()) if p != "variants"})
            raws.append(
                RawIssue(
                    code=issue.get("code"),
                    message=issue.get("message") or "",
                    severity=judged_severity(
                        issue.get("severity"),
                        issue.get("enforcement_actions") or (),
                        issue.get("exemption"),
                    ),
                    categories=tuple(issue.get("categories") or ()),
                    field=paths[0] if paths else None,
                )
            )
        found = normalise_many(self._map, Marketplace.AMAZON, raws)
        return tuple(fit_normalised_errors([e.model_dump(mode="json") for e in found]))

    # ---- Week 1 item 6 (DOC 2.11): the V2 contract methods ----

    async def read_snapshot(
        self, seller_sku: str, *, listing_id: UUID | None = None
    ) -> SnapshotResult:
        """M2-02: Listings GET (summaries, attributes, issues, offers) as the neutral snapshot,
        through the V1 read; a failed read is `unavailable`, never a raise."""
        return await self._snapshot_via_get_listing(seller_sku, listing_id=listing_id)

    async def _dry_run(self, item: AdapterListing) -> RemotePreview:
        """VALIDATION_PREVIEW (SI11), which stores nothing. Without the photos, as `preview_remote`
        asks: an unsaved version names them by id, and one that is not a public link stops the
        run before Amazon is asked."""
        return await self.preview_remote(dataclasses.replace(item, image_refs={}))

    def normalise_error(self, raw: RawIssue) -> NormalisedError:
        return normalise(self._map, Marketplace.AMAZON, raw)

    # ---- v2-1 T17: the catalog reads (`app.adapters.base.CatalogReader`) ----

    async def start_catalog_export(self) -> str:
        """The seller's whole catalog as a GET_MERCHANT_LISTINGS_ALL_DATA report: its id."""
        return await self._client.create_report(c.MERCHANT_LISTINGS_REPORT)

    async def catalog_export_status(self, export_id: str) -> ExportStatus:
        """IN_QUEUE and IN_PROGRESS are pending, DONE is done (with its document), FATAL is
        failed. CANCELLED is no failure: Amazon had no data to report, or the report was cancelled,
        and it does not say which (Troubleshoot Reports API errors)."""
        found = await self._client.get_report(export_id)
        if found.processing_status == "DONE":
            if found.document_id is None:
                raise _unavailable("Amazon finished the report without a document.")
            return ExportStatus(state="done", document_id=found.document_id)
        if found.processing_status == "FATAL":
            return ExportStatus(state="failed")
        if found.processing_status == "CANCELLED":
            return ExportStatus(state="cancelled")
        return ExportStatus(state="pending")

    async def read_catalog_export(self, document_id: str) -> CatalogExport:
        """The report document, downloaded (`reports.download_report`, its own short-lived httpx
        client: no redirects, no environment) and parsed. A report that is not the expected TSV
        is `CatalogExportUnreadable`."""
        document = await self._client.get_report_document(document_id)
        resolver = self._report_resolver or reports.DEFAULT_RESOLVER
        async with httpx.AsyncClient(
            transport=self._report_transport,
            timeout=TIMEOUT,
            follow_redirects=False,
            trust_env=False,
        ) as http:
            report = await reports.download_report(
                document,
                http=http,
                app_env=self._report_app_env,
                spapi_endpoint=self._report_endpoint,
                resolver=resolver,
            )
        try:
            return reports.parse_merchant_listings(report.data, report.coding)
        except reports.ReportUnreadable as exc:
            raise CatalogExportUnreadable(exc.report) from None

    async def read_listings(self, skus: Sequence[str], *, budget: ReadBudget) -> ListingsBatch:
        """The current content of a batch of SKUs, normally up to 20 (D11; PLAN B9). A SKU that
        fails `validate_sku` (empty, over 40 characters, a control or format character, `.` or
        `..`) is never sent: it is skipped (`invalid_sku`), so one bad row never fails the
        batch. A SKU with a comma cannot ride a search (`identifiers` is comma separated): it is
        read with one `get(offers=True)` while `budget.single_gets_left` lasts, else skipped
        (`single_get_cap`). The rest go to searchListingsItems, 20 per call (more than 20 plain
        SKUs cost one call per 20); a reply past its cap (`ReplyTooLarge`) halves the batch,
        down to one SKU, each extra call spending `budget.extra_search_calls_left` (none left:
        the SKUs are skipped as `oversize`); one SKU still too large is missing. Every item goes
        through `_snapshot` (`normalise_item` with this session's secrets, issues normalised); a
        SKU in no reply is missing."""
        found: dict[str, SnapshotRead] = {}
        missing: list[str] = []
        skipped: Counter[str] = Counter()
        wanted: list[str] = []
        for sku in dict.fromkeys(skus):
            if validate_sku(sku):
                wanted.append(sku)
            else:
                skipped["invalid_sku"] += 1
        for sku in (s for s in wanted if "," in s):
            if budget.single_gets_left <= 0:
                skipped["single_get_cap"] += 1
                continue
            budget.single_gets_left -= 1
            response = await self._client.get(sku, offers=True)
            if response.status == 404:
                missing.append(sku)
                continue
            if response.status != 200:
                raise _unavailable("Amazon did not return the listing.")
            snapshot = self._snapshot(response.json, None)
            if snapshot is None or snapshot.seller_sku != sku:
                missing.append(sku)
            else:
                found[sku] = snapshot
        plain = [s for s in wanted if "," not in s]
        size = c.LISTINGS_SEARCH_MAX_IDENTIFIERS
        for start in range(0, len(plain), size):
            await self._search_listings(
                plain[start : start + size], budget, found, missing, skipped, extra=False
            )
        return ListingsBatch(
            snapshots=[found[s] for s in wanted if s in found],
            missing=missing,
            skipped=dict(skipped),
        )

    async def _search_listings(
        self,
        batch: list[str],
        budget: ReadBudget,
        found: dict[str, SnapshotRead],
        missing: list[str],
        skipped: Counter[str],
        *,
        extra: bool,
    ) -> None:
        if extra:
            if budget.extra_search_calls_left <= 0:
                skipped["oversize"] += len(batch)
                return
            budget.extra_search_calls_left -= 1
        try:
            reply = await self._client.search_listings(batch)
        except ReplyTooLarge:
            if len(batch) == 1:
                missing.append(batch[0])
                return
            half = len(batch) // 2
            for part in (batch[:half], batch[half:]):
                await self._search_listings(part, budget, found, missing, skipped, extra=True)
            return
        body = reply.json if isinstance(reply.json, dict) else None
        items = body.get("items") if body is not None else None
        if reply.status != 200 or not isinstance(items, list):
            raise _unavailable("Amazon did not return the listings.")
        asked = set(batch)
        for item in items:
            snapshot = self._snapshot(item, None)
            if snapshot is not None and snapshot.seller_sku in asked:
                found.setdefault(snapshot.seller_sku, snapshot)
        partial = isinstance(body.get("pagination"), dict) if body is not None else False
        for sku in batch:
            if sku in found:
                continue
            if partial:  # a page was left unread: the SKU may be on it (provisional, T17)
                skipped["partial_page"] += 1
            else:
                missing.append(sku)

    def _read_fields(
        self, paths: Sequence[str], issues: Sequence[Any], index: Mapping[str, tuple[str, ...]]
    ) -> tuple[list[FieldResult], list[ErrorItem]]:
        """SI4 A16 (AC13): the read's ERROR and WARNING issues as field results (one per path)
        and as items (one per issue, read order), mapped through
        this adapter's error map like a write's (`_issue_items`). A named path fails on that
        path (a warning keeps it `succeeded` with the item); an item-level one is `listing`. The
        raw text is scrubbed of this session's tokens; no value is read back."""
        fields = {p: FieldResult(field=p, status="succeeded") for p in paths}
        errors: list[ErrorItem] = []  # every issue, in read order (round 3 F2)
        secrets = self._client.used_secrets()
        for issue in issues:
            if not isinstance(issue, dict):
                continue
            severity = str(issue.get("severity", "")).upper()
            if severity not in ("ERROR", "WARNING"):
                continue
            names = self._named(issue)
            found: Sequence[str | None] = sorted(
                {p for n in names for p in index.get(n, ()) if p != "variants"}
            )
            for path in found or [None]:
                one = self._map.to_item(
                    raw_code=str(issue.get("code", "")),
                    raw_message=str(issue.get("message", "")),
                    field=path,
                    marketplace=Marketplace.AMAZON,
                    categories=_names(issue.get("categories")),
                    secrets=secrets,
                )
                one = read_issue(one, warning=severity == "WARNING")
                errors.append(one)
                fields = fold_read_issue(fields, one, warning=severity == "WARNING")
        return sorted(fields.values(), key=lambda f: f.field), errors[:MAX_ERROR_ITEMS]

    # ---- v2-6 W3CA-20: the market reads (GET only; app.adapters.base) ----

    async def read_catalog_item(
        self, asin: str, *, capabilities: CapabilityMatrix
    ) -> MarketRead[CatalogItemRead]:
        """getCatalogItem for one ASIN, once the `catalog_search` cell is usable (else the gate's
        reason, with no call). A 403 after the fresh token (the account has not granted the
        catalog role) is `marketplace_access_pending` (logged `market_read.role_missing`), never
        a raise, so the refresh stores it instead of retrying into the same 403. A reply that is
        not a readable item is `MarketplaceUnavailable`; any other client failure propagates
        (the refresh job decides)."""
        reason = market_gate(self.marketplace, capabilities, "catalog_search")
        if reason is not None:
            return MarketRead(reason=reason)
        try:
            response = await self._client.get_catalog_item(asin)
        except PermissionDenied:
            return _catalog_denied("catalog_item_get")
        if response.status == 404:
            raise CatalogItemNotFound(
                _unavailable("Amazon has no catalog item for this ASIN.").report
            )
        read = (
            parse_catalog_item(response.json, marketplace_id=self._marketplace_id)
            if response.status == 200
            else None
        )
        if read is None or read.asin != asin:
            raise _unavailable("Amazon answered with an unexpected catalog item.")
        return MarketRead(read)

    async def search_comparables(
        self,
        keywords: Sequence[str],
        *,
        capabilities: CapabilityMatrix,
        classification_id: str | None = None,
        rank_node: str | None = None,
    ) -> MarketRead[tuple[CatalogItemRead, ...]]:
        """One page (`max_pages=1`) of searchCatalogItems by keywords, asking for the product
        type, the family, the facts and the images (`CATALOG_SEARCH_INCLUDED`), once the
        `catalog_search` cell is usable. When Amazon refuses that (403 or 400) or the reply is too
        large, it asks once more without the facts and the images (`CATALOG_SEARCH_PLAIN`): the
        products matter more. A 403 to that too is `marketplace_access_pending`, as for
        `read_catalog_item`."""
        reason = market_gate(self.marketplace, capabilities, "catalog_search")
        if reason is not None:
            return MarketRead(reason=reason)
        classes = () if classification_id is None else (classification_id,)

        async def search(included: str) -> SpApiResponse:
            return await self._client.search_catalog_keywords(
                keywords, classification_ids=classes, included=included, max_pages=1
            )

        why: str | None = None
        try:
            response = await search(c.CATALOG_SEARCH_INCLUDED)
            if response.status == 400:
                why = "bad_request"
        except PermissionDenied:
            why = "denied"
        except ReplyTooLarge:
            why = "too_large"
        if why is not None:
            log.warning("market_read.facts_refused", marketplace="amazon", why=why)
            try:
                response = await search(c.CATALOG_SEARCH_PLAIN)
            except PermissionDenied:
                return _catalog_denied("catalog_keyword_search")
        if response.status != 200:
            raise _unavailable("Amazon answered the catalog search with an error.")
        items = parse_keyword_results(
            response.json, marketplace_id=self._marketplace_id, rank_node=rank_node
        )
        return MarketRead(items)

    async def read_competitive_pricing(
        self, asins: Sequence[str], *, capabilities: CapabilityMatrix
    ) -> MarketRead[dict[str, PriceRead]]:
        """getCompetitivePricing for 1-20 ASINs, once the `read_offer` cell is usable. A 403
        after the fresh token is `pricing_role_missing` (logged `market_read.role_missing`),
        never a raise; every amount is kept exactly as given (`c.CURRENCY` is the listing's)."""
        reason = market_gate(self.marketplace, capabilities, "read_offer")
        if reason is not None:
            return MarketRead(reason=reason)
        try:
            response = await self._client.get_competitive_pricing(asins)
        except PermissionDenied:
            log.info(
                "market_read.role_missing",
                marketplace="amazon",
                operation="pricing_competitive_get",
            )
            return MarketRead(reason=PRICING_ROLE_MISSING)
        if response.status != 200:
            raise _unavailable("Amazon answered the price read with an error.")
        return MarketRead(
            parse_competitive_pricing(response.json, asins=list(asins), currency=c.CURRENCY)
        )

    async def get_performance(
        self, listing_id: UUID, from_date: date, to_date: date
    ) -> list[PerformanceDay]:
        if to_date < from_date:
            raise ValueError("to_date is before from_date")
        if (to_date - from_date).days + 1 > MAX_PERFORMANCE_DAYS:
            raise ValueError(f"at most {MAX_PERFORMANCE_DAYS} days per call")
        raise NotImplementedError("Amazon performance data lands with S23")


# ---- helpers ----


def _catalog_denied(operation: str) -> MarketRead[Any]:
    """A catalog read's 403 after the fresh token: the gate-style reason, logged once."""
    log.info("market_read.role_missing", marketplace="amazon", operation=operation)
    return MarketRead(reason=MARKET_ACCESS_PENDING)


def _read_product_type(summary: Mapping[str, Any]) -> str | None:
    """SI13: the summary's `productType`, only when it is a plain product-type name."""
    value = summary.get("productType")
    return value if isinstance(value, str) and PRODUCT_TYPE_READ.fullmatch(value) else None


def _on_image(issue: Any) -> bool:
    """An issue on an image attribute, or one with no attribute whose only group is a missing
    image."""
    if not isinstance(issue, dict):
        return False
    names = set(_names(issue.get("attributeNames")))
    return bool(names & IMAGE_ATTRIBUTES) or (
        not names and set(_names(issue.get("categories"))) == {"MISSING_IMAGE"}
    )


def _photo_refused(body: Mapping[str, Any]) -> bool:
    """The reply has an ERROR on an image, and each one is on an image alone: the photo a dry run
    leaves out itself. An issue with no severity is an ERROR, as in `_issue_items`."""
    issues = body.get("issues") or body.get("errors") or []
    errors = [
        i
        for i in (issues if isinstance(issues, list) else [])
        if _on_image(i) and str(i.get("severity", "ERROR")).upper() not in ("WARNING", "INFO")
    ]
    return bool(errors) and all(
        set(_names(i.get("attributeNames"))) <= IMAGE_ATTRIBUTES for i in errors
    )


def _without_images(response: SpApiResponse, body: Mapping[str, Any]) -> SpApiResponse:
    """The preview reply with every issue on an image removed (CP-D23: a preview sends no image,
    so Amazon's "missing image" is the gap the preview made itself)."""
    issues = body.get("issues") or body.get("errors") or []
    kept = [i for i in (issues if isinstance(issues, list) else []) if not _on_image(i)]
    return SpApiResponse(
        status=response.status,
        json={**body, "issues": kept, "errors": None},
        headers=response.headers,
        raw=b"",
    )


def _preview_refused(status: int) -> ErrorItem:
    return error(
        "listing",
        ErrorCode.MARKETPLACE_UNAVAILABLE,
        f"Amazon's check answered {status}; nothing was judged.",
    )


def _preview_unread() -> ErrorItem:
    return error(
        "listing",
        ErrorCode.MARKETPLACE_UNCONFIRMED,
        "Amazon's check answered in a way Kuinn could not read.",
    )


def _unavailable(message: str) -> MarketplaceUnavailable:
    return MarketplaceUnavailable(
        _report(
            "failed",
            ErrorCode.MARKETPLACE_UNAVAILABLE,
            [error("listing", ErrorCode.MARKETPLACE_UNAVAILABLE, message)],
            None,
        )
    )


def _is_child(attributes: Mapping[str, Any]) -> bool:
    """The read item is a variation child: its `parentage_level` says `child`, or it names a
    parent SKU (a child always sends both; mapping `family_payloads`)."""
    if c.RELATIONSHIP_ATTRIBUTE in attributes:
        return True
    levels = attributes.get(c.PARENTAGE_ATTRIBUTE)
    return isinstance(levels, list) and any(
        isinstance(one, dict) and str(one.get("value", "")).casefold() == "child" for one in levels
    )


def _theme_has_colour(attributes: Mapping[str, Any]) -> bool:
    """True unless the read's `variation_theme` names a theme with no COLOR axis."""
    themes = attributes.get(c.THEME_ATTRIBUTE)
    names = [
        str(one.get("name", "")).upper()
        for one in (themes if isinstance(themes, list) else [])
        if isinstance(one, dict)
    ]
    return not names or any("COLOR" in name.split("/") for name in names)


def _read_index(attributes: Mapping[str, Any]) -> Mapping[str, tuple[str, ...]]:
    """The read-back index. `reverse_index(None)` reads image slot k as `images[k]`, which holds
    for a standalone (every image, version order). A colour child's slots carry its own
    colourway's images first (SI8 T4, CP-D4), and a read has no version to rebuild them from, so
    a child's read drops the image rows: an image issue fails `listing` and no image path reads
    as succeeded, never a wrong `images[k]` (SI8 fix round 1, R1-1). A child whose theme has no
    COLOR axis (e.g. `SIZE`) sends every image in version order, so it keeps the image rows; a
    child with no readable theme drops them. The country of origin has one attribute in every
    product type; the other attributes only a template maps stay on `listing`."""
    index = {**reverse_index(None), COUNTRY: ("facts.country_of_origin",)}
    if not _is_child(attributes) or not _theme_has_colour(attributes):
        return index
    return {name: paths for name, paths in index.items() if name not in IMAGE_NAMES}


def _read_listing(
    raw: Any,
) -> tuple[list[Any], dict[str, Any], list[str], dict[str, Any], list[Any]]:
    """(summaries, first summary, its states, attributes, issues) of a 200 GET reply;
    `_UnreadableReplyError` when its structure is not the one SP-API documents (audit JOBS-3)."""
    if not isinstance(raw, dict):
        raise _UnreadableReplyError
    summaries = raw.get("summaries")
    if summaries is None:
        summaries = []
    if not isinstance(summaries, list) or not all(isinstance(s, dict) for s in summaries):
        raise _UnreadableReplyError
    summary: dict[str, Any] = summaries[0] if summaries else {}
    status = summary.get("status")
    if status is None:
        status = []
    if not isinstance(status, list) or not all(isinstance(s, str) for s in status):
        raise _UnreadableReplyError
    attributes = raw.get("attributes")
    if attributes is None:
        attributes = {}
    issues = raw.get("issues")
    if issues is None:
        issues = []
    if not isinstance(attributes, dict) or not isinstance(issues, list):
        raise _UnreadableReplyError
    return summaries, summary, [s.upper() for s in status], attributes, issues


def _dedupe(results: Iterable[FieldResult]) -> list[FieldResult]:
    seen: dict[str, FieldResult] = {}
    for one in results:
        held = seen.get(one.field)
        if held is None or _ORDER[one.status] < _ORDER[held.status]:
            seen[one.field] = one
    return [seen[k] for k in sorted(seen)]


def _aggregate(items: Iterable[ItemResult]) -> list[FieldResult]:
    """One result per path over every item: failed wins, then succeeded, then skipped."""
    return _dedupe(f for one in items for f in one.fields)


def _sent_paths(one: MappedItem, choice: PatchChoice) -> list[str]:
    return [p for p in choice.scope if p in one.submitted and p not in choice.blocked]


def _require_carried(
    by_sku: Mapping[str, MappedItem], per_sku: Mapping[str, Sequence[str]]
) -> None:
    for sku, paths in per_sku.items():
        if any(p not in by_sku[sku].paths and not whole_item(sku, [p]) for p in paths):
            raise ValueError("a field path this item does not carry")


def _not_found(result: ItemResult) -> bool:
    """The answer of a change of an item Amazon does not have (`NOT_FOUND_MESSAGE`)."""
    return any(
        f.field == "listing"
        and f.error is not None
        and f.error.error_code is ErrorCode.SUBMISSION_NOT_APPLIED
        for f in result.fields
    )


def _refused_here(one: MappedItem, problems: Sequence[ErrorItem]) -> ItemResult:
    """An item that fails its own check: it is not sent, and nothing else is about it."""
    by_path: dict[str, ErrorItem] = {}
    for problem in problems:
        by_path.setdefault(problem.field, problem)
    return _local_item(one.unit, sorted({*one.paths, *by_path}), by_path)


def _local_item(
    unit: AdapterItem, scope: Sequence[str], blocked: Mapping[str, ErrorItem]
) -> ItemResult:
    fields = [
        (
            FieldResult(field=p, status="failed", error=blocked[p])
            if p in blocked
            else FieldResult(field=p, status="skipped")
        )
        for p in scope
    ]
    return ItemResult(
        product_id=unit.product_id,
        seller_sku=unit.seller_sku,
        marketplace_state=ItemMarketplaceState.NOT_SUBMITTED,
        fields=fields,
    )


def _report(
    status: str,
    code: ErrorCode,
    errors: Sequence[ErrorItem],
    item: AdapterListing | None,
    *,
    retryable: bool | None = None,
) -> ErrorReport:
    from mkos_schemas.codes import ERROR_CODE_META
    from mkos_schemas.enums import RetryClass

    if retryable is None:
        retryable = ERROR_CODE_META[code].retry_class in (
            RetryClass.AUTO_RETRY,
            RetryClass.AI_CORRECT,
        )
    data: dict[str, Any] = {
        "status": status,
        "error_code": code,
        "retryable": retryable,
        "errors": list(errors)[:500],
        "listing_id": item.listing_id if item is not None else None,
    }
    return ErrorReport.model_validate(data)
