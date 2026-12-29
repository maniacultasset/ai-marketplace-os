"""The photo and the typed details agree before a listing is written, as app_rw through the real
wrapper and the stub pipeline. An open clash on the Front photo (its check says `mismatch` and
nobody kept the photo) refuses a generate, a regenerate and a reject-and-regenerate; a clash that
appears after the request ends the job with nothing written and nothing spent. A check that is
slow, failed or switched off never stops the writing."""

from __future__ import annotations

import asyncio
import dataclasses
import json
import uuid
from collections.abc import AsyncIterator
from typing import Any

import pytest
from app.core.errors import ConflictError
from mkos_schemas.codes import ErrorCode
from mkos_schemas.enums import Marketplace

from .conftest import LOCAL_HOSTS
from .generation_support import set_status
from .photo_support import (
    OPERATOR,
    REVIEWER,
    PhotoWorld,
    approve,
    build_photo_world,
    photo_fact,
    seller_fact,
    seller_patch,
)
from .review_support import new_product

pytestmark = pytest.mark.allow_hosts(LOCAL_HOSTS)
GENERATE = "/api/v1/listings/generate"
BLUE_FRONT = {"verdict": "mismatch", "product_match": 0.95, "colour_match": 0.05}
OTHER_GARMENT = {"verdict": "mismatch", "product_match": 0.05, "colour_match": 0.9}


def _switch(monkeypatch: pytest.MonkeyPatch, *, on: bool) -> None:
    from app.core.config import get_settings

    monkeypatch.setenv("PHOTO_MATCH_ENABLED", "true" if on else "false")
    get_settings.cache_clear()


@pytest.fixture
async def pw(auth_db: Any, monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[PhotoWorld]:
    from app.db.queue import get_queue_app
    from app.workers import photo_match, photo_wait

    get_queue_app.cache_clear()
    world = await build_photo_world(auth_db, monkeypatch)
    monkeypatch.setattr(photo_match, "get_storage", lambda: world.store)
    # a check nobody runs is waited for a moment, not the 25 seconds of production
    monkeypatch.setattr(photo_wait, "WAIT_LIMIT_S", 0.2)
    monkeypatch.setattr(photo_wait, "POLL_S", 0.05)
    _switch(monkeypatch, on=True)
    yield world
    get_queue_app.cache_clear()


@pytest.fixture
def answers(monkeypatch: pytest.MonkeyPatch) -> dict[uuid.UUID, dict[str, Any]]:
    """What the photo check answers per image id; any other photo is a match (the stub's)."""
    import mkos_pipeline

    told: dict[uuid.UUID, dict[str, Any]] = {}
    real = mkos_pipeline.photo_match

    async def answer(request: Any, credentials: Any) -> Any:
        result = await real(request, credentials)
        return result.model_copy(update=told.get(request.image.image_id, {}))

    monkeypatch.setattr(mkos_pipeline, "photo_match", answer)
    return told


async def _run(job_id: uuid.UUID) -> None:
    from app.workers import wrapper
    from app.workers.tasks import register_bodies

    register_bodies()
    await wrapper.run_job(str(job_id))


def _stored(pw: PhotoWorld, image_id: uuid.UUID) -> dict[str, Any]:
    row = pw.conn.execute("SELECT metadata FROM images WHERE id = %s", [image_id]).fetchone()
    assert row is not None
    return dict((row[0] or {}).get("photo_match") or {})


def _title(pw: PhotoWorld, title: str) -> None:
    """The name as another writer than the product edit stores it: no check is queued."""
    pw.conn.execute("UPDATE products SET title = %s WHERE id = %s", [title, pw.product_id])


async def _run_checks(pw: PhotoWorld) -> int:
    """Run every queued photo check of the product, in queue order; how many ran."""
    rows = pw.conn.execute(
        "SELECT j.id FROM job_runs j JOIN images i ON i.id = j.entity_id "
        "WHERE j.entity_type = 'photo_match' AND j.status = 'queued' AND i.product_id = %s "
        "ORDER BY j.queued_at, j.queue_job_id::bigint",
        [pw.product_id],
    ).fetchall()
    for (job_id,) in rows:
        await _run(job_id)
    return len(rows)


async def _uploaded(pw: PhotoWorld, slot: str) -> None:
    """What the upload does once its rules are judged: the photo's check is queued."""
    from app.repositories.uow import tenant_uow
    from app.services.photo_match import queue_photo_match

    async with tenant_uow(pw.tenant) as uow:
        await queue_photo_match(uow, pw.images[slot])


async def _ask(pw: PhotoWorld, *, marketplace: str = "amazon", key: str | None = None) -> uuid.UUID:
    """`accept_generate` as the route calls it; the job's id."""
    from app.services.generation import accept_generate
    from mkos_schemas.jobs import GenerateListingRequest

    body = GenerateListingRequest(product_id=pw.product_id, marketplace=Marketplace(marketplace))
    stored = await accept_generate(
        pw.world.principal(OPERATOR), key or str(uuid.uuid4()), GENERATE, body
    )
    return uuid.UUID(stored["job_id"])


async def _refused(pw: PhotoWorld, **kwargs: Any) -> None:
    with pytest.raises(ConflictError) as caught:
        await _ask(pw, **kwargs)
    assert caught.value.code is ErrorCode.IMAGE_NON_COMPLIANT


def _versions(pw: PhotoWorld) -> int:
    return pw.world.count(
        "listing_versions",
        "listing_id IN (SELECT id FROM listings WHERE product_id = %s)",
        [pw.product_id],
    )


def _generations(pw: PhotoWorld) -> int:
    return pw.world.count(
        "job_runs",
        "kind = 'listing_generate' AND listing_id IN "
        "(SELECT id FROM listings WHERE product_id = %s)",
        [pw.product_id],
    )


def _checks(pw: PhotoWorld, image_id: uuid.UUID) -> int:
    return pw.world.count("job_runs", "entity_type = 'photo_match' AND entity_id = %s", [image_id])


async def _keep(pw: PhotoWorld, image_id: uuid.UUID) -> None:
    from app.services.photo_match import keep_photo

    path = f"/api/v1/images/{image_id}/photo-match/keep"
    await keep_photo(pw.world.principal(OPERATOR), str(uuid.uuid4()), path, image_id)


async def _written(pw: PhotoWorld, job_id: uuid.UUID) -> uuid.UUID:
    """Run the generation; it must write a version. The listing's id."""
    await _run(job_id)
    job = pw.job(job_id)
    assert job["status"] == "succeeded", job["error_report_json"]
    listing = pw.world.listing(job["listing_id"])
    assert listing["current_version_id"] is not None
    return uuid.UUID(str(listing["id"]))


async def _warnings(pw: PhotoWorld, slot: str = "main") -> str | None:
    """What the approval gate says of the photo (`photo_match.unresolved`)."""
    from app.repositories.uow import tenant_uow
    from app.services.review import _photo_matches

    async with tenant_uow(pw.tenant) as uow:
        return (await _photo_matches(uow, [pw.images[slot]])).get(pw.images[slot])


async def _clash(pw: PhotoWorld, answers: dict[uuid.UUID, dict[str, Any]], says: Any) -> None:
    """Every photo checked, the Front with an open clash."""
    answers[pw.images["main"]] = says
    for slot in ("main", "secondary", "lifestyle"):
        await _uploaded(pw, slot)
    await _run_checks(pw)
    assert _stored(pw, pw.images["main"])["status"] == "mismatch"


# ---- case 1: the photo failed an image rule, so its clash was never seen ----


async def test_a_blue_front_that_failed_an_image_rule_refuses_magenta(
    pw: PhotoWorld, answers: dict[uuid.UUID, dict[str, Any]]
) -> None:
    front = pw.images["main"]
    answers[front] = {**BLUE_FRONT, "seen_colour": "blue"}
    pw.put_fact("color", seller_fact("Magenta"))
    pw.conn.execute("UPDATE images SET compliance_status = 'failed' WHERE id = %s", [front])
    await _uploaded(pw, "main")
    await _run_checks(pw)
    await _refused(pw)
    assert _stored(pw, front)["status"] == "mismatch"
    assert pw.world.listing_of(pw.product_id) is None  # no listing, no job, nothing written
    assert _generations(pw) == 0 and _versions(pw) == 0


# ---- case 13: the clash appears after the request, before the worker starts ----


async def test_a_clash_found_after_the_request_ends_the_job_with_nothing_spent(
    pw: PhotoWorld, answers: dict[uuid.UUID, dict[str, Any]]
) -> None:
    answers[pw.images["main"]] = BLUE_FRONT
    job_id = await _ask(pw)  # the check is still queued: the request is accepted
    assert await _run_checks(pw) == 3
    await _run(job_id)
    job = pw.job(job_id)
    assert (job["status"], job["error_code"]) == ("failed", "IMAGE_NON_COMPLIANT")
    assert "do not match" in job["error_report_json"]["errors"][0]["message"]
    listing = pw.world.listing(job["listing_id"])
    assert (listing["status"], listing["status_reason"]) == ("failed", "generation_failed")
    assert _versions(pw) == 0
    assert pw.world.count("agent_runs", "job_id = %s", [job_id]) == 0
    assert job["cost_reserved_usd"] in (None, 0)


async def test_the_upload_checks_queue_the_match_of_a_photo_they_failed(
    pw: PhotoWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    from app.repositories.jobs import EnqueueSpec
    from app.repositories.uow import tenant_uow
    from app.services import image_compliance
    from mkos_schemas.enums import JobKind

    monkeypatch.setattr(image_compliance, "get_storage", lambda: pw.store)
    front = pw.images["main"]
    async with tenant_uow(pw.tenant) as uow:
        made = await uow.job_runs.enqueue(
            EnqueueSpec(
                kind=JobKind.IMAGE_COMPLIANCE,
                entity_type="image",
                entity_id=front,
                created_by=None,
                payload={"image_id": str(front)},
            )
        )
        upload = made.job.id
    await _run(upload)
    result = pw.job(upload)["result_json"]
    assert result["compliance_status"] == "failed"  # a 64 x 80 photo breaks the size rule
    assert result["photo_match_job_id"] == _stored(pw, front)["job_id"]


# ---- case 2: another garment ----


async def test_a_photo_of_trousers_in_jackets_is_asked_about_and_the_category_answers_it(
    pw: PhotoWorld, answers: dict[uuid.UUID, dict[str, Any]]
) -> None:
    front = pw.images["main"]
    await _clash(pw, answers, OTHER_GARMENT)
    await _refused(pw)
    assert pw.world.listing_of(pw.product_id) is None and _versions(pw) == 0
    before = _stored(pw, front)
    answers.clear()  # in its right category the photo shows the product
    await seller_patch(pw, {"category": "tshirts"})
    after = _stored(pw, front)
    assert after["status"] == "checking" and after["job_id"] != before["job_id"]
    assert (before["category"], after["category"]) == ("ethnic_wear_kurta_sets", "tshirts")
    await _run_checks(pw)
    assert _stored(pw, front)["status"] == "match"
    assert await _ask(pw)


async def test_correcting_the_name_answers_a_product_clash_when_a_colour_is_typed(
    pw: PhotoWorld, answers: dict[uuid.UUID, dict[str, Any]]
) -> None:
    front = pw.images["main"]
    pw.put_fact("color", seller_fact("Blue"))
    _title(pw, "Denim Jacket")
    await _clash(pw, answers, OTHER_GARMENT)
    await _refused(pw)
    before = _stored(pw, front)
    assert before["question"] == "Is this photo the Blue Denim Jacket?"
    answers.clear()  # the photo shows jeans
    await seller_patch(pw, {"title": "Denim Jeans"})
    after = _stored(pw, front)
    assert after["status"] == "checking" and "question" not in after  # the old one is gone
    assert after["key"] == before["key"] and after["job_id"] != before["job_id"]
    job_id = await _ask(pw)
    await _run_checks(pw)
    assert _stored(pw, front)["status"] == "match" and _checks(pw, front) == 2
    await _written(pw, job_id)


async def test_each_corrected_name_is_checked_once_while_the_question_is_open(
    pw: PhotoWorld, answers: dict[uuid.UUID, dict[str, Any]]
) -> None:
    front, back = pw.images["main"], pw.images["secondary"]
    pw.put_fact("color", seller_fact("Blue"))
    names = ["Denim Jacket", "Denim Coat"]
    _title(pw, names[0])
    await _clash(pw, answers, OTHER_GARMENT)
    for number in range(1, 11):  # to and fro: a name that was wrong before is asked again
        await seller_patch(pw, {"title": names[number % 2]})
        assert _stored(pw, front)["status"] == "checking"
        await _run_checks(pw)
        await _refused(pw)  # still another garment, and the same name is not paid for again
        assert _checks(pw, front) == number + 1
    assert _checks(pw, back) == 1  # its check was a match


async def test_a_name_changed_by_another_path_is_checked_with_the_next_request(
    pw: PhotoWorld, answers: dict[uuid.UUID, dict[str, Any]]
) -> None:
    front = pw.images["main"]
    pw.put_fact("color", seller_fact("Blue"))
    await _clash(pw, answers, OTHER_GARMENT)
    answers.clear()
    _title(pw, "Denim Jeans")
    job_id = await _ask(pw)  # accepted: the question was about the old name
    assert _stored(pw, front)["status"] == "checking"
    await _run_checks(pw)
    await _written(pw, job_id)


async def test_the_check_records_the_title_it_read(
    pw: PhotoWorld, answers: dict[uuid.UUID, dict[str, Any]]
) -> None:
    front = pw.images["main"]
    pw.put_fact("color", seller_fact("Blue"))
    _title(pw, "Denim Jacket")
    answers[front] = OTHER_GARMENT
    await _uploaded(pw, "main")
    await seller_patch(pw, {"title": "Denim Coat"})  # its check has not started: it reads this
    await _run_checks(pw)
    assert _stored(pw, front)["question"] == "Is this photo the Blue Denim Coat?"
    await _refused(pw)
    assert _checks(pw, front) == 1


@pytest.mark.parametrize("stored", ["colour clash", "kept", "match"])
async def test_a_new_name_pays_for_no_check_that_is_not_about_the_product(
    pw: PhotoWorld, answers: dict[uuid.UUID, dict[str, Any]], stored: str
) -> None:
    pw.put_fact("color", seller_fact("Blue"))
    if stored == "match":
        for slot in ("main", "secondary", "lifestyle"):
            await _uploaded(pw, slot)
        await _run_checks(pw)
    else:
        await _clash(pw, answers, BLUE_FRONT if stored == "colour clash" else OTHER_GARMENT)
    if stored == "kept":
        await _keep(pw, pw.images["main"])
    await seller_patch(pw, {"title": "Denim Jeans"})
    if stored == "colour clash":
        await _refused(pw)
    else:
        await _ask(pw)
    photos = ("main", "secondary", "lifestyle")
    assert [_checks(pw, pw.images[slot]) for slot in photos] == [1, 1, 1]


async def test_the_check_records_the_category_it_read(pw: PhotoWorld) -> None:
    front = pw.images["main"]
    await _uploaded(pw, "main")
    # another writer changed the category while the check waited, and queued nothing
    pw.conn.execute("UPDATE products SET category = 'tshirts' WHERE id = %s", [pw.product_id])
    await _run_checks(pw)
    assert _stored(pw, front)["category"] == "tshirts"
    await _uploaded(pw, "main")
    assert _checks(pw, front) == 1  # it was checked in the category it has: nothing is due


async def test_a_check_stored_before_this_rule_is_not_paid_for_again(pw: PhotoWorld) -> None:
    """Its key took the AI's colour and it names no category: it answers until an edit."""
    from app.services.photo_match import match_key

    front = pw.images["main"]
    pw.put_fact("color", photo_fact("navy blue", front))
    pixels = pw.world.scalar("SELECT clean_content_hash FROM images WHERE id = %s", [front])
    old = {
        "status": "mismatch",
        "key": match_key(front, pixels, "navy blue"),
        "source_hash": pixels,
        "colour": "navy blue",
        "product_match": 0.05,
    }
    pw.conn.execute(
        "UPDATE images SET metadata = metadata || jsonb_build_object('photo_match', %s::jsonb) "
        "WHERE id = %s",
        [json.dumps(old), front],
    )
    await _uploaded(pw, "main")
    assert _checks(pw, front) == 0
    await _refused(pw)  # its question is still open
    await seller_patch(pw, {"category": "tshirts"})
    assert _checks(pw, front) == 1 and _stored(pw, front)["status"] == "checking"


async def test_a_check_stored_without_its_title_is_due_only_by_the_edit_of_the_title(
    pw: PhotoWorld, answers: dict[uuid.UUID, dict[str, Any]]
) -> None:
    front = pw.images["main"]
    pw.put_fact("color", seller_fact("Blue"))
    await _clash(pw, answers, OTHER_GARMENT)
    pw.conn.execute(
        "UPDATE images SET metadata = metadata #- '{photo_match,title}' WHERE id = %s", [front]
    )
    _title(pw, "Denim Jacket")
    await _refused(pw)  # nobody knows which name it read: nothing old is paid for twice
    assert _checks(pw, front) == 1
    await seller_patch(pw, {"title": "DENIM  jacket"})  # the same words
    assert _checks(pw, front) == 1
    await seller_patch(pw, {"title": "Denim Jeans"})
    assert _checks(pw, front) == 2 and _stored(pw, front)["status"] == "checking"


# ---- cases 3 to 5: the answers ----


async def test_a_photo_that_agrees_is_written_with_no_question(pw: PhotoWorld) -> None:
    job_id = await _ask(pw)
    await _run_checks(pw)
    await _written(pw, job_id)
    assert await _warnings(pw) is None


async def test_changing_the_colour_answers_the_clash_and_the_same_key_then_writes(
    pw: PhotoWorld, answers: dict[uuid.UUID, dict[str, Any]]
) -> None:
    key = str(uuid.uuid4())
    pw.put_fact("color", seller_fact("Magenta"))
    await _clash(pw, answers, BLUE_FRONT)
    await _refused(pw, key=key)
    await _refused(pw, key=key)  # pressed twice: the same question, still nothing written
    answers.clear()
    await seller_patch(pw, {"attributes": {"color": "Blue"}})
    assert _stored(pw, pw.images["main"])["status"] == "checking"  # the old question is gone
    job_id = await _ask(pw, key=key)
    assert await _ask(pw, key=key) == job_id  # and pressed twice again: one job
    await _run_checks(pw)
    await _written(pw, job_id)
    assert _generations(pw) == 1


async def test_a_kept_photo_is_written_and_never_asked_about_again(
    pw: PhotoWorld, answers: dict[uuid.UUID, dict[str, Any]]
) -> None:
    from app.services.generation import accept_regenerate

    front = pw.images["main"]
    await _clash(pw, answers, BLUE_FRONT)
    await _keep(pw, front)
    listing_id = await _written(pw, await _ask(pw))
    assert await _warnings(pw) == "kept_mismatch"  # the approver sees it was questioned
    path = f"/api/v1/listings/{listing_id}/regenerate"
    stored = await accept_regenerate(
        pw.world.principal(OPERATOR), str(uuid.uuid4()), path, listing_id, None
    )
    await _written(pw, uuid.UUID(stored["job_id"]))
    assert _checks(pw, front) == 1


async def test_nothing_is_filled_from_a_kept_photo_of_another_garment(
    pw: PhotoWorld, answers: dict[uuid.UUID, dict[str, Any]], monkeypatch: pytest.MonkeyPatch
) -> None:
    from app.services import photo_facts
    from app.workers import generation

    seen: list[frozenset[uuid.UUID]] = []
    real = photo_facts.screen

    def spy(*args: Any, **kwargs: Any) -> Any:
        seen.append(kwargs["other_product"])
        return real(*args, **kwargs)

    monkeypatch.setattr(generation, "screen", spy)
    await _clash(pw, answers, OTHER_GARMENT)
    await _keep(pw, pw.images["main"])
    await _written(pw, await _ask(pw))
    assert seen == [frozenset({pw.images["main"]})]


# ---- case 6: the check never stops the writing because it is broken ----


async def test_a_slow_check_is_waited_for_then_the_listing_is_written(pw: PhotoWorld) -> None:
    listing_id = await _written(pw, await _ask(pw))  # nobody ran the checks
    assert await _warnings(pw) == "checking"
    assert (await approve(pw, listing_id)).http_status == 200


@pytest.mark.parametrize("said", ["mismatch", "match"])
async def test_a_check_that_ends_during_the_wait_is_heard(
    pw: PhotoWorld,
    answers: dict[uuid.UUID, dict[str, Any]],
    monkeypatch: pytest.MonkeyPatch,
    said: str,
) -> None:
    from app.workers import photo_wait

    monkeypatch.setattr(photo_wait, "WAIT_LIMIT_S", 20.0)
    if said == "mismatch":
        answers[pw.images["main"]] = BLUE_FRONT
    job_id = await _ask(pw)
    writing = asyncio.create_task(_run(job_id))
    for _ in range(100):  # the start of the job, however busy the machine is
        if pw.job(job_id)["status"] == "running":
            break
        await asyncio.sleep(0.05)
    await asyncio.sleep(0.3)
    assert not writing.done() and pw.job(job_id)["status"] == "running"
    assert pw.job(job_id)["cost_reserved_usd"] in (None, 0)  # nothing is held while it waits
    await _run_checks(pw)
    await writing
    assert pw.job(job_id)["status"] == ("failed" if said == "mismatch" else "succeeded")


async def test_a_check_with_no_answer_or_no_budget_is_written_with_a_warning(
    pw: PhotoWorld, answers: dict[uuid.UUID, dict[str, Any]], monkeypatch: pytest.MonkeyPatch
) -> None:
    from app.workers import budget

    front = pw.images["main"]
    answers[front] = {"status": "failed", "verdict": None}
    job_id = await _ask(pw)
    await _run_checks(pw)
    await _written(pw, job_id)
    assert await _warnings(pw) == "unchecked"
    pw.put_fact("color", seller_fact("Mustard Yellow"))  # a new check, now out of budget
    real = budget.reserve

    async def refuse(*_a: Any, **_kw: Any) -> bool:
        raise budget.BudgetRefused("tenant")

    job_id = await _ask(pw, marketplace="flipkart")
    monkeypatch.setattr(budget, "reserve", refuse)
    await _run_checks(pw)
    monkeypatch.setattr(budget, "reserve", real)
    assert _stored(pw, front)["retry"] is True
    await _written(pw, job_id)
    assert await _warnings(pw) == "unchecked"


async def test_switched_off_an_old_clash_stops_nothing(
    pw: PhotoWorld, answers: dict[uuid.UUID, dict[str, Any]], monkeypatch: pytest.MonkeyPatch
) -> None:
    await _clash(pw, answers, BLUE_FRONT)
    _switch(monkeypatch, on=False)  # the product read hides the question too
    await _written(pw, await _ask(pw))


# ---- case 7: another view ----


async def test_a_wrong_back_is_written_and_stops_the_approval_only(
    pw: PhotoWorld, answers: dict[uuid.UUID, dict[str, Any]]
) -> None:
    answers[pw.images["secondary"]] = OTHER_GARMENT
    job_id = await _ask(pw)
    await _run_checks(pw)
    listing_id = await _written(pw, job_id)
    refused = await approve(pw, listing_id)
    assert refused.http_status == 422 and refused.error is not None
    assert refused.error.error_code is ErrorCode.IMAGE_NON_COMPLIANT


# ---- case 8: the colour is in the name ----


async def test_the_colour_in_the_name_is_checked_and_the_ais_own_reading_never_is(
    pw: PhotoWorld, answers: dict[uuid.UUID, dict[str, Any]]
) -> None:
    front = pw.images["main"]
    pw.conn.execute(
        "UPDATE products SET title = 'Magenta Cotton Kurta', attributes = attributes - 'color' "
        "WHERE id = %s",
        [pw.product_id],
    )
    await _clash(pw, answers, BLUE_FRONT)
    assert _stored(pw, front)["colour"] == "magenta"
    # the upload read takes the colour from this same photo: it answers nothing
    pw.put_fact("color", photo_fact("navy blue", front))
    await _refused(pw)
    assert _checks(pw, front) == 1
    pw.conn.execute(
        "UPDATE products SET title = 'Magenta and Navy Cotton Kurta' WHERE id = %s",
        [pw.product_id],
    )
    answers.clear()
    await _ask(pw)  # two colours name none: the photo is checked for the product only
    assert _stored(pw, front)["colour"] is None and _checks(pw, front) == 2


# ---- case 9: a family with colourways ----


async def test_a_colourways_front_stops_the_family_and_a_shared_photo_has_no_colour(
    pw: PhotoWorld, answers: dict[uuid.UUID, dict[str, Any]]
) -> None:
    style = pw.world.product("acme", "KURTA-FAM-01")
    family = dataclasses.replace(pw, product_id=style, images={})
    colourways = pw.conn.execute(
        "SELECT id FROM product_colourways WHERE style_product_id = %s AND deleted_at IS NULL "
        "ORDER BY position",
        [style],
    ).fetchall()
    for number, (colourway,) in enumerate(colourways):
        image_id = family.images[f"front{number}"] = family.add_image("main")
        pw.conn.execute("UPDATE images SET colourway_id = %s WHERE id = %s", [colourway, image_id])
    family.images["shared"] = family.add_image("secondary")
    answers[family.images["front1"]] = BLUE_FRONT
    versions = _versions(family)
    job_id = await _ask(family)
    assert await _run_checks(family) == len(colourways) + 1
    assert _stored(pw, family.images["shared"])["colour"] is None
    assert _stored(pw, family.images["front0"])["colour"] is not None
    await _run(job_id)
    assert pw.job(job_id)["error_code"] == "IMAGE_NON_COMPLIANT"
    assert _versions(family) == versions


# ---- case 10: a bulk run ----


async def test_a_bulk_run_of_three_writes_two_and_says_why_the_third_failed(
    pw: PhotoWorld, answers: dict[uuid.UUID, dict[str, Any]], monkeypatch: pytest.MonkeyPatch
) -> None:
    from app.core.config import get_settings
    from app.services.bulk_draft.request import accept_selection_draft

    monkeypatch.setenv("LISTING_HEALTH_ENABLED", "on")
    get_settings.cache_clear()
    items = [pw]
    for _ in range(2):
        sku = await new_product(pw.world)
        item = dataclasses.replace(pw, product_id=pw.world.product("acme", sku), images={})
        item.images["back"] = item.add_image("secondary")
        item.images["main"] = item.add_image("main")
        items.append(item)
    answers[items[1].images["main"]] = BLUE_FRONT
    stored = await accept_selection_draft(
        pw.world.principal(OPERATOR),
        str(uuid.uuid4()),
        "/api/v1/listings/generate/batch",
        [item.product_id for item in items],
        ["amazon"],
        b"{}",
    )
    await _run(uuid.UUID(stored["job_id"]))
    order = pw.conn.execute(
        "SELECT i.slot FROM procrastinate_jobs q JOIN job_runs j ON j.queue_job_id = q.id::text "
        "JOIN images i ON i.id = j.entity_id WHERE j.entity_type = 'photo_match' "
        "ORDER BY q.priority DESC, q.id"
    ).fetchall()
    assert [slot for (slot,) in order[:3]] == ["main"] * 3  # every Front of the chunk first
    assert "main" not in [slot for (slot,) in order[3:]]
    for item in items:
        await _run_checks(item)
    batch = uuid.UUID(stored["batch_id"])
    for (job_id,) in pw.conn.execute(
        "SELECT id FROM job_runs WHERE batch_id = %s AND kind = 'listing_generate'", [batch]
    ).fetchall():
        await _run(job_id)
    rows = pw.conn.execute(
        "SELECT product_id, state, error_code, message FROM batch_items WHERE batch_id = %s",
        [batch],
    ).fetchall()
    ended = {row[0]: row[1:] for row in rows}
    assert ended[items[0].product_id][0] == ended[items[2].product_id][0] == "drafted"
    assert ended[items[1].product_id] == (
        "failed",
        "IMAGE_NON_COMPLIANT",
        "The photo and the product's details do not match.",
    )


# ---- case 11: two marketplaces at once ----


async def test_two_marketplaces_asked_at_once_share_one_check_and_one_question(
    pw: PhotoWorld, answers: dict[uuid.UUID, dict[str, Any]]
) -> None:
    front = pw.images["main"]
    answers[front] = BLUE_FRONT
    first = await asyncio.gather(_ask(pw), _ask(pw, marketplace="flipkart"))
    assert _checks(pw, front) == 1
    await _run_checks(pw)
    for job_id in first:
        await _run(job_id)
        assert pw.job(job_id)["error_code"] == "IMAGE_NON_COMPLIANT"
    for listing in ("amazon", "flipkart"):  # as if neither had been asked for yet
        found = pw.world.listing_of(pw.product_id, listing)
        assert found is not None
        set_status(pw.world, found, "created")
    both = await asyncio.gather(_ask(pw), _ask(pw, marketplace="flipkart"), return_exceptions=True)
    assert [getattr(e, "code", None) for e in both] == [ErrorCode.IMAGE_NON_COMPLIANT] * 2
    await _keep(pw, front)
    for job_id in await asyncio.gather(_ask(pw), _ask(pw, marketplace="flipkart")):
        await _written(pw, job_id)
    assert _checks(pw, front) == 1


# ---- case 12: writing again ----


async def test_a_regenerate_a_section_and_a_reject_that_rewrites_are_refused_too(
    pw: PhotoWorld, answers: dict[uuid.UUID, dict[str, Any]]
) -> None:
    from app.services.generation import accept_regenerate
    from app.services.review import ReviewItem, accept_review

    front = pw.images["main"]
    job_id = await _ask(pw)
    await _run_checks(pw)
    listing_id = await _written(pw, job_id)
    before = pw.world.listing(listing_id)
    answers[front] = BLUE_FRONT
    pw.put_fact("color", seller_fact("Mustard Yellow"))  # by a path that queued no check
    path = f"/api/v1/listings/{listing_id}/regenerate"

    async def again(sections: tuple[Any, ...] = ()) -> None:
        with pytest.raises(ConflictError) as caught:
            await accept_regenerate(
                pw.world.principal(OPERATOR), str(uuid.uuid4()), path, listing_id, None, sections
            )
        assert caught.value.code is ErrorCode.IMAGE_NON_COMPLIANT

    async def reject(*, regenerate: bool) -> dict[str, Any]:
        item = ReviewItem(
            listing_id,
            before["current_version_id"],
            "reject",
            reason_code="other",
            feedback="Write it again",
            regenerate=regenerate,
        )
        body = await accept_review(
            pw.world.principal(REVIEWER), str(uuid.uuid4()), "/api/v1/listings/approve", b"", [item]
        )
        return dict(body["items"][0])

    await _uploaded(pw, "main")
    await _run_checks(pw)
    await again()
    await again(("title",))
    refused = await reject(regenerate=True)
    assert refused["http_status"] == 409
    assert refused["error"]["error_code"] == "IMAGE_NON_COMPLIANT"
    assert "do not match" in refused["error"]["errors"][0]["message"]
    assert pw.world.listing(listing_id)["status"] == before["status"]
    assert _generations(pw) == 1
    assert (await reject(regenerate=False))["http_status"] == 200  # a plain reject is allowed


async def test_a_refused_request_leaves_the_due_checks_queued(
    pw: PhotoWorld, answers: dict[uuid.UUID, dict[str, Any]]
) -> None:
    await _uploaded(pw, "main")
    answers[pw.images["main"]] = BLUE_FRONT
    await _run_checks(pw)
    assert _stored(pw, pw.images["secondary"]) == {}
    await _refused(pw)
    assert _stored(pw, pw.images["secondary"])["status"] == "checking"
    assert _checks(pw, pw.images["secondary"]) == 1


async def test_a_listing_ended_by_a_clash_is_written_again_after_the_answer(
    pw: PhotoWorld, answers: dict[uuid.UUID, dict[str, Any]]
) -> None:
    from app.services.generation import accept_regenerate

    answers[pw.images["main"]] = BLUE_FRONT
    job_id = await _ask(pw)
    await _run_checks(pw)
    await _run(job_id)
    listing_id = pw.job(job_id)["listing_id"]
    await _keep(pw, pw.images["main"])
    path = f"/api/v1/listings/{listing_id}/regenerate"
    stored = await accept_regenerate(
        pw.world.principal(OPERATOR), str(uuid.uuid4()), path, listing_id, None
    )
    await _written(pw, uuid.UUID(stored["job_id"]))


# ---- case 14: the photo changes while its check runs ----


async def test_a_front_replaced_or_deleted_during_its_check(
    pw: PhotoWorld, answers: dict[uuid.UUID, dict[str, Any]]
) -> None:
    front = pw.images["main"]
    answers[front] = BLUE_FRONT
    job_id = await _ask(pw)
    pw.conn.execute(
        "UPDATE images SET clean_content_hash = %s WHERE id = %s", ["e" * 64, front]
    )  # other pixels: the running check is about a photo that is gone
    await _run_checks(pw)
    assert _checks(pw, front) == 1
    listing_id = await _written(pw, job_id)  # the worker queued the new photo's own check
    assert _checks(pw, front) == 2 and _stored(pw, front)["status"] == "checking"
    set_status(pw.world, listing_id, "created")
    await _run_checks(pw)
    await _refused(pw)
    pw.conn.execute("UPDATE images SET deleted_at = now() WHERE id = %s", [front])
    await _ask(pw)  # no Front: the other photos decide, and they agree
