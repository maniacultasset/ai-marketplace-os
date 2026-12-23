"""W3C-13: the shipped category pack index and its immutability lock.

Q16 (proposed): the backend learns that a pack is released from a vendored copy of the released
pack files, `app/core/data/category_packs/<category>.v<version>.json`, each a
`mkos_schemas.marketplace_config.CategoryPack`. Nothing writes them at runtime; a new version is
a reviewed file added next to the old ones. `scripts/ci/vendor_category_packs.py` makes the files and
the lock from the engine commit `PIPELINE_REF` pins (docs/runbooks/ENGINE-PIN.md).

`category_packs.lock.json` (in the same folder) holds the sha256 of every released file:
`{"version": 1, "packs": {"<file name>": "<sha256 hex>"}}`. A released version never changes
and is never removed, so `load_index` refuses:

- a released file whose bytes differ from its lock entry, or that has no lock entry;
- a lock entry whose file is gone (a removed version), or whose file is a draft;
- a file whose name is not `<category>.v<version>.json` of its own content, a file that is not
  a valid pack, and a repeated key or a NaN token in the lock (hidden dot files are skipped).

These checks see only one side of a change: they pass when a released file and its lock entry
change or go together. `scripts/ci/pack_lock_check.py` (run by `make contracts`) covers the
other side: every entry in the base branch's lock must still be there with the same digest.

Draft files are not locked: they may change until they are released. An empty folder (no pack
files, an empty lock or none) is valid and gives no pack. Today no pack is released.

`pack_index()` reads the shipped folder once; `pack_version(category, as_of)` is the one place
the scan builders ask which version a listing is scored against
(`category_packs.current_version`).
"""

from __future__ import annotations

import hashlib
import json
import re
from datetime import datetime
from functools import lru_cache
from pathlib import Path
from typing import Any, Final

from mkos_schemas.marketplace_config import CategoryPack

from app.services.category_packs import (
    RELEASED,
    PackIndex,
    PackRef,
    build_index,
    current_version,
    released_categories,
)

__all__ = [
    "LOCK_NAME",
    "PACKS_DIR",
    "PackLockError",
    "file_digest",
    "load_index",
    "pack_index",
    "pack_version",
    "released_slugs",
]

PACKS_DIR: Final = Path(__file__).resolve().parents[1] / "core" / "data" / "category_packs"
LOCK_NAME: Final = "category_packs.lock.json"
LOCK_VERSION: Final = 1
_FILE: Final = re.compile(r"^(?P<category>[a-z0-9_]{2,64})\.v(?P<version>[1-9][0-9]{0,8})\.json$")
_SHA256: Final = re.compile(r"^[0-9a-f]{64}$")


class PackLockError(ValueError):
    """The pack folder breaks the lock or holds a bad file (module docstring)."""


def file_digest(data: bytes) -> str:
    """The lock's digest of a pack file: sha256 of its bytes, lower-case hex."""
    return hashlib.sha256(data).hexdigest()


def _no_constant(token: str) -> Any:
    raise PackLockError(f"{token} is not allowed in the pack lock")


def _no_repeats(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    keys = [k for k, _ in pairs]
    repeats = sorted({k for k in keys if keys.count(k) > 1})
    if repeats:
        raise PackLockError(f"repeated key in the pack lock: {repeats}")
    return dict(pairs)


def _read_lock(path: Path) -> dict[str, str]:
    if not path.is_file():
        return {}
    try:
        data = json.loads(
            path.read_text(encoding="utf-8"),
            parse_constant=_no_constant,
            object_pairs_hook=_no_repeats,
        )
    except json.JSONDecodeError as exc:
        raise PackLockError(f"{LOCK_NAME} is not JSON: {exc}") from None
    if not isinstance(data, dict) or set(data) != {"version", "packs"}:
        raise PackLockError(f"{LOCK_NAME} must hold exactly 'version' and 'packs'")
    if data["version"] != LOCK_VERSION or isinstance(data["version"], bool):
        raise PackLockError(f"{LOCK_NAME} version must be {LOCK_VERSION}")
    packs = data["packs"]
    if not isinstance(packs, dict):
        raise PackLockError(f"{LOCK_NAME} 'packs' must be an object")
    for name, digest in packs.items():
        if not _FILE.fullmatch(name):
            raise PackLockError(f"{LOCK_NAME}: {name!r} is not a pack file name")
        if not isinstance(digest, str) or not _SHA256.fullmatch(digest):
            raise PackLockError(f"{LOCK_NAME}: {name} needs a lower-case sha256 hex digest")
    return dict(packs)


def _pack(path: Path, data: bytes) -> CategoryPack:
    match = _FILE.fullmatch(path.name)
    if match is None:
        raise PackLockError(f"{path.name} is not named <category>.v<version>.json")
    try:
        pack = CategoryPack.model_validate_json(data)
    except ValueError as exc:  # pydantic's ValidationError is a ValueError
        raise PackLockError(f"{path.name} is not a valid category pack: {exc}") from None
    if (pack.category, pack.version) != (match["category"], int(match["version"])):
        raise PackLockError(
            f"{path.name} holds {pack.category} v{pack.version}; the name must match its content"
        )
    return pack


def load_index(directory: Path) -> PackIndex:
    """The packs in `directory`, checked against its lock (module docstring)."""
    lock = _read_lock(directory / LOCK_NAME)
    files = (
        sorted(
            p
            for p in directory.iterdir()
            if p.is_file() and p.name != LOCK_NAME and not p.name.startswith(".")
        )
        if directory.is_dir()
        else []
    )
    refs: list[PackRef] = []
    released: set[str] = set()
    for path in files:
        data = path.read_bytes()
        pack = _pack(path, data)
        if pack.status == RELEASED:
            released.add(path.name)
            locked = lock.get(path.name)
            if locked is None:
                raise PackLockError(f"{path.name} is released but not in {LOCK_NAME}")
            if locked != file_digest(data):
                raise PackLockError(f"{path.name} changed after release (its lock digest differs)")
        elif path.name in lock:
            raise PackLockError(f"{path.name} is locked but is a draft")
        refs.append(
            PackRef(
                category=pack.category,
                version=pack.version,
                status=pack.status,
                effective_from=pack.effective_from,
            )
        )
    gone = sorted(set(lock) - {p.name for p in files})
    if gone:
        raise PackLockError(f"released versions were removed: {gone}")
    return build_index(refs)


@lru_cache(maxsize=1)
def pack_index() -> PackIndex:
    """The shipped packs, read and checked once."""
    return load_index(PACKS_DIR)


def pack_version(category: str | None, as_of: datetime) -> int | None:
    """The shipped pack version a listing of `category` is scored against at `as_of`."""
    return current_version(pack_index(), category, as_of)


def released_slugs(as_of: datetime) -> frozenset[str]:
    """The categories with a shipped released pack in effect at `as_of`."""
    return released_categories(pack_index(), as_of)
