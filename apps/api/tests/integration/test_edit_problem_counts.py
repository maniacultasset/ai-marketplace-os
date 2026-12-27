"""After an edit of a blocked draft every screen still tells the same open problems.

An open issue row keeps the version it was first opened on, so an edit that leaves the problem in
place must not turn it into history: the listing's count and state, Home, the Issues list, the
Inbox and the next step read the same before and after the edit. A problem that is gone drops out,
a new one is added, and a question the seller already answered is not asked again.
"""

from __future__ import annotations

import json
import uuid
from dataclasses import dataclass
from typing import Any

import httpx
import pytest

from . import factories as f
from .conftest import LOCAL_HOSTS
from .generation_support import GenWorld, gen_world, set_status
from .products_support import bearer_for
from .review_support import OPERATOR, OWNER, Made, generated, new_product
from .test_edit_stays_blocked import (
    LONG_TITLE,
    _current,
    _edit,
    _open_questions,
    _stored,
    _tshirt_without_barcode,
)
from .test_issue_tasks import (
    FIBER,
    FILLABLE,
    Pipeline,
    product_of,
    regenerate,
    require,
    state,
    stored_image,
    tasks,
)

pytestmark = pytest.mark.allow_hosts(LOCAL_HOSTS)
__all__ = ["gen_world"]
GOOD_TITLE = "Cotton Kurta Set for Women"
ANSWERS = {FIBER: "100% cotton", FILLABLE: "Round Neck"}


@dataclass(frozen=True)
class Screens:
    """What each screen says about one listing. `home` is what the listing adds to Home."""

    count: int
    state: str
    home: tuple[int, int, int]
    """`needs_you` blocked, questions, total."""
    issues: tuple[tuple[str, str, str], ...]
    """The open blocking rows of the Issues list: source, field, code."""
    questions: tuple[str, ...]
    """The Inbox's open questions of the product, by target."""
    inbox: tuple[int, int]
    """Home's Inbox counts: open questions, issues no question stands for."""
    step: str


async def _get(api: httpx.AsyncClient, world: GenWorld, path: str, **params: Any) -> Any:
    response = await api.get(f"/api/v1{path}", params=params, headers=bearer_for(world, OWNER))
    assert response.status_code == 200, response.text
    return response.json()


async def _home(api: httpx.AsyncClient, world: GenWorld) -> tuple[int, ...]:
    body = await _get(api, world, "/home/summary")
    needs, inbox = body["needs_you"], body["inbox"]
    return (
        needs["blocked"],
        needs["questions"],
        needs["blocked"] + needs["questions"],
        inbox["blocking_questions"],
        inbox["issues_without_question"],
    )


async def _baseline(api: httpx.AsyncClient, world: GenWorld) -> tuple[int, ...]:
    """Home before the listing exists, once the reads have rechecked what was there."""
    await _home(api, world)
    return await _home(api, world)


async def _screens(
    api: httpx.AsyncClient, world: GenWorld, made: Made, base: tuple[int, ...]
) -> Screens:
    detail = await _get(api, world, f"/listings/{made.listing_id}")
    issues = await _get(api, world, "/issues", listing_id=str(made.listing_id), limit=100)
    inbox = await _get(api, world, "/tasks", limit=100)
    assert not inbox["page"]["has_more"]
    product = str(product_of(world, made))
    steps = await _get(api, world, f"/listings/{made.listing_id}/resolution")
    added = [now - then for now, then in zip(await _home(api, world), base, strict=True)]
    listed = await _get(api, world, "/listings", product_id=product)
    [row] = [r for r in listed["data"] if r["id"] == str(made.listing_id)]
    assert (row["needs_you_count"], row["display_state"]) == (
        detail["needs_you_count"],
        detail["display_state"],
    )
    return Screens(
        count=detail["needs_you_count"],
        state=detail["display_state"],
        home=(added[0], added[1], added[2]),
        issues=tuple(
            sorted(
                (i["source"], i["field_path"], i["error_code"])
                for i in issues["data"]
                if i["severity"] == "error"
            )
        ),
        questions=tuple(
            sorted(
                t["target_path"] or t["kind"] for t in inbox["data"] if t["product_id"] == product
            )
        ),
        inbox=(added[3], added[4]),
        step=steps["next_step"]["kind"],
    )


async def _edited(api: httpx.AsyncClient, world: GenWorld, made: Made, **content: Any) -> Made:
    """One seller edit of the current text (a fresh bullet, so it always changes something)."""
    before = _current(world, made)
    fields = {"bullets": [f"Soft cotton fabric {uuid.uuid4().hex[:6]}"], **content}
    response = await _edit(api, world, before, **fields)
    assert response.status_code == 200, response.text
    after = _current(world, made)
    assert after.version_id != before.version_id
    assert (
        response.json()["needs_you_count"]
        == (await _get(api, world, f"/listings/{made.listing_id}"))["needs_you_count"]
    )
    return after


async def _recheck(api: httpx.AsyncClient, world: GenWorld, made: Made) -> None:
    response = await api.post(
        "/api/v1/listings/validate",
        headers=bearer_for(world, OPERATOR),
        json={"listing_id": str(made.listing_id)},
    )
    assert response.status_code == 200, response.text


async def _change_product(
    api: httpx.AsyncClient, world: GenWorld, made: Made, body: dict[str, Any]
) -> None:
    path = f"/api/v1/products/{product_of(world, made)}"
    got = await api.get(path, headers=bearer_for(world, OPERATOR))
    response = await api.patch(
        path, json=body, headers={**bearer_for(world, OPERATOR), "If-Match": got.headers["ETag"]}
    )
    assert response.status_code == 200, response.text


async def _answer(api: httpx.AsyncClient, world: GenWorld, made: Made, body: Any) -> None:
    [task] = [t for t in tasks(world, product_of(world, made)) if t["status"] == "open"]
    response = await api.post(
        f"/api/v1/tasks/{task['id']}/answer", headers=world.headers(OPERATOR), json=body
    )
    assert response.status_code == 200, response.text


def _statuses(world: GenWorld, made: Made) -> list[str]:
    return [t["status"] for t in tasks(world, product_of(world, made))]


# ---- the same problem, before and after ----


async def _draft(
    kind: str, api: httpx.AsyncClient, world: GenWorld, monkeypatch: pytest.MonkeyPatch
) -> Made:
    if kind == "barcode":  # the marketplace check, behind a question
        return await _tshirt_without_barcode(world)
    if kind == "photo":  # a photo check: an edit keeps the photos
        sku = await new_product(world, OPERATOR)
        stored_image(world, sku, passed=False, codes=("BACKGROUND_OFF",))
        return await generated(world, sku=sku)
    # a rule with no question behind it
    require(world, "fit_note")
    Pipeline(monkeypatch).overrides["fit_note"] = None
    made = await generated(world)
    # the reason an edit could always leave blocked, so the fault was reachable from it too
    set_status(world, made.listing_id, "blocked", "validation_errors")
    return made


@pytest.mark.parametrize("kind", ["barcode", "photo", "rule"])
async def test_every_screen_reads_the_same_after_edits_and_a_recheck(
    api: httpx.AsyncClient, gen_world: GenWorld, monkeypatch: pytest.MonkeyPatch, kind: str
) -> None:
    base = await _baseline(api, gen_world)
    made = await _draft(kind, api, gen_world, monkeypatch)
    before = await _screens(api, gen_world, made, base)
    asks = kind != "rule"
    assert (before.count, before.state) == (1, "needs_you")
    assert len(before.issues) == 1 and len(before.questions) == int(asks)
    # one problem is one job: the question when one waits, else the blocked listing
    assert before.home == ((0, 1, 1) if asks else (1, 0, 1))
    assert before.inbox == ((1, 0) if asks else (0, 1))

    await _edited(api, gen_world, made)
    assert await _screens(api, gen_world, made, base) == before
    await _edited(api, gen_world, made)
    assert await _screens(api, gen_world, made, base) == before
    await _recheck(api, gen_world, made)
    assert await _screens(api, gen_world, made, base) == before
    assert _statuses(gen_world, made) == (["open"] if asks else [])


async def test_every_screen_reads_the_same_after_a_rewrite_that_leaves_the_problem(
    api: httpx.AsyncClient, gen_world: GenWorld
) -> None:
    """A generation makes a new version too, and its checks repeat the same open row."""
    base = await _baseline(api, gen_world)
    made = await _tshirt_without_barcode(gen_world)
    before = await _screens(api, gen_world, made, base)
    await regenerate(gen_world, made)
    assert _current(gen_world, made).version_id != made.version_id
    assert await _screens(api, gen_world, made, base) == before
    assert _statuses(gen_world, made) == ["open"]


# ---- a problem closes, a problem opens ----


async def test_a_problem_that_is_gone_drops_out(
    api: httpx.AsyncClient, gen_world: GenWorld
) -> None:
    base = await _baseline(api, gen_world)
    made = await _tshirt_without_barcode(gen_world)
    await _edited(api, gen_world, made)
    await _change_product(api, gen_world, made, {"identifier_exemption": True})
    await _edited(api, gen_world, made)
    after = await _screens(api, gen_world, made, base)
    assert (after.count, after.issues, after.questions) == (0, (), ())
    assert after.home == (0, 0, 0) and after.inbox == (0, 0)
    assert after.state in ("ready_to_approve", "needs_review")
    assert _statuses(gen_world, made) == ["cancelled"]


async def test_a_new_problem_is_added_and_a_fixed_one_taken_off(
    api: httpx.AsyncClient, gen_world: GenWorld
) -> None:
    base = await _baseline(api, gen_world)
    made = await _tshirt_without_barcode(gen_world)
    before = await _screens(api, gen_world, made, base)
    # the title breaks a rule as well: the text is a second job beside the question
    await _edited(api, gen_world, made, title=LONG_TITLE)
    both = await _screens(api, gen_world, made, base)
    assert both.count == len(both.issues) > before.count
    assert set(before.issues) < set(both.issues)
    assert both.home == (1, 1, 2) and both.questions == before.questions
    # still both after an edit that touches neither
    await _edited(api, gen_world, made, title=f"{LONG_TITLE} Set")
    assert (await _screens(api, gen_world, made, base)).count == both.count
    # the title is fixed: only the barcode is left
    await _edited(api, gen_world, made, title=GOOD_TITLE)
    assert await _screens(api, gen_world, made, base) == before


async def test_a_photo_that_passes_now_is_not_counted_after_an_edit(
    api: httpx.AsyncClient, gen_world: GenWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    base = await _baseline(api, gen_world)
    made = await _draft("photo", api, gen_world, monkeypatch)
    assert (await _screens(api, gen_world, made, base)).count == 1
    product = product_of(gen_world, made)
    report = gen_world.scalar(
        "SELECT image_report_json FROM images WHERE product_id = %s", [product]
    )
    report["amazon"].update({"pass": True, "checks": [], "issues": []})
    gen_world.conn.execute(
        "UPDATE images SET image_report_json = %s::jsonb WHERE product_id = %s",
        [json.dumps(report), product],
    )
    gen_world.conn.commit()
    await _edited(api, gen_world, made)
    after = await _screens(api, gen_world, made, base)
    assert (after.count, after.issues, after.questions, after.home) == (0, (), (), (0, 0, 0))
    assert state(gen_world, made)[0] in ("validated", "needs_review")


async def test_a_marketplace_answer_about_the_version_before_stays_history(
    api: httpx.AsyncClient, gen_world: GenWorld
) -> None:
    """The marketplace judged the version it was sent; it has not seen the edited one."""
    base = await _baseline(api, gen_world)
    made = await _tshirt_without_barcode(gen_world)
    before = await _screens(api, gen_world, made, base)
    f.listing_issue(
        gen_world.conn,
        gen_world.tenant("acme"),
        made.listing_id,
        source="amazon_adapter",
        field_path="content.description",
        listing_version_id=made.version_id,
    )
    gen_world.conn.commit()
    sent = await _screens(api, gen_world, made, base)
    assert (sent.count, sent.home) == (before.count + 1, (1, 1, 2))
    await _edited(api, gen_world, made)
    after = await _screens(api, gen_world, made, base)
    assert (after.count, after.home) == (before.count, before.home)


# ---- a question the seller already answered ----


async def _answered(
    api: httpx.AsyncClient, world: GenWorld, monkeypatch: pytest.MonkeyPatch, key: str
) -> Made:
    require(world, key)
    Pipeline(monkeypatch).overrides[key] = None
    made = await generated(world)
    assert _open_questions(world, made) == [f"facts.attributes.{key}"]
    await _answer(api, world, made, {"value": ANSWERS[key]})
    return made


@pytest.mark.parametrize("key", [FIBER, FILLABLE])
async def test_an_answered_question_is_not_asked_again(
    api: httpx.AsyncClient, gen_world: GenWorld, monkeypatch: pytest.MonkeyPatch, key: str
) -> None:
    base = await _baseline(api, gen_world)
    made = await _answered(api, gen_world, monkeypatch, key)
    before = await _screens(api, gen_world, made, base)
    assert (before.count, before.questions, before.step) == (1, (), "regenerate")
    assert before.home == (1, 0, 1)
    for _ in range(2):
        await _edited(api, gen_world, made)
        assert _statuses(gen_world, made) == ["applied"]
        assert await _screens(api, gen_world, made, base) == before
        assert state(gen_world, made) == ("blocked", "human_task_open")
    await _recheck(api, gen_world, made)
    assert _statuses(gen_world, made) == ["applied"]
    assert await _screens(api, gen_world, made, base) == before


async def test_an_answer_taken_off_the_product_is_asked_again(
    api: httpx.AsyncClient, gen_world: GenWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    base = await _baseline(api, gen_world)
    made = await _answered(api, gen_world, monkeypatch, FILLABLE)
    await _change_product(api, gen_world, made, {"attributes": {FILLABLE: None}})
    await _edited(api, gen_world, made)
    assert _statuses(gen_world, made) == ["applied", "open"]
    after = await _screens(api, gen_world, made, base)
    assert (after.count, after.home, after.step) == (1, (0, 1, 1), "answer")


@pytest.mark.parametrize(("saved", "asked"), [("Relaxed", False), ("zigzag", True)])
async def test_a_saved_value_the_check_refuses_is_asked_again(
    api: httpx.AsyncClient,
    gen_world: GenWorld,
    monkeypatch: pytest.MonkeyPatch,
    saved: str,
    asked: bool,
) -> None:
    """The listing says "zigzag". With another value saved, a new text uses that one; with
    "zigzag" saved, a new text would fail the same way."""
    Pipeline(monkeypatch).overrides["fit"] = "zigzag"
    made = await generated(gen_world)
    [task] = tasks(gen_world, product_of(gen_world, made))
    choices = task["expected_answer"]["allowed_values"]
    await _answer(api, gen_world, made, {"value": choices[0]})
    await _change_product(api, gen_world, made, {"attributes": {"fit": saved}})
    await _edited(api, gen_world, made)
    assert _statuses(gen_world, made) == (["applied", "open"] if asked else ["applied"])


async def test_a_skipped_question_is_asked_again(
    api: httpx.AsyncClient, gen_world: GenWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    require(gen_world, FILLABLE)
    Pipeline(monkeypatch).overrides[FILLABLE] = None
    made = await generated(gen_world)
    await _answer(api, gen_world, made, {"skip": True})
    await _edited(api, gen_world, made)
    assert _statuses(gen_world, made) == ["applied", "open"]


@pytest.mark.parametrize("filled", [False, True])
async def test_a_skipped_question_never_offers_a_rewrite(
    api: httpx.AsyncClient, gen_world: GenWorld, monkeypatch: pytest.MonkeyPatch, filled: bool
) -> None:
    """Nothing was saved, so a new text would cost and change nothing. The step the seller is told
    is free: an edit that adds the detail clears it, any other edit brings the question back."""
    require(gen_world, FILLABLE)
    Pipeline(monkeypatch).overrides[FILLABLE] = None
    made = await generated(gen_world)
    await _answer(api, gen_world, made, {"skip": True})
    assert state(gen_world, made) == ("blocked", "human_task_open")
    step = await _next_step(api, gen_world, made)
    assert step["kind"] == "edit_content"
    assert "skipped" in step["text"] and "saved" not in step["text"]
    assert "enerate" not in step["text"]

    if filled:
        old = _stored(gen_world, _current(gen_world, made))["attributes"]
        await _edited(api, gen_world, made, attributes={**old, FILLABLE: ANSWERS[FILLABLE]})
        assert state(gen_world, made)[0] == "validated"
        assert _open_questions(gen_world, made) == []
        return
    await _edited(api, gen_world, made)
    assert _open_questions(gen_world, made) == [f"facts.attributes.{FILLABLE}"]
    assert (await _next_step(api, gen_world, made))["kind"] == "answer"


async def test_an_answer_given_beside_a_skipped_question_still_offers_the_rewrite(
    api: httpx.AsyncClient, gen_world: GenWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    pipeline = Pipeline(monkeypatch)
    for key in (FIBER, FILLABLE):
        require(gen_world, key)
        pipeline.overrides[key] = None
    made = await generated(gen_world)
    for task in tasks(gen_world, product_of(gen_world, made)):
        skip = task["target_path"].endswith(FILLABLE)
        response = await api.post(
            f"/api/v1/tasks/{task['id']}/answer",
            headers=gen_world.headers(OPERATOR),
            json={"skip": True} if skip else {"value": ANSWERS[FIBER]},
        )
        assert response.status_code == 200, response.text
    assert (await _next_step(api, gen_world, made))["kind"] == "regenerate"


async def test_an_answer_a_rewrite_did_not_help_is_asked_again_once(
    api: httpx.AsyncClient, gen_world: GenWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The listing was generated with the answer and the check still fails: "generate again" would
    be a dead end, so the rewrite asks, and the edits after it keep that one question."""
    made = await _answered(api, gen_world, monkeypatch, FILLABLE)
    await regenerate(gen_world, made)
    assert _statuses(gen_world, made) == ["applied", "open"]
    await _edited(api, gen_world, made)
    await _recheck(api, gen_world, made)
    assert _statuses(gen_world, made) == ["applied", "open"]


async def _next_step(api: httpx.AsyncClient, world: GenWorld, made: Made) -> dict[str, Any]:
    body = await _get(api, world, f"/listings/{made.listing_id}/resolution")
    return dict(body["next_step"])


async def test_an_edit_keeps_asking_after_a_rewrite_that_did_not_help(
    api: httpx.AsyncClient, gen_world: GenWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The edit turns "missing" into "not an allowed value", so the check closes one row and opens
    another. The rewrite already used the first answer: "generate again" would fail once more."""
    base = await _baseline(api, gen_world)
    made = await _answered(api, gen_world, monkeypatch, FILLABLE)
    await regenerate(gen_world, made)
    assert _statuses(gen_world, made) == ["applied", "open"]
    refused = {**_stored(gen_world, _current(gen_world, made))["attributes"], FILLABLE: "Roundish"}
    await _edited(api, gen_world, made, attributes=refused)
    assert _open_questions(gen_world, made) == [f"facts.attributes.{FILLABLE}"]
    after = await _screens(api, gen_world, made, base)
    # our rules and the marketplace check both refuse the value: two rows, one question
    assert {code for _source, _field, code in after.issues} == {"VALUE_NOT_ALLOWED"}
    assert (after.count, after.home, after.step) == (2, (0, 1, 1), "answer")

    # a second answer no rewrite has read yet: the next step is to generate again, and edits keep it
    # (the edit also locked this field; whether that generation may change it is not checked here)
    await _answer(api, gen_world, made, {"value": ANSWERS[FILLABLE]})
    await _edited(api, gen_world, made)
    assert _open_questions(gen_world, made) == []
    assert (await _next_step(api, gen_world, made))["kind"] == "regenerate"


async def test_an_edit_that_removes_a_value_a_rewrite_used_asks_for_it(
    api: httpx.AsyncClient, gen_world: GenWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    base = await _baseline(api, gen_world)
    made = await _answered(api, gen_world, monkeypatch, FILLABLE)
    Pipeline(monkeypatch).overrides[FILLABLE] = ANSWERS[FILLABLE]
    await regenerate(gen_world, made)
    used = _stored(gen_world, _current(gen_world, made))["attributes"]
    assert used[FILLABLE] == ANSWERS[FILLABLE]
    assert (await _screens(api, gen_world, made, base)).count == 0
    assert _statuses(gen_world, made) == ["applied"]

    without = {key: value for key, value in used.items() if key != FILLABLE}
    await _edited(api, gen_world, made, attributes=without)
    step = await _next_step(api, gen_world, made)
    assert "Generate the listing again" not in step.get("text", "")
    after = await _screens(api, gen_world, made, base)
    assert (after.count, after.home, after.step) == (1, (0, 1, 1), "answer")
    assert _statuses(gen_world, made) == ["applied", "open"]
