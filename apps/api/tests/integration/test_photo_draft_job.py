"""The photo check before a product is saved, run through the real wrapper on the stub pipeline: what
the model is asked, what the form reads, and that a check with no answer never names one."""

from __future__ import annotations

import hashlib
import importlib
import uuid
from collections.abc import Callable
from decimal import Decimal
from typing import Any

import httpx
import mkos_pipeline
import pytest

from .conftest import LOCAL_HOSTS
from .images_support import images_db, run_image_job
from .jobs_support import JobWorld, as_member, job_row
from .photo_draft_support import (
    URL,
    DraftPhoto,
    ask,
    blue_jeans,
    body_of,
    drafts,
    put_photo,
    records,
    storage,
    switch,
)

__all__ = ["images_db", "storage"]
pytestmark = pytest.mark.allow_hosts(LOCAL_HOSTS)


def _stub() -> Any:
    """The stub's module (the package's `photo_match` name is the entry point function)."""
    return importlib.import_module("mkos_pipeline.photo_match")


@pytest.fixture(autouse=True)
def _on(images_db: JobWorld, monkeypatch: pytest.MonkeyPatch) -> None:
    switch(monkeypatch, on=True)
    _stub().LAST_REQUEST[:] = []


async def _checked(
    api: httpx.AsyncClient, jw: JobWorld, photo: DraftPhoto, **changed: Any
) -> tuple[uuid.UUID, dict[str, Any]]:
    asked = await ask(api, jw, body_of(photo, **changed))
    assert asked.status_code == 202, asked.text
    job = uuid.UUID(asked.json()["check_id"])
    await run_image_job(job, max_runs=3)
    read = await api.get(f"{URL}/{job}", headers=as_member(jw, "operator@acme.test"))
    assert read.status_code == 200, read.text
    return job, read.json()


def _sees(monkeypatch: pytest.MonkeyPatch, change: Callable[[Any], dict[str, Any]]) -> None:
    """The stub's answer with what a model would see in the photo in its place."""
    real = mkos_pipeline.photo_match

    async def see(request: Any, credentials: Any) -> Any:
        return (await real(request, credentials)).model_copy(update=change(request))

    monkeypatch.setattr(mkos_pipeline, "photo_match", see)


async def test_blue_jeans_typed_as_a_magenta_jacket_is_a_clash(
    images_db: JobWorld, api: httpx.AsyncClient, storage: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    _sees(monkeypatch, blue_jeans)
    photo = put_photo(images_db, storage)
    job, body = await _checked(
        api, images_db, photo, category="jackets", colour="Magenta", title="Denim jacket"
    )
    assert body["status"] == "checked"
    match = body["photo_match"]
    assert (match["status"], match["colour"], match["seen_colour"]) == (
        "mismatch", "Magenta", "blue",
    )  # fmt: skip
    assert (match["product_match"], match["colour_match"]) == (0.05, 0.04)
    assert match["reason"] == "The photo shows blue jeans." and match["kept"] is False
    # the model read this photo and these details, with no product behind them
    (request,) = _stub().LAST_REQUEST
    assert (request.title, request.category, request.colour) == (
        "Denim jacket", "jackets", "Magenta",
    )  # fmt: skip
    assert request.image.image_id == photo.image_id and request.reference is None
    assert request.product_id == job
    (run,) = records(images_db, job)
    assert (run["agent_name"], run["trigger"], run["product_id"]) == ("image", "vision", None)
    assert (run["marketplace"], run["feature"], run["sku"]) == (None, "creation", None)
    row = job_row(images_db.conn, job)
    assert row["result_json"]["sha256"] == hashlib.sha256(storage.objects[photo.key][0]).hexdigest()
    assert Decimal(row["cost_reserved_usd"]) == 0
    # the photo itself is the only object: nothing is prepared before the save
    assert list(storage.objects) == [photo.key]

    # the type corrected, then the colour: each is one new check, and the last one agrees
    _job, colour = await _checked(api, images_db, photo, colour="Magenta")
    assert (colour["photo_match"]["product_match"], colour["photo_match"]["status"]) == (
        0.95, "mismatch",
    )  # fmt: skip
    _job, agreed = await _checked(api, images_db, photo, colour="Blue")
    assert agreed["photo_match"]["status"] == "match" and agreed["photo_match"]["question"] is None
    # the same details once more: answered at once, with nothing spent
    _stub().LAST_REQUEST[:] = []
    again = await ask(api, images_db, body_of(photo, colour="blue"))
    assert again.status_code == 200 and again.json() == agreed
    assert _stub().LAST_REQUEST == [] and drafts(images_db) == 3


async def test_with_no_colour_only_the_product_is_judged(
    images_db: JobWorld, api: httpx.AsyncClient, storage: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Blue jeans typed as a jacket, before a colour is chosen."""
    _sees(monkeypatch, blue_jeans)
    photo = put_photo(images_db, storage)
    body = body_of(photo, category="jackets", title="Denim one")
    del body["colour"]
    asked = await ask(api, images_db, body)
    assert asked.status_code == 202, asked.text
    job = uuid.UUID(asked.json()["check_id"])
    await run_image_job(job, max_runs=3)
    read = await api.get(f"{URL}/{job}", headers=as_member(images_db, "operator@acme.test"))
    assert read.json()["status"] == "checked"
    match = read.json()["photo_match"]
    assert (match["status"], match["product_match"]) == ("mismatch", 0.05)
    assert (match["colour"], match["colour_match"]) == (None, None)
    assert match["question"] == "Is this photo the Denim one?"
    (request,) = _stub().LAST_REQUEST
    assert (request.title, request.category, request.colour) == ("Denim one", "jackets", None)
    # null is the same as left out, and asks nothing new
    again = await ask(api, images_db, body | {"colour": None})
    assert again.status_code == 200 and again.json() == read.json()
    # a colour chosen now is one new check
    _job, chosen = await _checked(
        api, images_db, photo, category="jackets", title="Denim one", colour="Blue"
    )
    assert chosen["photo_match"]["colour_match"] == 0.95 and drafts(images_db) == 2


async def test_with_no_colour_the_one_in_the_name_is_checked(
    images_db: JobWorld, api: httpx.AsyncClient, storage: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    _sees(monkeypatch, blue_jeans)
    photo = put_photo(images_db, storage)
    job, body = await _checked(api, images_db, photo, title="Magenta slim jeans", colour=None)
    assert body["photo_match"]["colour"] == "magenta"
    assert (body["photo_match"]["product_match"], body["photo_match"]["colour_match"]) == (
        0.95, 0.04,
    )  # fmt: skip
    # the same colour chosen after: the same check
    again = await ask(api, images_db, body_of(photo, title="Magenta slim jeans", colour="magenta"))
    assert again.status_code == 200 and again.json()["check_id"] == str(job)


async def test_a_corrected_name_asks_again_while_the_product_is_in_question(
    images_db: JobWorld, api: httpx.AsyncClient, storage: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    _sees(monkeypatch, blue_jeans)
    photo = put_photo(images_db, storage)
    first, _body = await _checked(api, images_db, photo, category="jackets", title="Jacket")
    renamed = await ask(api, images_db, body_of(photo, category="jackets", title="Denim"))
    assert renamed.status_code == 202 and renamed.json()["check_id"] != str(first)


@pytest.mark.parametrize(
    ("title", "held", "runs"),
    [
        ("Jeans [photo-failed]", "0", 1),  # the model gave no usable answer
        # the call broke: it is not tried again, and its hold stays, for it may be paid
        ("Jeans [photo-boom]", "0.01", 0),
    ],
)
async def test_a_check_that_fails_says_so_once(
    images_db: JobWorld, api: httpx.AsyncClient, storage: Any, title: str, held: str, runs: int
) -> None:
    photo = put_photo(images_db, storage)
    job, body = await _checked(api, images_db, photo, title=title)
    assert body == {"check_id": str(job), "status": "failed", "photo_match": None}
    row = job_row(images_db.conn, job)
    assert row["attempt"] == 1 and row["status"] in ("succeeded", "failed")
    assert Decimal(row["cost_reserved_usd"]) == Decimal(held)
    assert len(records(images_db, job)) == runs
    # asked again it is a new check, inside the limits
    again = await ask(api, images_db, body_of(photo, title=title))
    assert again.status_code == 202 and again.json()["check_id"] != str(job)


async def test_a_file_that_is_no_photo_is_never_sent(
    images_db: JobWorld, api: httpx.AsyncClient, storage: Any
) -> None:
    photo = put_photo(images_db, storage, data=b"not a photo")
    job, body = await _checked(api, images_db, photo)
    assert (body["status"], body["photo_match"]) == ("failed", None)
    assert _stub().LAST_REQUEST == [] and records(images_db, job) == []


@pytest.mark.parametrize("why", ["switch", "entry", "budget", "saved", "gone"])
async def test_nothing_is_called_when_the_check_cannot_run(
    images_db: JobWorld,
    api: httpx.AsyncClient,
    storage: Any,
    monkeypatch: pytest.MonkeyPatch,
    why: str,
) -> None:
    from .images_support import image_row, product

    photo = put_photo(images_db, storage)
    tenant = images_db.tenant("acme")
    asked = await ask(api, images_db, body_of(photo))
    job = uuid.UUID(asked.json()["check_id"])
    if why == "switch":
        switch(monkeypatch, on=False)
    elif why == "entry":
        monkeypatch.delattr(mkos_pipeline, "photo_match")
    elif why == "budget":
        images_db.conn.execute(
            "UPDATE tenants SET llm_daily_budget_usd = 0.001 WHERE id = %s", [tenant]
        )
    elif why == "gone":
        del storage.objects[photo.key]
    else:  # the product was saved first: its own check answers
        saved = product(images_db.conn, tenant)
        image_row(images_db.conn, tenant, saved, image_id=photo.image_id, key=photo.key)
    await run_image_job(job)
    read = await api.get(f"{URL}/{job}", headers=as_member(images_db, "operator@acme.test"))
    said = "failed" if why == "gone" else "unavailable"
    assert read.json() == {"check_id": str(job), "status": said, "photo_match": None}
    assert _stub().LAST_REQUEST == [] and records(images_db, job) == []


async def test_a_key_of_another_brand_in_a_job_is_never_read(
    images_db: JobWorld, storage: Any
) -> None:
    """The body judges the key by itself, whoever wrote the job."""
    from .ops_support import job_run

    theirs = put_photo(images_db, storage, "bharat")
    storage.calls.clear()
    asked = body_of(theirs)
    job = job_run(
        images_db.conn,
        images_db.tenant("acme"),
        kind="image_compliance",
        entity_type="photo_match",
        entity_id=theirs.image_id,
        payload_json={"photo_draft": asked},
        status="queued",
    )
    await run_image_job(job)
    assert job_row(images_db.conn, job)["status"] == "failed"
    assert storage.calls == [] and _stub().LAST_REQUEST == []
