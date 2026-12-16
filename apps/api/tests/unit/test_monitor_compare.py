"""V2-W2 design 5.1, 5.2, 5.4 (pinned cases): `compare_snapshots`, the drift paths, the new
marketplace errors and the baseline match. NULL maps are unknown, never changed."""

from __future__ import annotations

from dataclasses import dataclass, replace
from typing import Any

import pytest
from app.services.monitoring.compare import (
    PathChange,
    compare_snapshots,
    content_matches,
    error_keys,
    is_content_path,
)

H1, H2, H3 = "1" * 64, "2" * 64, "3" * 64
BASE_MAP = {
    "title": H1,
    "description": H1,
    "bullets[0]": H1,
    "bullets[1]": H1,
    "attributes.item_name": H1,
    "attributes.color": H1,
    "price": H1,
    "status": H1,
}
ERROR = {
    "raw_code": "90220",
    "field_hint": "attributes.color",
    "severity": "error",
    "blocking": False,
    "error_code": "MARKETPLACE_REJECTED",
}


@dataclass(frozen=True)
class Side:
    content_digest: bytes = b"same"
    field_digests: dict[str, str] | None = None
    normalised_errors: tuple[dict[str, Any], ...] | None = ()
    statuses: tuple[str, ...] = ("BUYABLE", "DISCOVERABLE")
    suppressed: bool = False
    price: str | None = "499.00"


def test_content_paths_exclude_price_and_status() -> None:
    assert not is_content_path("price") and not is_content_path("status")
    assert is_content_path("title") and is_content_path("attributes.anything")
    assert is_content_path("a_new_content_key")  # defined by exclusion


@pytest.mark.parametrize(
    ("old", "new"),
    [(None, None), (None, dict(BASE_MAP)), (dict(BASE_MAP), None)],
    ids=["null-null", "null-map", "map-null"],
)
def test_a_null_map_is_unknown_never_changed(old: Any, new: Any) -> None:
    got = compare_snapshots(
        Side(field_digests=old, content_digest=b"a"), Side(field_digests=new, content_digest=b"b")
    )
    assert got.content is PathChange.UNKNOWN and not got.maps_known
    assert all(c is PathChange.UNKNOWN for c in got.paths.values())
    assert got.drift_paths() == []


def test_a_null_map_with_an_equal_content_digest_is_same() -> None:
    got = compare_snapshots(Side(field_digests=None), Side(field_digests=dict(BASE_MAP)))
    assert got.content is PathChange.SAME and got.paths == {}


def test_an_oversize_row_stays_unknown_while_the_map_is_null() -> None:
    old = Side(field_digests=dict(BASE_MAP), content_digest=b"a")
    new = Side(field_digests=None, content_digest=b"b")  # over FIELD_DIGESTS_MAX_TEXT
    got = compare_snapshots(old, new)
    assert got.content is PathChange.UNKNOWN and got.drift_paths() == []
    assert got.timeline_paths() == sorted(k for k in BASE_MAP if is_content_path(k))


def test_price_only_and_status_only_changes_are_no_drift() -> None:
    old = Side(field_digests=dict(BASE_MAP))
    for key in ("price", "status"):
        new = Side(field_digests={**BASE_MAP, key: H2}, price="599.00", statuses=("BUYABLE",))
        got = compare_snapshots(old, new)
        assert got.content is PathChange.SAME and got.drift_paths() == []
    assert got.price == ("499.00", "599.00")
    assert got.statuses == (("BUYABLE", "DISCOVERABLE"), ("BUYABLE",))


def test_a_changed_title_is_drift() -> None:
    got = compare_snapshots(
        Side(field_digests=dict(BASE_MAP)), Side(field_digests={**BASE_MAP, "title": H2})
    )
    assert got.paths == {"title": PathChange.CHANGED}
    assert got.drift_paths() == ["title"]


def test_an_attribute_added_or_removed_only_is_timeline_only() -> None:
    added = {**BASE_MAP, "attributes.material": H3}
    removed = {k: v for k, v in BASE_MAP.items() if k != "attributes.color"}
    for new in (added, removed):
        got = compare_snapshots(Side(field_digests=dict(BASE_MAP)), Side(field_digests=new))
        assert got.content is PathChange.CHANGED
        assert got.drift_paths() == []
        assert got.timeline_paths()


def test_a_removed_bullet_is_drift() -> None:
    new = {k: v for k, v in BASE_MAP.items() if k != "bullets[1]"}
    got = compare_snapshots(Side(field_digests=dict(BASE_MAP)), Side(field_digests=new))
    assert got.paths == {"bullets[1]": PathChange.REMOVED}
    assert got.drift_paths() == ["bullets[1]"]


def test_every_content_path_counts_as_drift() -> None:
    """Design 5.3 (review P2): drift is any `CONTENT_PATHS` key, not only the paths Kuinn's
    version wrote; price and status never count."""
    new = {**BASE_MAP, "attributes.color": H2, "title": H2, "price": H2, "status": H2}
    got = compare_snapshots(Side(field_digests=dict(BASE_MAP)), Side(field_digests=new))
    assert got.drift_paths() == ["attributes.color", "title"]


def test_a_description_added_where_ours_was_blank_is_drift() -> None:
    old = {k: v for k, v in BASE_MAP.items() if k != "description"}
    got = compare_snapshots(Side(field_digests=old), Side(field_digests=dict(BASE_MAP)))
    assert got.paths == {"description": PathChange.ADDED}
    assert got.drift_paths() == ["description"]


def test_a_changed_attribute_kuinn_never_sent_is_drift() -> None:
    old = {**BASE_MAP, "attributes.unindexed_thing": H1}
    new = {**BASE_MAP, "attributes.unindexed_thing": H2}
    got = compare_snapshots(Side(field_digests=old), Side(field_digests=new))
    assert got.drift_paths() == ["attributes.unindexed_thing"]


def test_a_null_error_list_is_unknown() -> None:
    known = Side(normalised_errors=(ERROR,))
    assert compare_snapshots(Side(normalised_errors=None), known).new_errors is None
    assert compare_snapshots(known, Side(normalised_errors=None)).new_errors is None


def test_a_new_error_is_keyed_on_raw_code_and_field_hint() -> None:
    got = compare_snapshots(Side(normalised_errors=()), Side(normalised_errors=(ERROR,)))
    assert got.new_errors == (ERROR,)
    other_field = {**ERROR, "field_hint": "attributes.size"}
    got = compare_snapshots(
        Side(normalised_errors=(ERROR,)), Side(normalised_errors=(ERROR, other_field))
    )
    assert got.new_errors == (other_field,)


def test_a_remapped_error_code_with_the_same_raw_code_is_not_new() -> None:
    remapped = {**ERROR, "error_code": "SOMETHING_ELSE", "error_class": "content"}
    got = compare_snapshots(Side(normalised_errors=(ERROR,)), Side(normalised_errors=(remapped,)))
    assert got.new_errors == ()


def test_only_errors_or_blocking_items_raise_and_junk_is_skipped() -> None:
    warning = {**ERROR, "raw_code": "1", "severity": "warning"}
    blocking = {**ERROR, "raw_code": "2", "severity": "warning", "blocking": True}
    junk: Any = ["x", {"severity": "error"}, {"raw_code": 5, "severity": "error"}]
    assert set(error_keys([warning, blocking, *junk])) == {("2", "attributes.color")}


def test_content_matches_the_baseline() -> None:
    base = Side(field_digests=dict(BASE_MAP), content_digest=b"x")
    assert content_matches(base, replace(base, field_digests=None))  # same content_digest
    drifted = Side(field_digests={**BASE_MAP, "title": H2}, content_digest=b"y")
    assert not content_matches(base, drifted)
    back = Side(field_digests={**BASE_MAP, "attributes.material": H3}, content_digest=b"y")
    assert content_matches(base, back)  # only an attribute came: content is back
    bullet_gone = {k: v for k, v in BASE_MAP.items() if k != "bullets[0]"}
    assert not content_matches(base, Side(field_digests=bullet_gone, content_digest=b"y"))
    # a NULL map with a different content digest proves nothing
    assert not content_matches(Side(field_digests=None, content_digest=b"x"), drifted)
