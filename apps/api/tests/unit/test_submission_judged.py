"""What the private file of an update says of the values it left out (`submission_store`)."""

from __future__ import annotations

import json
from typing import Any

import pytest
from app.adapters.storage import StorageNotFound, StorageUnavailable
from app.services import submission_store
from app.services.submission_store import read_judged, read_sent

LEFT = {"price": {"value": "499", "since": "2026-12-01T00:00:00+00:00", "paths": ["facts.mrp"]}}
ITEM = {"product_type": "KURTA", "attributes": {"item_name": []}, "images": [], "paths": {}}
FILE: dict[str, Any] = {
    "product_type": "KURTA",
    "sent": {"version": 1, "items": {"S-1": ITEM}},
    "field_paths": {"S-1": ["content.title"], "S-3": ["content.title"]},
    "left_out": {"S-1": LEFT, "S-2": LEFT},
    "dropped": {"S-1": ["material"]},
    "not_there": ["S-3", "S-4"],
}


class _Store:
    def __init__(self, found: Any) -> None:
        self.found = found

    async def get(self, _bucket: str, _key: str, *, max_bytes: int | None = None) -> bytes:
        if isinstance(self.found, Exception):
            raise self.found
        return self.found if isinstance(self.found, bytes) else json.dumps(self.found).encode()


@pytest.fixture(autouse=True)
def _bucket(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(submission_store, "submissions_bucket", lambda: "b")


async def test_the_record_tells_what_was_left_out_beside_what_went() -> None:
    found = await read_sent(_Store(FILE), "k")  # type: ignore[arg-type]
    assert found == {
        "S-1": {**ITEM, "left_out": LEFT, "dropped": ["material"]},
        "S-2": {"product_type": "KURTA", "left_out": LEFT},
    }


async def test_the_plan_of_an_update_is_read_back() -> None:
    file = await read_judged(_Store(FILE), "k")  # type: ignore[arg-type]
    assert file is not None
    assert (file.left_out, file.sent) == (FILE["left_out"], {"S-1": ITEM})
    assert file.paths == {"S-1": ("content.title",), "S-3": ("content.title",)}
    assert file.gone == {"S-3"}  # one with no change of its own is no item of this send


@pytest.mark.parametrize(
    "found",
    [
        StorageNotFound("k"),
        b"not json",
        [],
        {k: v for k, v in FILE.items() if k != "left_out"},
        {**FILE, "sent": None},
        {**FILE, "field_paths": None},
        {**FILE, "field_paths": {}},
        {**FILE, "field_paths": {"S-1": []}},
    ],
)
async def test_a_file_that_does_not_say_it_has_no_plan(found: Any) -> None:
    assert await read_judged(_Store(found), "k") is None  # type: ignore[arg-type]


async def test_a_store_that_is_down_is_no_missing_file() -> None:
    with pytest.raises(StorageUnavailable):
        await read_judged(_Store(StorageUnavailable("down")), "k")  # type: ignore[arg-type]


async def test_a_plan_with_nothing_left_out_is_still_a_plan() -> None:
    file = await read_judged(_Store({**FILE, "left_out": {}}), "k")  # type: ignore[arg-type]
    assert file is not None and file.left_out == {}
