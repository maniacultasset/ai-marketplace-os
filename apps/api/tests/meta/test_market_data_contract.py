"""v2-6 W3CA-30 (CODE-PLAN T22): the competitor refresh reaches Amazon only through the market
reader view, and the market-data services stay pure. `make lint-imports` enforces both; this
pins that neither contract is loosened or dropped."""

from __future__ import annotations

import configparser
from pathlib import Path

READER_ONLY = "importlinter:contract:market-data-reader-only"
PURE = "importlinter:contract:market-data-pure"
MUTATING_DOORS = {
    "app.workers.adapters",
    "app.workers.publish",
    "app.adapters.base",
    "app.adapters.amazon.adapter",
    "app.adapters.amazon.client",
    "app.adapters.amazon.reports",
    "app.adapters.flipkart",
    "app.adapters.fake",
    "mkos_pipeline",
}


def _lines(value: str) -> set[str]:
    return {line.strip() for line in value.splitlines() if line.strip()}


def _contract(repo_root: Path, name: str) -> configparser.SectionProxy:
    parser = configparser.ConfigParser()
    parser.read(repo_root / ".importlinter", encoding="utf-8")
    assert name in parser.sections(), name
    return parser[name]


def test_refresh_reaches_amazon_only_through_the_reader_view(repo_root: Path) -> None:
    contract = _contract(repo_root, READER_ONLY)
    assert contract["type"] == "forbidden"
    assert _lines(contract["source_modules"]) == {
        "app.services.market_data",
        "app.workers.market_data",
    }
    assert _lines(contract["forbidden_modules"]) == MUTATING_DOORS
    assert "ignore_imports" not in contract
    # the view itself is the one door, so it is never a source here
    assert "app.workers.market_readers" not in _lines(contract["source_modules"])


def test_market_data_services_stay_pure(repo_root: Path) -> None:
    contract = _contract(repo_root, PURE)
    assert _lines(contract["source_modules"]) == {"app.services.market_data"}
    assert {"app.adapters.amazon", "app.adapters.flipkart", "app.workers", "mkos_pipeline"} <= (
        _lines(contract["forbidden_modules"])
    )
    assert "ignore_imports" not in contract


def test_refresh_body_imports_the_view_not_an_adapter() -> None:
    source = (Path(__file__).resolve().parents[2] / "app" / "workers" / "market_data.py").read_text(
        encoding="utf-8"
    )
    assert "from app.workers.market_readers import" in source
    for door in ("app.adapters.base", "app.adapters.amazon.adapter", "app.workers.adapters"):
        assert door not in source, door
