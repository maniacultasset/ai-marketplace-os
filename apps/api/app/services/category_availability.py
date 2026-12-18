"""W3C-21/22: what Kuinn may do with a category on a marketplace, read from the shipped data.

`support_for(category, marketplace, as_of=)` is the pure resolver (`core.category_support.
resolve`) over the shipped launch-matrix table (`core.support_levels`), the category registry and
the released category packs. It is None for a category the launch matrix does not name (lamps
today): such a category is never judged by the support level, so nothing here can refuse it.

The publish guard below `live_tested` (W3C-21, PLAN Q9 default "built but unreachable in prod"):

- `ENFORCE_SUPPORT_LEVEL` is a module constant, False, and pinned False by
  `tests/unit/test_publish_support_guard.py`. It is not a setting, an environment read or a V2
  switch: nothing in a deploy can turn it on. It turns on only once the owner supplies the
  Live-test records for Amazon T-shirts and kurta sets (Q9, Q10), which are `api_validated` today
  (launch-matrix.json:19, :37), so enforcing it now would stop their live publishing.
- With it off, `publish_refused` is never called and the publish path is byte-identical.
- With it on (tests only), a publish request of a listing whose category the matrix names and
  whose marketplace cell is below `live_tested` is refused before anything is enqueued
  (`services.publish`, per item in a batch, `CATEGORY_NOT_MAPPED`, no job row). A category the
  matrix does not name (lamps) is never refused. It covers adopted listings (they are published
  through the same batch). It does not cover the field retry: a field retry only follows a send
  that already happened, and its operation declares no `CATEGORY_NOT_MAPPED` (a contract change,
  handed to the regen as text).
"""

from __future__ import annotations

from datetime import datetime
from typing import Final

from app.core.category_registry import registry
from app.core.category_registry import row as registry_row
from app.core.category_support import Support, resolve
from app.core.support_levels import cell, support_levels
from app.services.category_pack_index import released_slugs

__all__ = [
    "ENFORCE_SUPPORT_LEVEL",
    "NOT_LIVE_TESTED_MESSAGE",
    "publish_refused",
    "support_for",
]

ENFORCE_SUPPORT_LEVEL: Final = False
"""W3C-21: off, and pinned off by a test, until the owner's Live-test records (Q9, Q10)."""

NOT_LIVE_TESTED_MESSAGE: Final = (
    "Kuinn can draft and score this category here; publishing it opens once it is live tested."
)


def support_for(category: str | None, marketplace: str, *, as_of: datetime) -> Support | None:
    """The category's support on `marketplace` at `as_of`, or None when the launch matrix does
    not name it (module docstring)."""
    levels = cell(support_levels(), category)
    if levels is None:
        return None
    return resolve(
        levels,
        marketplace,
        has_row=registry_row(registry(), category) is not None,
        released=category in released_slugs(as_of),
    )


def publish_refused(category: str | None, marketplace: str, *, as_of: datetime) -> bool:
    """Whether the W3C-21 guard refuses a publish (only read while `ENFORCE_SUPPORT_LEVEL`)."""
    support = support_for(category, marketplace, as_of=as_of)
    return support is not None and not support.can_publish
