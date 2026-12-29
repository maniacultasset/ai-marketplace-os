"""Paid once: the answer of the check before the save moves to the product the save makes, over the
real create route and the real jobs. A changed colour, type or photo is one new check, and an
answer the seller gave on the form stays given."""

from __future__ import annotations

import uuid
from collections.abc import Callable
from typing import Any

import httpx
import mkos_pipeline
import pytest

from .conftest import LOCAL_HOSTS
from .images_support import headers, images_db, run_image_job
from .jobs_support import JobWorld, as_member, count
from .photo_draft_support import URL, ask, blue_jeans, body_of, put_photo, storage, switch

__all__ = ["images_db", "storage"]
pytestmark = pytest.mark.allow_hosts(LOCAL_HOSTS)
ASKING = "Jeans [photo-mismatch]"


CALLS: list[Any] = []


def _asked() -> list[Any]:
    """Every request the stub model got in this test (the stub itself keeps only the last)."""
    return CALLS


@pytest.fixture(autouse=True)
def _on(images_db: JobWorld, monkeypatch: pytest.MonkeyPatch) -> None:
    switch(monkeypatch, on=True)
    CALLS[:] = []
    real = mkos_pipeline.photo_match

    async def counted(request: Any, credentials: Any) -> Any:
        CALLS.append(request)
        return await real(request, credentials)

    monkeypatch.setattr(mkos_pipeline, "photo_match", counted)


def _judged(monkeypatch: pytest.MonkeyPatch, change: Callable[[Any], dict[str, Any]]) -> None:
    """The stub's answer, still counted, with what a model would see in its place."""
    counted = mkos_pipeline.photo_match

    async def see(request: Any, credentials: Any) -> Any:
        return (await counted(request, credentials)).model_copy(update=change(request))

    monkeypatch.setattr(mkos_pipeline, "photo_match", see)


def _another_product(monkeypatch: pytest.MonkeyPatch, unless: str | None = None) -> None:
    """A photo of another product, unless the name says the word."""

    def change(request: Any) -> dict[str, Any]:
        if unless is not None and unless in request.title:
            return {}
        return {"verdict": "mismatch", "product_match": 0.05}

    _judged(monkeypatch, change)


def _own_words_on(monkeypatch: pytest.MonkeyPatch, jw: JobWorld) -> None:
    """The brand may use its own words for a type."""
    from app.core.config import get_settings

    monkeypatch.setenv("NEW_CATEGORIES_ENABLED", "pilot")
    monkeypatch.setenv("V2_PILOT_TENANT_IDS", str(jw.tenant("acme")))
    get_settings.cache_clear()


async def _patch(api: httpx.AsyncClient, jw: JobWorld, photo: Any, changes: dict[str, Any]) -> None:
    url = f"/api/v1/products/{photo.product_id}"
    read = await api.get(url, headers=as_member(jw, "operator@acme.test"))
    edited = await api.patch(
        url, json=changes, headers={**headers(jw), "If-Match": read.headers["ETag"]}
    )
    assert edited.status_code == 200, edited.text


async def _draft(api: httpx.AsyncClient, jw: JobWorld, photo: Any, **changed: Any) -> str:
    asked = await ask(api, jw, body_of(photo, **changed))
    assert asked.status_code == 202, asked.text
    check = str(asked.json()["check_id"])
    await run_image_job(uuid.UUID(check), max_runs=3)
    return check


async def _create(
    api: httpx.AsyncClient,
    jw: JobWorld,
    photo: Any,
    *,
    title: str = "Slim jeans",
    category: str = "jeans",
    colour: str | None = "Magenta",
    kept: str | None = None,
    words: str | None = None,
    email: str = "operator@acme.test",
) -> httpx.Response:
    body: dict[str, Any] = {
        "id": str(photo.product_id),
        "sku": f"JEANS-{photo.product_id.hex[:8]}",
        "title": title,
        "category": category,
        "attributes": {} if colour is None else {"color": colour},
        "image_uploads": [{"storage_key": photo.key, "slot": "main"}],
    }
    if kept is not None:
        body["kept_photo_check"] = kept
    if words is not None:
        body["product_type"] = words
    return await api.post("/api/v1/products", json=body, headers=headers(jw, email))


async def _run_photo_jobs(jw: JobWorld) -> None:
    """Every queued job about a photo, as the worker would: the photo's own check, then the match."""
    for _ in range(4):
        rows = jw.conn.execute(
            "SELECT id FROM job_runs WHERE kind = 'image_compliance' AND status = 'queued' "
            "ORDER BY queued_at"
        ).fetchall()
        if not rows:
            return
        for (job,) in rows:
            await run_image_job(job, max_runs=3)


async def _save(api: httpx.AsyncClient, jw: JobWorld, photo: Any, **changed: Any) -> dict[str, Any]:
    """The product saved with its photo, the photo's jobs run, and what the product page reads."""
    created = await _create(api, jw, photo, **changed)
    assert created.status_code == 201, created.text
    await _run_photo_jobs(jw)
    return await _match(api, jw, photo)


async def _match(api: httpx.AsyncClient, jw: JobWorld, photo: Any) -> dict[str, Any]:
    read = await api.get(
        f"/api/v1/products/{photo.product_id}", headers=as_member(jw, "operator@acme.test")
    )
    assert read.status_code == 200, read.text
    (image,) = read.json()["image_details"]
    assert image["image_id"] == str(photo.image_id)
    return dict(image["photo_match"] or {})


async def test_the_answer_moves_to_the_saved_product(
    images_db: JobWorld, api: httpx.AsyncClient, storage: Any
) -> None:
    photo = put_photo(images_db, storage)
    await _draft(api, images_db, photo, title=ASKING)
    assert len(_asked()) == 1
    # the colour in other letters is the same colour
    match = await _save(api, images_db, photo, title=ASKING, colour="magenta")
    assert (match["status"], match["seen_colour"], match["kept"]) == ("mismatch", "red", False)
    assert match["question"]
    assert len(_asked()) == 1, "the same photo, colour and type were paid for twice"
    assert count(images_db.conn, "SELECT count(*) FROM agent_runs") == 1
    # nor does writing the listing ask again
    refused = await api.post(
        "/api/v1/listings/generate",
        json={"product_ids": [str(photo.product_id)], "marketplaces": ["amazon"]},
        headers=headers(images_db),
    )
    assert refused.status_code == 422, refused.text  # Write waits for the answer
    await _run_photo_jobs(images_db)
    assert len(_asked()) == 1


@pytest.mark.parametrize(
    "changed", [{"colour": "Blue"}, {"category": "jackets"}], ids=["colour", "type"]
)
async def test_a_changed_colour_or_type_is_one_new_check(
    images_db: JobWorld, api: httpx.AsyncClient, storage: Any, changed: dict[str, Any]
) -> None:
    photo = put_photo(images_db, storage)
    await _draft(api, images_db, photo, title=ASKING)
    match = await _save(api, images_db, photo, **changed)
    assert match["status"] == "match" and len(_asked()) == 2


async def test_a_check_still_running_at_the_save_is_waited_for(
    images_db: JobWorld, api: httpx.AsyncClient, storage: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The product is saved while the model looks: the product's own check takes that answer."""
    photo = put_photo(images_db, storage)
    real = mkos_pipeline.photo_match
    saved: list[int] = []

    async def slow(request: Any, credentials: Any) -> Any:
        if not saved:
            saved.append((await _create(api, images_db, photo, title=ASKING)).status_code)
            image = images_db.conn.execute(
                "SELECT id FROM job_runs WHERE entity_type = 'image' AND entity_id = %s",
                [photo.image_id],
            ).fetchone()
            assert image is not None
            await run_image_job(image[0])
        return await real(request, credentials)

    monkeypatch.setattr(mkos_pipeline, "photo_match", slow)
    await _draft(api, images_db, photo, title=ASKING)
    assert saved == [201]
    assert (await _match(api, images_db, photo))["status"] == "checking"
    await _run_photo_jobs(images_db)
    assert (await _match(api, images_db, photo))["status"] == "mismatch"
    assert len(_asked()) == 1
    assert count(images_db.conn, "SELECT count(*) FROM agent_runs") == 1


async def test_a_check_queued_at_the_save_ends_with_no_call(
    images_db: JobWorld, api: httpx.AsyncClient, storage: Any
) -> None:
    photo = put_photo(images_db, storage)
    asked = await ask(api, images_db, body_of(photo, title=ASKING))
    assert asked.status_code == 202
    match = await _save(api, images_db, photo, title=ASKING)
    assert match["status"] == "mismatch" and len(_asked()) == 1


async def test_a_failed_check_leaves_the_products_own(
    images_db: JobWorld, api: httpx.AsyncClient, storage: Any
) -> None:
    photo = put_photo(images_db, storage)
    await _draft(api, images_db, photo, title="Jeans [photo-boom]")
    before = len(_asked())
    match = await _save(api, images_db, photo, title=ASKING)
    assert match["status"] == "mismatch" and len(_asked()) == before + 1


# ---- the seller's answer on the form ----


async def test_a_photo_kept_on_the_form_stays_kept(
    images_db: JobWorld, api: httpx.AsyncClient, storage: Any
) -> None:
    photo = put_photo(images_db, storage)
    check = await _draft(api, images_db, photo, title=ASKING)
    # a new name after the keep changes nothing
    match = await _save(api, images_db, photo, title="Slim jeans, washed", kept=check)
    assert match["status"] == "mismatch" and match["kept"] is True
    assert match["kept_by_user_id"] and match["kept_at"]
    assert len(_asked()) == 1
    audit = images_db.conn.execute(
        "SELECT actor_user_id, reason FROM audit_log "
        "WHERE action = 'image.photo_match_kept' AND entity_id = %s",
        [photo.image_id],
    ).fetchall()
    assert [str(user) for user, _reason in audit] == [match["kept_by_user_id"]]
    assert audit[0][1] == "photo match mismatch"
    written = await api.post(
        "/api/v1/listings/generate",
        json={"product_ids": [str(photo.product_id)], "marketplaces": ["amazon"]},
        headers=headers(images_db),
    )
    assert "IMAGE_NON_COMPLIANT" not in written.text


@pytest.mark.parametrize("second", ["finished", "queued", "agrees"])
async def test_a_keep_stands_when_the_new_name_was_checked_too(
    images_db: JobWorld,
    api: httpx.AsyncClient,
    storage: Any,
    monkeypatch: pytest.MonkeyPatch,
    second: str,
) -> None:
    """The product is in question, so a new name is a second check: the keep of the first holds."""
    _another_product(monkeypatch, unless="agrees" if second == "agrees" else None)
    photo = put_photo(images_db, storage)
    check = await _draft(api, images_db, photo, title="Denim one")
    title = "Slim jeans that agrees" if second == "agrees" else "Slim jeans"
    if second == "queued":
        asked = await ask(api, images_db, body_of(photo, title=title))
        assert asked.status_code == 202 and asked.json()["check_id"] != check
    else:
        assert await _draft(api, images_db, photo, title=title) != check
    match = await _save(api, images_db, photo, title=title, kept=check)
    kept = images_db.conn.execute(
        "SELECT count(*) FROM audit_log WHERE action = 'image.photo_match_kept'"
    ).fetchone()
    assert kept == (1,)
    if second == "agrees":  # the newest answer has no question left
        assert (match["status"], match["kept"]) == ("match", False)
    else:
        assert (match["status"], match["kept"]) == ("mismatch", True)
        assert match["kept_by_user_id"] and match["kept_at"]
    assert len(_asked()) == (1 if second == "queued" else 2)
    written = await api.post(
        "/api/v1/listings/generate",
        json={"product_ids": [str(photo.product_id)], "marketplaces": ["amazon"]},
        headers=headers(images_db),
    )
    assert "IMAGE_NON_COMPLIANT" not in written.text


async def test_a_keep_is_not_carried_to_another_colour(
    images_db: JobWorld, api: httpx.AsyncClient, storage: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Both colours were checked on the form and one was kept: the other asks on the product."""
    _another_product(monkeypatch)
    photo = put_photo(images_db, storage)
    await _draft(api, images_db, photo, colour="Blue")
    check = await _draft(api, images_db, photo)
    assert (await _save(api, images_db, photo, kept=check))["kept"] is True
    await _patch(api, images_db, photo, {"attributes": {"color": "Blue"}})
    match = await _match(api, images_db, photo)
    assert (match["colour"], match["status"], match["kept"]) == ("Blue", "mismatch", False)
    assert len(_asked()) == 2


# ---- no colour chosen ----


async def test_an_answer_with_no_colour_moves_and_is_paid_once(
    images_db: JobWorld, api: httpx.AsyncClient, storage: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    _judged(monkeypatch, blue_jeans)
    photo = put_photo(images_db, storage)
    check = await _draft(api, images_db, photo, category="jackets", colour=None)
    match = await _save(api, images_db, photo, category="jackets", colour=None, kept=check)
    assert (match["status"], match["colour"], match["kept"]) == ("mismatch", None, True)
    assert len(_asked()) == 1


async def test_a_colour_the_name_says_is_checked_and_paid_once(
    images_db: JobWorld, api: httpx.AsyncClient, storage: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    _judged(monkeypatch, blue_jeans)
    photo = put_photo(images_db, storage)
    await _draft(api, images_db, photo, title="Magenta slim jeans", colour=None)
    match = await _save(api, images_db, photo, title="Magenta slim jeans", colour=None)
    assert (match["status"], match["colour"]) == ("mismatch", "magenta")
    assert [r.colour for r in _asked()] == ["magenta"]


async def test_a_colour_the_name_says_at_the_save_is_still_checked(
    images_db: JobWorld, api: httpx.AsyncClient, storage: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The name gained a colour after the check: the answer about the product alone is not one."""
    _judged(monkeypatch, blue_jeans)
    photo = put_photo(images_db, storage)
    await _draft(api, images_db, photo, colour=None)
    match = await _save(api, images_db, photo, title="Magenta slim jeans", colour=None)
    assert [r.colour for r in _asked()] == [None, "magenta"]
    assert (match["status"], match["colour"], match["colour_match"]) == (
        "mismatch",
        "magenta",
        0.04,
    )


@pytest.mark.parametrize("second", ["finished", "queued", "never asked"])
@pytest.mark.parametrize(("colour", "stays"), [("Blue", True), ("Magenta", False)])
async def test_a_product_kept_before_a_colour_was_chosen(
    images_db: JobWorld,
    api: httpx.AsyncClient,
    storage: Any,
    monkeypatch: pytest.MonkeyPatch,
    second: str,
    colour: str,
    stays: bool,
) -> None:
    """The photo of blue jeans was kept as a jacket. In blue nothing new is asked; in magenta the
    colour is a question nobody answered, so the photo is not kept by the older answer."""
    _judged(monkeypatch, blue_jeans)
    photo = put_photo(images_db, storage)
    kept = await _draft(api, images_db, photo, category="jackets", colour=None)
    if second == "finished":
        await _draft(api, images_db, photo, category="jackets", colour=colour)
    elif second == "queued":
        asked = await ask(api, images_db, body_of(photo, category="jackets", colour=colour))
        assert asked.status_code == 202
    match = await _save(api, images_db, photo, category="jackets", colour=colour, kept=kept)
    assert (match["status"], match["colour"], match["kept"]) == ("mismatch", colour, stays)
    assert bool(match["kept_by_user_id"]) is bool(match["kept_at"]) is stays
    assert [r.colour for r in _asked()] == [None, colour]


# ---- the seller's own words for the type ----

OWN = {"category": "other_clothing", "colour": "Blue", "title": "Classic denim"}


async def test_own_words_are_what_the_photo_is_checked_to_be(
    images_db: JobWorld, api: httpx.AsyncClient, storage: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Blue jeans typed as a jacket, in the right colour and with a name that says neither: it asks.
    The words corrected are one new check, and the save pays for nothing more."""
    _own_words_on(monkeypatch, images_db)
    _judged(monkeypatch, blue_jeans)
    photo = put_photo(images_db, storage)
    check = await _draft(api, images_db, photo, **OWN, product_type="Jacket")
    assert [r.category for r in _asked()] == ["jacket"]
    read = await api.get(f"{URL}/{check}", headers=as_member(images_db, "operator@acme.test"))
    asks = read.json()["photo_match"]
    assert (asks["status"], asks["product_match"]) == ("mismatch", 0.05)
    # the same words in other letters are the same type
    again = await ask(api, images_db, body_of(photo, **OWN, product_type="jacket"))
    assert again.status_code == 200 and again.json()["check_id"] == check
    assert await _draft(api, images_db, photo, **OWN, product_type="Jeans") != check
    assert [r.category for r in _asked()] == ["jacket", "jeans"]
    # a keep of the jacket question is not one of the jeans
    match = await _save(api, images_db, photo, **OWN, words="jeans", kept=check)
    assert (match["status"], match["kept"]) == ("match", False)
    assert len(_asked()) == 2, "the saved product paid for the same words again"


async def test_a_keep_under_own_words_stays(
    images_db: JobWorld, api: httpx.AsyncClient, storage: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    _own_words_on(monkeypatch, images_db)
    _judged(monkeypatch, blue_jeans)
    photo = put_photo(images_db, storage)
    check = await _draft(api, images_db, photo, **OWN, product_type="jacket")
    match = await _save(api, images_db, photo, **OWN, words="Jacket", kept=check)
    assert (match["status"], match["kept"]) == ("mismatch", True) and len(_asked()) == 1


async def test_the_products_own_check_reads_the_own_words_too(
    images_db: JobWorld, api: httpx.AsyncClient, storage: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """No check on the form: the last guard asks, and corrected words are one new check."""
    _own_words_on(monkeypatch, images_db)
    _judged(monkeypatch, blue_jeans)
    photo = put_photo(images_db, storage)
    match = await _save(api, images_db, photo, **OWN, words="jacket")
    assert match["status"] == "mismatch" and [r.category for r in _asked()] == ["jacket"]
    await _patch(api, images_db, photo, {"product_type": "jeans"})
    await _run_photo_jobs(images_db)
    assert (await _match(api, images_db, photo))["status"] == "match"
    assert [r.category for r in _asked()] == ["jacket", "jeans"]


async def test_a_check_stored_before_the_own_words_were_read_is_not_paid_for_again(
    images_db: JobWorld, api: httpx.AsyncClient, storage: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    _own_words_on(monkeypatch, images_db)
    _judged(monkeypatch, blue_jeans)
    photo = put_photo(images_db, storage)
    await _save(api, images_db, photo, **OWN, words="jeans")
    images_db.conn.execute(
        "UPDATE images SET metadata = jsonb_set(metadata, '{photo_match,category}', "
        "'\"other_clothing\"') WHERE id = %s",
        [photo.image_id],
    )
    await _patch(api, images_db, photo, {"attributes": {"color": "blue"}, "title": "Old denim"})
    await _run_photo_jobs(images_db)
    assert len(_asked()) == 1
    await _patch(api, images_db, photo, {"product_type": "jacket"})  # an edit is a new check
    await _run_photo_jobs(images_db)
    assert [r.category for r in _asked()] == ["jeans", "jacket"]


@pytest.mark.parametrize("which", ["colour", "photo", "tenant", "unknown", "match", "own check"])
async def test_a_keep_of_another_question_is_not_taken(
    images_db: JobWorld, api: httpx.AsyncClient, storage: Any, which: str
) -> None:
    """The save goes through, and the question stays open."""
    photo = put_photo(images_db, storage)
    if which == "colour":
        check = await _draft(api, images_db, photo, title=ASKING, colour="Blue")
    elif which == "photo":
        check = await _draft(api, images_db, put_photo(images_db, storage), title=ASKING)
    elif which == "match":  # nothing was asked
        check = await _draft(api, images_db, photo)
    elif which == "tenant":
        theirs = put_photo(images_db, storage, "bharat")
        asked = await ask(
            api, images_db, body_of(theirs, title=ASKING), email="operator@bharat.test"
        )
        check = str(asked.json()["check_id"])
        await run_image_job(uuid.UUID(check))
    elif which == "own check":
        saved = put_photo(images_db, storage)
        await _save(api, images_db, saved, title=ASKING)
        row = images_db.conn.execute(
            "SELECT id FROM job_runs WHERE entity_type = 'photo_match' AND entity_id = %s",
            [saved.image_id],
        ).fetchone()
        assert row is not None
        check = str(row[0])
    else:
        check = str(uuid.uuid4())
    match = await _save(api, images_db, photo, title=ASKING, kept=check)
    assert match["kept"] is False
    assert (
        count(
            images_db.conn,
            "SELECT count(*) FROM audit_log WHERE action = 'image.photo_match_kept'",
        )
        == 0
    )


async def test_another_brand_never_gets_the_answer(
    images_db: JobWorld, api: httpx.AsyncClient, storage: Any
) -> None:
    """The same file, colour and type at another brand is its own check."""
    from .images_support import picture

    data = picture(1200, 1200)
    ours = put_photo(images_db, storage, data=data)
    await _draft(api, images_db, ours, title=ASKING)
    theirs = put_photo(images_db, storage, "bharat", data=data)
    created = await _create(api, images_db, theirs, title=ASKING, email="operator@bharat.test")
    assert created.status_code == 201, created.text
    await _run_photo_jobs(images_db)
    assert len(_asked()) == 2
    assert {str(r.tenant_id) for r in _asked()} == {
        str(images_db.tenant("acme")),
        str(images_db.tenant("bharat")),
    }
