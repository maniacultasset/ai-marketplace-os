"""An edit of a blocked draft that leaves it blocked is saved, whatever the draft is blocked for.

A seller may improve the text while a question (a missing barcode) still waits. The edit makes a
version, voids any approval, and leaves a `status_reason` that is true afterwards:

- a question still open -> `human_task_open`; the last one closed -> `validation_errors`;
- `corrections_exhausted`, `marketplace_action_required` and `publish_attempts_exhausted` spoke of
  the version before the edit -> the edited version's own result (one of the two above);
- `rejected` stays: only an edit that passes every check takes a person's rejection off the
  draft, and then a person other than the editor still has to approve it.
"""

from __future__ import annotations

import uuid
from decimal import Decimal
from typing import Any

import httpx
import pytest

from . import factories as f
from .conftest import LOCAL_HOSTS
from .generation_support import GenWorld, gen_world, set_status
from .products_support import bearer_for
from .review_support import (
    OPERATOR,
    OWNER,
    REVIEWER,
    Made,
    audits,
    decisions,
    generated,
    item,
    only_item,
    post_approve,
)
from .test_issue_tasks import (
    FIBER,
    FILLABLE,
    Pipeline,
    _allowed,
    issues,
    product_of,
    require,
    state,
    tasks,
)
from .test_keywords_listing_api import keywords_on

pytestmark = pytest.mark.allow_hosts(LOCAL_HOSTS)
__all__ = ["gen_world", "keywords_on"]
TSHIRTS = "tshirts"
BARCODE = "facts.identifier"
TEXT = "A soft cotton piece for daily wear."
LONG_TITLE = ("Cotton Kurta Set " * 14).strip()  # over the title limit: a blocking rule
# `ck_status_reason`: every reason a blocked listing can have
REASONS = (
    "validation_errors",
    "human_task_open",
    "corrections_exhausted",
    "rejected",
    "marketplace_action_required",
    "publish_attempts_exhausted",
)


async def _tshirt_without_barcode(world: GenWorld) -> Made:
    """A generated Amazon T-shirt draft: `blocked/human_task_open`, one open barcode question."""
    from app.services.products import NewProduct, create_product

    sku = f"TEE-{uuid.uuid4().hex[:10].upper()}"
    await create_product(
        world.principal(OPERATOR),
        NewProduct(
            sku=sku,
            title="Cotton T-Shirt",
            category=TSHIRTS,
            images=(),
            attributes={"color": "blue", "fabric_type": "cotton", "style": "Casual"},
            mrp=Decimal("999.00"),
            selling_price=Decimal("499.00"),
            gender="women",
        ),
    )
    made = await generated(world, sku=sku)
    assert state(world, made) == ("blocked", "human_task_open")
    assert _open_questions(world, made) == [BARCODE]
    return made


def _open_questions(world: GenWorld, made: Made) -> list[str]:
    found = tasks(world, product_of(world, made))
    return [t["target_path"] for t in found if t["status"] == "open"]


def _current(world: GenWorld, made: Made) -> Made:
    version = world.listing(made.listing_id)["current_version_id"]
    return Made(made.listing_id, version, made.job_id)


def _stored(world: GenWorld, made: Made) -> dict[str, Any]:
    return dict(
        world.scalar("SELECT content_json FROM listing_versions WHERE id = %s", [made.version_id])
    )


async def _edit(
    api: httpx.AsyncClient,
    world: GenWorld,
    made: Made,
    *,
    email: str = OPERATOR,
    attributes: dict[str, Any] | None = None,
    **content: Any,
) -> httpx.Response:
    old = _stored(world, made)
    body: dict[str, Any] = {"content": {**old["content"], "description": TEXT, **content}}
    if attributes is not None:
        body["attributes"] = attributes
    return await api.patch(
        f"/api/v1/listings/{made.listing_id}/content",
        headers={**bearer_for(world, email), "If-Match": f'"{made.version_id}"'},
        json=body,
    )


def _saved(world: GenWorld, before: Made, response: httpx.Response) -> dict[str, Any]:
    """The edit made one new current version of the sent text, and the answer tells the row."""
    assert response.status_code == 200, response.text
    body: dict[str, Any] = response.json()
    row = world.listing(before.listing_id)
    assert body["current_version_id"] == str(row["current_version_id"]) != str(before.version_id)
    assert (body["status"], body["status_reason"]) == (row["status"], row["status_reason"])
    assert row["approved_version_id"] is None
    stored = _stored(world, _current(world, before))
    assert stored["content"]["description"] == TEXT
    return body


# ---- the fault: a missing barcode, then an edit of the description ----


async def test_an_edit_is_saved_while_the_barcode_question_waits(
    api: httpx.AsyncClient, gen_world: GenWorld
) -> None:
    made = await _tshirt_without_barcode(gen_world)
    [before] = tasks(gen_world, product_of(gen_world, made))
    _saved(gen_world, made, await _edit(api, gen_world, made))
    assert state(gen_world, made) == ("blocked", "human_task_open")
    [after] = tasks(gen_world, product_of(gen_world, made))
    assert (after["id"], after["status"]) == (before["id"], "open")  # the same question
    assert audits(gen_world, made.listing_id, "listing.edited") == 1
    # and again: the second edit is as good as the first
    again = _current(gen_world, made)
    response = await _edit(api, gen_world, again, bullets=["Soft cotton fabric"])
    _saved(gen_world, again, response)
    assert state(gen_world, made) == ("blocked", "human_task_open")


# ---- every reason of a blocked draft ----


@pytest.mark.parametrize("reason", REASONS)
async def test_a_question_still_open_after_the_edit(
    api: httpx.AsyncClient, gen_world: GenWorld, reason: str
) -> None:
    made = await _tshirt_without_barcode(gen_world)
    set_status(gen_world, made.listing_id, "blocked", reason)
    _saved(gen_world, made, await _edit(api, gen_world, made))
    expected = "rejected" if reason == "rejected" else "human_task_open"
    assert state(gen_world, made) == ("blocked", expected)
    assert _open_questions(gen_world, made) == [BARCODE]


@pytest.mark.parametrize("reason", REASONS)
async def test_no_question_but_a_blocking_error_after_the_edit(
    api: httpx.AsyncClient, gen_world: GenWorld, reason: str
) -> None:
    made = await generated(gen_world)
    set_status(gen_world, made.listing_id, "blocked", reason)
    _saved(gen_world, made, await _edit(api, gen_world, made, title=LONG_TITLE))
    expected = "rejected" if reason == "rejected" else "validation_errors"
    assert state(gen_world, made) == ("blocked", expected)
    assert _open_questions(gen_world, made) == []


@pytest.mark.parametrize("reason", REASONS)
async def test_an_edit_that_passes_every_check_unblocks(
    api: httpx.AsyncClient, gen_world: GenWorld, reason: str
) -> None:
    """Unchanged behaviour: a passing edit leaves `blocked`, and waits for an approval."""
    made = await generated(gen_world)
    set_status(gen_world, made.listing_id, "blocked", reason)
    _saved(gen_world, made, await _edit(api, gen_world, made))
    assert state(gen_world, made) == ("validated", None)


async def test_the_edit_that_answers_the_last_question_but_breaks_a_rule(
    api: httpx.AsyncClient, gen_world: GenWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The question is closed by the edit itself, so the reason stops saying one waits."""
    require(gen_world, FILLABLE)
    Pipeline(monkeypatch).overrides[FILLABLE] = None
    made = await generated(gen_world)
    assert state(gen_world, made) == ("blocked", "human_task_open")
    attributes = {**_stored(gen_world, made)["attributes"], FILLABLE: _allowed(FILLABLE)}
    response = await _edit(api, gen_world, made, attributes=attributes, title=LONG_TITLE)
    _saved(gen_world, made, response)
    [task] = tasks(gen_world, product_of(gen_world, made))
    assert (task["status"], task["cancelled_reason"]) == ("cancelled", "issues_closed")
    assert state(gen_world, made) == ("blocked", "validation_errors")


# ---- a person's rejection, and the approval rules ----


async def test_a_rejection_outlives_an_edit_that_fails_and_a_clean_recheck(
    api: httpx.AsyncClient, gen_world: GenWorld
) -> None:
    made = await generated(gen_world)
    refused = item(made, "reject", reason_code="poor_quality", feedback="The fit reads wrong.")
    done = only_item(await post_approve(api, gen_world, REVIEWER, [refused]))
    assert done["http_status"] == 200, done
    assert state(gen_world, made) == ("blocked", "rejected")

    require(gen_world, "fit_note")  # a rule this draft fails
    _saved(gen_world, made, await _edit(api, gen_world, made))
    assert state(gen_world, made) == ("blocked", "rejected")
    assert decisions(gen_world, made.listing_id, "reject") == 1

    # the rule goes away and the recheck is clean: it lifts `validation_errors`, never a rejection
    with gen_world.conn.transaction():
        gen_world.conn.execute("SET LOCAL session_replication_role = replica")
        gen_world.conn.execute("DELETE FROM rules WHERE subject = 'fit_note'")
    checked = await api.post(
        "/api/v1/listings/validate",
        headers=bearer_for(gen_world, OPERATOR),
        json={"listing_id": str(made.listing_id)},
    )
    assert checked.status_code == 200, checked.text
    assert checked.json()["passed"] is True
    assert state(gen_world, made) == ("blocked", "rejected")
    failed = _current(gen_world, made)
    still = only_item(await post_approve(api, gen_world, REVIEWER, [item(failed)]))
    assert still["error"]["error_code"] == "INVALID_STATUS_TRANSITION"

    # an edit that passes every check takes it off; the reject decision stays in the history
    _saved(gen_world, failed, await _edit(api, gen_world, failed, bullets=["Soft cotton fabric"]))
    assert state(gen_world, made)[0] == "validated"
    assert decisions(gen_world, made.listing_id, "reject") == 1


async def test_the_approval_rules_hold_after_an_edit_of_a_blocked_draft(
    api: httpx.AsyncClient, gen_world: GenWorld
) -> None:
    made = await generated(gen_world)
    approved = only_item(await post_approve(api, gen_world, REVIEWER, [item(made)]))
    assert approved["http_status"] == 200, approved
    assert gen_world.listing(made.listing_id)["approved_version_id"] == made.version_id
    # the marketplace asked for something after the approval: blocked, the approval still there
    set_status(gen_world, made.listing_id, "blocked", "marketplace_action_required")

    response = await _edit(api, gen_world, made, email=OWNER, title=LONG_TITLE)
    _saved(gen_world, made, response)  # asserts that the approval is void
    blocked = _current(gen_world, made)
    for email in (OWNER, REVIEWER):  # a blocked draft: nobody approves it
        refused = only_item(await post_approve(api, gen_world, email, [item(blocked)]))
        assert refused["error"]["error_code"] == "INVALID_STATUS_TRANSITION"
    assert gen_world.listing(made.listing_id)["approved_version_id"] is None

    response = await _edit(api, gen_world, blocked, email=OWNER, title="Cotton Kurta Set for Women")
    _saved(gen_world, blocked, response)
    assert state(gen_world, made)[0] == "validated"
    clean = _current(gen_world, made)
    own = only_item(await post_approve(api, gen_world, OWNER, [item(clean)]))
    assert own["error"]["error_code"] == "MAKER_CHECKER_VIOLATION"  # the editor
    second = only_item(await post_approve(api, gen_world, REVIEWER, [item(clean)]))
    assert second["http_status"] == 200, second


# ---- the other two callers of the same save ----


async def test_keywords_are_added_while_the_barcode_question_waits(
    api: httpx.AsyncClient, gen_world: GenWorld, keywords_on: None
) -> None:
    made = await _tshirt_without_barcode(gen_world)
    set_id = f.listing_keyword_set(
        gen_world.conn, gen_world.tenant("acme"), made.listing_id, made.version_id
    )
    response = await api.post(
        f"/api/v1/keywords/listings/{made.listing_id}/apply",
        headers=gen_world.headers(OPERATOR),
        json={
            "keyword_set_id": str(set_id),
            "based_on_version_id": str(made.version_id),
            "terms": ["summer shirt"],
        },
    )
    assert response.status_code == 200, response.text
    assert response.json()["version_id"] != str(made.version_id)
    assert state(gen_world, made) == ("blocked", "human_task_open")
    assert _open_questions(gen_world, made) == [BARCODE]


async def test_an_answer_is_saved_while_another_error_blocks(
    api: httpx.AsyncClient, gen_world: GenWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The answer to a marketplace refusal makes a fact-only version through the same save."""
    require(gen_world, "fit_note")  # no dictionary target: blocks and never asks
    Pipeline(monkeypatch).overrides["fit_note"] = None
    made = await generated(gen_world)
    assert state(gen_world, made) == ("blocked", "corrections_exhausted")
    tenant, product = gen_world.tenant("acme"), product_of(gen_world, made)
    task = f.human_task(
        gen_world.conn,
        tenant,
        product_id=product,
        target_path=f"facts.attributes.{FIBER}",
        expected_answer={"kind": "percent_composition"},
    )
    f.listing_issue(
        gen_world.conn,
        tenant,
        made.listing_id,
        source="amazon_adapter",
        field_path=f"attributes.{FIBER}",
        error_code="MISSING_ATTRIBUTE",
        human_task_id=task,
        listing_version_id=made.version_id,
    )
    response = await api.post(
        f"/api/v1/tasks/{task}/answer",
        headers=gen_world.headers(OPERATOR),
        json={"value": "100% cotton"},
    )
    assert response.status_code == 200, response.text
    assert _current(gen_world, made).version_id != made.version_id
    assert audits(gen_world, made.listing_id, "listing.fact_answered") == 1
    assert state(gen_world, made) == ("blocked", "validation_errors")
    assert [t["status"] for t in tasks(gen_world, product)] == ["applied"]
    assert [i for i in issues(gen_world, made.listing_id) if i["status"] == "open"]
