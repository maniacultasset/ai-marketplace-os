"""v2-5 W2-A (PLAN D8): the checks of an adopted listing judged by what its publish would send.

An adopted (import-rooted) listing is published as one PATCH of the published -> current text
diff, never its images, price or seller facts (`workers/publish.py`). Its human check points (a
seller edit, a re-check on demand or on read) read the Rules Engine and marketplace reports through
`adopted_view`: an error the PATCH would not carry (`blocks_adopted` False: a seller fact such as
MRP, price or colour that an imported product lacks, an image, text outside the diff) opens no
issue row or question and does not block, as it never blocks the approve (`review.py`). The run
keeps the whole report. Its photos are not checked (the approve's image gate never runs for it).
An error inside the diff still blocks.
"""

from __future__ import annotations

from collections.abc import Iterable
from typing import Any

from mkos_schemas.enums import Severity
from mkos_schemas.errors import ErrorReport
from mkos_schemas.listing import CanonicalListing
from mkos_schemas.validation import ValidationSummary

from app.repositories.uow import TenantUnitOfWork
from app.repositories.validation_runs import summary_of
from app.services.generation_context import previous_listing
from app.services.generation_result import BLOCKED, NEEDS_REVIEW, VALIDATED, Move
from app.services.listing_health.adopt import is_adopted
from app.services.listings import human_move
from app.services.publish_rules import blocks_adopted, keep_published_text, resend_paths
from app.services.review import adopted_paths


async def adopted_scope(
    uow: TenantUnitOfWork,
    listing: Any,
    new: CanonicalListing | None,
    changed_paths: Iterable[str] | None = None,
) -> frozenset[str] | None:
    """None for a Kuinn listing; for an adopted one, the text paths its publish would send for
    `new` (the published -> `new` diff, as the approve reads it; `new` unreadable: every text
    path), and the ones its version sends again (`changed_paths`, T66)."""
    if not await is_adopted(uow, listing.id):
        return None
    return await adopted_paths(uow, listing, new) | resend_paths(changed_paths)


async def adopted_generated(
    uow: TenantUnitOfWork, listing: Any, generated: CanonicalListing
) -> tuple[CanonicalListing, frozenset[str] | None]:
    """A generation job's content and scope: `(generated, None)` for a Kuinn listing. For an
    adopted one, `generated` with the published text it left out kept (`keep_published_text`)
    and the scope of that content, so the saved version is one the approve can accept."""
    if not await is_adopted(uow, listing.id):
        return generated, None
    published_id = listing.published_version_id
    row = None if published_id is None else await uow.listing_versions.get(listing.id, published_id)
    kept = keep_published_text(previous_listing(listing, row), generated)
    return kept, await adopted_paths(uow, listing, kept)


def adopted_view(report: ErrorReport, changed: frozenset[str]) -> ErrorReport:
    """`report` without the errors an adopted listing's PATCH would not carry (`blocks_adopted`
    False: a seller fact, an image, text outside the diff); warnings are kept."""
    return report.model_copy(
        update={
            "errors": [
                e
                for e in report.errors
                if e.severity is not Severity.ERROR or blocks_adopted(e.field, changed)
            ]
        }
    )


def edit_move(
    report: ErrorReport, adapter: ErrorReport | None, changed: frozenset[str] | None
) -> tuple[str, str | None]:
    """A human check point's status (`human_move`). On an adopted listing (`changed` set) an
    error the PATCH would not carry never blocks, as it never blocks the approve; the listing
    then waits in `needs_review`, never `validated`. `adapter` is the whole marketplace check:
    an item dropped from it counts as one dropped from the Rules report."""
    if changed is None:
        return human_move(report, adapter)
    kept = adopted_view(report, changed)
    market = None if adapter is None else adopted_view(adapter, changed)
    to, reason = human_move(kept, market)
    dropped = len(kept.errors) != len(report.errors) or (
        adapter is not None and market is not None and len(market.errors) != len(adapter.errors)
    )
    return ("needs_review", None) if to == "validated" and dropped else (to, reason)


def adopted_move(
    move: Move, rules: ErrorReport | None, adapter: ErrorReport | None, changed: frozenset[str]
) -> Move:
    """`edit_move` for a generation job's move on an adopted listing (before `escalate`, which
    then reads the adapter's `adopted_view`): a `blocked` move whose Rules items the PATCH would
    not carry becomes `needs_review`, and so does a `validated` one when an error was dropped
    from either report. Any other move stays as it is."""
    kept = None if rules is None else adopted_view(rules, changed)
    market = None if adapter is None else adopted_view(adapter, changed)
    dropped = (
        rules is not None and kept is not None and len(kept.errors) != len(rules.errors)
    ) or (adapter is not None and market is not None and len(market.errors) != len(adapter.errors))
    if move == BLOCKED and rules is not None and kept is not None:
        return NEEDS_REVIEW if rules.blocking and not kept.blocking else move
    return NEEDS_REVIEW if move == VALIDATED and dropped else move


def adopted_passed(run: Any, scope: frozenset[str]) -> bool:
    """Does the `rules_engine` run `run` count as passed for an adopted listing whose PATCH sends
    `scope`? A passed run does. A failed one does only when it has blocking items and none of
    them `blocks_adopted` (a seller fact, an image, text outside the diff). A failed run with an
    empty or unreadable report does not (fail closed)."""
    if run.passed:
        return True
    try:
        report = ErrorReport.model_validate(run.error_report_json or {})
    except ValueError:
        return False
    return bool(report.blocking) and not any(
        blocks_adopted(item.field, scope) for item in report.blocking
    )


def adopted_summary(
    rows: list[Any], scope: frozenset[str] | None, *, request_id: str | None = None
) -> ValidationSummary:
    """`summary_of(rows)` as the listing detail shows it. On an adopted listing (`scope` set)
    whose newest run `adopted_passed`, `passed` is True, so the detail agrees with the approve.
    The stored run and its `blocking_count` are left as they are (`_pins_digest` reads them)."""
    summary = summary_of(rows, request_id=request_id)
    if scope is None or summary.passed or not adopted_passed(rows[-1], scope):
        return summary
    return summary.model_copy(update={"passed": True})


async def version_summary(
    uow: TenantUnitOfWork, listing: Any, version_id: Any, canonical: CanonicalListing | None
) -> ValidationSummary | None:
    """The runs of `version_id` as `adopted_summary` (None when it has none); `canonical` is
    that version's content, read for the adopted scope."""
    rows = await uow.validation_runs.for_version(version_id)
    if not rows:
        return None
    return adopted_summary(rows, await adopted_scope(uow, listing, canonical))
