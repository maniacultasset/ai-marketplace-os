"""V2 M1-05: the launch matrix (`docs/v2/launch-matrix.json` and `docs/v2/LAUNCH-MATRIX.md`) and
the capability matrix page (`docs/v2/CAPABILITY-MATRIX.md`) stay equal to their data.

The launch matrix is 16 categories x 5 marketplaces: category availability (`not_available`,
`draft`, `available`) kept apart from marketplace listing support (the contract's
`SupportLevel`), `unknown` where nothing is known; a level above `unsupported` carries a note,
`live_tested` cites its live-test record and `available` its released pack, and listing support
needs the marketplace's `write` capability in the capability seed. The current categories are the check
registry's seed categories. The capability page's table is the 45-cell seed.

W3C-17: the app's runtime copy (`app/core/data/support_levels.json`) holds the same 16x5 values,
so the evidence rules above hold for what the app reads.

W4-D04: the matrix page's dated evidence check names each cell that could move and what would
move it, at the level the JSON holds, so a cell cannot move without that table moving too."""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any, get_args

import pytest
from mkos_schemas.enums import Marketplace
from mkos_schemas.marketplace_config import CategoryAvailability, SupportLevel

REPO = Path(__file__).resolve().parents[4]
DOCS = REPO / "docs/v2"
SEED = REPO / "apps/api/app/db/seed_data"
UNKNOWN = "unknown"
# W3C-16: the contract's `CategoryAvailability`, plus the matrix's own `unknown`
AVAILABILITY = set(get_args(CategoryAvailability)) | {UNKNOWN}
GROUPS = {"current", "agreed", "candidate", "unknown"}


def _matrix() -> dict[str, Any]:
    data: dict[str, Any] = json.loads((DOCS / "launch-matrix.json").read_text(encoding="utf-8"))
    return data


def _table(text: str, header: str) -> list[list[str]]:
    """The markdown table whose header row starts with `header`, as cells (backticks dropped)."""
    lines = text.splitlines()
    start = next(i for i, line in enumerate(lines) if line.startswith(f"| {header} |"))
    rows = []
    for line in lines[start + 2 :]:
        if not line.startswith("|"):
            break
        rows.append([c.strip().strip("`") for c in line.strip().strip("|").split("|")])
    return rows


def test_launch_matrix_is_16_categories_by_5_marketplaces() -> None:
    data = _matrix()
    assert data["marketplaces"] == [m.value for m in Marketplace]
    cats = data["categories"]
    assert len(cats) == 16
    assert len({c["id"] for c in cats}) == 16
    levels = set(get_args(SupportLevel)) | {UNKNOWN}
    for cat in cats:
        assert set(cat) == {
            "id",
            "name",
            "group",
            "availability",
            "availability_note",
            "support",
            "support_notes",
        }
        assert re.fullmatch(r"[a-z0-9_]{2,64}", cat["id"]), cat["id"]
        assert cat["group"] in GROUPS and cat["availability"] in AVAILABILITY
        assert list(cat["support"]) == data["marketplaces"]
        assert set(cat["support"].values()) <= levels, cat["id"]
        assert set(cat["support_notes"]) <= set(data["marketplaces"])
        assert cat["availability_note"].strip()


LIVE_RECORD = "Live-test record:"
RELEASED_PACK = "Released pack:"


def test_launch_matrix_claims_nothing_unproven() -> None:
    """A level above `unsupported` says why (a support note); `live_tested` cites its live-test
    record and `available` its released pack, in the note; a marketplace with no adapter supports
    nothing. A promotion with evidence passes without editing this test."""
    from mkos_schemas.enums import ADAPTER_MARKETPLACES

    for cat in _matrix()["categories"]:
        if cat["availability"] == "available":
            assert RELEASED_PACK in cat["availability_note"], cat["id"]
        for marketplace, level in cat["support"].items():
            where = (cat["id"], marketplace)
            note = cat["support_notes"].get(marketplace, "")
            if level not in ("unsupported", UNKNOWN):
                assert note.strip(), where
            if level == "live_tested":
                assert LIVE_RECORD in note, where
            if marketplace not in {m.value for m in ADAPTER_MARKETPLACES}:
                assert level in ("unsupported", UNKNOWN), where
        if cat["availability"] == "not_available":  # nothing to list yet
            assert set(cat["support"].values()) <= {"unsupported", UNKNOWN}, cat["id"]


def test_listing_support_needs_the_marketplace_write_capability() -> None:
    """A cell above `unsupported` only where the capability seed can write to that marketplace."""
    seed = json.loads((SEED / "marketplace_capabilities.json").read_text(encoding="utf-8"))
    write = {
        e["marketplace"]: next(r for r in e["capabilities"] if r["capability"] == "write")
        for e in seed
    }
    for cat in _matrix()["categories"]:
        for marketplace, level in cat["support"].items():
            if level not in ("unsupported", UNKNOWN):
                cell = write[marketplace]
                assert cell["status"] != "unsupported", (cat["id"], marketplace)
                assert cell["access"] == "yes", (cat["id"], marketplace)


def test_current_categories_are_the_check_registry_seed() -> None:
    # W3C-25: the seed lists no category; its scopes are the registry's health-scored rows
    from app.db.platform_loads import load_check_file

    seeded = {p.category for p in load_check_file(SEED / "evaluation_checks.json")}
    current = {c["id"] for c in _matrix()["categories"] if c["group"] == "current"}
    assert current == seeded and len(current) == 7
    agreed = {c["id"] for c in _matrix()["categories"] if c["group"] == "agreed"}
    assert agreed == {"shirts", "tops", "kurtis"}  # V2-DECISIONS 33(d)


def test_launch_matrix_doc_is_the_json() -> None:
    data = _matrix()
    rows = _table((DOCS / "LAUNCH-MATRIX.md").read_text(encoding="utf-8"), "Category")
    expected = [
        [
            c["name"],
            c["id"],
            c["group"],
            c["availability"],
            *(c["support"][m] for m in data["marketplaces"]),
        ]
        for c in data["categories"]
    ]
    assert rows == expected


def test_capability_doc_is_the_45_cell_seed() -> None:
    seed = json.loads((SEED / "marketplace_capabilities.json").read_text(encoding="utf-8"))
    cells = {
        (e["marketplace"], r["capability"]): f"{r['access']} / {r['status']}"
        for e in seed
        for r in e["capabilities"]
    }
    assert len(cells) == 45
    text = (DOCS / "CAPABILITY-MATRIX.md").read_text(encoding="utf-8")
    rows = _table(text, "Capability | Amazon")
    marketplaces = [e["marketplace"] for e in seed]
    documented = {
        (marketplace, row[0]): cell
        for row in rows
        for marketplace, cell in zip(marketplaces, row[1:], strict=True)
    }
    assert documented == cells
    assert "45 cells" in text


def _parity_problems(table: Any, data: dict[str, Any]) -> list[str]:
    """W3C-17: where the app's runtime table differs from the launch matrix (empty: equal)."""
    found: list[str] = []
    if list(table.marketplaces) != data["marketplaces"]:
        found.append("marketplaces differ")
    if table.as_of != data["as_of"]:
        found.append("as_of differs")
    runtime = [(c.id, c.availability, dict(c.support)) for c in table.categories]
    matrix = [(c["id"], c["availability"], c["support"]) for c in data["categories"]]
    if [r[0] for r in runtime] != [m[0] for m in matrix]:
        found.append("categories differ or are out of order")
    for got, want in zip(runtime, matrix, strict=False):
        if got != want:
            found.append(f"{want[0]}: runtime {got[1:]} != matrix {want[1:]}")
    return found


def test_the_runtime_support_levels_are_the_matrix() -> None:
    """W3C-17: every availability and support cell the app reads equals the matrix, in order."""
    from app.core.support_levels import support_levels

    table = support_levels()
    assert _parity_problems(table, _matrix()) == []
    assert len(table.categories) == 16
    assert sum(len(c.support) for c in table.categories) == 80


@pytest.mark.parametrize(
    "mutate",
    [
        lambda d: d["categories"][0]["support"].update(amazon="live_tested"),
        lambda d: d["categories"][2].update(availability="available"),
        lambda d: d["categories"].pop(),
        lambda d: d["categories"].reverse(),
        lambda d: d.update(as_of="2027-01-01"),
    ],
)
def test_guard_must_fail_a_runtime_table_that_drifts_from_the_matrix(mutate: Any) -> None:
    from app.core import support_levels as sl

    data = json.loads(sl.SUPPORT_LEVELS_PATH.read_text(encoding="utf-8"))
    mutate(data)
    assert _parity_problems(sl.parse(data), _matrix())


AMAZON_COMPETITOR_OPERATIONS = (
    "getListingsItem",
    "getCompetitivePricing",
    "getCompetitiveSummary",
    "searchCatalogItems",
    "getCatalogItem",
)


def test_amazon_competitor_read_cells_cite_public_urls() -> None:
    """W3CA-06: every SP-API operation named in the Amazon `read_offer` and `catalog_search`
    restrictions has a public source with a URL and a checked date in STAGED-MARKETPLACES.md."""
    seed = json.loads((SEED / "marketplace_capabilities.json").read_text(encoding="utf-8"))
    amazon = next(e for e in seed if e["marketplace"] == "amazon")
    restrictions = " ".join(
        r["restrictions"]
        for r in amazon["capabilities"]
        if r["capability"] in {"read_offer", "catalog_search"}
    )
    named = [op for op in AMAZON_COMPETITOR_OPERATIONS if op in restrictions]
    assert named == list(AMAZON_COMPETITOR_OPERATIONS)
    text = (DOCS / "STAGED-MARKETPLACES.md").read_text(encoding="utf-8")
    heading = "### Amazon competitor reads"
    assert heading in text
    section = text.split(heading, 1)[1].split("\n#", 1)[0]
    sources = dict(re.findall(r"^- \[(A\d+)\] (.+?)(?=^- \[|^\S|\Z)", section, re.M | re.S))
    assert sources
    for key, body in sources.items():
        assert "https://" in body, key
        assert "(2026-12-14)" in body, key
    for op in named:
        cited = [key for key, body in sources.items() if f"`{op}`" in body]
        assert cited, f"{op} has no source"


EVIDENCE_CHECK = "## Evidence check (W4-D04, 19 Dec 2026)"
WIDE_ROWS = {
    "Flipkart, every cell": ("flipkart",),
    "Myntra, Meesho, Nykaa, every cell": ("myntra", "meesho", "nykaa"),
}
WIDE_LEVEL = "unsupported; the 2 unnamed rows unknown"


def _evidence_problems(text: str, data: dict[str, Any]) -> list[str]:
    """W4-D04: where the evidence-check table differs from the matrix (empty: equal)."""
    section = text.split(EVIDENCE_CHECK, 1)[1].split("\n## ", 1)[0]
    rows = [[c.replace("`", "") for c in row] for row in _table(section, "Cell")]
    cats = {c["id"]: c for c in data["categories"]}
    found: list[str] = []
    for cell, level, why in rows:
        if not why.strip():
            found.append(f"{cell}: no evidence named")
        if cell in WIDE_ROWS:
            for marketplace in WIDE_ROWS[cell]:
                for cat in data["categories"]:
                    want = UNKNOWN if cat["group"] == UNKNOWN else "unsupported"
                    if cat["support"][marketplace] != want:
                        found.append(f"{cell}: {cat['id']} on {marketplace}")
            if level != WIDE_LEVEL:
                found.append(f"{cell}: {level}")
        elif cell.startswith("Amazon "):
            got = cats[cell.removeprefix("Amazon ")]["support"]["amazon"]
            if got != level:
                found.append(f"{cell}: doc {level} != matrix {got}")
        else:
            got = cats[cell.removesuffix(" availability")]["availability"]
            if got != level:
                found.append(f"{cell}: doc {level} != matrix {got}")
    named = {r[0] for r in rows}
    above = {
        f"Amazon {c['id']}"
        for c in data["categories"]
        if c["support"]["amazon"] != "unsupported" and c["group"] != UNKNOWN
    }
    if not above <= named:
        found.append(f"Amazon cells above unsupported not in the check: {sorted(above - named)}")
    return found


def test_the_evidence_check_states_the_matrix() -> None:
    """W4-D04: the dated evidence check names every Amazon cell above `unsupported` and every
    staged marketplace, each with what would move it, at the level the JSON holds. A cell moved
    without editing this table fails here."""
    text = (DOCS / "LAUNCH-MATRIX.md").read_text(encoding="utf-8")
    assert EVIDENCE_CHECK in text
    data = _matrix()
    assert _evidence_problems(text, data) == []
    staged = {m.value for m in Marketplace} - {"amazon", "flipkart"}
    assert {m for ms in WIDE_ROWS.values() for m in ms} == staged | {"flipkart"}


@pytest.mark.parametrize(
    "mutate",
    [
        lambda d: d["categories"][0]["support"].update(amazon="live_tested"),
        lambda d: d["categories"][2]["support"].update(amazon="limited"),
        lambda d: d["categories"][7].update(availability="draft"),
        lambda d: d["categories"][10]["support"].update(nykaa="limited"),
        lambda d: d["categories"][14]["support"].update(flipkart="unsupported"),
        lambda d: d["categories"][13]["support"].update(amazon="limited"),
    ],
)
def test_guard_must_fail_a_matrix_cell_moved_without_the_evidence_check(mutate: Any) -> None:
    data = _matrix()
    mutate(data)
    text = (DOCS / "LAUNCH-MATRIX.md").read_text(encoding="utf-8")
    assert _evidence_problems(text, data)


REGISTRY = REPO / "apps/api/app/core/data/category_registry.json"


def _offered_too_early(data: dict[str, Any], registry: dict[str, Any]) -> list[str]:
    """W4-D1: matrix categories that are not yet available but sit in the category registry
    without the per-tenant `new_categories_enabled` switch, so the picker could offer them
    (empty: none). A V1 switch such as `category_lamps_enabled` does not count: it is one
    setting for every tenant, so the row would be offered to all once that switch is on."""
    rows = {r["slug"]: r for r in registry["categories"]}
    return [
        c["id"]
        for c in data["categories"]
        if c["availability"] in ("not_available", UNKNOWN)
        and c["id"] in rows
        and rows[c["id"]].get("switch") != "new_categories_enabled"
    ]


def test_a_category_not_yet_available_is_never_an_open_registry_row() -> None:
    """W4-D1: shirts, tops, kurtis and the candidates stay `not_available` without a record. A
    registry row for one must carry a switch (`new_categories_enabled`), so it is listed off, not
    offered, until its data and pack land."""
    registry = json.loads(REGISTRY.read_text(encoding="utf-8"))
    assert _offered_too_early(_matrix(), registry) == []


def test_guard_must_fail_an_open_registry_row_for_a_not_available_category() -> None:
    registry = json.loads(REGISTRY.read_text(encoding="utf-8"))
    registry["categories"].append({"slug": "shirts", "label": "Shirts"})
    assert _offered_too_early(_matrix(), registry) == ["shirts"]
    registry["categories"][-1]["switch"] = "category_lamps_enabled"
    assert _offered_too_early(_matrix(), registry) == ["shirts"]
    registry["categories"][-1]["switch"] = "new_categories_enabled"
    assert _offered_too_early(_matrix(), registry) == []
