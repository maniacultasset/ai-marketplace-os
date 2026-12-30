"""The `monitor` Inbox rows (v2-4 T8, T9; PLAN AC6, AC7, D7, D8; CODE-PLAN B1, B2).

Kuinn listings only. An event opens a row:

| event | code | severity | field |
|---|---|---|---|
| `suppressed` (hidden from search) | `LISTING_SUPPRESSED` | error | `listing` |
| `buyable_lost` | `LISTING_NOT_BUYABLE` | warning | `listing` |
| `enforced`: buying stopped, or the product removed (T42) | `LISTING_NOT_BUYABLE` | warning | `listing` |
| `enforced`: a value rejected (T42) | `VALUE_NOT_ALLOWED` | warning | `attributes` |
| `content_drift` | `CONTENT_DRIFT` | warning | `content.title` when `title` changed, else `attributes` |
| `asin_changed` (T52) | `CONTENT_DRIFT` | warning | `asin` |
| `amazon_title_changed` (T53) | `CONTENT_DRIFT` | warning | `amazon_title` |
| `amazon_image_changed` (T53), once out of `TIMELINE_ONLY` | `CONTENT_DRIFT` | warning | `amazon_main_image` |
| `fact_lost` (T51) | `CONTENT_DRIFT` | warning | the fact's own field (`FACT_FIELDS`) |
| none: what was sent is not what Amazon shows (T61, `services.sent_alerts`) | `CONTENT_DRIFT` | warning | `sent_version` |
| `score_drop` (the score-drop rule) | `HEALTH_SCORE_DROP` | warning | `listing` |

Every other event (a `marketplace_error`; Medium and Low events) stays on the timeline. For a
published listing status sync already opened the error's own adapter row. A watched one (V2 week 2,
T40) has no such row: an error that stops nothing is told on its timeline only, until T45 and T48.

Key `monitor|<field>|<code>|sku:<seller_sku>`, so a repeat repeats and never duplicates. The rows
are advisory (D8): `retry_class` `ai_correct` (`user_action` on another ASIN or a lost fact, which
no text corrects: `FIELD_CLASS`; a warning on no version, so the publish gate never counts it), no
`fix_action`, never auto-fixable, no rule or marketplace code (never through `issues.classify`, so
no auto-fix, question or resolution run starts from one).

Dedupe by event time (B1), with `seen` = each key's `last_seen_at` (its open row, else its newest
closed row; never `resolved_at`): several events of one key collapse to the newest time `t`; the
key is skipped when `last_seen_at >= c`, where `c = t` for an event at or before the window start
`W` (an overlap row an earlier pass may have counted) and `c = bound` for a later one (only an
earlier attempt of this job can have written it). A dismissed warning therefore re-opens only on
a newer event. Same-pass skip: no `LISTING_SUPPRESSED` / `LISTING_NOT_BUYABLE` when the SKU's
latest snapshot already clears it, no `CONTENT_DRIFT` when our own publish finished after `t`.

Closes are explicit (B2; never `close_missing`, so a monitor write never closes another source's
row or another monitor code) and need a **fresh** snapshot (V2-W2 design 5.4): the SKU's latest
row with `created_at > last_seen_at`, both on the DB clock (`fetched_at` is the app clock and is
never compared with an issue time; a close can come a day late, never early):
- `LISTING_SUPPRESSED`: the fresh row is not hidden (`events.hidden`; `marketplace_cleared`). When
  Amazon stopped the buying instead, it closes only beside an open `LISTING_NOT_BUYABLE` row of the
  SKU; alone it stays and `plan_texts` gives it the right words (T42);
- `LISTING_NOT_BUYABLE`: the fresh row is `BUYABLE` and Amazon stops nothing (`marketplace_cleared`);
- `VALUE_NOT_ALLOWED`: the fresh row no longer carries the rejected value (`marketplace_cleared`);
- `CONTENT_DRIFT` on `asin` (T52) or on a lost fact (T51), `revalidated_clean`: the fresh row shows
  what the listing had before the alert was first raised (the caller's `restored`, from the stored
  rows): that product number, the fact in any of its forms, that many extra photos. Never by the
  drift baseline or an own publish: neither says that it is right again. A row already back opens
  and repeats nothing;
- `CONTENT_DRIFT` on what Amazon itself shows (T53), `revalidated_clean`: by the same rule of the
  value from before; also a title that is the seller's own again; also, after an own publish, any
  value but the one the alert told (Amazon gives an image sent again a new address);
- `CONTENT_DRIFT` on `sent_version` (T61): never here; `services.sent_alerts` opens and closes it;
- `CONTENT_DRIFT` on any other field (`revalidated_clean`): (1) the fresh row's content
  equals the SKU's drift
  baseline (`compare.content_matches`; the baseline is the first row after the listing's last
  own publish that shows the publish landed, else the first row after it, else the oldest row:
  `repositories.listing_health.pick_drift_baseline`), or (2) an own publish finished after `last_seen_at` and the
  fresh row was written after that publish (`job_runs.finished_at` is DB `now()` too). The seller
  may also dismiss it (a warning; the existing guard allows it). On `attributes` also (3), V2 week
  2 T54: the product type is all that differs from the baseline, and status sync's own row
  (`facts.category`) names that type (the caller's `type_told`): one change, one alert. For the
  same reason such a drift opens nothing (`only_type_moved`). Nor does a shown title or image that
  only follows the seller's own value or the product number (T53, `events.follows_told_change`).
  T66: a row from before our newest send (the caller's `unproven`) ends by none of (1) and (2): a
  send alone puts nothing right, and the row the baseline is picked from can still show the old
  text. `services.sent_alerts` closes it once a newer row shows what was sent.
`HEALTH_SCORE_DROP` closes by the score-drop rule only (a fresh snapshot's scan).

A SKU Amazon no longer finds (V2 week 2, T41) has no snapshot, so the pass cannot see it: the
status read raises it (`raise_gone`), on the `LISTING_NOT_BUYABLE` key with its own text. The first
miss raises it, while the listing is still published (`status_sync`, "The second look"): the text
says only what that read showed, a real removal is told at once, and a found read closes it. The next
gone reads leave the open alert as it is, so an acknowledged one stays acknowledged, and one the
seller dismissed stays away until Amazon showed the SKU again (a dismissed single size never
silences the whole listing). An older not-buyable event never
writes over it. It closes or changes its text like any not-buyable alert, on a fresh snapshot.

A size of a family that the marketplace accepted and has not shown (`raise_not_shown`) was never
live, so no event and no gone read tells of it. A day after the listing's last answered send the
status read raises it, once, on the same key. It closes on the first snapshot of the SKU, on sale or
not: it is there, and it is never called not shown again. One read once and never live that is
missing later has no alert, as before. While the whole listing is gone, the alert of the listing
speaks for this size too. One the seller put away stays away, and hides no later loss of the size.
"""

from __future__ import annotations

import uuid
from collections.abc import Collection, Iterable, Mapping, Sequence
from dataclasses import dataclass, replace
from datetime import datetime, timedelta
from types import MappingProxyType
from typing import TYPE_CHECKING, Final, Protocol

from mkos_schemas.codes import ERROR_CODE_META, ErrorCode

from app.core.seller_text import without_api_text
from app.repositories.listing_issues import NewIssue
from app.services.monitoring.compare import (
    SnapshotLike,
    content_matches,
    differing_paths,
    error_keys,
)
from app.services.monitoring.events import (
    BUYABLE,
    BUYING_STOPPED,
    CATALOG_REMOVED,
    EVENT_SEVERITY,
    SEARCH_HIDDEN,
    SHOWN_KINDS,
    VALUE_REJECTED,
    MonitorEvent,
    MonitorEventKind,
    hidden,
)

if TYPE_CHECKING:
    from app.repositories.uow import TenantUnitOfWork

__all__ = [
    "ASIN_FIELD",
    "CONTENT_FIELDS",
    "FACT_FIELDS",
    "MONITOR_CODE",
    "MONITOR_SOURCE",
    "SENT_FIELD",
    "SENT_TEXT",
    "SHOWN_FIELDS",
    "ListingRef",
    "OpenRow",
    "SkuState",
    "apply_closes",
    "apply_monitor_items",
    "event_code",
    "event_field",
    "field_from_key",
    "gone_text",
    "is_gone_text",
    "is_not_shown_text",
    "monitor_issue",
    "monitor_key",
    "not_shown_text",
    "only_type_moved",
    "plan_closes",
    "plan_monitor_items",
    "plan_texts",
    "raise_gone",
    "raise_not_shown",
    "settle_drift",
    "sku_from_key",
]

MONITOR_SOURCE: Final = "monitor"
KEY_SKU: Final = "sku:"
LISTING_FIELD: Final = "listing"
TITLE_FIELD: Final = "content.title"
ATTRIBUTES_FIELD: Final = "attributes"
CONTENT_FIELDS: Final = frozenset({TITLE_FIELD, ATTRIBUTES_FIELD})
"""The `CONTENT_DRIFT` fields that close by the drift baseline or an own publish."""
PRODUCT_TYPE_PATH: Final = "product_type"
ASIN_FIELD: Final = "asin"
SHOWN_FIELDS: Final = MappingProxyType({"title": "amazon_title", "image": "amazon_main_image"})
"""T53: a part of `SnapshotSide.shown` -> the field of its alert."""
SENT_FIELD: Final = "sent_version"
"""T61: the field of the one alert that says that the listing is not as it was sent."""
# T51: fact (`registry.snapshot_fact_counts`) -> the field of its alert
FACT_FIELDS: Final = MappingProxyType(
    {
        "main_image": "images[0]",
        "other_images": "images",
        "barcode": "facts.identifier",
        "fabric": "attributes.fabric_type",
        "size": "attributes.size",
        "color": "attributes.color",
    }
)
# T52, T51, T53: the kind of problem the Inbox names for a field of `CONTENT_DRIFT` that is no text.
# Nothing in Kuinn corrects such a row, so its next step is a person's (`user_action`).
FIELD_CLASS: Final = MappingProxyType(
    {
        ASIN_FIELD: "marketplace_technical",
        SENT_FIELD: "content_error",
        SHOWN_FIELDS["title"]: "content_error",
        SHOWN_FIELDS["image"]: "media_error",
        FACT_FIELDS["main_image"]: "media_error",
        FACT_FIELDS["other_images"]: "media_error",
        FACT_FIELDS["barcode"]: "identifier_error",
        FACT_FIELDS["fabric"]: "missing_data",
        FACT_FIELDS["size"]: "variation_error",
        FACT_FIELDS["color"]: "variation_error",
    }
)
MESSAGE_MAX: Final = 400
K = MonitorEventKind
MONITOR_CODE: Final = MappingProxyType(
    {
        K.SUPPRESSED: ErrorCode.LISTING_SUPPRESSED,
        K.BUYABLE_LOST: ErrorCode.LISTING_NOT_BUYABLE,
        K.CONTENT_DRIFT: ErrorCode.CONTENT_DRIFT,
        K.ASIN_CHANGED: ErrorCode.CONTENT_DRIFT,
        K.SHOWN_TITLE: ErrorCode.CONTENT_DRIFT,
        K.SHOWN_IMAGE: ErrorCode.CONTENT_DRIFT,
        K.FACT_LOST: ErrorCode.CONTENT_DRIFT,
        K.SCORE_DROP: ErrorCode.HEALTH_SCORE_DROP,
    }
)
TIMELINE_ONLY: Final = frozenset({K.SHOWN_IMAGE})
"""T53: kinds that have an alert and open none yet. Nobody has seen on a real listing whether the
marketplace's image address stays the same from day to day, and an address that moves by itself would
be a false alert. Take the kind out here once real reads show that it does."""
SEVERITY: Final = MappingProxyType(
    {
        ErrorCode.LISTING_SUPPRESSED: "error",
        ErrorCode.LISTING_NOT_BUYABLE: "warning",
        ErrorCode.CONTENT_DRIFT: "warning",
        ErrorCode.HEALTH_SCORE_DROP: "warning",
        ErrorCode.VALUE_NOT_ALLOWED: "warning",
    }
)
# fixed seller texts (no attribute value, no model words; <= MESSAGE_MAX)
MESSAGES: Final = MappingProxyType(
    {
        ErrorCode.LISTING_SUPPRESSED: (
            "Amazon is hiding this listing from search. Check the listing on Amazon to see why."
        ),
        ErrorCode.LISTING_NOT_BUYABLE: (
            "Buyers cannot buy this listing on Amazon right now. Check its status on Amazon."
        ),
        ErrorCode.CONTENT_DRIFT: (
            "This listing changed on Amazon, and the change did not come from Kuinn."
        ),
        ErrorCode.HEALTH_SCORE_DROP: (
            "This listing's health score dropped since its last check. Open its health report."
        ),
        ErrorCode.VALUE_NOT_ALLOWED: (
            "Amazon did not accept one of this listing's details. "
            "Check it in your Amazon seller account."
        ),
    }
)
# T42: Amazon's own action, each with the next step; its reason follows (`_with_reason`)
ACTION_TEXTS: Final = MappingProxyType(
    {
        SEARCH_HIDDEN: (
            "Amazon is hiding this listing from search. Check it in your Amazon seller account."
        ),
        BUYING_STOPPED: (
            "Amazon stopped buyers from buying this listing. "
            "Check it in your Amazon seller account."
        ),
        CATALOG_REMOVED: (
            "Amazon removed this product from its catalogue, so nobody can buy it. "
            "Check it in your Amazon seller account."
        ),
        VALUE_REJECTED: MESSAGES[ErrorCode.VALUE_NOT_ALLOWED],
    }
)
ASIN_TEXT: Final = (
    "Amazon now shows this SKU under another product number (ASIN). Check the listing on Amazon."
)
SENT_TEXT: Final = (
    "Amazon still shows this listing differently from what you sent. "
    "Open the listing to see both side by side."
)
FACT_TEXTS: Final = MappingProxyType(
    {
        FACT_FIELDS[fact]: f"This listing {lost} on Amazon. Check it in your Amazon seller account."
        for fact, lost in {
            "main_image": "no longer has a main photo",
            "other_images": "has fewer extra photos than before",
            "barcode": "no longer has a barcode or a barcode exemption",
            "fabric": "no longer has a fabric or material",
            "size": "no longer has a size",
            "color": "no longer has a colour",
        }.items()
    }
)
SHOWN_TEXTS: Final = MappingProxyType(
    {
        SHOWN_FIELDS[part]: (
            f"Amazon now shows another {what} for this listing, and the change did not come from "
            "Kuinn. Check the listing on Amazon."
        )
        for part, what in {"title": "title", "image": "main image"}.items()
    }
)
STOPS: Final = (CATALOG_REMOVED, BUYING_STOPPED)
"""The actions that end the buying; the first one active names the alert."""
STOP_TEXTS: Final = tuple(ACTION_TEXTS[action] for action in STOPS)
REASON: Final = " Amazon says: "
CUT: Final = "..."
# T43: the two reasons Amazon's own numbers prove, at the last stored read (a change of the stock
# alone is stored once a day, so it can be a day or two old). "Had stock" is all we know in the
# second case: Amazon gives no reason, so the text never says that Amazon stopped the listing.
OUT_OF_STOCK: Final = (
    "At the last check, this listing was out of stock on Amazon, so buyers could not buy it. "
    "If it still is, add stock in your Amazon seller account."
)
HAS_STOCK: Final = (
    "At the last check, this listing had stock, but Amazon was not selling it. "
    "Check its status on Amazon."
)
# T41: what one not-found read proves, in the present tense (a later found read closes it)
GONE_PREFIX: Final = "Amazon no longer shows"
GONE_STEP: Final = "Check it in your Amazon seller account."
GONE_SKU_MAX: Final = 64
NOT_SHOWN_PREFIX: Final = "Amazon accepted the SKU"
NOT_SHOWN_AFTER: Final = timedelta(hours=24)
"""From the last answer to a send: until then a new item may simply need its time."""
MARKETPLACE_CLEARED: Final = "marketplace_cleared"
REVALIDATED_CLEAN: Final = "revalidated_clean"


class SkuState(SnapshotLike, Protocol):
    """A SKU's latest snapshot as the Inbox rules read it (`SnapshotSide` fits)."""

    @property
    def created_at(self) -> datetime: ...

    @property
    def stock(self) -> int | None: ...

    @property
    def enforced(self) -> Mapping[str, str] | None: ...


class OpenRow(Protocol):
    """An open `monitor` row as the close rules read it (`ListingIssue` fits)."""

    @property
    def id(self) -> uuid.UUID: ...

    @property
    def listing_id(self) -> uuid.UUID: ...

    @property
    def error_code(self) -> str: ...

    @property
    def dedupe_key(self) -> str: ...

    @property
    def last_seen_at(self) -> datetime: ...

    @property
    def message(self) -> str: ...


AlertRef = tuple[uuid.UUID, str, str]
"""T52, T51, T53: `(listing, SKU, field)` of an alert that closes by its own rule."""


@dataclass(frozen=True, slots=True)
class ListingRef:
    id: uuid.UUID
    marketplace: str


def monitor_key(field_path: str, code: ErrorCode | str, seller_sku: str) -> str:
    """`monitor|<field>|<code>|sku:<seller_sku>` (the `source|field|code|` prefix
    `li_key_prefix` reads)."""
    return f"{MONITOR_SOURCE}|{field_path}|{ErrorCode(code).value}|{KEY_SKU}{seller_sku}"


def sku_from_key(key: str) -> str | None:
    """The seller SKU of a monitor key (the SKU may hold `|`); None for any other key."""
    parts = key.split("|", 3)
    if len(parts) != 4 or parts[0] != MONITOR_SOURCE or not parts[3].startswith(KEY_SKU):
        return None
    return parts[3][len(KEY_SKU) :]


def field_from_key(key: str) -> str:
    """The field of a monitor key (`monitor|<field>|...`)."""
    return key.split("|", 2)[1]


def event_code(event: MonitorEvent) -> ErrorCode | None:
    """The alert an event raises; None for a timeline-only one."""
    if event.kind is K.ENFORCED:
        rejected = event.detail.get("action") == VALUE_REJECTED
        return ErrorCode.VALUE_NOT_ALLOWED if rejected else ErrorCode.LISTING_NOT_BUYABLE
    if event.kind in TIMELINE_ONLY:
        return None
    return MONITOR_CODE.get(event.kind)


def event_field(event: MonitorEvent) -> str:
    if event_code(event) is ErrorCode.VALUE_NOT_ALLOWED:
        return ATTRIBUTES_FIELD
    if event.kind is K.ASIN_CHANGED:
        return ASIN_FIELD
    if event.kind in SHOWN_KINDS:
        return SHOWN_FIELDS[SHOWN_KINDS[event.kind]]
    if event.kind is K.FACT_LOST:
        return FACT_FIELDS[str(event.detail["fact"])]
    if event.kind is K.CONTENT_DRIFT:
        paths = event.detail.get("paths")
        return TITLE_FIELD if isinstance(paths, list) and "title" in paths else ATTRIBUTES_FIELD
    return LISTING_FIELD


def only_type_moved(paths: object) -> bool:
    """T54: are these the paths of a changed product type and nothing else?"""
    return paths == [PRODUCT_TYPE_PATH]


def _error_class(code: ErrorCode) -> str:
    meta = ERROR_CODE_META.get(code)
    if meta is None or meta.error_class is None:
        return "unknown"
    return str(meta.error_class.value)


def _retry_class(code: ErrorCode) -> str:
    meta = ERROR_CODE_META.get(code)
    if meta is None or meta.retry_class is None:
        return "ai_correct"
    return str(meta.retry_class.value)


def _with_reason(text: str, reason: str) -> str:
    """`text`, then the reason in Amazon's own words, cleaned and cut to fit `MESSAGE_MAX`."""
    said = " ".join(without_api_text(reason).split())
    if not said:
        return text
    room = MESSAGE_MAX - len(text) - len(REASON)
    if len(said) > room:
        said = said[: room - len(CUT)].rsplit(" ", 1)[0].rstrip(" .,;:") + CUT
    return f"{text}{REASON}{said}"


def _action_text(latest: SkuState | None, *actions: str) -> str | None:
    """The words of the first of `actions` active on the newest read, or None."""
    enforced = None if latest is None else latest.enforced
    for action in actions:
        if enforced and action in enforced:
            return _with_reason(ACTION_TEXTS[action], enforced[action])
    return None


def _stopped(latest: SkuState) -> bool:
    return any(action in (latest.enforced or {}) for action in STOPS)


def _can_buy(latest: SkuState) -> bool:
    return BUYABLE in latest.statuses and not _stopped(latest)


def _value_ok(latest: SkuState) -> bool:
    return latest.enforced is not None and VALUE_REJECTED not in latest.enforced


def _event_text(code: ErrorCode, field_path: str, latest: SkuState | None) -> str | None:
    """The text of a row on the newest read; None for the code's fixed text."""
    if field_path == ASIN_FIELD:
        return ASIN_TEXT
    if code is ErrorCode.CONTENT_DRIFT:
        return SHOWN_TEXTS.get(field_path) or FACT_TEXTS.get(field_path)
    if code is ErrorCode.LISTING_NOT_BUYABLE:
        return not_buyable_text(latest)
    if code is ErrorCode.LISTING_SUPPRESSED:
        return _action_text(latest, SEARCH_HIDDEN)
    if code is ErrorCode.VALUE_NOT_ALLOWED:
        return _action_text(latest, VALUE_REJECTED)
    return None


def not_buyable_text(latest: SkuState | None) -> str:
    """Why buyers cannot buy it, as far as the newest read proves it. An action of Amazon wins
    (T42). An open error or a hidden listing has its own alert with the real reason, so the stock
    is then not offered as one."""
    stopped = _action_text(latest, *STOPS)
    if stopped is not None:
        return stopped
    neutral = MESSAGES[ErrorCode.LISTING_NOT_BUYABLE]
    if latest is None or latest.stock is None or latest.suppressed:
        return neutral
    if latest.normalised_errors is None or error_keys(latest.normalised_errors):
        return neutral
    return OUT_OF_STOCK if latest.stock == 0 else HAS_STOCK


def monitor_issue(
    listing: ListingRef,
    *,
    code: ErrorCode,
    field_path: str,
    seller_sku: str,
    job_id: uuid.UUID | None,
    message: str | None = None,
) -> NewIssue:
    """One advisory `monitor` row (module docstring); shared by the pass and the score-drop rule."""
    own_class = FIELD_CLASS.get(field_path) if code is ErrorCode.CONTENT_DRIFT else None
    # advisory (D8), whatever the code says of an adapter's own row
    retry_class = "ai_correct" if code is ErrorCode.VALUE_NOT_ALLOWED else _retry_class(code)
    return NewIssue(
        listing_id=listing.id,
        marketplace=listing.marketplace,
        source=MONITOR_SOURCE,
        field_path=field_path,
        error_code=code.value,
        error_class=own_class or _error_class(code),
        retry_class="user_action" if own_class else retry_class,
        severity=SEVERITY[code],
        message=(message or MESSAGES[code])[:MESSAGE_MAX],
        dedupe_key=monitor_key(field_path, code, seller_sku),
        job_id=job_id,
        auto_fixable=False,
        fix_action=None,
        rule_id=None,
        marketplace_code=None,
    )


def _cleared(
    event: MonitorEvent,
    latest: SkuState | None,
    last_publish_at: datetime | None,
    baseline: SnapshotLike | None,
) -> bool:
    """B1's same-pass skip: the close condition already holds on a row newer than the event, so
    opening would close at once (a drift: the newer row is back at the baseline, or our own
    publish came after the event and the newer row after that publish)."""
    if latest is None or latest.created_at <= event.occurred_at:
        return False
    if event.kind is K.SUPPRESSED:
        return not hidden(latest)
    if event.kind is K.ENFORCED and event_code(event) is ErrorCode.VALUE_NOT_ALLOWED:
        return _value_ok(latest)
    if event.kind in (K.BUYABLE_LOST, K.ENFORCED):
        return _can_buy(latest)
    if event.kind is K.CONTENT_DRIFT:
        if baseline is not None and content_matches(baseline, latest):
            return True
        return (
            last_publish_at is not None
            and last_publish_at > event.occurred_at
            and latest.created_at > last_publish_at
        )
    return False


def settle_drift(
    events: Sequence[MonitorEvent],
    new_sides: Mapping[uuid.UUID, SnapshotLike],
    baselines: Mapping[str, SnapshotLike],
) -> list[MonitorEvent]:
    """A `content_drift` whose row is back at the SKU's drift baseline (`content_matches`) is
    Kuinn's own content returning, not someone else's change: it becomes a timeline-only
    `content_changed` (`returned_to_baseline`), so it never re-raises the alert it should close.
    Every other event is kept as it is."""
    out: list[MonitorEvent] = []
    for event in events:
        side = None if event.snapshot_id is None else new_sides.get(event.snapshot_id)
        baseline = baselines.get(event.seller_sku)
        if (
            event.kind is K.CONTENT_DRIFT
            and side is not None
            and baseline is not None
            and content_matches(baseline, side)
        ):
            detail = {**event.detail, "returned_to_baseline": True}
            event = replace(
                event,
                kind=K.CONTENT_CHANGED,
                severity=EVENT_SEVERITY[K.CONTENT_CHANGED],
                detail=detail,
            )
        out.append(event)
    return out


def seen_cut(event_at: datetime, *, watermark: datetime, bound: datetime) -> datetime:
    """B1's cut-off `c`: the event time for an event at or before the window start, else the
    pass's `bound` (only an earlier attempt of this same job can have raised it)."""
    return event_at if event_at <= watermark else bound


def plan_monitor_items(
    events: Iterable[MonitorEvent],
    *,
    listing: ListingRef,
    seen: Mapping[str, datetime],
    watermark: datetime,
    bound: datetime,
    latest_by_sku: Mapping[str, SkuState],
    last_publish_at: datetime | None,
    job_id: uuid.UUID | None,
    baselines: Mapping[str, SnapshotLike] | None = None,
    restored: Collection[AlertRef] = frozenset(),
) -> list[NewIssue]:
    """The rows one pass opens or repeats on one Kuinn listing (module docstring), by key."""
    newest: dict[str, tuple[MonitorEvent, ErrorCode, str]] = {}
    for event in events:
        code = event_code(event)
        if code is None or event.kind is K.SCORE_DROP or event.listing_id != listing.id:
            continue
        field_path = event_field(event)
        key = monitor_key(field_path, code, event.seller_sku)
        held = newest.get(key)
        if held is None or event.occurred_at > held[0].occurred_at:
            newest[key] = (event, code, field_path)
    rows: list[NewIssue] = []
    for key in sorted(newest):
        event, code, field_path = newest[key]
        last = seen.get(key)
        cut = seen_cut(event.occurred_at, watermark=watermark, bound=bound)
        if code is ErrorCode.LISTING_NOT_BUYABLE:
            # T41: a gone read raises this key between two passes, so its time is no pass's
            # bound; an event at or before it is older news
            cut = event.occurred_at
        if last is not None and last >= cut:
            continue
        baseline = None if baselines is None else baselines.get(event.seller_sku)
        latest = latest_by_sku.get(event.seller_sku)
        if _cleared(event, latest, last_publish_at, baseline):
            continue
        if (listing.id, event.seller_sku, field_path) in restored:
            continue
        rows.append(
            monitor_issue(
                listing,
                code=code,
                field_path=field_path,
                seller_sku=event.seller_sku,
                job_id=job_id,
                message=_event_text(code, field_path, latest),
            )
        )
    return rows


def _fresh(latest: SkuState | None, row: OpenRow) -> SkuState | None:
    """The SKU's latest row when it was written after the alert was last raised, else None."""
    if latest is None or latest.created_at <= row.last_seen_at:
        return None
    return latest


def _drift_closes(
    row: OpenRow,
    fresh: SkuState,
    baseline: SnapshotLike | None,
    published_at: datetime | None,
    *,
    type_told: bool = False,
    unproven: bool = False,
) -> bool:
    if not unproven and baseline is not None and content_matches(baseline, fresh):
        return True
    if type_told and baseline is not None and only_type_moved(differing_paths(baseline, fresh)):
        return True
    return (
        not unproven
        and published_at is not None
        and published_at > row.last_seen_at
        and fresh.created_at > published_at
    )


def _not_buyable_keys(open_rows: Iterable[OpenRow]) -> set[tuple[uuid.UUID, str]]:
    """The `(listing, SKU)` of each open "not buyable" row."""
    return {
        (row.listing_id, sku)
        for row in open_rows
        if row.error_code == ErrorCode.LISTING_NOT_BUYABLE.value
        and (sku := sku_from_key(row.dedupe_key)) is not None
    }


def plan_closes(
    open_rows: Iterable[OpenRow],
    *,
    latest_by_sku: Mapping[str, SkuState],
    baselines: Mapping[str, SnapshotLike],
    last_publish_at: Mapping[uuid.UUID, datetime],
    restored: Collection[AlertRef] = frozenset(),
    type_told: Collection[tuple[uuid.UUID, str]] = frozenset(),
    unproven: Collection[uuid.UUID] = frozenset(),
) -> list[tuple[uuid.UUID, str]]:
    """`(issue_id, resolution)` of each open `monitor` row whose close condition holds on a
    fresh snapshot (module docstring). `latest_by_sku` is read in the Inbox unit of work;
    `unproven` names the content rows a comparison with what was sent has to end (T66)."""
    closes: list[tuple[uuid.UUID, str]] = []
    open_rows = list(open_rows)
    not_buyable = _not_buyable_keys(open_rows)
    for row in open_rows:
        sku = sku_from_key(row.dedupe_key)
        if sku is None:
            continue
        fresh = _fresh(latest_by_sku.get(sku), row)
        if fresh is None:
            continue
        code, field = row.error_code, field_from_key(row.dedupe_key)
        if code == ErrorCode.LISTING_SUPPRESSED.value:
            if not hidden(fresh) and (not _stopped(fresh) or (row.listing_id, sku) in not_buyable):
                closes.append((row.id, MARKETPLACE_CLEARED))
        elif code == ErrorCode.LISTING_NOT_BUYABLE.value:
            if _can_buy(fresh) or is_not_shown_text(row.message):
                closes.append((row.id, MARKETPLACE_CLEARED))
        elif code == ErrorCode.VALUE_NOT_ALLOWED.value:
            if _value_ok(fresh):
                closes.append((row.id, MARKETPLACE_CLEARED))
        elif code == ErrorCode.CONTENT_DRIFT.value and field not in CONTENT_FIELDS:
            if (row.listing_id, sku, field) in restored:
                closes.append((row.id, REVALIDATED_CLEAN))
        elif code == ErrorCode.CONTENT_DRIFT.value and _drift_closes(
            row,
            fresh,
            baselines.get(sku),
            last_publish_at.get(row.listing_id),
            type_told=field == ATTRIBUTES_FIELD and (row.listing_id, sku) in type_told,
            unproven=row.id in unproven,
        ):
            closes.append((row.id, REVALIDATED_CLEAN))
    return closes


def _current_text(row: OpenRow, latest: SkuState, *, beside: bool) -> str | None:
    """The text the newest read gives an open row; None to leave it. `beside`: a "not buyable"
    row of the SKU is open too."""
    code = row.error_code
    if code == ErrorCode.LISTING_NOT_BUYABLE.value:
        shown = _can_buy(latest) or is_not_shown_text(row.message)  # then the row is over
        return None if shown else not_buyable_text(latest)
    if code == ErrorCode.VALUE_NOT_ALLOWED.value:
        return _action_text(latest, VALUE_REJECTED)
    if code == ErrorCode.LISTING_SUPPRESSED.value:
        if hidden(latest):
            return _action_text(latest, SEARCH_HIDDEN) or MESSAGES[ErrorCode.LISTING_SUPPRESSED]
        return None if beside else _action_text(latest, *STOPS)
    return None


def plan_texts(
    open_rows: Iterable[OpenRow], *, latest_by_sku: Mapping[str, SkuState]
) -> list[tuple[uuid.UUID, str]]:
    """`(issue_id, text)` of each open alert whose reason moved on the newest snapshot while its
    problem goes on (0 units, then 5; T42: another action of Amazon): such a read may raise no
    event of its own. The snapshot must be fresh, with one exception: a stop by Amazon also
    corrects the row it was raised from, whose text may be older than T42 ("hiding from search" on
    a listing Amazon only stopped the buying of), but never the text of a gone listing (T41)."""
    texts: list[tuple[uuid.UUID, str]] = []
    open_rows = list(open_rows)
    not_buyable = _not_buyable_keys(open_rows)
    for row in open_rows:
        sku = sku_from_key(row.dedupe_key)
        latest = None if sku is None else latest_by_sku.get(sku)
        if sku is None or latest is None:
            continue
        if _fresh(latest, row) is None and (not _stopped(latest) or is_gone_text(row.message)):
            continue
        text = _current_text(row, latest, beside=(row.listing_id, sku) in not_buyable)
        if text is not None and text != row.message:
            texts.append((row.id, text))
    return texts


async def apply_texts(uow: TenantUnitOfWork, texts: Sequence[tuple[uuid.UUID, str]]) -> int:
    """Write each planned text on its open row; the count written."""
    return sum(
        [int(await uow.listing_issues.set_open_message(row_id, text)) for row_id, text in texts]
    )


async def apply_monitor_items(uow: TenantUnitOfWork, rows: Sequence[NewIssue]) -> int:
    """Open or repeat each planned row (`upsert_open`); the count written."""
    for row in rows:
        await uow.listing_issues.upsert_open(row)
    return len(rows)


async def apply_closes(uow: TenantUnitOfWork, closes: Sequence[tuple[uuid.UUID, str]]) -> int:
    """Close each planned row (`close_open`, a compare-and-set: a row closed meanwhile counts
    0); the count closed."""
    closed = 0
    for issue_id, resolution in closes:
        closed += int(await uow.listing_issues.close_open(issue_id, resolution))
    return closed


# ---- V2 week 2, T41: a listing the marketplace no longer finds ----


def gone_text(seller_sku: str | None = None) -> str:
    """The alert of a listing (None) or of one of its sizes that Amazon no longer finds."""
    if seller_sku is None:
        return f"{GONE_PREFIX} this listing. {GONE_STEP}"
    return f"{GONE_PREFIX} one item of this listing, SKU {seller_sku[:GONE_SKU_MAX]}. {GONE_STEP}"


def is_gone_text(message: str) -> bool:
    return message.startswith(GONE_PREFIX)


async def raise_gone(
    uow: TenantUnitOfWork,
    *,
    listing: ListingRef,
    account_id: uuid.UUID,
    missing: frozenset[str],
    job_id: uuid.UUID | None,
) -> int:
    """Tell the seller about the SKUs in `missing`, which this read did not find although Kuinn
    once read them live (module docstring); the rows written. A not-found SKU stores no snapshot,
    so the daily pass cannot see it. The whole listing gone is one alert, on one SKU, and it
    closes the open alerts of its single sizes."""
    items = [i for i in await uow.listing_items.for_listing(listing.id) if i.item_role != "parent"]
    gone = sorted(
        i.seller_sku for i in items if i.seller_sku in missing and i.live_confirmed_at is not None
    )
    if not gone:
        return 0
    code = ErrorCode.LISTING_NOT_BUYABLE
    issues = uow.listing_issues
    key_of = {sku: monitor_key(LISTING_FIELD, code, sku) for sku in gone}
    held = {sku: await issues.open_row(listing.id, key) for sku, key in key_of.items()}
    told = {sku for sku, row in held.items() if row is not None and is_gone_text(row.message)}
    latest = await uow.listing_snapshots.latest_sides(account_id, gone, price_of=lambda _: None)
    whole = all(i.seller_sku in missing for i in items)

    def shown_after(sku: str, at: datetime) -> bool:
        return sku in latest and latest[sku].created_at > at

    dismissed: set[str] = set()  # put away by the seller, and Amazon has not shown it since
    for sku in gone:
        if held[sku] is not None:
            continue
        closed = await issues.latest_closed(listing.id, key_of[sku])
        if closed is None or closed.status != "dismissed" or not is_gone_text(closed.message):
            continue
        if shown_after(sku, closed.last_seen_at):
            continue
        if whole:
            # one size put away says nothing about the whole listing; the whole one put away
            # holds until any size was found again
            again = closed.resolved_at is not None and any(
                shown_after(other, closed.resolved_at) for other in gone
            )
            if closed.message != gone_text() or again:
                continue
        dismissed.add(sku)
    if whole and dismissed:
        return 0
    targets = [min(told or gone)] if whole else gone
    written = 0
    for sku in targets:
        text = gone_text(None if whole else sku)
        row = held[sku]
        if row is not None and sku in told:
            if row.message != text:
                written += int(await issues.set_open_message(row.id, text))
        elif sku not in dismissed:
            await issues.upsert_open(
                monitor_issue(
                    listing,
                    code=code,
                    field_path=LISTING_FIELD,
                    seller_sku=sku,
                    job_id=job_id,
                    message=text,
                )
            )
            written += 1
    if whole:  # one problem, one alert: the ones of the single sizes are said by it now
        for sku in sorted(told - set(targets)):
            row = held[sku]
            if row is not None:
                await issues.close_open(row.id, REVALIDATED_CLEAN)
    return written


# ---- a size the marketplace accepted and never showed ----


def not_shown_text(seller_sku: str) -> str:
    return (
        f"{NOT_SHOWN_PREFIX} {seller_sku[:GONE_SKU_MAX]} more than a day ago but does not show it "
        "yet. Check it in Seller Central."
    )


def is_not_shown_text(message: str) -> bool:
    return message.startswith(NOT_SHOWN_PREFIX)


async def raise_not_shown(
    uow: TenantUnitOfWork,
    *,
    listing: ListingRef,
    account_id: uuid.UUID,
    missing: frozenset[str],
    job_id: uuid.UUID | None,
) -> int:
    """Tell the seller about each size in `missing`, which this read did not find, that the
    marketplace accepted at least `NOT_SHOWN_AFTER` ago and no read ever found: a found one leaves
    its id or a snapshot, on sale or not (module docstring). The rows written. The caller asks it
    only where a family gets its sizes one by one."""
    sizes = [i for i in await uow.listing_items.for_listing(listing.id) if i.item_role == "child"]
    absent = sorted(
        i.seller_sku
        for i in sizes
        if i.seller_sku in missing and i.live_confirmed_at is None and i.external_id is None
    )
    if not absent:
        return 0
    code = ErrorCode.LISTING_NOT_BUYABLE
    if all(i.seller_sku in missing for i in sizes) and any(i.live_confirmed_at for i in sizes):
        # one problem, one alert: `raise_gone` tells it for the whole listing
        for sku in absent:
            row = await uow.listing_issues.open_row(
                listing.id, monitor_key(LISTING_FIELD, code, sku)
            )
            if row is not None and is_not_shown_text(row.message):
                await uow.listing_issues.close_open(row.id, REVALIDATED_CLEAN)
        return 0
    found = await uow.listing_snapshots.latest_sides(account_id, absent, price_of=lambda _: None)
    never_shown = [sku for sku in absent if sku not in found]
    if not never_shown:
        return 0
    last = await uow.submissions.latest(listing.id)
    if last is None or last.responded_at is None:
        return 0
    if await uow.job_runs.db_now() - last.responded_at < NOT_SHOWN_AFTER:
        return 0
    accepted = await uow.submissions.accepted_skus(listing.id)
    written = 0
    for sku in never_shown:
        key = monitor_key(LISTING_FIELD, code, sku)
        if sku not in accepted or await uow.listing_issues.open_row(listing.id, key) is not None:
            continue
        closed = await uow.listing_issues.latest_closed(listing.id, key)
        if (
            closed is not None
            and closed.status == "dismissed"
            and is_not_shown_text(closed.message)
        ):
            continue
        await uow.listing_issues.upsert_open(
            monitor_issue(
                listing,
                code=code,
                field_path=LISTING_FIELD,
                seller_sku=sku,
                job_id=job_id,
                message=not_shown_text(sku),
            )
        )
        written += 1
    return written
