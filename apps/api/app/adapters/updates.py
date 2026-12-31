"""An update of a listing on sale, as the publish job and a marketplace's rule for it speak of it
(`registry.update_rule`, `amazon.held`). Pure data."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Literal

from mkos_schemas.errors import ErrorItem

from app.adapters.base import Held

State = Literal["taken", "unanswered", "other"]


class UpdateStoppedError(Exception):
    """The update must not go as it is; `item` says why and what the seller can do."""

    def __init__(self, item: ErrorItem) -> None:
        super().__init__(item.message)
        self.item = item


@dataclass(frozen=True)
class PastSend:
    """One earlier send of the listing."""

    operation: str
    body: Mapping[str, Any]
    """Its private file; empty when it is gone or cannot be read."""
    at: datetime | None = None
    state: State = "taken"
    refused: Mapping[str, frozenset[str]] | None = None
    """SKU -> the fields Amazon refused; None: it refused none. A SKU that is not named got no
    word, so what Amazon took of it is not sure."""
    unsure: frozenset[str] = frozenset()
    """The fields a later read refused. Amazon took them at first and can still have them, and in a
    family it does not say of which item."""
    silent: frozenset[str] = frozenset()
    """The SKUs that went out with this send and got no answer."""


@dataclass(frozen=True)
class UpdateChoice:
    """What an update carries, by SKU."""

    fields: Mapping[str, tuple[str, ...]]
    """The field paths each item answers for. An item with nothing left is not here; all of it is
    empty when there is nothing to send at all."""
    held: Mapping[str, Held]
    left_out: Mapping[str, Mapping[str, Any]]
    """SKU -> attribute (`price` and `mrp` apart, a photo by its slot) -> `{value, since, paths}`,
    or `{unknown, paths}`: for the file of the send. `maybe`: the other values of Kuinn that can be
    there, when Amazon showed none that could be read."""
    dropped: Mapping[str, list[str]]
    """SKU -> what Amazon had from Kuinn and this version no longer has."""
