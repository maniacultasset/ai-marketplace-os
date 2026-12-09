"""V2 M1-05: the launch matrix (`docs/v2/launch-matrix.json` and `docs/v2/LAUNCH-MATRIX.md`) and
the capability matrix page (`docs/v2/CAPABILITY-MATRIX.md`) stay equal to their data.

The launch matrix is 16 categories x 5 marketplaces: category availability (`not_available`,
`draft`, `available`) kept apart from marketplace listing support (the contract's
`SupportLevel`), `unknown` where nothing is known; no cell is `live_tested` without a record, and
no category is `available` before a pack is released. The current categories are the check
registry's seed categories. The capability page's table is the 45-cell seed."""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any, get_args

from mkos_schemas.enums import Marketplace
from mkos_schemas.marketplace_config import SupportLevel

REPO = Path(__file__).resolve().parents[4]
DOCS = REPO / "docs/v2"
SEED = REPO / "apps/api/app/db/seed_data"
UNKNOWN = "unknown"
AVAILABILITY = {"not_available", "draft", "available", UNKNOWN}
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


def test_launch_matrix_claims_nothing_unproven() -> None:
    """No `live_tested` cell (no live-test record is cited), no `available` category (no pack is
    released), and a marketplace with no adapter supports nothing."""
    from mkos_schemas.enums import ADAPTER_MARKETPLACES

    for cat in _matrix()["categories"]:
        assert cat["availability"] != "available", cat["id"]
        for marketplace, level in cat["support"].items():
            assert level != "live_tested", (cat["id"], marketplace)
            if marketplace not in {m.value for m in ADAPTER_MARKETPLACES}:
                assert level in ("unsupported", UNKNOWN), (cat["id"], marketplace)
        if cat["availability"] == "not_available":  # nothing to list yet
            assert set(cat["support"].values()) <= {"unsupported", UNKNOWN}, cat["id"]


def test_current_categories_are_the_check_registry_seed() -> None:
    seed = json.loads((SEED / "evaluation_checks.json").read_text(encoding="utf-8"))
    seeded = {c for s in seed["sets"] for c in s["categories"]}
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
