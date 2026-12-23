"""W3C-13: the category pack index loader and its immutability lock
(`app.services.category_pack_index`).

An empty folder is valid. A released pack's bytes are locked: changed bytes, a removed version,
a released file missing from the lock and a locked draft all fail. W3C-11's launch matrix check
reads the shipped index (`test_registry_meta.py`)."""

from __future__ import annotations

import json
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest
from app.services import category_pack_index as cpi
from app.services.category_pack_index import LOCK_NAME, PackLockError, file_digest, load_index
from app.services.category_packs import EMPTY, current_version

FIXTURE = Path(__file__).resolve().parents[4] / "packages/schemas/fixtures/CategoryPack.json"
NOW = datetime(2026, 12, 14, tzinfo=UTC)
SHIPPED = frozenset(
    {
        "ethnic_wear_kurta_sets",
        "jeans",
        "shorts",
        "skirts",
        "track_pants",
        "trousers",
        "tshirts",
    }
)


def pack(category: str = "tshirts", version: int = 1, status: str = "released") -> bytes:
    """A test pack: the contract's golden fixture under another category and version. Its
    content is fixture data, never a real pack value."""
    data: dict[str, Any] = json.loads(FIXTURE.read_text(encoding="utf-8"))
    data.update(category=category, version=version, status=status)
    return json.dumps(data, indent=2).encode("utf-8")


def write(folder: Path, files: dict[str, bytes], lock: dict[str, str] | None = None) -> Path:
    folder.mkdir(exist_ok=True)
    for name, data in files.items():
        (folder / name).write_bytes(data)
    if lock is None:
        lock = {
            name: file_digest(data)
            for name, data in files.items()
            if json.loads(data)["status"] == "released"
        }
    (folder / LOCK_NAME).write_text(json.dumps({"version": 1, "packs": lock}), encoding="utf-8")
    return folder


def test_the_shipped_folder_is_valid_and_releases_the_seven_packs_of_engine_0_13() -> None:
    assert cpi.PACKS_DIR.is_dir() and (cpi.PACKS_DIR / LOCK_NAME).is_file()
    shipped = load_index(cpi.PACKS_DIR)  # raises when a shipped file and the lock differ
    assert {(p.category, p.version, p.status) for p in shipped.packs} == {
        (category, 1, "released") for category in SHIPPED
    }
    cpi.pack_index.cache_clear()
    assert cpi.pack_index() == shipped
    now = datetime.now(UTC)
    assert cpi.pack_version("tshirts", now) == 1
    assert cpi.pack_version("sarees", now) is None
    assert cpi.released_slugs(now) == SHIPPED


def test_an_empty_folder_is_valid(tmp_path: Path) -> None:
    assert load_index(tmp_path) == EMPTY  # no lock, no files
    assert load_index(tmp_path / "absent") == EMPTY
    assert load_index(write(tmp_path / "locked", {})) == EMPTY  # an empty lock


def test_a_released_pack_is_indexed(tmp_path: Path) -> None:
    folder = write(
        tmp_path,
        {
            "tshirts.v1.json": pack(),
            "tshirts.v2.json": pack(version=2),
            "tshirts.v3.json": pack(version=3, status="draft"),
        },
    )
    (folder / ".DS_Store").write_bytes(b"\0")  # a hidden file is skipped
    index = load_index(folder)
    assert [(p.category, p.version, p.status) for p in index.packs] == [
        ("tshirts", 1, "released"),
        ("tshirts", 2, "released"),
        ("tshirts", 3, "draft"),
    ]
    assert current_version(index, "tshirts", NOW) == 2


def test_a_draft_may_change(tmp_path: Path) -> None:
    folder = write(tmp_path, {"tshirts.v1.json": pack(status="draft")})
    (folder / "tshirts.v1.json").write_bytes(pack(status="draft") + b"\n")
    assert current_version(load_index(folder), "tshirts", NOW) is None


def test_guard_must_fail_changed_bytes(tmp_path: Path) -> None:
    folder = write(tmp_path, {"tshirts.v1.json": pack()})
    (folder / "tshirts.v1.json").write_bytes(pack() + b"\n")
    with pytest.raises(PackLockError, match=r"tshirts.v1.json changed after release"):
        load_index(folder)


def test_guard_must_fail_a_removed_version(tmp_path: Path) -> None:
    folder = write(tmp_path, {"tshirts.v1.json": pack(), "tshirts.v2.json": pack(version=2)})
    (folder / "tshirts.v1.json").unlink()
    with pytest.raises(
        PackLockError, match=r"released versions were removed: \['tshirts.v1.json'\]"
    ):
        load_index(folder)


def test_guard_must_fail_a_released_file_not_in_the_lock(tmp_path: Path) -> None:
    folder = write(tmp_path, {"tshirts.v1.json": pack()}, lock={})
    with pytest.raises(PackLockError, match="released but not in"):
        load_index(folder)


def test_guard_must_fail_a_release_turned_back_to_draft(tmp_path: Path) -> None:
    folder = write(tmp_path, {"tshirts.v1.json": pack()})
    (folder / "tshirts.v1.json").write_bytes(pack(status="draft"))
    with pytest.raises(PackLockError, match="is locked but is a draft"):
        load_index(folder)


@pytest.mark.parametrize(
    ("name", "data", "message"),
    [
        ("tshirts.v2.json", pack(), "holds tshirts v1; the name must match"),
        ("jeans.v1.json", pack(), "holds tshirts v1; the name must match"),
        ("tshirts.json", pack(), "is not named"),
        ("tshirts.v01.json", pack(), "is not named"),
        ("tshirts.v1.json", b"{}", "is not a valid category pack"),
        ("tshirts.v1.json", b"not json", "is not a valid category pack"),
    ],
)
def test_guard_must_fail_a_bad_pack_file(
    tmp_path: Path, name: str, data: bytes, message: str
) -> None:
    folder = write(tmp_path, {name: data}, lock={})
    with pytest.raises(PackLockError, match=message):
        load_index(folder)


@pytest.mark.parametrize(
    ("text", "message"),
    [
        ('{"version": 1, "packs": {}, "packs": {}}', "repeated key"),
        ('{"version": 1, "packs": {"tshirts.v1.json": NaN}}', "NaN is not allowed"),
        ('{"version": 2, "packs": {}}', "version must be 1"),
        ('{"version": true, "packs": {}}', "version must be 1"),
        ('{"packs": {}}', "exactly 'version' and 'packs'"),
        ('{"version": 1, "packs": []}', "'packs' must be an object"),
        ('{"version": 1, "packs": {"tshirts": "' + "0" * 64 + '"}}', "is not a pack file name"),
        ('{"version": 1, "packs": {"tshirts.v1.json": "ABC"}}', "sha256 hex digest"),
        ("[", "is not JSON"),
    ],
)
def test_guard_must_fail_a_bad_lock(tmp_path: Path, text: str, message: str) -> None:
    (tmp_path / LOCK_NAME).write_text(text, encoding="utf-8")
    with pytest.raises(PackLockError, match=message):
        load_index(tmp_path)


def test_guard_must_fail_a_duplicate_version_cannot_be_written(tmp_path: Path) -> None:
    """One file per (category, version): its name is the key, and the content must match it."""
    folder = write(tmp_path, {"tshirts.v1.json": pack(), "tshirts.v2.json": pack()})
    with pytest.raises(PackLockError, match=r"tshirts\.v2\.json holds tshirts v1"):
        load_index(folder)
