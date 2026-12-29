"""The photo check before a product is saved: `POST /catalog/photo-checks` and its read, as app_rw
over HTTP. What is asked, what is reused, and what is refused with nothing spent."""

from __future__ import annotations

import asyncio
import uuid
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any

import httpx
import pytest

from . import factories as f
from .conftest import LOCAL_HOSTS
from .images_support import headers, images_db, product
from .jobs_support import JobWorld, as_member, bad_token, count, job_row
from .photo_draft_support import URL, ask, body_of, code, drafts, put_photo, storage, switch

__all__ = ["images_db", "storage"]
pytestmark = pytest.mark.allow_hosts(LOCAL_HOSTS)
OFF = {"check_id": None, "status": "unavailable", "photo_match": None}


@pytest.fixture(autouse=True)
def _on(images_db: JobWorld, monkeypatch: pytest.MonkeyPatch) -> None:
    switch(monkeypatch, on=True)


async def _read(
    api: httpx.AsyncClient, jw: JobWorld, check_id: Any, email: str = "reviewer@acme.test"
) -> httpx.Response:
    return await api.get(f"{URL}/{check_id}", headers=as_member(jw, email))


# ---- the ask ----


@pytest.mark.endpoint("catalog_photo_check_create", case="success")
async def test_ask_queues_one_job_and_a_replay_answers_it(
    images_db: JobWorld, api: httpx.AsyncClient, storage: Any
) -> None:
    photo = put_photo(images_db, storage)
    form, key = str(uuid.uuid4()), str(uuid.uuid4())
    first = await ask(api, images_db, body_of(photo, form_id=form), key=key)
    assert first.status_code == 202, first.text
    body = first.json()
    assert body["status"] == "queued" and body["photo_match"] is None
    again = await ask(api, images_db, body_of(photo, form_id=form), key=key)
    assert again.status_code == 202 and again.json() == body
    assert drafts(images_db) == 1
    row = job_row(images_db.conn, uuid.UUID(body["check_id"]))
    assert (row["kind"], row["entity_type"]) == ("image_compliance", "photo_match")
    assert row["entity_id"] == photo.image_id
    assert row["payload_json"] == {
        "photo_draft": {
            "form_id": form,
            "storage_key": photo.key,
            "title": "Slim jeans",
            "category": "jeans",
            "colour": "Magenta",
        }
    }
    # nothing is saved: no product, no image
    assert count(images_db.conn, "SELECT count(*) FROM images") == 0


async def test_the_same_photo_colour_and_type_are_asked_once(
    images_db: JobWorld, api: httpx.AsyncClient, storage: Any
) -> None:
    photo = put_photo(images_db, storage)
    first = await ask(api, images_db, body_of(photo))
    # another form, a new name while it runs, another way to write the colour
    for changed in ({}, {"title": "Wide jeans"}, {"colour": " magenta "}):
        again = await ask(api, images_db, body_of(photo, **changed))
        assert again.status_code == 202 and again.json() == first.json(), changed
    assert drafts(images_db) == 1
    for changed in ({"colour": "Blue"}, {"category": "jackets"}):
        other = await ask(api, images_db, body_of(photo, **changed))
        assert other.json()["check_id"] != first.json()["check_id"], changed
    # the first colour again: the first check
    back = await ask(api, images_db, body_of(photo))
    assert back.json() == first.json()
    assert drafts(images_db) == 3


async def test_parallel_asks_make_one_job(
    images_db: JobWorld, api: httpx.AsyncClient, storage: Any
) -> None:
    photo = put_photo(images_db, storage)
    answers = await asyncio.gather(*(ask(api, images_db, body_of(photo)) for _ in range(3)))
    assert {a.status_code for a in answers} == {202}
    assert len({a.json()["check_id"] for a in answers}) == 1
    assert drafts(images_db) == 1


async def test_switch_off_is_unavailable_and_spends_nothing(
    images_db: JobWorld, api: httpx.AsyncClient, storage: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    switch(monkeypatch, on=False)
    response = await ask(api, images_db, body_of(put_photo(images_db, storage)))
    assert response.status_code == 200, response.text
    assert response.json() == OFF
    assert drafts(images_db) == 0
    assert count(images_db.conn, "SELECT count(*) FROM idempotency_keys") == 0


async def test_a_form_and_a_brand_have_a_limit(
    images_db: JobWorld, api: httpx.AsyncClient, storage: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    from app.services import photo_draft

    monkeypatch.setattr(photo_draft, "FORM_LIMIT", 2)
    monkeypatch.setattr(photo_draft, "TENANT_LIMIT", 3)
    photo = put_photo(images_db, storage)
    form = str(uuid.uuid4())
    for colour in ("Red", "Blue"):
        asked = await ask(api, images_db, body_of(photo, form_id=form, colour=colour))
        assert asked.status_code == 202
    over = await ask(api, images_db, body_of(photo, form_id=form, colour="Green"))
    assert (over.status_code, over.json()) == (200, OFF)
    # what was asked before still answers past the limit
    known = await ask(api, images_db, body_of(photo, form_id=form, colour="Red"))
    assert known.status_code == 202
    another_form = await ask(api, images_db, body_of(photo, colour="Green"))
    assert another_form.status_code == 202
    over = await ask(api, images_db, body_of(photo, colour="Grey"))
    assert (over.status_code, over.json()) == (200, OFF)
    assert drafts(images_db) == 3
    # another brand has its own count
    theirs = put_photo(images_db, storage, "bharat")
    bharat = await ask(api, images_db, body_of(theirs), email="operator@bharat.test")
    assert bharat.status_code == 202


async def test_a_check_never_takes_the_place_of_an_upload(
    images_db: JobWorld, api: httpx.AsyncClient, storage: Any
) -> None:
    """The cap of live image jobs counts uploads: a draft check cannot have a save refused."""
    from app.repositories.uow import tenant_uow

    assert (await ask(api, images_db, body_of(put_photo(images_db, storage)))).status_code == 202
    async with tenant_uow(images_db.tenant("acme")) as uow:
        assert await uow.images.count_live_image_jobs() == 0


async def test_a_photo_that_belongs_to_a_product_is_left_to_the_products_own_check(
    images_db: JobWorld, api: httpx.AsyncClient, storage: Any
) -> None:
    from .images_support import image_row

    tenant = images_db.tenant("acme")
    photo = put_photo(images_db, storage)
    saved = product(images_db.conn, tenant)
    image_row(images_db.conn, tenant, saved, image_id=photo.image_id, key=photo.key, slot="main")
    response = await ask(api, images_db, body_of(photo))
    assert (response.status_code, response.json()) == (200, OFF)
    assert drafts(images_db) == 0


async def test_ai_paused_503_writes_nothing(
    images_db: JobWorld, api: httpx.AsyncClient, storage: Any
) -> None:
    images_db.conn.execute(
        "UPDATE ai_credit_state SET paused_reason = 'credit_exhausted', paused_at = now() "
        "WHERE id = 1"
    )
    try:
        response = await ask(api, images_db, body_of(put_photo(images_db, storage)))
    finally:
        images_db.conn.execute(
            "UPDATE ai_credit_state SET paused_reason = NULL, paused_at = NULL WHERE id = 1"
        )
    assert response.status_code == 503 and code(response) == "AI_CREDIT_EXHAUSTED"
    assert drafts(images_db) == 0


async def test_daily_cap_429_writes_nothing(
    images_db: JobWorld, api: httpx.AsyncClient, storage: Any
) -> None:
    tenant = images_db.tenant("acme")
    images_db.conn.execute("UPDATE tenants SET llm_daily_budget_usd = 1 WHERE id = %s", [tenant])
    f.agent_run(images_db.conn, tenant, cost_usd=Decimal("0.999"), started_at=datetime.now(UTC))
    response = await ask(api, images_db, body_of(put_photo(images_db, storage)))
    assert response.status_code == 429 and code(response) == "BUDGET_EXCEEDED"
    assert response.headers["Retry-After"]
    assert drafts(images_db) == 0


# ---- the photo ----


@pytest.mark.endpoint("catalog_photo_check_create", case="not_found")
async def test_a_key_with_no_object_404(
    images_db: JobWorld, api: httpx.AsyncClient, storage: Any
) -> None:
    photo = put_photo(images_db, storage)
    del storage.objects[photo.key]
    response = await ask(api, images_db, body_of(photo))
    assert response.status_code == 404 and drafts(images_db) == 0


@pytest.mark.endpoint("catalog_photo_check_create", case="wrong_tenant")
async def test_another_brands_photo_404_like_a_missing_one(
    images_db: JobWorld, api: httpx.AsyncClient, storage: Any
) -> None:
    theirs = put_photo(images_db, storage, "bharat")
    storage.calls.clear()
    foreign = await ask(api, images_db, body_of(theirs))
    assert foreign.status_code == 404 and storage.calls == []
    missing = put_photo(images_db, storage)
    del storage.objects[missing.key]
    gone = await ask(api, images_db, body_of(missing))
    assert foreign.json()["error"]["message"] == gone.json()["error"]["message"]
    assert foreign.json()["error"]["details"] == gone.json()["error"]["details"]
    assert drafts(images_db) == 0


async def test_a_photo_too_old_or_too_large_is_refused(
    images_db: JobWorld, api: httpx.AsyncClient, storage: Any
) -> None:
    photo = put_photo(images_db, storage)
    data, kind, _when = storage.objects[photo.key]
    storage.objects[photo.key] = (data, kind, datetime.now(UTC) - timedelta(hours=24))
    assert (await ask(api, images_db, body_of(photo))).status_code == 422
    storage.objects[photo.key] = (b"x" * 10_485_761, kind, datetime.now(UTC))
    assert (await ask(api, images_db, body_of(photo))).status_code == 413
    assert drafts(images_db) == 0


# ---- the body, the key and the role ----


@pytest.mark.endpoint("catalog_photo_check_create", case="validation")
@pytest.mark.parametrize(
    "changed",
    [
        {"title": "  "},
        {"colour": ""},
        {"category": None},
        {"storage_key": "photo.jpg"},
        {"form_id": "x"},
        {"title": "Slim\u0000jeans"},
        {"colour": "Ma\u0000genta"},
        {"product_id": str(uuid.uuid4())},
    ],
)
async def test_bad_body_422(
    images_db: JobWorld, api: httpx.AsyncClient, storage: Any, changed: dict[str, Any]
) -> None:
    response = await ask(api, images_db, body_of(put_photo(images_db, storage), **changed))
    assert response.status_code == 422, response.text
    assert drafts(images_db) == 0


async def test_missing_key_422(images_db: JobWorld, api: httpx.AsyncClient, storage: Any) -> None:
    hdrs = headers(images_db)
    hdrs.pop("Idempotency-Key")
    body = body_of(put_photo(images_db, storage))
    assert (await api.post(URL, json=body, headers=hdrs)).status_code == 422


@pytest.mark.endpoint("catalog_photo_check_create", case="conflict")
async def test_key_reused_with_another_body_409(
    images_db: JobWorld, api: httpx.AsyncClient, storage: Any
) -> None:
    photo, key = put_photo(images_db, storage), str(uuid.uuid4())
    assert (await ask(api, images_db, body_of(photo), key=key)).status_code == 202
    reused = await ask(api, images_db, body_of(photo, colour="Blue"), key=key)
    assert reused.status_code == 409 and code(reused) == "IDEMPOTENCY_KEY_REUSED"


@pytest.mark.endpoint("catalog_photo_check_create", case="wrong_role")
async def test_reviewer_403(images_db: JobWorld, api: httpx.AsyncClient, storage: Any) -> None:
    body = body_of(put_photo(images_db, storage))
    assert (await ask(api, images_db, body, email="reviewer@acme.test")).status_code == 403


@pytest.mark.endpoint("catalog_photo_check_create", case="missing_auth")
async def test_ask_missing_auth(images_db: JobWorld, api: httpx.AsyncClient, storage: Any) -> None:
    body = body_of(put_photo(images_db, storage))
    response = await api.post(URL, json=body, headers={"Idempotency-Key": str(uuid.uuid4())})
    assert response.status_code == 401


@pytest.mark.endpoint("catalog_photo_check_create", case="invalid_token", variant="expired")
@pytest.mark.endpoint("catalog_photo_check_create", case="invalid_token", variant="bad_signature")
@pytest.mark.endpoint("catalog_photo_check_create", case="invalid_token", variant="wrong_typ")
@pytest.mark.parametrize("variant", ["expired", "bad_signature", "wrong_typ"])
async def test_ask_invalid_token(
    images_db: JobWorld, api: httpx.AsyncClient, storage: Any, variant: str
) -> None:
    hdrs = {**bad_token(images_db, variant), "Idempotency-Key": str(uuid.uuid4())}
    body = body_of(put_photo(images_db, storage))
    assert (await api.post(URL, json=body, headers=hdrs)).status_code == 401


# ---- the read ----


@pytest.mark.endpoint("catalog_photo_check_get", case="success")
async def test_read_queued(images_db: JobWorld, api: httpx.AsyncClient, storage: Any) -> None:
    asked = (await ask(api, images_db, body_of(put_photo(images_db, storage)))).json()
    read = await _read(api, images_db, asked["check_id"])
    assert read.status_code == 200 and read.json() == asked


@pytest.mark.endpoint("catalog_photo_check_get", case="validation")
async def test_read_bad_id_422(images_db: JobWorld, api: httpx.AsyncClient) -> None:
    assert (await _read(api, images_db, "not-a-uuid")).status_code == 422


@pytest.mark.endpoint("catalog_photo_check_get", case="not_found")
async def test_read_unknown_or_another_job_404(images_db: JobWorld, api: httpx.AsyncClient) -> None:
    from .ops_support import job_run

    assert (await _read(api, images_db, uuid.uuid4())).status_code == 404
    # a saved product's own check is no draft check
    other = job_run(
        images_db.conn,
        images_db.tenant("acme"),
        kind="image_compliance",
        entity_type="photo_match",
        payload_json={"photo_match": True},
    )
    assert (await _read(api, images_db, other)).status_code == 404


@pytest.mark.endpoint("catalog_photo_check_get", case="wrong_tenant")
async def test_read_another_brands_404_like_a_missing_one(
    images_db: JobWorld, api: httpx.AsyncClient, storage: Any
) -> None:
    theirs = put_photo(images_db, storage, "bharat")
    asked = await ask(api, images_db, body_of(theirs), email="operator@bharat.test")
    foreign = await _read(api, images_db, asked.json()["check_id"])
    missing = await _read(api, images_db, uuid.uuid4())
    assert foreign.status_code == missing.status_code == 404
    assert foreign.json()["error"]["message"] == missing.json()["error"]["message"]


@pytest.mark.endpoint("catalog_photo_check_get", case="missing_auth")
async def test_read_missing_auth(images_db: JobWorld, api: httpx.AsyncClient) -> None:
    assert (await api.get(f"{URL}/{uuid.uuid4()}")).status_code == 401


@pytest.mark.endpoint("catalog_photo_check_get", case="invalid_token", variant="expired")
@pytest.mark.endpoint("catalog_photo_check_get", case="invalid_token", variant="bad_signature")
@pytest.mark.endpoint("catalog_photo_check_get", case="invalid_token", variant="wrong_typ")
@pytest.mark.parametrize("variant", ["expired", "bad_signature", "wrong_typ"])
async def test_read_invalid_token(
    images_db: JobWorld, api: httpx.AsyncClient, variant: str
) -> None:
    response = await api.get(f"{URL}/{uuid.uuid4()}", headers=bad_token(images_db, variant))
    assert response.status_code == 401
