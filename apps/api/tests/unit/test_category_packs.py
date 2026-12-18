"""W3C-12: the category pack version rules (`app.services.category_packs`), pure.

No pack gives None; a draft is never picked; the highest released version whose
`effective_from` is at or before `as_of` wins; a repeated (category, version) is refused."""

from __future__ import annotations

import ast
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from app.services import category_packs as cp
from app.services.category_packs import PackRef, build_index, current_version

NOW = datetime(2026, 12, 14, 12, 0, tzinfo=UTC)
DAY = timedelta(days=1)


def ref(category: str, version: int, status: str = "released", at: datetime = NOW - DAY) -> PackRef:
    return PackRef(category=category, version=version, status=status, effective_from=at)  # type: ignore[arg-type]


def test_no_pack_gives_none() -> None:
    assert current_version(cp.EMPTY, "tshirts", NOW) is None
    assert current_version(build_index([ref("jeans", 1)]), "tshirts", NOW) is None
    assert cp.released_categories(cp.EMPTY, NOW) == frozenset()


@pytest.mark.parametrize("category", [None, ""])
def test_no_category_gives_none(category: str | None) -> None:
    assert current_version(build_index([ref("tshirts", 1)]), category, NOW) is None


def test_a_draft_is_never_picked() -> None:
    index = build_index([ref("tshirts", 1, "draft")])
    assert current_version(index, "tshirts", NOW) is None
    assert cp.released_categories(index, NOW) == frozenset()
    index = build_index([ref("tshirts", 1), ref("tshirts", 2, "draft")])
    assert current_version(index, "tshirts", NOW) == 1


def test_the_highest_released_version_in_effect_wins() -> None:
    index = build_index(
        [ref("tshirts", 3, at=NOW + DAY), ref("tshirts", 1), ref("tshirts", 2, at=NOW)]
    )
    assert current_version(index, "tshirts", NOW - DAY) == 1
    assert current_version(index, "tshirts", NOW) == 2  # at effective_from exactly
    assert current_version(index, "tshirts", NOW + DAY) == 3
    assert cp.released_categories(index, NOW - 2 * DAY) == frozenset()
    assert cp.released_categories(index, NOW) == {"tshirts"}


def test_the_highest_version_wins_over_a_later_effective_from() -> None:
    index = build_index([ref("tshirts", 2, at=NOW - 2 * DAY), ref("tshirts", 1, at=NOW - DAY)])
    assert current_version(index, "tshirts", NOW) == 2


def test_categories_do_not_mix() -> None:
    index = build_index([ref("tshirts", 1), ref("jeans", 4)])
    assert current_version(index, "tshirts", NOW) == 1
    assert current_version(index, "jeans", NOW) == 4
    assert cp.released_categories(index, NOW) == {"tshirts", "jeans"}


@pytest.mark.parametrize("second", ["released", "draft"])
def test_guard_must_fail_a_repeated_version_is_refused(second: str) -> None:
    with pytest.raises(cp.DuplicatePackError, match="tshirts v1 is given twice"):
        build_index([ref("tshirts", 1), ref("tshirts", 1, second)])


def test_the_index_is_sorted() -> None:
    index = build_index([ref("tshirts", 2), ref("jeans", 1), ref("tshirts", 1)])
    assert [(p.category, p.version) for p in index.packs] == [
        ("jeans", 1),
        ("tshirts", 1),
        ("tshirts", 2),
    ]


@pytest.mark.parametrize(
    ("kwargs", "message"),
    [
        ({"version": 0}, "1 or more"),
        ({"version": True}, "must be an integer"),
        ({"status": "live"}, "unknown status"),
        ({"effective_from": datetime(2026, 12, 1)}, "needs a timezone"),
        ({"category": ""}, "needs its category"),
    ],
)
def test_guard_must_fail_a_bad_pack_row_is_refused(kwargs: dict[str, object], message: str) -> None:
    values: dict[str, object] = {
        "category": "tshirts",
        "version": 1,
        "status": "released",
        "effective_from": NOW,
    }
    values.update(kwargs)
    with pytest.raises(ValueError, match=message):
        PackRef(**values)  # type: ignore[arg-type]


def test_a_naive_as_of_is_refused() -> None:
    with pytest.raises(ValueError, match="as_of needs a timezone"):
        current_version(cp.EMPTY, "tshirts", datetime(2026, 12, 1))
    with pytest.raises(ValueError, match="as_of needs a timezone"):
        cp.released_categories(cp.EMPTY, datetime(2026, 12, 1))


def test_the_rules_import_only_the_stdlib_and_the_contract() -> None:
    tree = ast.parse(Path(cp.__file__).read_text(encoding="utf-8"))
    roots = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            roots |= {a.name.split(".")[0] for a in node.names}
        elif isinstance(node, ast.ImportFrom) and node.module:
            roots.add(node.module.split(".")[0])
    assert roots <= {
        "__future__",
        "collections",
        "dataclasses",
        "datetime",
        "typing",
        "mkos_schemas",
    }
