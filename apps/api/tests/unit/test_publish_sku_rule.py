"""What Kuinn does with one seller SKU, from its history and one read just before the send: one
row per case of the rule (`publish_rules.sku_rule`), and the note the read leaves with the send."""

from __future__ import annotations

import json
from typing import Any

import pytest
from app.adapters.storage import StorageNotFound
from app.services.publish_rules import sku_rule
from app.services.submission_store import read_not_there, snapshot_bytes
from tests.adapters.amazon_support import amazon_item

RULE = [
    # accepted before, shown now, brought in from the marketplace -> what is done
    (False, True, False, "stop_exists"),
    (False, False, False, "whole"),
    (True, True, False, "changes"),
    (True, False, False, "whole_again"),
    (False, False, True, "stop_gone"),
    (True, False, True, "stop_gone"),
    (False, True, True, "changes"),
    (True, True, True, "changes"),
    (False, None, False, "later"),
    (True, None, False, "later"),
    (False, None, True, "later"),
    (True, None, True, "later"),
]


@pytest.mark.parametrize(("accepted", "shown", "adopted", "step"), RULE)
def test_one_rule_per_sku(accepted: bool, shown: bool | None, adopted: bool, step: str) -> None:
    assert sku_rule(accepted=accepted, shown=shown, adopted=adopted) == step


def test_every_case_has_a_row() -> None:
    assert len({row[:3] for row in RULE}) == 2 * 3 * 2 == len(RULE)


# ---- the note kept with the send ----


class _Files:
    def __init__(self, body: Any) -> None:
        self.body = body

    async def get(self, _bucket: str, _key: str, **_k: Any) -> bytes:
        if isinstance(self.body, Exception):
            raise self.body
        return self.body  # type: ignore[no-any-return]


def _bytes(**over: Any) -> bytes:
    return snapshot_bytes(
        amazon_item(sku="A-1"), operation="create", field_paths=None, image_tags={}, **over
    )


async def test_the_note_is_kept_with_the_send_and_read_back() -> None:
    noted = _bytes(not_there=["B-2", "A-1"])
    assert json.loads(noted)["not_there"] == ["A-1", "B-2"]
    assert await read_not_there(_Files(noted), "k") == {"A-1", "B-2"}  # type: ignore[arg-type]


def test_a_send_with_no_note_keeps_its_bytes() -> None:
    assert _bytes() == _bytes(not_there=())
    assert "not_there" not in json.loads(_bytes())


@pytest.mark.parametrize(
    "body",
    [_bytes(), StorageNotFound("k"), b"{", b"[]", b'{"not_there": "A-1"}', b'{"not_there": [1]}'],
    ids=["older send", "no file", "cut", "a list", "a text", "a number"],
)
async def test_no_readable_note_names_no_sku(body: Any) -> None:
    assert await read_not_there(_Files(body), "k") == frozenset()  # type: ignore[arg-type]


async def test_a_store_that_is_down_is_not_an_empty_note() -> None:
    with pytest.raises(OSError):
        await read_not_there(_Files(OSError("down")), "k")  # type: ignore[arg-type]
