"""Is a stored scan still what a scan of its target would read today? A fix is planned and judged
on its base scan, so both the fix request (`health_fix_requests`, before anything is written) and
the fix job (`health_fix_job`, before any spend) ask `base_truth`.

A scan holds when the installed engine scored it and the request built again from its stored target
has its `input_digest`. `StaleScanError.cause` is for the log only. Reads the database, never a
marketplace or a model; the caller passes the engine's version (`listing-health-pure`)."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any

from pydantic import ValidationError

from app.services.listing_health.inputs import (
    UnreadableDraftError,
    evaluate_request,
    stored_scan_inputs,
)
from app.services.listing_health.seller_truth import NO_TRUTH, SellerTruth
from app.services.listing_health.store import input_digest

if TYPE_CHECKING:
    from app.repositories.uow import TenantUnitOfWork

__all__ = ["StaleScanError", "base_truth"]


class StaleScanError(Exception):
    """The scan no longer matches its target, its definitions or the engine."""

    def __init__(self, cause: str) -> None:
        super().__init__(cause)
        self.cause = cause


async def base_truth(
    uow: TenantUnitOfWork, scan: Any, engine: str | None, *, request_id: str, tenant_id: uuid.UUID
) -> SellerTruth:
    """The seller facts and brand voice the scan was judged on, proved by its input digest; raises
    `StaleScanError` when the scan was scored by another engine (or either version is unknown) or
    its request can no longer be built the same, and `RuleLoadError` when the rules do not load.

    A fix's own after-scan (`fix_verify`) of a fix on an imported listing's scan carries no
    truth, as its base had none, while its draft now reads its product's. So a `fix_verify` scan
    of a draft may also match without the truth, and the next fix is then judged without it too.

    A snapshot scan whose live read found no listing says so in C01, which its stored row does not
    know: it may also match as `gone`, so a new scan is not asked for again and again. A scan that
    read the listing as live before the status sync marked it removed no longer holds: a new scan
    says it is gone, and that one holds."""
    if engine is None or scan.engine_version != engine:
        raise StaleScanError("engine_version")
    if scan.input_digest is None:
        raise StaleScanError("no_digest")
    try:
        inputs = await stored_scan_inputs(uow, scan)
        if inputs is None or inputs.defs is None:
            raise StaleScanError("target")
        request = evaluate_request(
            inputs, request_id=request_id, tenant_id=tenant_id, as_of=datetime.now(UTC)
        )
    except (UnreadableDraftError, ValidationError):
        raise StaleScanError("unreadable") from None
    stored = bytes(scan.input_digest)
    if input_digest(request) == stored:
        return SellerTruth(request.listing.facts, request.listing.brand_profile)
    if scan.reason == "fix_verify" and scan.snapshot_id is None:
        bare = request.listing.model_copy(update={"facts": None, "brand_profile": None})
        if input_digest(request.model_copy(update={"listing": bare})) == stored:
            return NO_TRUTH
    if scan.snapshot_id is not None:
        again = await stored_scan_inputs(uow, scan, gone=True)
        if again is not None and again.defs is not None:
            findings = list(again.finding_set.findings)
            told = request.model_copy(update={"deterministic_findings": findings})
            if input_digest(told) == stored:
                return SellerTruth(request.listing.facts, request.listing.brand_profile)
    raise StaleScanError("input_digest")
