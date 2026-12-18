"""W3C-12: the category pack version rules, pure.

A category pack (`mkos_schemas.marketplace_config.CategoryPack`) is one category's knowledge at
one version. The backend never edits a pack; it only picks which version a scan is scored
against and records it (`HealthListing.category_pack_version`). The rules, over plain rows:

- `build_index(refs)`: the packs as one index. Two rows with the same category and version are
  refused (`DuplicatePackError`), whatever their status: a version names one pack.
- `current_version(index, category, as_of)`: the highest `released` version of the category
  whose `effective_from` is at or before `as_of`; None for no category, no pack, only drafts, or
  only packs not yet in effect. A draft is never picked.
- `released_categories(index, as_of)`: the categories that have such a version.

Where the packs come from (Q16, proposed: a vendored copy of the released pack files) is the
loader's business (`app.services.category_pack_index`), not this module's: it does no I/O and
imports only the stdlib and the contract. It sits in the `listing-health-pure` import contract.
"""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass
from datetime import datetime
from typing import Final, get_args

from mkos_schemas.marketplace_config import PackStatus

__all__ = [
    "EMPTY",
    "RELEASED",
    "DuplicatePackError",
    "PackIndex",
    "PackRef",
    "build_index",
    "current_version",
    "released_categories",
]

RELEASED: Final = "released"
_STATUSES: Final = frozenset(get_args(PackStatus))


class DuplicatePackError(ValueError):
    """Two packs name the same category and version."""


@dataclass(frozen=True, slots=True)
class PackRef:
    """What the rules read of one pack: its category slug, version, status and the moment it
    takes effect (timezone-aware)."""

    category: str
    version: int
    status: PackStatus
    effective_from: datetime

    def __post_init__(self) -> None:
        if not self.category:
            raise ValueError("a pack needs its category")
        if isinstance(self.version, bool) or not isinstance(self.version, int):
            raise ValueError(f"{self.category}: the pack version must be an integer")
        if self.version < 1:
            raise ValueError(f"{self.category}: the pack version must be 1 or more")
        if self.status not in _STATUSES:
            raise ValueError(f"{self.category} v{self.version}: unknown status {self.status!r}")
        if self.effective_from.utcoffset() is None:
            raise ValueError(f"{self.category} v{self.version}: effective_from needs a timezone")


@dataclass(frozen=True, slots=True)
class PackIndex:
    """Every known pack, sorted by category then version. Build it with `build_index`."""

    packs: tuple[PackRef, ...]


EMPTY: Final = PackIndex(())


def build_index(refs: Iterable[PackRef]) -> PackIndex:
    """The packs as one index; a repeated (category, version) is refused."""
    seen: set[tuple[str, int]] = set()
    out: list[PackRef] = []
    for ref in refs:
        key = (ref.category, ref.version)
        if key in seen:
            raise DuplicatePackError(f"{ref.category} v{ref.version} is given twice")
        seen.add(key)
        out.append(ref)
    return PackIndex(tuple(sorted(out, key=lambda r: (r.category, r.version))))


def _aware(as_of: datetime) -> datetime:
    if as_of.utcoffset() is None:
        raise ValueError("as_of needs a timezone")
    return as_of


def current_version(index: PackIndex, category: str | None, as_of: datetime) -> int | None:
    """The version a scan of `category` at `as_of` is scored against (module docstring)."""
    _aware(as_of)
    if not category:
        return None
    versions = [
        p.version
        for p in index.packs
        if p.category == category and p.status == RELEASED and p.effective_from <= as_of
    ]
    return max(versions, default=None)


def released_categories(index: PackIndex, as_of: datetime) -> frozenset[str]:
    """The categories with a released version in effect at `as_of`."""
    _aware(as_of)
    return frozenset(
        p.category for p in index.packs if p.status == RELEASED and p.effective_from <= as_of
    )
