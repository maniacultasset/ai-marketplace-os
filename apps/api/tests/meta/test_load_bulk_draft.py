"""v2-2 T27, T28 (AC14): `make load-bulk-draft` (scripts/load/bulk_draft.py, bulk_draft.sh).

The generated 200-row XLSX reads as 200 valid rows through the real reader and CSV parser; the
planned polls stay under 100 requests a minute per tenant; the thresholds are AC14's; non-local
URLs are refused; the sources hold no Locust and only local URLs; the wrapper turns on exactly
the one V2 switch and no limit; the Makefile target exists and no workflow runs it."""

from __future__ import annotations

import importlib.util
import re
import sys
from pathlib import Path
from types import ModuleType
from typing import Any

import pytest
from app.services.imports.csv_file import iter_rows, parse_upload
from app.services.imports.row_model import normalize_row, validate_row
from app.services.imports.xlsx_reader import xlsx_to_csv

SCRIPT = "scripts/load/bulk_draft.py"
WRAPPER = "scripts/load/bulk_draft.sh"


@pytest.fixture
def load(repo_root: Path) -> ModuleType:
    if "load_bulk_draft" in sys.modules:
        return sys.modules["load_bulk_draft"]
    spec = importlib.util.spec_from_file_location("load_bulk_draft", repo_root / SCRIPT)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules["load_bulk_draft"] = module
    spec.loader.exec_module(module)
    return module


def test_xlsx_generator_200_rows_valid(load: ModuleType) -> None:
    converted = xlsx_to_csv(load.make_xlsx(200, "RUN1"))
    assert converted.sheet == "Products" and converted.sheets == ["Products"]
    assert parse_upload(converted.csv).row_count == 200
    skus: set[str] = set()
    for row in iter_rows(converted.csv):
        assert row.error is None
        result = validate_row(normalize_row(row.cells), brands=())
        assert result.errors == [], (row.row_number, result.errors)
        skus.add(row.cells["seller_sku"])
    assert len(skus) == 200 and all(s.startswith("LOAD-RUN1-") for s in skus)
    assert load.make_xlsx(2, "RUN2") != load.make_xlsx(2, "RUN3")


@pytest.mark.parametrize("phase", ["import", "draft", "bharat"])
def test_rate_budget_under_100_per_min(load: ModuleType, phase: str) -> None:
    plan = load.plan_polls(phase)
    assert plan.interval_s >= 3.0
    assert plan.peak_per_min <= 100
    combined = load.plan_polls("import").peak_per_min + load.plan_polls("draft").peak_per_min
    assert combined <= 100


def test_unknown_phase_refused(load: ModuleType) -> None:
    with pytest.raises(ValueError, match="unknown phase"):
        load.plan_polls("other")


def _report(**counts: Any) -> dict[str, Any]:
    base: dict[str, Any] = {
        "import_imported": 200,
        "import_failed": 0,
        "drafts_succeeded": 200,
        "dead_letters": 0,
        "server_errors": 0,
        "rate_limited": 0,
        "bharat_generation_start_s": 12.0,
        "tenant_requests_peak_per_min": {"acme": 40, "bharat": 10},
        "rows": {"outcome": "succeeded", "counts": {"drafted": 200, "failed": 0}},
    }
    base.update(counts)
    return {"counts": base}


@pytest.mark.parametrize(
    ("counts", "missed"),
    [
        ({}, None),
        ({"import_imported": 199, "import_failed": 1}, "import"),
        ({"drafts_succeeded": 199}, "draft"),
        ({"dead_letters": 1}, "dead letters"),
        ({"server_errors": 1}, "5xx"),
        ({"rate_limited": 1}, "429"),
        ({"bharat_generation_start_s": 60.5}, "60 s"),
        ({"bharat_generation_start_s": None}, "60 s"),
        ({"tenant_requests_peak_per_min": {"acme": 101}}, "acme sent 101"),
        ({"rows": None}, "per-row state"),
        ({"rows": {"outcome": "partial", "counts": {"drafted": 199, "failed": 1}}}, "partial"),
        ({"rows": {"outcome": "succeeded", "counts": {"drafted": 199, "failed": 0}}}, "rows"),
        ({"rows": {"outcome": "running", "counts": {"drafted": 200, "failed": 0}}}, "running"),
    ],
)
def test_thresholds_match_ac14(
    load: ModuleType, counts: dict[str, Any], missed: str | None
) -> None:
    assert load.THRESHOLDS == {
        "import_rows": 200,
        "import_failed_rows_max": 0,
        "drafts": 200,
        "drafts_succeeded_min": 200,
        "dead_letters_max": 0,
        "server_errors_max": 0,
        "rate_limited_max": 0,
        "bharat_generation_start_max_s": 60,
        "tenant_requests_per_min_max": 100,
        "rows_drafted_min": 200,
        "rows_failed_max": 0,
    }
    found = load.failures(_report(**counts))
    if missed is None:
        assert found == []
    else:
        assert len(found) == 1 and missed in found[0], found


@pytest.mark.parametrize(
    "url", ["http://10.0.0.5:8000", "https://127.0.0.1:8000", "http://example.com"]
)
def test_local_urls_only(load: ModuleType, url: str) -> None:
    assert load.main(["--base-url", url]) == 2


def test_sources_local_only_no_locust(repo_root: Path) -> None:
    for name in (SCRIPT, WRAPPER):
        text = (repo_root / name).read_text(encoding="utf-8")
        assert not re.search(r"^\s*(import|from) locust", text, re.MULTILINE)
        for url in re.findall(r"https?://[^\s\"'$*|)]+", text):
            assert url.startswith(
                ("http://127.0.0.1", "http://localhost", "https://cdn.example.com")
            ), url
    assert "follow_redirects=False" in (repo_root / SCRIPT).read_text(encoding="utf-8")


def test_wrapper_turns_on_the_one_switch_only(repo_root: Path) -> None:
    """T28 1: the extra env holds exactly the V2 switch line, no limit or rate key (Week 1: the
    one switch `LISTING_HEALTH_ENABLED`, values `off|pilot|on`)."""
    wrapper = (repo_root / WRAPPER).read_text(encoding="utf-8")
    lines = re.findall(r"printf '%s\\n' ((?:\"[^\"]*\" ?)+)>\"\$env_file\"", wrapper)
    assert lines == ['"LISTING_HEALTH_ENABLED=on" '], lines
    assert not re.search(r"_LIMIT|RATE", wrapper.split("trap cleanup EXIT", 1)[1])
    assert "set -euo pipefail" in wrapper
    assert 'FRESH_ENV_FILE="$env_file" scripts/e2e/lib/fresh_stack.sh up --profile acceptance' in (
        wrapper.replace("\n", " ")
    )
    assert "trap cleanup EXIT" in wrapper and "fresh_stack.sh down" in wrapper
    assert 'rm -f "$env_file"' in wrapper
    assert "seed --profile demo" in wrapper


def test_makefile_target_and_no_workflow(repo_root: Path) -> None:
    makefile = (repo_root / "Makefile").read_text(encoding="utf-8")
    assert (
        ".PHONY: load-bulk-draft\nload-bulk-draft:\n\tscripts/load/bulk_draft.sh --out "
        "$(LOAD_BULK_DRAFT_OUT)" in makefile
    )
    assert "LOAD_BULK_DRAFT_OUT ?= .e2e/load-bulk-draft.json" in makefile
    workflows = "\n".join(
        p.read_text(encoding="utf-8") for p in (repo_root / ".github/workflows").glob("*.yml")
    )
    assert "load-bulk-draft" not in workflows


def test_rows_per_min_reads_the_per_row_summary(load: ModuleType) -> None:
    """Week 1 v1.1 item 5: drafted rows per minute over the run, None for a batch without rows."""
    items = {"counts": {"drafted": 180, "failed": 20}}
    assert load.rows_per_min(items, 600.0) == 18.0
    assert load.rows_per_min(None, 600.0) is None
    assert load.rows_per_min(items, 0.0) is None


def test_the_capacity_doc_has_the_load_sections(repo_root: Path) -> None:
    doc = (repo_root / "docs/v2/BULK-CAPACITY.md").read_text(encoding="utf-8")
    for heading in (
        "## How to run",
        "## Results (fill in)",
        "## Resume after a worker kill",
        "## Forced row failure",
        "## Worker-capacity decision",
    ):
        assert heading in doc, heading
    assert "make load-bulk-draft" in doc
