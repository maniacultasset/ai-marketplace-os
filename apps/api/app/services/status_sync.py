"""Pure status-sync rules (S21 T20; DATABASE.md :756, :764, :770; PLAN D7; CP5; T13, T18;
invariant 9). No I/O.

- `next_slot(count)`: the gap to the next counted poll after `count` polls: the DATABASE.md:770
  schedule (+2 m, +10 m, +30 m, +1 h, +3 h, +6 h, +12 h, +24 h, +72 h after the accept) as gaps;
  None after the 9th (once a day from then on). A live listing is polled once a day, uncounted.
- `aggregate(states)`: the listing's `marketplace_state` from its non-parent items (:756): all live
  → live; ≥ 1 live → partially_live; else the first of processing, pending_review, rejected,
  inactive; all removed → removed; else not_submitted (a published listing never reads
  not_submitted: an unseen item stays processing).
- `sync_decision(...)`: what one sync writes. A SKU the marketplace no longer knows is `removed`
  if it was live, else still `processing`; a size of a family that was refused or not sent, and
  never made (`never_made`), keeps that state, while the listing's own state counts it as
  `processing`: a new one would allow the refused version again. On a `published` listing: live or partially live →
  `live_*` stamped, the open submission `accepted → live`, the daily poll; rejected →
  `failed/marketplace_rejected` (submission `rejected`), except SI11 T18 (CP-D13): a blocking
  read error of class `account_permission` (only the marketplace can approve the brand or
  category) → `blocked/marketplace_action_required` (the resolution engine then opens the Seller
  Central step and never retries); inactive or removed →
  `blocked/marketplace_action_required` (an open submission `error MARKETPLACE_UNCONFIRMED`),
  except SI9 B3: every non-parent item `inactive` and read `not_buyable` (on the marketplace, no
  offer or stock) stays `published/inactive` with the submission still `accepted`, polled on the
  bounded gaps, then daily and uncounted. V2 T44: a `published` listing's
  item the marketplace does not sell because a field has an ERROR issue (`field_error`) is
  `inactive` too, with or without a product page, and takes that same path: the seller acts next
  and Kuinn keeps reading. In a family that holds unless a child is live or still waiting; beside
  a rejected, inactive or removed child it neither stops the reads nor starts a resend (such a
  family waited before). A family whose main item is refused, as a whole or for one field, while
  its sizes only wait takes that path too from the fourth counted read on (`PARENT_POLLS`), also
  when the refusal is an account permission: `inactive`, the seller acts next, and the reads go on,
  so a size that goes on sale later brings the listing back. A read a person asks for starts the
  count again and changes nothing of that. The error itself is told at the first read;
  still processing → a counted poll, and after the 9th one a day: the listing stays published and
  its submission accepted, for as long as the marketplace says nothing against it. On
  `failed/publish_partial` (D7) only the
  items and `marketplace_state` change, polled on the same bounded schedule; a field error stays
  `processing` there, since a new marketplace state would allow the refused version again
  (`publish_rules.choose_justification`). Anything else (a
  publish in flight, a blocked or paused listing) writes nothing.
- **The second look.** One "not found" never stops a `published` listing. When a SKU that was live
  is missing and the rule above would end in `blocked` or `failed`, the decision is `held`: the
  item is written `removed`, the listing keeps its state, and the next read is `GONE_RECHECK` after
  the first miss. The item's own `removed` and `state_changed_at` are the memory of that miss. A
  read less than `GONE_AFTER` after it is still the first look, a found one ends the wait, and the
  first not-found one after it gets the rule above. A size not for sale at the first look and
  missing at the second gets one more look of its own. In a family a size on sale means there is
  nothing to wait for; a size that went missing beside one waits (`processing`) from its second
  miss on, as it always did.
- **An update of a listing on sale.** The item was buyable before the update, so a live read does
  not confirm it. While the marketplace does not show what the update carried (`update_waits`, from
  `services.update_shown`), a live or partially live listing keeps its `live_*` and its open
  submission, and is read again on the counted gaps, never more than a day apart (`soon`). The read
  that shows it settles as above. Without that word (no stored values, another marketplace) a live
  read settles at once.
- **A stop after the sale.** A listing that was on sale since its last send (`_was_on_sale`) and is
  refused as a whole, also for want of a permission, was stopped: that is no answer to the send. A
  family is on sale while one of its sizes is, whatever stock the others have. The listing stays
  `published/inactive` like one that is not buyable, its items `rejected`, and the read that finds
  it on sale again brings it back. An item of it that is not found meanwhile stays as it was: the
  marketplace had its last word on it, so it is not `processing`. The version it has is never sent
  again as it is, so nothing is lost by it: a corrected detail, an edit and an answer all make or
  free the next version there too. A send refused before it was on sale (the first look at it, or
  after a wait) keeps the rule above, and so does a family with a size that this send was refused
  for or that still waits for its first answer.
- `watched(listing)` (V2 week 2, T40): the listings that were live once and are read once a day
  only to look (`status_sync_outcome.apply_watch`).
"""

from __future__ import annotations

import secrets
from collections.abc import Collection, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import timedelta
from typing import Any, Final, Literal

from mkos_schemas.enums import ErrorClass, Severity
from mkos_schemas.errors import ErrorItem

from app.adapters.snapshots import SnapshotRead

MAX_POLLS: Final = 9
# One "not found" can be a slip of the marketplace that lasts longer than one job. Six hours is a gap
# the polls after a publish have too (`DELTAS`): long enough to outlive a slip, and a real removal
# still ends the same day. The hour between the two is for a read that runs a little early.
GONE_RECHECK: Final = timedelta(hours=6)
GONE_AFTER: Final = timedelta(hours=5)
DELTAS: Final[tuple[timedelta, ...]] = (
    timedelta(minutes=2),
    timedelta(minutes=8),
    timedelta(minutes=20),
    timedelta(minutes=30),
    timedelta(hours=2),
    timedelta(hours=3),
    timedelta(hours=6),
    timedelta(hours=12),
    timedelta(hours=48),
)
DAILY: Final = timedelta(hours=24)
# V1 hardening #8: a daily slot is spread over the next hour, so the listings of one bulk publish
# do not all come due in the same minute and fill the publish slots together.
SYNC_JITTER: Final = timedelta(hours=1)
_rand = secrets.SystemRandom()


def spread(delta: timedelta, rand: float | None = None) -> timedelta:
    """`delta` plus up to `SYNC_JITTER` when it is a daily slot (or longer); the short polls
    after a publish keep their exact times. `rand` in [0, 1) (tests pass it)."""
    if delta < DAILY:
        return delta
    r = _rand.random() if rand is None else rand
    if not 0.0 <= r < 1.0:
        raise ValueError("rand must be in [0, 1)")
    return delta + SYNC_JITTER * r


ORDER: Final = ("processing", "pending_review", "rejected", "inactive")
WAITING: Final = frozenset({"processing", "pending_review"})
ON_SALE: Final = frozenset({"live", "partially_live"})

Event = Literal["sync", "marketplace_rejected", "marketplace_action_required"]
SubmissionTo = Literal["live", "rejected", "error"]


def next_slot(count: int) -> timedelta | None:
    if count < 0:
        raise ValueError("count must be >= 0")
    return DELTAS[count] if count < MAX_POLLS else None


def soon(count: int) -> timedelta:
    """The gap after `count` polls of a listing on sale whose update is not shown yet: never more
    than a day, as for every listing on sale."""
    return min(next_slot(count) or DAILY, DAILY)


def aggregate(states: Sequence[str]) -> str:
    if not states:
        return "not_submitted"
    if all(s == "live" for s in states):
        return "live"
    if any(s == "live" for s in states):
        return "partially_live"
    for state in ORDER:
        if state in states:
            return state
    if all(s == "removed" for s in states):
        return "removed"
    return "not_submitted"


@dataclass(frozen=True, slots=True)
class ItemRead:
    """One SKU as read: its state (None = unknown to the marketplace) and external id."""

    seller_sku: str
    state: str | None
    external_id: str | None = None
    parent: bool = False
    # SI4 A16: the read's field errors (mapped by the adapter) and the paths it read
    errors: tuple[ErrorItem, ...] = ()
    fields: tuple[str, ...] = ()
    # SI9 B3: the adapter read the product on the marketplace, not buyable yet; with a state
    # other than `inactive` a field's ERROR issue is what keeps it from being sold (`field_error`)
    not_buyable: bool = False
    # SI13: the product type the marketplace files the item under (the reassignment signal)
    product_type: str | None = None
    # v2-1 T19: the listing snapshot, only when the job asked for one; the decision ignores it
    snapshot: SnapshotRead | None = None


@dataclass(frozen=True, slots=True)
class SyncDecision:
    items: Mapping[str, str] = field(default_factory=dict)
    marketplace_state: str | None = None
    event: Event | None = None
    listing_to: str | None = None
    reason: str | None = None
    counted: bool = False
    poll_count: int = 0
    next_in: timedelta | None = None
    stamp_live: bool = False
    submission_to: SubmissionTo | None = None
    not_buyable: bool = False
    held: bool = False


def field_error(read: ItemRead) -> bool:
    """V2 T44: the marketplace has the item and does not sell it because a field has an ERROR issue
    (`partially_live` and `not_buyable` at the adapter; the job hands it over as `processing`)."""
    return read.not_buyable and read.state != "inactive"


NEVER_MADE: Final = frozenset({"rejected", "not_submitted"})
"""The states of a size the marketplace never took, as the send wrote them."""


def _item_state(read: ItemRead, previous: str | None, *, published: bool) -> str:
    if read.state is None:
        return "removed" if previous == "live" else "processing"
    if published and field_error(read):
        return "inactive"
    return read.state


PARENT_POLLS: Final = 3
"""The counted polls a family waits for its sizes when its main item is refused: about an hour.
Sizes that go on sale before then ask nobody to do anything."""


def refused_parent(reads: Sequence[ItemRead]) -> bool:
    """The marketplace refuses the main item of a family, as a whole or for one field."""
    return any(r.parent and (r.state == "rejected" or field_error(r)) for r in reads)


def only_parent_refused(listing: Any, items: Sequence[Any]) -> bool:
    """A published family that is not for sale for its main item alone (`_decide`): the listing reads
    `inactive` and no size does. A `rejected` size that was live once was stopped itself."""
    if (listing.status, listing.marketplace_state) != ("published", "inactive"):
        return False
    sizes = [i for i in items if i.item_role != "parent"]
    return 0 < len(sizes) < len(items) and not any(
        i.marketplace_state == "inactive"
        or (i.marketplace_state == "rejected" and i.live_confirmed_at is not None)
        for i in sizes
    )


def stopped(listing: Any, items: Sequence[Any]) -> bool:
    """A published listing that was on sale and that the marketplace stopped with an error on the
    whole of it (`_decide`): it reads `inactive`, an item that was live is `rejected`, and no other
    one to be sold still waits."""
    if (listing.status, listing.marketplace_state) != ("published", "inactive"):
        return False
    sold = [i for i in items if i.item_role != "parent"] or list(items)
    return WAITING.isdisjoint(i.marketplace_state for i in sold) and any(
        i.marketplace_state == "rejected" and i.live_confirmed_at is not None for i in sold
    )


def _waits(current_state: str, states: Sequence[str]) -> bool:
    """Do these stored states of the sizes to be sold say that a second look is due? Only a held
    decision leaves a published listing on sale with no size on sale, or with every size removed."""
    if "removed" not in states or "live" in states:
        return False
    return current_state in ON_SALE or all(s == "removed" for s in states)


def waits_for_second_look(listing: Any, items: Sequence[Any]) -> bool:
    """Was this listing not found once, with the second look still to come (module docstring)?"""
    states = [i.marketplace_state for i in items if i.item_role != "parent"]
    return listing.status == "published" and _waits(listing.marketplace_state, states)


def sync_decision(
    *,
    status: str,
    reason: str | None,
    current_state: str,
    poll_count: int,
    reads: Sequence[ItemRead],
    previous: Mapping[str, str],
    submission_open: bool,
    missing_for: Mapping[str, timedelta] | None = None,
    never_made: Collection[str] = frozenset(),
    sold_before: bool = False,
    sold_since: Collection[str] = frozenset(),
    update_waits: bool = False,
) -> SyncDecision:
    """What one sync writes (module docstring). `missing_for`: how long ago each item that is
    `removed` now became so. `never_made`: the sizes of a family the marketplace never took.
    `sold_before`: the listing was live once. `sold_since`: the items a read confirmed live after
    the open send. `update_waits`: the marketplace does not show yet what the open update carried
    (`update_shown.waits`)."""
    sold = [r for r in reads if not r.parent] or list(reads)
    all_missing = bool(sold) and all(r.state is None for r in sold)
    before = [previous.get(r.seller_sku, "") for r in sold]
    if status == "published" and _waits(current_state, before):
        # the rule is asked as if the miss was new: only its first answer ends in `removed`
        previous = {sku: "live" if s == "removed" else s for sku, s in previous.items()}
        if all_missing:  # also a size that was only not for sale at the first look: it is gone now
            previous = {**previous, **{r.seller_sku: "live" for r in sold}}
    decision = _decide(
        status=status,
        reason=reason,
        current_state=current_state,
        poll_count=poll_count,
        reads=reads,
        previous=previous,
        submission_open=submission_open,
        never_made=never_made,
        sold_before=sold_before,
        sold_since=sold_since,
        update_waits=update_waits,
    )
    if decision.listing_to is None or not (all_missing or current_state in ON_SALE):
        return decision
    ages = [
        (missing_for or {}).get(r.seller_sku, timedelta(0))
        for r in sold
        if r.state is None and decision.items[r.seller_sku] == "removed"
    ]
    if not ages or min(ages) >= GONE_AFTER:
        return decision
    return SyncDecision(
        decision.items,
        current_state,
        poll_count=poll_count,
        next_in=GONE_RECHECK - min(ages),
        held=True,
    )


def _decide(
    *,
    status: str,
    reason: str | None,
    current_state: str,
    poll_count: int,
    reads: Sequence[ItemRead],
    previous: Mapping[str, str],
    submission_open: bool,
    never_made: Collection[str] = frozenset(),
    sold_before: bool = False,
    sold_since: Collection[str] = frozenset(),
    update_waits: bool = False,
) -> SyncDecision:
    partial = status == "failed" and reason == "publish_partial"
    if status != "published" and not partial:
        return SyncDecision(poll_count=poll_count)
    items = {
        r.seller_sku: _item_state(r, previous.get(r.seller_sku), published=not partial)
        for r in reads
    }
    considered = [r for r in reads if not r.parent] or list(reads)
    known = {r.seller_sku: previous.get(r.seller_sku) for r in considered}
    halted = sold_before and not partial and _halted(current_state, known.values())
    if halted:
        for r in considered:
            before = known[r.seller_sku]
            if r.state is None and before in ("rejected", "inactive"):
                items[r.seller_sku] = before
    states = [items[r.seller_sku] for r in reads if not r.parent] or list(items.values())
    for r in reads:
        before = previous.get(r.seller_sku)
        if r.state is None and r.seller_sku in never_made and before in NEVER_MADE:
            items[r.seller_sku] = before  # for the item alone: `states` has it as `processing`
    agg = aggregate(states)
    if partial:
        agg = "processing" if agg in ("removed", "not_submitted") else agg
        if agg in ("live", "partially_live"):
            return SyncDecision(items, agg, poll_count=poll_count, next_in=DAILY, stamp_live=True)
        count = min(poll_count + 1, MAX_POLLS)
        next_in = next_slot(count) or DAILY
        return SyncDecision(items, agg, counted=True, poll_count=count, next_in=next_in)
    if agg in ("live", "partially_live") and update_waits:
        count = min(poll_count + 1, MAX_POLLS)
        return SyncDecision(
            items,
            agg,
            event="sync" if agg != current_state else None,
            counted=True,
            poll_count=count,
            next_in=soon(count),
        )
    if agg in ("live", "partially_live"):
        return SyncDecision(
            items,
            agg,
            event="sync" if agg != current_state else None,
            poll_count=poll_count,
            next_in=DAILY,
            stamp_live=True,
            submission_to="live" if submission_open and agg == "live" else None,
        )
    if agg in ("rejected", "inactive") and any(field_error(r) for r in considered):
        return _not_buyable(items, current_state, poll_count)
    if (
        agg == "rejected"
        and sold_before
        and (halted or not submission_open or _was_on_sale(current_state, known, sold_since))
    ):
        return _not_buyable(items, current_state, poll_count)
    told = poll_count >= PARENT_POLLS or current_state == "inactive"
    if told and set(states) <= WAITING and refused_parent(reads):
        return _not_buyable(items, current_state, poll_count)
    if agg == "rejected" and _needs_permission(reads):
        return SyncDecision(
            items,
            "rejected",
            event="marketplace_action_required",
            listing_to="blocked",
            reason="marketplace_action_required",
            submission_to="rejected" if submission_open else None,
        )
    if agg == "rejected":
        return SyncDecision(
            items,
            "rejected",
            event="marketplace_rejected",
            listing_to="failed",
            reason="marketplace_rejected",
            submission_to="rejected" if submission_open else None,
        )
    if agg == "inactive" and all(
        r.not_buyable and items[r.seller_sku] == "inactive" for r in considered
    ):
        return _not_buyable(items, current_state, poll_count)
    if agg in ("inactive", "removed"):
        return SyncDecision(
            items,
            agg,
            event="marketplace_action_required",
            listing_to="blocked",
            reason="marketplace_action_required",
            submission_to="error" if submission_open else None,
        )
    # still waiting (processing / pending_review / never seen): a counted poll, then a daily one.
    # Nothing was refused, so the listing stays published and its send accepted
    agg = agg if agg in WAITING else "processing"
    # clamped: a not-buyable or live listing may already sit at 9 (the 0..9 CHECK)
    count = min(poll_count + 1, MAX_POLLS)
    return SyncDecision(
        items,
        agg,
        event="sync" if agg != current_state else None,
        counted=True,
        poll_count=count,
        next_in=next_slot(count) or DAILY,
    )


def _halted(current_state: str, before: Collection[str | None]) -> bool:
    """Was a listing that was live once stopped before this read (module docstring)? It is
    `inactive` with an item `rejected` and none that waits."""
    return current_state == "inactive" and "rejected" in before and WAITING.isdisjoint(before)


def _was_on_sale(
    current_state: str, before: Mapping[str, str | None], sold_since: Collection[str]
) -> bool:
    """Was a listing with an open send on sale since that send, so that a refusal now is a stop and
    no answer to it? A send makes the listing `processing`, so a read after it found what is on sale
    now. But a size that still waits, or that was refused with no proof of a sale since the send
    (`sold_since`), has its own answer to this send: then the refusal is one too."""
    answers = {state for sku, state in before.items() if sku not in sold_since}
    return (current_state in ON_SALE or bool(sold_since)) and answers.isdisjoint(
        {"rejected", *WAITING}
    )


def _needs_permission(reads: Sequence[ItemRead]) -> bool:
    """T18: a blocking read error only the marketplace can clear (an account or category
    permission)."""
    from app.services.publish_ledger import item_class

    return any(
        e.severity is Severity.ERROR and item_class(e) is ErrorClass.ACCOUNT_PERMISSION
        for r in reads
        for e in r.errors
    )


def _not_buyable(items: Mapping[str, str], current_state: str, poll_count: int) -> SyncDecision:
    """SI9 B3 (D3), V2 T44, a refused main item: published and re-checked. The bounded counted polls
    first (the offer or the fix may be on its way), then a daily uncounted poll; the poll count
    stays within the 0..9 CHECK."""
    if poll_count < MAX_POLLS:
        count, counted = poll_count + 1, True
        next_in = next_slot(count) or DAILY
    else:
        count, counted, next_in = poll_count, False, DAILY
    return SyncDecision(
        items,
        "inactive",
        event="sync" if current_state != "inactive" else None,
        counted=counted,
        poll_count=count,
        next_in=next_in,
        not_buyable=True,
    )


# ---- V2 week 2, T40: the daily check of a listing that is not `published` now ----

OWN_READS: Final = frozenset({"published", "publishing"})


def watched(listing: Any) -> bool:
    """Was this listing live once, and does nothing else read it now? An edited, refused, blocked
    or re-approved listing can still be sold on the marketplace as it was, so Kuinn keeps looking
    once a day. A look is no sync: it saves what the marketplace shows and never moves the draft,
    a status, an item or a submission. `published` and `failed/publish_partial` have their own
    polls, a publish in flight owns its listing, and a paused or archived one is left alone.
    `repositories.listings.watched_rule` is the same rule in SQL."""
    return (
        listing.live_confirmed_at is not None
        and listing.paused_at is None
        and listing.archived_at is None
        and listing.status not in OWN_READS
        and not (listing.status == "failed" and listing.status_reason == "publish_partial")
    )


def any_time_today(rand: float | None = None) -> timedelta:
    """A moment in the next 24 hours, so many listings that start to be watched at once (the first
    day after a release) are not all read in one minute. `rand` in [0, 1) (tests pass it)."""
    r = _rand.random() if rand is None else rand
    if not 0.0 <= r < 1.0:
        raise ValueError("rand must be in [0, 1)")
    return DAILY * r
