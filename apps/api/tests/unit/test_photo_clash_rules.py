"""The photo and the typed details, the pure parts: the colour a photo is checked against, when a
stored check still answers, the open-clash rule on the Front, the photos nothing is read from,
the check's place in the queue, and the generation's bounded wait."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any

import pytest
from app.repositories.images import ListingImageRow
from app.services import photo_match as pm
from app.services.bulk_draft import rows as bulk_rows
from app.services.photo_facts import title_colour
from app.services.photo_match import FrontLook, colour_to_check, front_look, question_for
from app.workers import photo_wait
from app.workers.policy import (
    PHOTO_FACTS_READ_ENTITY,
    PHOTO_MATCH_ENTITY,
    PHOTO_MATCH_PRIORITY,
    priority_for,
)
from mkos_schemas.enums import JobKind
from tests.unit.test_photo_screen import MAIN, SECOND, facts, obs, target
from tests.unit.test_photo_screen import run as screened

NOW = datetime(2026, 12, 28, 12, 0, tzinfo=UTC)
HASH = "a" * 64
JOB = uuid.uuid4()


# ---- the colour ----


@pytest.mark.parametrize(
    ("title", "colour"),
    [
        ("Women Cotton Kurta", None),
        ("Women Magenta Cotton Kurta", "magenta"),
        ("Navy Blue Slim Jeans", "navy blue"),  # one colour, never navy and blue
        ("Off-White Linen Shirt", "off white"),
        ("NAVY T-shirt", "navy blue"),
        ("Royal Blue Saree", "blue"),
        ("Black and White Striped Shirt", None),  # two colours: none is the product's
        ("Black Kurta with black border", "black"),
        ("Tired of Blueberry Print Shirt", None),  # whole words only
        ("Multi Pocket Cargo Trousers", None),
        ("Multi Colour Dupatta", "multicolour"),
        ("", None),
    ],
)
def test_the_one_colour_a_title_names(title: str, colour: str | None) -> None:
    assert title_colour(title) == colour


def _colour(value: str, source: str = "seller", **extra: Any) -> dict[str, Any]:
    return {"color": {"value": value, "source": source, **extra}}


def test_a_typed_colour_wins_over_the_title() -> None:
    assert colour_to_check(_colour("Magenta"), "Blue Jeans") == "Magenta"
    assert colour_to_check({}, "Blue Jeans") == "blue"
    assert colour_to_check({}, "Jeans") is None
    assert colour_to_check(None, "Blue and Red Jeans") is None


def test_a_colour_the_ai_read_counts_only_once_confirmed() -> None:
    """The upload read takes the colour from this very photo: checked against it, the photo would
    always match itself."""
    assert colour_to_check(_colour("Navy Blue", "ai"), "Magenta Kurta") == "magenta"
    assert colour_to_check(_colour("Navy Blue", "ai"), "Kurta") is None
    confirmed = _colour("Navy Blue", "ai", confirmed_at="2026-12-28T00:00:00Z")
    assert colour_to_check(confirmed, "Magenta Kurta") == "Navy Blue"


def test_the_question_never_says_the_titles_colour_twice() -> None:
    assert question_for("magenta", "Magenta Kurta") == "Is this photo the Magenta Kurta?"
    assert question_for("Navy", "Navy Blue Kurta") == "Is this photo the Navy Blue Kurta?"
    assert question_for("Red", "Magenta Kurta") == "Is this photo the Red Magenta Kurta?"


# ---- when a stored check still answers ----

NEW, OLD = "n" * 64, "o" * 64


@pytest.mark.parametrize(
    ("stored", "changed", "same"),
    [
        ({"key": NEW, "category": "jackets"}, False, True),
        ({"key": NEW, "category": "jackets"}, True, True),  # already checked in the new one
        ({"key": NEW, "category": "trousers"}, False, False),
        ({"key": NEW, "category": None}, False, False),
        ({"key": OLD, "category": "jackets"}, False, False),
        # stored before the category was kept: today's colour or the older rule's answers
        ({"key": NEW}, False, True),
        ({"key": OLD}, False, True),
        ({"key": "x" * 64}, False, False),
        ({"key": OLD}, True, False),  # the seller has just changed the category
    ],
)
def test_a_stored_check_answers_for_one_colour_and_category(
    stored: dict[str, Any], changed: bool, same: bool
) -> None:
    assert pm._same_check(stored, (NEW, OLD), "jackets", category_changed=changed) is same


@pytest.mark.parametrize(
    ("stored", "changed", "same"),
    [
        ("tank_tops", False, True),
        ("jacket", False, False),
        ("other_clothing", False, True),  # stored before the own words were read
        ("other_clothing", True, False),  # the seller has just changed the words
        ("jeans", False, False),
    ],
)
def test_own_words_are_the_type_a_stored_check_answers_for(
    stored: str, changed: bool, same: bool
) -> None:
    kind = pm.type_to_check("other_clothing", "tank_tops")
    assert kind == "tank_tops"
    current = {"key": NEW, "category": stored}
    assert (
        pm._same_check(current, (NEW, OLD), kind, category_changed=changed, slug="other_clothing")
        is same
    )


def test_the_type_is_the_category_unless_it_is_the_general_one() -> None:
    assert pm.type_to_check("jeans", "tank_tops") == "jeans"
    assert pm.type_to_check("other_clothing", None) == "other_clothing"
    assert pm.type_to_check(None, "tank_tops") is None


JACKET, JEANS = pm.title_mark("Denim Jacket"), pm.title_mark("Denim Jeans")
ASKED = {"status": "mismatch", "product_match": 0.05, "title": JACKET}
UNTITLED = {"status": "mismatch", "product_match": 0.05}


@pytest.mark.parametrize(
    ("stored", "changed", "due"),
    [
        (ASKED, False, True),
        ({**ASKED, "status": "unsure"}, False, True),
        ({**ASKED, "title": JEANS}, True, False),  # already checked under this name
        ({**ASKED, "product_match": pm.MISMATCH_BELOW}, True, False),  # not about the product
        ({**ASKED, "product_match": None}, True, False),
        ({**ASKED, "kept_at": "2026-12-28T00:00:00Z"}, True, False),
        ({**ASKED, "status": "match"}, True, False),
        ({**ASKED, "status": "checking"}, True, False),  # it reads the name when it runs
        ({**ASKED, "status": "failed"}, True, False),
        (UNTITLED, False, False),  # stored before the title was kept
        (UNTITLED, True, True),
    ],
)
def test_a_new_name_reopens_only_an_open_question_about_the_product(
    stored: dict[str, Any], changed: bool, due: bool
) -> None:
    assert pm.renamed(stored, JEANS, title_changed=changed) is due


def test_the_title_mark_is_of_the_words_the_model_reads() -> None:
    assert pm.title_mark("  DENIM   jacket ") == JACKET != JEANS
    long = "word " * 40  # 200 characters: what follows is never sent
    assert pm.title_mark(long + "one") == pm.title_mark(long + "two")


# ---- the open clash ----


def _row(slot: str = "main", status: str | None = None, **extra: Any) -> ListingImageRow:
    match = extra.pop("match", {})
    raw = None if status is None else {"status": status, "source_hash": HASH, **match}
    if status == "checking":
        raw = {**(raw or {}), "job_id": str(JOB)}
    fields: dict[str, Any] = {
        "image_id": uuid.uuid4(),
        "product_id": uuid.uuid4(),
        "slot": slot,
        "colourway_id": None,
        "position": 0,
        "clean_content_hash": HASH,
        "vision": None,
        "colourway_position": None,
        "created_at": NOW,
        "photo_match_raw": raw,
    }
    return ListingImageRow(**(fields | extra))


def _look(*rows: ListingImageRow, live: bool = True) -> FrontLook:
    return front_look(rows, now=NOW, live={JOB} if live else set())


KEPT = {"kept_at": NOW.isoformat(), "kept_by": str(uuid.uuid4())}


@pytest.mark.parametrize(
    ("status", "match", "verdict"),
    [
        ("mismatch", {}, "clash"),
        ("mismatch", KEPT, "clear"),
        ("unsure", {}, "clear"),
        ("match", {}, "clear"),
        ("failed", {}, "unchecked"),
        ("checking", {}, "checking"),
    ],
)
def test_the_front_decides(status: str, match: dict[str, Any], verdict: str) -> None:
    assert _look(_row(status=status, match=match)).verdict == verdict


def test_only_the_front_stops_the_writing() -> None:
    back = _row("secondary", "mismatch")
    assert _look(_row(status="match"), back).verdict == "clear"
    assert _look(back).verdict == "clash"  # no Front at all: any product photo
    assert _look(_row("size_chart", "mismatch")).verdict == "clear"
    assert _look() == FrontLook("clear")


def test_a_colourways_front_counts_and_a_clash_beats_a_running_check() -> None:
    colour = _row(status="mismatch", colourway_id=uuid.uuid4())
    look = _look(_row(status="checking"), colour)
    assert (look.verdict, look.image_id) == ("clash", colour.image_id)


def test_a_front_still_in_its_upload_checks_is_waited_for() -> None:
    fresh = _row(compliance_status="pending", clean_content_hash=None)
    assert _look(fresh).verdict == "checking"
    # its pixels were compared before it moved to this view: nothing to wait for
    assert _look(_row(status="match", compliance_status="pending")).verdict == "clear"


def test_a_running_check_reads_by_its_job_never_by_the_clock() -> None:
    assert _look(_row(status="checking"), live=False).verdict == "unchecked"


def test_a_front_nobody_compared_is_due_only_when_it_can_be() -> None:
    front = _row()
    assert _look(front) == FrontLook("unchecked", front.image_id, due=True)
    assert _look(_row(compliance_status="failed")).due is True
    assert _look(_row(clean_content_hash=None, compliance_status="failed")).due is False
    assert _look(_row(status="failed")).due is False  # it ran: the request may ask again


# ---- the photos nothing is read from ----


def _switch(monkeypatch: pytest.MonkeyPatch, *, on: bool) -> None:
    settings = SimpleNamespace(photo_match_enabled=on)
    monkeypatch.setattr(pm, "get_settings", lambda: settings)
    monkeypatch.setattr(photo_wait, "get_settings", lambda: settings)


def test_a_photo_under_the_band_shows_another_product(monkeypatch: pytest.MonkeyPatch) -> None:
    _switch(monkeypatch, on=True)
    other = _row(status="mismatch", match={"product_match": 0.29, **KEPT})
    unanswered = _row("secondary", "mismatch", match={"product_match": 0.0})
    band = _row(status="unsure", match={"product_match": pm.MISMATCH_BELOW})
    colour = _row(status="mismatch", match={"product_match": 0.9, "colour_match": 0.0})
    pixels = _row(
        status="mismatch", match={"product_match": 0.1}, clean_content_hash="b" * 64
    )  # the check was for the photo it replaced
    rows = [other, unanswered, band, colour, pixels, _row()]
    assert pm.shows_other_product(rows, now=NOW) == {other.image_id, unanswered.image_id}
    _switch(monkeypatch, on=False)
    assert pm.shows_other_product(rows, now=NOW) == frozenset()


def test_nothing_is_filled_or_asked_from_another_products_photo() -> None:
    from app.services import photo_facts as pf
    from tests.unit import test_photo_screen as ts

    seen = [obs("neckline", "v-neck"), obs("color", "maroon", 0.5)]
    targets = [target("neckline"), target("color")]
    assert screened(seen, targets).writes and screened(seen, targets).tasks

    def drop(observations: list[Any], excluded: frozenset[uuid.UUID]) -> pf.PhotoDecision:
        return pf.screen(
            observations,
            [ts.record()],
            targets=targets,
            images=ts.IMAGES,
            facts=facts(),
            required=frozenset({"color"}),
            rejected={},
            template=ts.OPEN,
            other_product=excluded,
        )

    left = drop(seen, frozenset({MAIN}))
    assert left.writes == () and left.tasks == () and left.run_id is not None
    assert left.dropped == (("neckline", "other_product"), ("color", "other_product"))
    # the same key read from a right photo survives: the wrong photo's value is no duplicate
    both = [obs("neckline", "v-neck"), obs("neckline", "round neck", image_id=SECOND)]
    kept = drop(both, frozenset({MAIN}))
    assert [(w.key, w.value, w.image_id) for w in kept.writes] == [
        ("neckline", "round neck", SECOND)
    ]


# ---- the queue ----


def test_the_photo_check_goes_before_the_generations_that_wait_for_it() -> None:
    check = priority_for(JobKind.IMAGE_COMPLIANCE, PHOTO_MATCH_ENTITY)
    assert check == PHOTO_MATCH_PRIORITY > priority_for(JobKind.LISTING_GENERATE, "listing") == 0
    for entity in ("image", PHOTO_FACTS_READ_ENTITY, None):
        assert priority_for(JobKind.IMAGE_COMPLIANCE, entity) == 0


def test_a_bulk_row_ended_by_a_clash_says_what_to_do() -> None:
    settled = bulk_rows.settle("failed", "IMAGE_NON_COMPLIANT", 1, newest=True, now=NOW)
    assert settled is not None and (settled.state, settled.retryable) == ("failed", False)
    assert settled.message == "The photo and the product's details do not match."
    assert "question on the photo" in bulk_rows.next_step_for("IMAGE_NON_COMPLIANT")


# ---- the wait ----


class _Clock:
    """`time.monotonic` and `asyncio.sleep` on one hand-moved clock."""

    def __init__(self) -> None:
        self.now = 100.0
        self.slept: list[float] = []

    def monotonic(self) -> float:
        return self.now

    async def sleep(self, seconds: float) -> None:
        self.slept.append(seconds)
        self.now += seconds


CTX: Any = SimpleNamespace(tenant_id=uuid.uuid4(), job_run_id=JOB)


@pytest.fixture
def clock(monkeypatch: pytest.MonkeyPatch) -> _Clock:
    made = _Clock()
    _switch(monkeypatch, on=True)
    monkeypatch.setattr(photo_wait, "time", SimpleNamespace(monotonic=made.monotonic))
    monkeypatch.setattr(photo_wait, "asyncio", SimpleNamespace(sleep=made.sleep))

    async def product(_ctx: Any) -> uuid.UUID:
        return uuid.uuid4()

    monkeypatch.setattr(photo_wait, "_product_of", product)
    return made


def _looks(monkeypatch: pytest.MonkeyPatch, *verdicts: str) -> list[str]:
    """The looks in order, the last one for ever; the list of those taken."""
    taken: list[str] = []

    async def look(*_: Any) -> FrontLook:
        verdict = verdicts[min(len(taken), len(verdicts) - 1)]
        taken.append(verdict)
        return FrontLook(verdict)  # type: ignore[arg-type]

    monkeypatch.setattr(photo_wait, "_look", look)
    return taken


@pytest.mark.parametrize(
    ("verdict", "ends"), [("clear", False), ("unchecked", False), ("clash", True)]
)
async def test_a_known_answer_is_never_waited_for(
    monkeypatch: pytest.MonkeyPatch, clock: _Clock, verdict: str, ends: bool
) -> None:
    taken = _looks(monkeypatch, verdict)
    assert await photo_wait.clash_after_wait(CTX) is ends
    assert taken == [verdict] and clock.slept == []


@pytest.mark.parametrize(
    ("last", "ends"), [("clear", False), ("clash", True), ("unchecked", False)]
)
async def test_the_wait_ends_with_the_check(
    monkeypatch: pytest.MonkeyPatch, clock: _Clock, last: str, ends: bool
) -> None:
    _looks(monkeypatch, "checking", "checking", last)
    assert await photo_wait.clash_after_wait(CTX) is ends
    assert clock.slept == [photo_wait.POLL_S, photo_wait.POLL_S]


async def test_a_slow_check_is_waited_for_twenty_five_seconds_in_all(
    monkeypatch: pytest.MonkeyPatch, clock: _Clock
) -> None:
    _looks(monkeypatch, "checking")
    monkeypatch.setattr(photo_wait, "POLL_S", 10.0)
    assert await photo_wait.clash_after_wait(CTX) is False
    assert clock.slept == [10.0, 10.0, 5.0] and sum(clock.slept) == 25.0


async def test_switched_off_nothing_is_read(monkeypatch: pytest.MonkeyPatch, clock: _Clock) -> None:
    taken = _looks(monkeypatch, "clash")
    _switch(monkeypatch, on=False)
    assert await photo_wait.clash_after_wait(CTX) is False
    assert taken == []


@pytest.mark.parametrize(("ended", "verdict"), [("mismatch", "clash"), ("failed", "unchecked")])
async def test_a_check_that_ends_between_the_two_reads_is_read_again(
    monkeypatch: pytest.MonkeyPatch, ended: str, verdict: str
) -> None:
    """The photo was read while its check ran, the jobs after it had ended: the photo is read once
    more, so its answer counts."""
    _switch(monkeypatch, on=True)
    match = {} if ended == "failed" else {"product_match": 0.9, "colour_match": 0.1}
    reads = [[_row(status="checking")], [_row(status=ended, match=match)]]

    async def listing_set(_product: uuid.UUID) -> list[ListingImageRow]:
        return reads.pop(0)

    async def live_among(_ids: list[uuid.UUID]) -> set[uuid.UUID]:
        return set()

    uow: Any = SimpleNamespace(
        images=SimpleNamespace(listing_set=listing_set),
        job_runs=SimpleNamespace(live_among=live_among),
    )
    assert (await pm.look_at_front(uow, uuid.uuid4())).verdict == verdict
    assert reads == []
