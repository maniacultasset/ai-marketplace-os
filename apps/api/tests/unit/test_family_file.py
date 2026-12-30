"""The plan of a family's send in its stored file: written for such a send only, and read back
whole or not at all."""

from __future__ import annotations

import json
from typing import Any

import pytest
from app.services import submission_store as store
from tests.adapters.amazon_support import amazon_family

KEY = "t/submissions/s/payload.json"


class Files:
    def __init__(self, body: Any) -> None:
        self.data = body if isinstance(body, bytes) else json.dumps(body).encode()

    async def get(self, _bucket: str, _key: str, *, max_bytes: int | None = None) -> bytes:
        return self.data


def _bytes(**over: Any) -> bytes:
    kwargs: dict[str, Any] = {"operation": "create", "field_paths": None, "image_tags": {}}
    return store.snapshot_bytes(amazon_family(), **{**kwargs, **over})


async def _read(body: Any) -> store.FamilyFile | None:
    return await store.read_family(Files(body), KEY)  # type: ignore[arg-type]


async def test_a_plan_is_read_back_as_it_was_written() -> None:
    file = await _read(_bytes(whole={"B", "A"}, not_there=("A", "C")))
    assert file is not None
    assert file.whole == {"A", "B"} and file.not_there == {"A", "C"} and file.paths is None
    assert file.ours == {"A"}  # whole, and noted as not there


async def test_the_paths_of_a_change_are_read_back() -> None:
    paths = {"A": ("content.title",), "B": ("listing",)}
    file = await _read(_bytes(operation="patch", field_paths=paths, whole=()))
    assert file is not None and file.paths == paths and file.ours == frozenset()


def test_any_other_send_keeps_its_file() -> None:
    body = json.loads(_bytes())
    assert not {"steps", "whole"} & set(body)


@pytest.mark.parametrize(
    "body",
    [
        b"not json",
        [],
        {},
        {"whole": ["A"]},
        {"steps": 2, "whole": ["A"]},
        {"steps": 1},
        {"steps": 1, "whole": "A"},
        {"steps": 1, "whole": [1]},
        {"steps": 1, "whole": [], "field_paths": {}},
        {"steps": 1, "whole": [], "field_paths": {"A": []}},
        {"steps": 1, "whole": [], "field_paths": ["content.title"]},
        {"steps": 1, "whole": [], "not_there": {"A": 1}},
    ],
)
async def test_a_file_with_no_whole_plan_has_none(body: Any) -> None:
    assert await _read(body) is None
