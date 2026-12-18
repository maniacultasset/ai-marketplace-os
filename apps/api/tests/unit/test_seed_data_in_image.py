"""S20: the image's local-only `seed` role loads the fake error map, so the file lives in the
app tree the image copies, never under `apps/api/tests/` (excluded by `.dockerignore`).
W3C-03: the category registry is read at import, so a missing file stops boot; it is checked
the same way, and so is the W3C-13 category pack folder."""

from __future__ import annotations

from fnmatch import fnmatchcase
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[4]


def _rules(text: str) -> list[str]:
    return [
        line.strip().rstrip("/")
        for line in text.splitlines()
        if line.strip() and not line.strip().startswith(("#", "!"))
    ]


def _excluded_by(relative: str, rules: list[str]) -> list[str]:
    """The rules that exclude `relative` or one of its folders. Wider than Docker's matcher
    (`*` crosses `/` here, and `!` re-includes are ignored), so a pass here is a pass there."""
    parts = relative.split("/")
    paths = ["/".join(parts[: i + 1]) for i in range(len(parts))]
    hits = []
    for rule in rules:
        tails = [rule]
        while tails[-1].startswith("**/"):
            tails.append(tails[-1][3:])
        if any(fnmatchcase(p, t) for p in paths for t in tails):
            hits.append(rule)
    return hits


def _ships(path: Path) -> None:
    assert path.is_file()
    relative = path.resolve().relative_to(REPO).as_posix()
    assert relative.startswith("apps/api/app/"), relative
    rules = _rules((REPO / ".dockerignore").read_text(encoding="utf-8"))
    assert not _excluded_by(relative, rules)


@pytest.mark.parametrize(
    "name", ["ERROR_MAP_FAKE_PATH", "ERROR_MAP_AMAZON_PATH", "ERROR_MAP_FLIPKART_PATH"]
)
def test_error_map_ships_in_the_image(name: str) -> None:
    from app import cli

    _ships(getattr(cli, name))


def test_category_registry_ships_in_the_image() -> None:
    from app.core.category_registry import REGISTRY_PATH

    _ships(REGISTRY_PATH)


def test_category_pack_folder_ships_in_the_image() -> None:
    """W3C-13: the scan builders read the pack folder; its lock and every pack file ship."""
    from app.services.category_pack_index import LOCK_NAME, PACKS_DIR

    _ships(PACKS_DIR / LOCK_NAME)
    for path in PACKS_DIR.glob("*.json"):
        _ships(path)


def test_support_levels_ship_in_the_image() -> None:
    """W3C-17: the runtime support levels are read by the app; `docs/` is not in the image."""
    from app.core.support_levels import SUPPORT_LEVELS_PATH

    _ships(SUPPORT_LEVELS_PATH)


@pytest.mark.parametrize(
    "rule",
    [
        "apps/api/app/core",
        "apps/api/app/core/",
        "**/*.json",
        "apps/api/app/**/data",
        "**/data",
        "apps/*/app/core/data/category_registry.json",
    ],
)
def test_a_glob_rule_that_drops_the_registry_is_caught(rule: str) -> None:
    relative = "apps/api/app/core/data/category_registry.json"
    assert _excluded_by(relative, _rules(f"# x\n!{relative}\n{rule}\n")) == [rule.rstrip("/")]


def test_todays_rules_keep_the_registry() -> None:
    rules = _rules((REPO / ".dockerignore").read_text(encoding="utf-8"))
    assert _excluded_by("apps/api/tests/unit/x.py", rules) == ["apps/api/tests"]
    assert not _excluded_by("apps/api/app/core/data/category_registry.json", rules)
