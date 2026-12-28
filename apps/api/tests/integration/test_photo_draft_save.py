"""Paid once: the answer of the check before the save moves to the product the save makes, over the
real create route and the real jobs. A changed colour, type or photo is one new check, and an
answer the seller gave on the form stays given."""

from __future__ import annotations

import uuid
from typing import Any

import httpx
import mkos_pipeline
import pytest

from .conftest import LOCAL_HOSTS
from .images_support import headers, images_db, run_image_job
from .jobs_support import JobWorld, as_member, count
from .photo_draft_support import ask, body_of, put_photo, storage, switch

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
    colour: str = "Magenta",
    kept: str | None = None,
    email: str = "operator@acme.test",
) -> httpx.Response:
    body: dict[str, Any] = {
        "id": str(photo.product_id),
        "sku": f"JEANS-{photo.product_id.hex[:8]}",
        "title": title,
        "category": category,
        "attributes": {"color": colour},
        "image_uploads": [{"storage_key": photo.key, "slot": "main"}],
    }
    if kept is not None:
        body["kept_photo_check"] = kept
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
