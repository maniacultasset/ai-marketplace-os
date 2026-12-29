"""Shared helpers of the photo check before a save: a photo in the fake store under the key an
upload would get, and the ask."""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

import httpx
import pytest

from .images_support import FakeStorage, headers, picture
from .jobs_support import JobWorld, count

URL = "/api/v1/catalog/photo-checks"


@dataclass(frozen=True)
class DraftPhoto:
    key: str
    product_id: uuid.UUID
    image_id: uuid.UUID


@pytest.fixture
def storage(monkeypatch: pytest.MonkeyPatch) -> FakeStorage:
    """One store for every module that reads or writes a photo."""
    import importlib

    store = FakeStorage()
    for name in (
        "app.services.images",
        "app.services.image_compliance",
        "app.services.photo_draft",
        "app.workers.photo_draft",
        "app.workers.photo_match",
    ):
        monkeypatch.setattr(importlib.import_module(name), "get_storage", lambda: store)
    return store


def switch(monkeypatch: pytest.MonkeyPatch, *, on: bool) -> None:
    from app.core.config import get_settings

    monkeypatch.setenv("PHOTO_MATCH_ENABLED", "true" if on else "false")
    get_settings.cache_clear()


def put_photo(
    jw: JobWorld, store: FakeStorage, slug: str = "acme", data: bytes | None = None
) -> DraftPhoto:
    from app.services.image_keys import image_object_key

    product_id, image_id = uuid.uuid4(), uuid.uuid4()
    key = image_object_key(jw.tenant(slug), product_id, image_id)
    store.objects[key] = (data or picture(1200, 1200), "image/jpeg", datetime.now(UTC))
    return DraftPhoto(key, product_id, image_id)


def body_of(photo: DraftPhoto, **changed: Any) -> dict[str, Any]:
    return {
        "form_id": str(uuid.uuid4()),
        "storage_key": photo.key,
        "title": "Slim jeans",
        "category": "jeans",
        "colour": "Magenta",
        **changed,
    }


async def ask(
    api: httpx.AsyncClient,
    jw: JobWorld,
    body: dict[str, Any],
    *,
    email: str = "operator@acme.test",
    key: str | None = None,
) -> httpx.Response:
    return await api.post(URL, json=body, headers=headers(jw, email, key))


def code(response: httpx.Response) -> str:
    return str(response.json()["error"]["type"])


def drafts(jw: JobWorld) -> int:
    return count(jw.conn, "SELECT count(*) FROM job_runs WHERE payload_json ? 'photo_draft'")


def records(jw: JobWorld, job: uuid.UUID) -> list[dict[str, Any]]:
    """The paid calls of one job."""
    cur = jw.conn.execute("SELECT * FROM agent_runs WHERE job_id = %s", [job])
    names = [d.name for d in cur.description or ()]
    return [dict(zip(names, row, strict=True)) for row in cur.fetchall()]


def blue_jeans(request: Any) -> dict[str, Any]:
    """A photo of blue jeans, judged by the type and colour that were typed; with no colour the
    product alone is judged, as the pipeline does."""
    jeans, colour = request.category == "jeans", request.colour
    blue = colour is None or colour.casefold() == "blue"
    return {
        "verdict": "match" if jeans and blue else "mismatch",
        "product_match": 0.95 if jeans else 0.05,
        "colour_match": None if colour is None else 0.95 if blue else 0.04,
        "seen_colour": "blue",
        "reason": "The photo shows blue jeans.",
    }
