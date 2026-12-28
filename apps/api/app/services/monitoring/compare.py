"""`compare_snapshots()` over the per-field digests (V2-W2 design 5.1, 5.2; DOC 2.14). Pure.

**Paths.** A `field_digests` key is a content key (`title`, `description`, `backend_terms`,
`brand`, `product_type`, any other content key the adapter adds), `bullets[i]`,
`attributes.<name>`, `price` or `status`. `CONTENT_PATHS` is every key except `price` and
`status` (`NOT_CONTENT_PATHS`), defined by exclusion so a new content key is covered without a
code change. Price and status have their own events, read from the NOT NULL columns.

**NULL is unknown, never changed.** When either side's `field_digests` is NULL (every row
before the Week 1 train, or a map over the size cap) every content path is `unknown`; the whole
content is then `same` when the two `content_digest`s are equal (that column is NOT NULL on
every row and hashes the same canonical JSON), else `unknown`. When either side's
`normalised_errors` is NULL the new-error set is unknown (None).

**Per path,** with both maps present: equal digests `same`, different `changed`, a key on one
side only `added` or `removed`.

**New marketplace errors.** Identity `(raw_code, field_hint)` of the `NormalisedError` items
(never the mapped `error_code`: the map grows from real errors, and a remapped code must not
look new). Only items with `severity == "error"` or `blocking is true` count.

**Drift** (`drift_paths`): both maps present; a content path `changed`, or a non-attribute
content path `added` or `removed`. Only `attributes.*` paths added or removed (Amazon adds or
merges attributes on its side) is timeline only. Every `CONTENT_PATHS` key counts, whether or
not Kuinn's version wrote it (design 5.3; review P2 did not narrow drift to the approved
version's paths: no stored digest of that version exists).

**Baseline match** (`content_matches`, close rule 1 of design 5.4): equal `content_digest`; or,
both maps present, every content path present on both sides equal and no non-attribute content
path added or removed.

Nothing here reads a marketplace field name beyond the digest key grammar above.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from enum import StrEnum
from typing import Any, Final, Protocol

__all__ = [
    "ATTRIBUTE_PREFIX",
    "NOT_CONTENT_PATHS",
    "ErrorKey",
    "PathChange",
    "SnapshotCompare",
    "SnapshotLike",
    "compare_snapshots",
    "content_matches",
    "differing_paths",
    "error_keys",
    "is_content_path",
]

ATTRIBUTE_PREFIX: Final = "attributes."
NOT_CONTENT_PATHS: Final = frozenset({"price", "status"})
ERROR_SEVERITY: Final = "error"

ErrorKey = tuple[str, str | None]


class PathChange(StrEnum):
    SAME = "same"
    CHANGED = "changed"
    ADDED = "added"
    REMOVED = "removed"
    UNKNOWN = "unknown"


class SnapshotLike(Protocol):
    """One stored row as the compare reads it (`repositories.listing_health.SnapshotSide`)."""

    @property
    def content_digest(self) -> bytes: ...

    @property
    def field_digests(self) -> Mapping[str, str] | None: ...

    @property
    def normalised_errors(self) -> tuple[Mapping[str, Any], ...] | None: ...

    @property
    def statuses(self) -> tuple[str, ...]: ...

    @property
    def suppressed(self) -> bool: ...

    @property
    def price(self) -> str | None: ...


def is_content_path(path: str) -> bool:
    """`CONTENT_PATHS` membership: every digest key except `price` and `status`."""
    return path not in NOT_CONTENT_PATHS


def _is_attribute(path: str) -> bool:
    return path.startswith(ATTRIBUTE_PREFIX)


def _differs(path: str, change: PathChange) -> bool:
    """A content difference that counts: a changed path, or a non-attribute path that came or
    went (an attribute that only came or went is the marketplace's own merge)."""
    if change is PathChange.CHANGED:
        return True
    return change in (PathChange.ADDED, PathChange.REMOVED) and not _is_attribute(path)


@dataclass(frozen=True, slots=True)
class SnapshotCompare:
    """The result of one pair. `paths` holds only content paths that are not `same` (or every
    known content path as `unknown` when a map is missing). `content` is the whole-content
    verdict: `same`, `changed` (a known path differs, was added or removed) or `unknown`."""

    content: PathChange
    paths: Mapping[str, PathChange]
    maps_known: bool
    new_errors: tuple[Mapping[str, Any], ...] | None
    statuses: tuple[tuple[str, ...], tuple[str, ...]]
    suppressed: tuple[bool, bool]
    price: tuple[str | None, str | None]

    def drift_paths(self) -> list[str]:
        """The content paths that make a `CONTENT_DRIFT` (module docstring), sorted; empty when
        the maps are unknown or when only attributes came or went."""
        if not self.maps_known:
            return []
        return sorted(path for path, change in self.paths.items() if _differs(path, change))

    def timeline_paths(self) -> list[str]:
        """Every content path that is not `same` (the timeline's field list), sorted."""
        return sorted(p for p, c in self.paths.items() if c is not PathChange.SAME)


def _content_keys(digests: Mapping[str, str]) -> dict[str, str]:
    return {k: v for k, v in digests.items() if is_content_path(k)}


def _path_changes(old: Mapping[str, str], new: Mapping[str, str]) -> dict[str, PathChange]:
    out: dict[str, PathChange] = {}
    for path in sorted(set(old) | set(new)):
        if path not in old:
            out[path] = PathChange.ADDED
        elif path not in new:
            out[path] = PathChange.REMOVED
        elif old[path] != new[path]:
            out[path] = PathChange.CHANGED
    return out


def _text(value: object) -> str | None:
    return value if isinstance(value, str) and value else None


def error_keys(items: Iterable[Mapping[str, Any]]) -> dict[ErrorKey, Mapping[str, Any]]:
    """The raising items of one row's `normalised_errors` by `(raw_code, field_hint)`: severity
    `error` or `blocking`. A malformed item (no `raw_code`) is skipped, never raised on."""
    out: dict[ErrorKey, Mapping[str, Any]] = {}
    for item in items:
        if not isinstance(item, Mapping):
            continue
        raw_code = _text(item.get("raw_code"))
        if raw_code is None:
            continue
        severity = item.get("severity")
        raising = (isinstance(severity, str) and severity.lower() == ERROR_SEVERITY) or (
            item.get("blocking") is True
        )
        if raising:
            out.setdefault((raw_code, _text(item.get("field_hint"))), item)
    return out


def _new_errors(
    old: tuple[Mapping[str, Any], ...] | None, new: tuple[Mapping[str, Any], ...] | None
) -> tuple[Mapping[str, Any], ...] | None:
    if old is None or new is None:
        return None
    before = error_keys(old)
    after = error_keys(new)
    return tuple(after[key] for key in sorted(after, key=_sort_key) if key not in before)


def _sort_key(key: ErrorKey) -> tuple[str, str]:
    return key[0], key[1] or ""


def compare_snapshots(previous: SnapshotLike, new: SnapshotLike) -> SnapshotCompare:
    """Compare two rows of one SKU, `previous` first (module docstring)."""
    old_map, new_map = previous.field_digests, new.field_digests
    if old_map is None or new_map is None:
        known = sorted(set(_content_keys(old_map or {})) | set(_content_keys(new_map or {})))
        same = bytes(previous.content_digest) == bytes(new.content_digest)
        content = PathChange.SAME if same else PathChange.UNKNOWN
        paths: Mapping[str, PathChange] = {} if same else dict.fromkeys(known, PathChange.UNKNOWN)
        maps_known = False
    else:
        paths = _path_changes(_content_keys(old_map), _content_keys(new_map))
        content = PathChange.CHANGED if paths else PathChange.SAME
        maps_known = True
    return SnapshotCompare(
        content=content,
        paths=paths,
        maps_known=maps_known,
        new_errors=_new_errors(previous.normalised_errors, new.normalised_errors),
        statuses=(tuple(sorted(set(previous.statuses))), tuple(sorted(set(new.statuses)))),
        suppressed=(bool(previous.suppressed), bool(new.suppressed)),
        price=(previous.price, new.price),
    )


def differing_paths(baseline: SnapshotLike, fresh: SnapshotLike) -> list[str] | None:
    """The content paths that differ and count (`drift_paths`' rule), sorted; None when a map is
    missing and the digests differ, so nobody can say which."""
    if bytes(baseline.content_digest) == bytes(fresh.content_digest):
        return []
    old_map, new_map = baseline.field_digests, fresh.field_digests
    if old_map is None or new_map is None:
        return None
    changes = _path_changes(_content_keys(old_map), _content_keys(new_map))
    return sorted(path for path, change in changes.items() if _differs(path, change))


def content_matches(baseline: SnapshotLike, fresh: SnapshotLike) -> bool:
    """Close rule 1 (module docstring): is `fresh`'s content back to `baseline`'s?"""
    return differing_paths(baseline, fresh) == []
