"""The variant photo match (V1.1, client feedback item 9: a colour's photos must show this product
in this colour, not merely pass the technical checks).

`queue_photo_match(uow, image_id)` runs in its own short unit of work right after the upload checks
stored a photo's clean copy (`app.services.image_compliance`). It queues at most one
`image_compliance` job about a `photo_match` (entity = the image), and only when:

- `PHOTO_MATCH_ENABLED` is on;
- the photo is live, a product photo (`main`, `secondary` or `lifestyle`), has its clean copy and
  its technical checks ended, passed or failed: a Front that breaks an image rule can still be
  the wrong garment, and the seller is asked about both;
- its stored check is not about the same thing: the match key (the image, its clean copy's hash
  and the colour it is checked against) and the product's type, stored beside the key as
  `category`. So one image content, colour and type is checked once (invariant 10). The type is
  the category, or the seller's own words for a product of the general category
  (`type_to_check`); a check stored with the general category itself, before the words were
  read, answers until an edit changes the type. A check stored before the
  category was kept answers for the colour the older rule would check too, and for its category
  until an edit changes it (`category_changed`): nothing old is paid for twice. A new title
  alone makes a check due again only while its question about the product is open (`renamed`):
  the model judges the product by its title, so a corrected name must be able to answer it. A
  match, a kept photo and a clash of the colour alone are not paid for again. A check that
  ended with no call (`retry`: the switch went off, no entry point, a budget refusal) may be
  queued again. A key whose job already ended (the colour changed back) takes a fresh job key
  derived from that job.

Besides the upload, `queue_product_photo_matches` queues a product's due checks when the seller
edits the colour fact, the category or the title and when a listing is asked for: a check left with
no call, a changed colour, and a photo uploaded before the switch went on are checked then. Fronts are
queued first, across every product of a bulk chunk (`queue_photo_matches`), because the writing
waits for them. A request queues them in a unit of work of its own (`queue_ahead`), so they stay
queued when the request is refused.

The open clash: `front_look` is the one rule. The Front photos (slot `main`, each colourway's
too), or every product photo when there is no Front, are looked at; an unkept `mismatch` on one
is an open clash. `refuse_open_clash` refuses the request (409 `IMAGE_NON_COMPLIANT`), and the
worker looks again before it spends anything (`app.workers.photo_wait`). The other photos stop
approval only, and an `unsure` stops nothing. With `PHOTO_MATCH_ENABLED` off there is no clash and
no wait: the seller would see no question to answer.

F4 (client feedback item 9, Chrome pass 2): a photo uploaded while the switch was off, on a
product the seller never regenerates or recolours, was never checked at all (a Back photo of
another garment read "Passed" with no question). `queue_never_matched` closes that gap: the
worker's `schedule_photo_matches` pass (every 5 minutes) queues, tenant by tenant, every live
product photo (Front, Back, Close-up, any other view, lifestyle) of the last
`SWEEP_DAYS` that passed its checks and has no stored match at all. A check that ended with no
call (`retry`) is stored, so the pass never loops on it; the existing triggers re-run it.

The colour is the photo's colourway colour; on a product without colourways, the product's own
colour fact, else the one colour its title names (`colour_to_check`); a photo shared by every
colour of a colour style is checked for the product only. A colour the AI read from the photos
and nobody confirmed is no colour to check: the photo would only be compared with itself.
Queueing stores `metadata.photo_match = {status: "checking", ...}` on the image, so the product
read shows the check as running. The worker (`app.workers.photo_match`) stores the verdict there.

The verdict (`match`, `mismatch` or `unsure`) comes from the pipeline's fixed score bands. On a
`mismatch` or `unsure` the photo carries a question for the seller ("Is this photo the Green
Cotton Kurta?"); the seller keeps the photo (`POST /images/{image_id}/photo-match/keep`, recorded
with who and when, and audited) or removes it. At approval an unresolved `mismatch` blocks and an
unresolved `unsure`, a check still running, a check that ended `failed` (nobody compared the
photo) and a kept `mismatch` warn (`app.services.image_gate`). A photo whose product score is
under `MISMATCH_BELOW` fills no detail, kept or not (`shows_other_product`).
A Front the add form checked before the save (`app.services.photo_draft`) takes that answer when it
is about the same pixels, colour, type and title rule: no job, no second call (`take_drafted`).

A `checking` match reads by its job (`live_jobs`): running while the job is queued or running.

Pure helpers here read and shape the stored value; nothing here calls a model.
"""

from __future__ import annotations

import hashlib
import uuid
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
from typing import Any, Final, Literal

from mkos_schemas.codes import ErrorCode
from mkos_schemas.enums import JobKind

from app.core.category_registry import is_general
from app.core.config import get_settings
from app.core.errors import ConflictError, NotFoundError
from app.core.logging import get_logger
from app.core.rbac import Principal
from app.repositories.images import ListingImageRow
from app.repositories.jobs import TERMINAL, EnqueueSpec
from app.repositories.uow import TenantUnitOfWork, repositories_on, tenant_uow
from app.services.photo_facts import canonical, title_colour
from app.workers.policy import PHOTO_MATCH_ENTITY, lock_for

__all__ = [
    "ASKS",
    "CHECKING_STALE",
    "CLASH_MESSAGE",
    "MATCH_SLOTS",
    "MISMATCH_BELOW",
    "FrontLook",
    "GateVerdict",
    "MatchStatus",
    "PhotoMatchState",
    "colour_of",
    "colour_to_check",
    "front_look",
    "job_of",
    "keep_photo",
    "live_jobs",
    "look_at_front",
    "match_key",
    "question_for",
    "queue_ahead",
    "queue_never_matched",
    "queue_photo_match",
    "queue_photo_matches",
    "queue_product_photo_matches",
    "read_state",
    "refuse_open_clash",
    "renamed",
    "shows_other_product",
    "state_fields",
    "take_drafted",
    "title_mark",
    "title_read",
    "type_of",
    "type_to_check",
    "unresolved",
]

log = get_logger(__name__)
KEY_VERSION: Final = "photo_match:v1"
MATCH_SLOTS: Final = frozenset({"main", "secondary", "lifestyle"})
FRONT: Final = "main"
# The upload checks ended on these, whatever they found.
CHECKED: Final = frozenset({"passed", "failed"})
# The pipeline's mismatch band (`photo-match-bands/v1`): a score under it is a mismatch.
MISMATCH_BELOW: Final = 0.30
# What the seller reads when a photo and the typed details disagree, wherever it is said.
CLASH_MESSAGE: Final = (
    "Your photo and your details do not match. Answer the question on the photo first."
)
MatchStatus = Literal["checking", "match", "mismatch", "unsure", "failed"]
STATUSES: Final[frozenset[str]] = frozenset({"checking", "match", "mismatch", "unsure", "failed"})
# The verdicts that ask the seller.
ASKS: Final = frozenset({"mismatch", "unsure"})
# A `checking` match reads by its job: running while the job is `queued` or `running`, not checked
# once the job ended without storing a verdict (dead-lettered, cancelled). A reader that did not
# look the job up falls back to this clock: a check still `checking` after this long reads as not
# checked, never as running forever. Long past the per-brand AI lock's queue and the job's tries.
CHECKING_STALE: Final = timedelta(hours=6)
# How many already-finished jobs one queue walks past for a fresh job key (a colour changed back)
FRESH_KEY_TRIES: Final = 8
TITLE_WORDS: Final = 60
# How much of the title the model reads.
TITLE_READ: Final = 200
# The never-checked sweep (F4): how far back it looks, and how many photos one tenant queues a pass
SWEEP_DAYS: Final = 30
SWEEP_BATCH: Final = 25


def fold_colour(colour: str | None) -> str:
    return " ".join((colour or "").split()).casefold()


def match_key(image_id: uuid.UUID, clean_hash: str, colour: str | None) -> str:
    """64 hex: one check per image content and colour."""
    body = "\n".join([KEY_VERSION, str(image_id), clean_hash, fold_colour(colour)])
    return hashlib.sha256(body.encode()).hexdigest()


def title_read(title: str) -> str:
    """The title as the model reads it."""
    return " ".join(title.split())[:TITLE_READ]


def title_mark(title: str) -> str:
    """64 hex naming the title a check read; case and spacing make no new title."""
    return hashlib.sha256(title_read(title).casefold().encode()).hexdigest()


def type_to_check(category: str | None, product_type: str | None) -> str | None:
    """What the photo is checked to be: the seller's own words (`product_type`, a slug) when the
    category is the general one (`other_clothing`), which names nothing, else the category."""
    return product_type if product_type and is_general(category) else category


def colour_of(attributes: Any) -> str | None:
    """The `color` fact's text value, else None."""
    fact = attributes.get("color") if isinstance(attributes, Mapping) else None
    value = fact.get("value") if isinstance(fact, Mapping) else None
    if not isinstance(value, str) or not value.strip():
        return None
    return " ".join(value.split())[:60]


def _own_words(attributes: Any) -> bool:
    """Whether the `color` fact is anybody's word but the AI's: a colour the AI read (from this
    same photo) counts only once a person confirmed it."""
    fact = attributes.get("color") if isinstance(attributes, Mapping) else None
    if not isinstance(fact, Mapping):
        return False
    return fact.get("source") != "ai" or fact.get("confirmed_at") is not None


def colour_to_check(attributes: Any, title: str) -> str | None:
    """The colour a product without colourways is checked against: its own colour fact, else the
    one colour its title names, else None (the product only)."""
    typed = colour_of(attributes) if _own_words(attributes) else None
    return typed if typed is not None else title_colour(title)


def question_for(colour: str | None, title: str) -> str:
    """The seller's question, in plain words: "Is this photo the Green Cotton Kurta?". A colour
    the title names itself is not said twice."""
    if colour is not None and canonical("color", colour) == (title_colour(title) or ""):
        colour = None
    name = " ".join(title.split())
    if len(name) > TITLE_WORDS:
        name = name[: TITLE_WORDS - 1].rsplit(" ", 1)[0] + "…"
    subject = f"{colour} {name}" if colour else name
    return f"Is this photo the {subject}?"


@dataclass(frozen=True, slots=True)
class PhotoMatchState:
    """The stored match of one image as the product read and the approval gate see it."""

    status: MatchStatus
    colour: str | None = None
    product_match: float | None = None
    colour_match: float | None = None
    seen_colour: str | None = None
    reason: str | None = None
    question: str | None = None
    checked_at: datetime | None = None
    kept_at: datetime | None = None
    kept_by: uuid.UUID | None = None

    @property
    def kept(self) -> bool:
        return self.kept_at is not None


def _when(value: Any) -> datetime | None:
    if not isinstance(value, str):
        return None
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError:
        return None
    return parsed if parsed.tzinfo is not None else parsed.replace(tzinfo=UTC)


def _score(value: Any) -> float | None:
    if isinstance(value, bool) or not isinstance(value, int | float):
        return None
    number = float(value)
    return number if 0.0 <= number <= 1.0 else None


def _text(value: Any, limit: int) -> str | None:
    return value[:limit] if isinstance(value, str) and value else None


def _user(value: Any) -> uuid.UUID | None:
    try:
        return uuid.UUID(str(value)) if value is not None else None
    except ValueError:
        return None


def job_of(raw: Any) -> uuid.UUID | None:
    """The job id a stored `checking` match waits on, else None."""
    if not isinstance(raw, Mapping) or raw.get("status") != "checking":
        return None
    return _user(raw.get("job_id"))


async def live_jobs(uow: TenantUnitOfWork, raws: Any) -> set[uuid.UUID]:
    """The jobs still `queued` or `running` among those the stored `checking` matches wait on."""
    ids = [job for raw in raws if (job := job_of(raw)) is not None]
    return await uow.job_runs.live_among(ids) if ids else set()


def read_state(
    raw: Any, *, clean_hash: str | None, now: datetime, live: set[uuid.UUID] | None = None
) -> PhotoMatchState | None:
    """The stored `metadata.photo_match` of an image, or None when there is none, it is malformed,
    or it was made for other pixels (`source_hash` is not the image's clean hash). A `checking`
    reads by its job when `live` (the live job ids, `live_jobs`) is given: still `checking` while
    the job is live, `failed` (not checked) once it ended; without `live`, a `checking` left for
    `CHECKING_STALE` reads `failed`."""
    if not isinstance(raw, Mapping):
        return None
    found = raw.get("status")
    if found not in STATUSES or clean_hash is None or raw.get("source_hash") != clean_hash:
        return None
    status: MatchStatus = found
    if status == "checking":
        if live is not None:
            job = job_of(raw)
            if job is None or job not in live:
                status = "failed"
        else:
            queued = _when(raw.get("queued_at"))
            if queued is None or now - queued > CHECKING_STALE:
                status = "failed"
    kept_at = _when(raw.get("kept_at")) if status in ASKS else None
    return PhotoMatchState(
        status=status,
        colour=_text(raw.get("colour"), 60),
        product_match=_score(raw.get("product_match")),
        colour_match=_score(raw.get("colour_match")),
        seen_colour=_text(raw.get("seen_colour"), 40),
        reason=_text(raw.get("reason"), 160),
        question=_text(raw.get("question"), 200) if status in ASKS else None,
        checked_at=_when(raw.get("checked_at")),
        kept_at=kept_at,
        kept_by=_user(raw.get("kept_by")) if kept_at is not None else None,
    )


GateVerdict = Literal["mismatch", "unsure", "checking", "unchecked", "kept_mismatch"]


def unresolved(state: PhotoMatchState | None) -> GateVerdict | None:
    """What the approval gate judges: an unkept `mismatch` (blocks); an unkept `unsure`, a check
    still running, a check that ended `failed`, or a `mismatch` the seller kept (each warns: the
    approver sees the photo was questioned and kept, maker-checker). None when there is nothing
    to say."""
    if state is None:
        return None
    if state.status == "checking":
        return "checking"
    if state.status == "failed":
        return "unchecked"
    if state.status not in ASKS:
        return None
    if state.kept:
        return "kept_mismatch" if state.status == "mismatch" else None
    return "mismatch" if state.status == "mismatch" else "unsure"


@dataclass(frozen=True, slots=True)
class FrontLook:
    """What the checks of the photos that decide the writing say together (`front_look`), and
    the photo that says it. `due`: one of them has no stored check for its pixels yet, though
    its upload checks ended."""

    verdict: Literal["clash", "checking", "unchecked", "clear"]
    image_id: uuid.UUID | None = None
    due: bool = False


def front_look(
    rows: Iterable[ListingImageRow], *, now: datetime, live: set[uuid.UUID]
) -> FrontLook:
    """The open-clash rule over a product's live photos (module docstring). An open clash on any
    judged photo wins; then a check still running, or a photo whose upload checks still run; then
    a photo nobody compared."""
    photos = [row for row in rows if row.slot in MATCH_SLOTS]
    judged = [row for row in photos if row.slot == FRONT] or photos
    waiting: uuid.UUID | None = None
    unchecked: uuid.UUID | None = None
    due = False
    for row in judged:
        state = read_state(
            row.photo_match_raw, clean_hash=row.clean_content_hash, now=now, live=live
        )
        verdict = unresolved(state)
        if verdict == "mismatch":
            return FrontLook("clash", row.image_id)
        if verdict == "checking" or (state is None and row.compliance_status not in CHECKED):
            waiting = waiting or row.image_id
        elif state is None or verdict == "unchecked":
            unchecked = unchecked or row.image_id
            due = due or (state is None and row.clean_content_hash is not None)
    if waiting is not None:
        return FrontLook("checking", waiting, due)
    if unchecked is not None:
        return FrontLook("unchecked", unchecked, due)
    return FrontLook("clear")


async def look_at_front(uow: TenantUnitOfWork, product_id: uuid.UUID) -> FrontLook:
    """`front_look` on the product's stored photos; always `clear` while the switch is off."""
    if not get_settings().photo_match_enabled:
        return FrontLook("clear")
    rows = await uow.images.listing_set(product_id)
    live = await live_jobs(uow, [row.photo_match_raw for row in rows])
    look = front_look(rows, now=datetime.now(UTC), live=live)
    if look.verdict == "unchecked" and any(job_of(row.photo_match_raw) for row in rows):
        # the check may have ended between the two reads: its answer is stored before its job ends
        rows = await uow.images.listing_set(product_id)
        look = front_look(rows, now=datetime.now(UTC), live=live)
    return look


async def refuse_open_clash(uow: TenantUnitOfWork, product_id: uuid.UUID) -> None:
    """409 `IMAGE_NON_COMPLIANT` while the product has an open clash (module docstring)."""
    look = await look_at_front(uow, product_id)
    if look.verdict == "clash":
        log.info(
            "photo_match.request_refused",
            product_id=str(product_id),
            image_id=str(look.image_id),
        )
        raise ConflictError(ErrorCode.IMAGE_NON_COMPLIANT, "images")


def shows_other_product(rows: Iterable[ListingImageRow], *, now: datetime) -> frozenset[uuid.UUID]:
    """The photos whose check says they show another product (the product score is under the
    band), answered or not: nothing is read from them. None while the switch is off."""
    if not get_settings().photo_match_enabled:
        return frozenset()
    found: set[uuid.UUID] = set()
    for row in rows:
        state = read_state(row.photo_match_raw, clean_hash=row.clean_content_hash, now=now)
        score = None if state is None else state.product_match
        if score is not None and score < MISMATCH_BELOW:
            found.add(row.image_id)
    return frozenset(found)


async def _colours(
    uow: TenantUnitOfWork, product: Any, colourway_id: uuid.UUID | None
) -> tuple[str | None, str | None]:
    """The colour a photo is checked against, and the one the older rule took (any stored colour
    fact, never the title): a check stored under that rule is still about this photo."""
    colourways = await uow.colourways.colourways_of(product.id)
    if colourway_id is not None:
        own = next((row.colour for row in colourways if row.id == colourway_id), "")
        colour = " ".join(own.split())[:60] or None
        return colour, colour
    if colourways:
        return None, None  # a photo every colour shares: the product only
    return colour_to_check(product.attributes, product.title), colour_of(product.attributes)


async def type_of(uow: TenantUnitOfWork, product: Any) -> str | None:
    """`type_to_check` of a product; a variant's own words are its style's."""
    words = product.product_type
    if words is None and product.parent_product_id is not None and is_general(product.category):
        style = await uow.products.get_by_id(product.parent_product_id)
        words = None if style is None else style.product_type
    return type_to_check(product.category, words)


def _same_check(
    current: Mapping[str, Any],
    keys: tuple[str, str],
    kind: str | None,
    *,
    category_changed: bool,
    slug: str | None = None,
) -> bool:
    """Whether the stored check is about the same pixels, colour and type (`keys`: today's key
    and the older rule's; `kind`: today's type, `slug`: the product's category). A check
    stored without its type, or with the general category in place of the seller's own words, is
    taken as unchanged unless the caller has just changed the type."""
    if "category" in current:
        stored = current["category"]
        older = stored == slug and is_general(slug) and not category_changed
        return current.get("key") == keys[0] and (stored == kind or older)
    return current.get("key") in keys and not category_changed


def renamed(current: Mapping[str, Any], mark: str, *, title_changed: bool) -> bool:
    """Whether the stored check asks an open question about the product (an unkept `mismatch` or
    `unsure` with the product score under the band) under another title than today's (`mark`). A
    check stored without its title is taken as unchanged unless the caller has just changed it."""
    if current.get("status") not in ASKS or current.get("kept_at") is not None:
        return False
    score = _score(current.get("product_match"))
    if score is None or score >= MISMATCH_BELOW:
        return False
    return current["title"] != mark if "title" in current else title_changed


async def take_drafted(
    uow: TenantUnitOfWork,
    image: Any,
    product: Any,
    colours: tuple[str | None, str | None],
    *,
    key: str,
    job_id: uuid.UUID | None = None,
) -> bool:
    """Store the answer the add form already paid for (`app.services.photo_draft`) as this Front's
    own; False when there is none, or the image moved on. `job_id`: the check that is about to
    ask, which must still be the stored one."""
    from app.services.photo_draft import drafted_answer

    if image.slot != FRONT or image.colourway_id is not None:
        return False
    kind = await type_of(uow, product)
    answer = await drafted_answer(uow, image, product, colours, kind)
    if answer is None:
        return False
    written = await uow.images.write_photo_match(
        image.id,
        {
            "key": key,
            "source_hash": image.clean_content_hash,
            "colour": colours[0],
            **answer,
        },
        source_hash=image.clean_content_hash,
        expect_key=None if job_id is None else key,
        expect_job=None if job_id is None else str(job_id),
    )
    if written:
        log.info("photo_match.drafted", image_id=str(image.id), job_id=answer["job_id"])
    return written


async def queue_photo_match(
    uow: TenantUnitOfWork,
    image_id: uuid.UUID,
    *,
    category_changed: bool = False,
    title_changed: bool = False,
) -> uuid.UUID | None:
    """The queued (or already queued) check's job id, or None when no check is due.
    `category_changed`, `title_changed`: the caller has just changed the product's type
    (`type_to_check`) or title."""
    if not get_settings().photo_match_enabled:
        return None
    image = await uow.images.get_live(image_id)
    if image is None or image.clean_content_hash is None or image.slot not in MATCH_SLOTS:
        return None
    if image.compliance_status not in CHECKED:
        return None
    product = await uow.products.get_by_id(image.product_id)
    if product is None:
        return None
    colour, older = await _colours(uow, product, image.colourway_id)
    key = match_key(image.id, image.clean_content_hash, colour)
    keys = (key, match_key(image.id, image.clean_content_hash, older))
    kind = await type_of(uow, product)
    current = (image.metadata_ or {}).get("photo_match")
    job_key = key
    if isinstance(current, Mapping):
        if _same_check(
            current, keys, kind, category_changed=category_changed, slug=product.category
        ):
            mark = title_mark(product.title)
            if renamed(current, mark, title_changed=title_changed):
                # derived from the check that asked, so a name typed before is a new check too
                body = f"{key}\ntitle:{mark}\n{current.get('job_id')}"
                job_key = hashlib.sha256(body.encode()).hexdigest()
            elif current.get("retry") is True:
                # a check that ended with no call (switch off, no entry point, budget) may run
                # again, under a job key of its own
                job_key = hashlib.sha256(f"{key}\n{current.get('job_id')}".encode()).hexdigest()
            else:
                return None  # this content, colour and type is checked, or its check queued
        elif current.get("key") == key:  # the same photo and colour, now of another type
            job_key = hashlib.sha256(f"{key}\ncategory:{kind}".encode()).hexdigest()
    if await take_drafted(uow, image, product, (colour, older), key=key):
        return None  # answered before the product was saved
    tenant = uow.products.tenant_id
    for _ in range(FRESH_KEY_TRIES):
        enqueued = await uow.job_runs.enqueue(
            EnqueueSpec(
                kind=JobKind.IMAGE_COMPLIANCE,
                entity_type=PHOTO_MATCH_ENTITY,
                entity_id=image.id,
                created_by=None,
                payload={"photo_match": True, "image_id": str(image.id), "match_key": key},
                lock=lock_for(JobKind.IMAGE_COMPLIANCE, PHOTO_MATCH_ENTITY, tenant),
                job_key=job_key,
            )
        )
        if enqueued.created or enqueued.job.status not in TERMINAL:
            break
        # the key names a job that already ended (the colour changed back): that job never runs
        # again, so the check takes a key of its own, derived from the ended job
        job_key = hashlib.sha256(f"{key}\n{enqueued.job.id}".encode()).hexdigest()
    else:
        log.warning("photo_match.no_fresh_key", image_id=str(image.id))
        return None
    await uow.images.write_photo_match(
        image.id,
        {
            "status": "checking",
            "key": key,
            "source_hash": image.clean_content_hash,
            "colour": colour,
            "category": kind,
            "job_id": str(enqueued.job.id),
            "queued_at": datetime.now(UTC).isoformat(),
        },
        source_hash=image.clean_content_hash,
    )
    log.info(
        "photo_match.queued",
        image_id=str(image.id),
        job_id=str(enqueued.job.id),
        created=enqueued.created,
    )
    return enqueued.job.id


async def queue_photo_matches(
    uow: TenantUnitOfWork,
    product_ids: Iterable[uuid.UUID],
    *,
    category_changed: bool = False,
    title_changed: bool = False,
) -> int:
    """Queue the due checks of these products' live photos (`queue_photo_match` decides each): a
    colour or category that changed, a new title under an open question about the product, a
    check that ended with no call (`retry`), or a photo uploaded before the switch went on. Every product's Fronts first, then by id, so two
    requests lock the photos in one order. Each photo in its own savepoint: a failed queue never
    fails the caller. The number of checks queued."""
    if not get_settings().photo_match_enabled:
        return 0
    rows = [
        row
        for product_id in dict.fromkeys(product_ids)
        for row in await uow.images.listing_set(product_id)
        if row.slot in MATCH_SLOTS
    ]
    queued = 0
    for row in sorted(rows, key=lambda r: (r.slot != FRONT, str(r.image_id))):
        try:
            async with uow.session.begin_nested():
                found = await queue_photo_match(
                    uow,
                    row.image_id,
                    category_changed=category_changed,
                    title_changed=title_changed,
                )
                if found is not None:
                    queued += 1
        except Exception as error:
            log.warning(
                "photo_match.queue_failed", image_id=str(row.image_id), error=type(error).__name__
            )
    return queued


async def queue_product_photo_matches(
    uow: TenantUnitOfWork,
    product_id: uuid.UUID,
    *,
    category_changed: bool = False,
    title_changed: bool = False,
) -> int:
    """`queue_photo_matches` for one product."""
    return await queue_photo_matches(
        uow, [product_id], category_changed=category_changed, title_changed=title_changed
    )


async def queue_ahead(
    principal: Principal,
    *,
    product_ids: Sequence[uuid.UUID] = (),
    listing_ids: Sequence[uuid.UUID] = (),
) -> None:
    """Queue the due checks of the products a request asks listings for (named themselves, or by
    their listings), committed before the request's own transaction: they stay queued when it is
    refused. Never raises."""
    if not get_settings().photo_match_enabled:
        return
    try:
        async with tenant_uow(principal.tenant_id, user_id=principal.user_id) as uow:
            named = await uow.listings.product_ids(listing_ids)
            await queue_photo_matches(uow, [*product_ids, *named.values()])
    except Exception as error:
        log.warning("photo_match.queue_ahead_failed", error=type(error).__name__)


async def queue_never_matched(uow: TenantUnitOfWork, *, now: datetime | None = None) -> int:
    """Queue the checks of this tenant's product photos that no trigger ever queued (module
    docstring, F4). Each photo in its own savepoint: one failed queue never stops the others. The
    number of checks queued."""
    if not get_settings().photo_match_enabled:
        return 0
    since = (now or datetime.now(UTC)) - timedelta(days=SWEEP_DAYS)
    due = await uow.images.never_matched(sorted(MATCH_SLOTS), since=since, limit=SWEEP_BATCH)
    queued = 0
    for image_id in due:
        try:
            async with uow.session.begin_nested():
                if await queue_photo_match(uow, image_id) is not None:
                    queued += 1
        except Exception as error:
            log.warning(
                "photo_match.queue_failed", image_id=str(image_id), error=type(error).__name__
            )
    if queued:
        log.info("photo_match.swept", due=len(due), queued=queued)
    return queued


def state_fields(state: PhotoMatchState) -> dict[str, Any]:
    """The `PhotoMatchOut` fields of a stored match."""
    return {
        "status": state.status,
        "colour": state.colour,
        "product_match": state.product_match,
        "colour_match": state.colour_match,
        "seen_colour": state.seen_colour,
        "reason": state.reason,
        "question": state.question,
        "checked_at": state.checked_at,
        "kept": state.kept,
        "kept_at": state.kept_at,
        "kept_by_user_id": state.kept_by,
    }


def _json(fields: Mapping[str, Any]) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for name, value in fields.items():
        if isinstance(value, uuid.UUID):
            out[name] = str(value)
        elif isinstance(value, datetime):
            out[name] = value.isoformat()
        else:
            out[name] = value
    return out


async def _keep(uow: TenantUnitOfWork, principal: Principal, image_id: uuid.UUID) -> dict[str, Any]:
    image = await uow.images.get_live(image_id)
    if image is None:
        raise NotFoundError("image_id")
    await uow.images.lock_product_images(image.product_id)
    now = datetime.now(UTC)
    raw = (image.metadata_ or {}).get("photo_match")
    state = read_state(raw, clean_hash=image.clean_content_hash, now=now)
    if state is None or state.status not in ASKS:
        # nothing to keep: no question on this photo (not checked, checking, or a match)
        raise ConflictError(ErrorCode.INVALID_STATUS_TRANSITION, "images")
    if not state.kept:
        if not await uow.images.keep_photo_match(image_id, user_id=principal.user_id, at=now):
            raise ConflictError(ErrorCode.INVALID_STATUS_TRANSITION, "images")
        await uow.audit.write(
            tenant_id=principal.tenant_id,
            actor_type="user",
            actor_user_id=principal.user_id,
            action="image.photo_match_kept",
            entity_type="image",
            entity_id=image_id,
            reason=f"photo match {state.status}",
        )
        log.info("photo_match.kept", image_id=str(image_id), verdict=state.status)
        state = replace(state, kept_at=now, kept_by=principal.user_id)
    return {"image_id": str(image_id), "photo_match": _json(state_fields(state))}


async def keep_photo(
    principal: Principal, key: str, path: str, image_id: uuid.UUID
) -> dict[str, Any]:
    """`POST /images/{image_id}/photo-match/keep`: the seller keeps a photo the match questioned.
    Who and when join the stored match, and one `image.photo_match_kept` audit row is written; a
    second keep is 200 with the first keep's record. No question on the photo is 409
    `INVALID_STATUS_TRANSITION`. The route's idempotent transaction, stored under the key."""
    from app.services.idempotency import idempotent

    async def handler(session: Any) -> tuple[int, dict[str, Any]]:
        return 200, await _keep(repositories_on(session, principal.tenant_id), principal, image_id)

    _status, stored = await idempotent(principal, key, "POST", path, b"{}", handler)
    return stored
