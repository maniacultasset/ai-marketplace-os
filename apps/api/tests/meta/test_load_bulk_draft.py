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
        "## Results",
        "## Resume after a worker kill",
        "## Forced row failure",
        "## Worker-capacity decision",
    ):
        assert heading in doc, heading
    assert "make load-bulk-draft" in doc


# ---- M4-01 load: `make load-scan-vs-draft` (bulk_draft.py --scan-listings) ----


def test_scan_phase_rate_budget_under_100_per_min(load: ModuleType) -> None:
    """The scan's list poll runs beside the second draft's batch poll: both under 100/min."""
    plan = load.plan_polls("scan")
    assert plan.interval_s >= 3.0
    assert plan.peak_per_min + load.plan_polls("draft").peak_per_min <= 100


def _block(scan: dict[str, Any] | None = None, **draft: Any) -> dict[str, Any]:
    counts = _report(**draft)["counts"]
    counts["rows_drafted_per_min"] = draft.get("rows_drafted_per_min", 600.0)
    base_scan: dict[str, Any] = {
        "requested": 100,
        "finished": 100,
        "unfinished": 0,
        "by_status": {"succeeded": 100},
        "failed_by_code": {},
        "live_at_draft_start": 90,
    }
    base_scan.update(scan or {})
    return {"draft": counts, "scan": base_scan}


@pytest.mark.parametrize(
    ("block", "missed"),
    [
        (_block(), None),
        (_block(rows_drafted_per_min=450.0), None),  # 0.75 of 600: at the line, passes
        (_block(rows_drafted_per_min=449.0), "ratio 0.748"),
        (_block(rows_drafted_per_min=None), "ratio None"),
        (_block(bharat_generation_start_s=61.0), "during scan: bharat"),
        (_block(drafts_succeeded=199), "during scan: draft"),
        (_block(dead_letters=1), "during scan: jobs"),
        (_block({"unfinished": 3, "finished": 97}), "3 of 100 scans did not finish"),
        (
            _block({"by_status": {"succeeded": 98, "failed": 2}, "failed_by_code": {"X": 2}}),
            "2 scans failed",
        ),
        (_block({"by_status": {"succeeded": 99, "unavailable": 1}}), "1 scans failed"),
        (_block({"live_at_draft_start": 0}), "inconclusive"),
    ],
)
def test_scan_thresholds(load: ModuleType, block: dict[str, Any], missed: str | None) -> None:
    assert load.SCAN_THRESHOLDS == {
        "scans_unfinished_max": 0,
        "scans_failed_max": 0,
        "scans_live_at_draft_start_min": 1,
        "rows_per_min_ratio_min": 0.75,
        "bharat_generation_start_max_s": 60,
    }
    found = load.scan_failures(block, 600.0)
    if missed is None:
        assert found == []
    else:
        assert len(found) == 1 and missed in found[0], found


def test_failures_reads_the_scan_block_against_the_baseline(load: ModuleType) -> None:
    report = _report(rows_drafted_per_min=600.0)
    assert load.failures(report) == []
    report["scan_vs_draft"] = _block(rows_drafted_per_min=300.0)
    found = load.failures(report)
    assert len(found) == 1 and "baseline 600.0" in found[0], found


def test_scan_timeline_and_spans(load: ModuleType) -> None:
    timeline = [(0.1, 0), (3.2, 10), (6.3, 40), (9.4, 100)]
    assert load.finished_by(timeline, 0.0) == 0
    assert load.finished_by(timeline, 3.2) == 10
    assert load.finished_by(timeline, 8.0) == 40
    assert load.finished_by(timeline, 99.0) == 100
    scans = [
        {"created_at": "2026-12-21T10:00:00+00:00", "finished_at": "2026-12-21T10:00:30+00:00"},
        {"created_at": "2026-12-21T10:00:00+00:00", "finished_at": "2026-12-21T10:01:05.5+00:00"},
    ]
    assert load.server_span_s(scans) == 65.5
    assert load.server_span_s([]) is None
    assert load.rows_ratio(450.0, 600.0) == 0.75
    assert load.rows_ratio(None, 600.0) is None
    assert load.rows_ratio(450.0, 0.0) is None


def test_scan_listings_bounded(load: ModuleType) -> None:
    with pytest.raises(SystemExit):
        load.main(["--base-url", "http://127.0.0.1:1", "--scan-listings", "201"])


def test_wrapper_loads_checks_only_for_a_run_that_scans(repo_root: Path) -> None:
    wrapper = (repo_root / WRAPPER).read_text(encoding="utf-8")
    assert (
        'if [ "$scan" -gt 0 ] || [ "$gate" != off ]; then\n  APP_ROLE=migrate uv run --frozen python -m app.cli checks '
        "load >&2\nfi" in wrapper
    )
    assert '--scan-listings "$scan"' in wrapper
    makefile = (repo_root / "Makefile").read_text(encoding="utf-8")
    assert (
        ".PHONY: load-scan-vs-draft\nload-scan-vs-draft:\n\tscripts/load/bulk_draft.sh "
        "--scan-listings 100 --out $(LOAD_SCAN_VS_DRAFT_OUT)" in makefile
    )


# ---- M4-03: the creation gate, and a smaller run ----


def test_a_smaller_run_has_its_own_thresholds(load: ModuleType) -> None:
    rows = {"outcome": "succeeded", "counts": {"drafted": 40, "failed": 0}}
    report = _report(import_imported=40, drafts_succeeded=40, rows=rows)
    assert load.failures(report) != []
    report["thresholds"] = load.thresholds(40)
    assert load.failures(report) == []
    assert load.thresholds() == load.THRESHOLDS


def test_every_draft_needs_its_creation_scan(load: ModuleType) -> None:
    assert load.failures(_report(creation_scans=200)) == []
    [missed] = load.failures(_report(creation_scans=199))
    assert "199 of 200 drafts have their scan" in missed


@pytest.mark.parametrize(
    "args", [["--rows", "0"], ["--rows", "201"], ["--rows", "40", "--scan-listings", "5"]]
)
def test_rows_bounded(load: ModuleType, args: list[str]) -> None:
    with pytest.raises(SystemExit):
        load.main(["--base-url", "http://127.0.0.1:1", *args])


def test_wrapper_sets_the_gate_only_when_asked(repo_root: Path) -> None:
    wrapper = (repo_root / WRAPPER).read_text(encoding="utf-8")
    assert "\ngate=off\n" in wrapper and "off|score) ;;" in wrapper
    assert '[ "$gate" = off ] || echo "CREATION_GATE_MODE=$gate" >>"$env_file"' in wrapper
    assert '--rows "$rows" --creation-gate "$gate"' in wrapper
