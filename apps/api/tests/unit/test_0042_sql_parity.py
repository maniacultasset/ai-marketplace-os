"""Migration 0042's SQL text against the Python and contract vocabularies, without a database
(v2-0 PLAN AC9, AC10, AC12, AC13; CODE-PLAN T5, T10-T14). The database parity tests
(`test_0002_catalog.py`, `test_0003_job_runs.py`, `test_0042_v2_listing_health.py`) prove the
same lists against a migrated schema in CI; these catch a one-sided edit on every local unit run:
each CHECK list in `sql/0042/` equals its Python or contract twin, the queue trigger matches
`POLICIES`, the budget-index predicate matches `RESERVING_KINDS`, every down file restores the
list it replaced and refuses every value its up file added, and the purge order deletes each new
table before every table it references."""

from __future__ import annotations

import importlib.util
import re
from pathlib import Path
from types import ModuleType
from typing import get_args

import pytest
from app.db.queue import QUEUES
from app.repositories import jobs
from app.repositories.budget import RESERVING_KINDS
from app.repositories.listing_health import SCAN_REASONS, SCAN_STATUSES
from app.workers.payloads import RunReason
from app.workers.policy import POLICIES
from mkos_schemas import health
from mkos_schemas.agent import AgentName, Trigger
from mkos_schemas.enums import ErrorSource, JobKind

ALEMBIC = Path(jobs.__file__).resolve().parents[2] / "alembic"
SQL = ALEMBIC / "sql"
STEP = SQL / "0042"
# the five tenant tables 0042 creates (v2-0 PLAN AC9)
TENANT_TABLES = (
    "listing_snapshots",
    "health_scans",
    "health_check_results",
    "health_issues",
    "optimization_versions",
)


def _read(path: Path) -> str:
    return path.read_text(encoding="utf-8")


def _quoted(text: str) -> list[str]:
    return re.findall(r"'([^']*)'", text)


def _alter_check(text: str, name: str) -> set[str]:
    """The quoted values of `ADD CONSTRAINT <name> ...;` in an ALTER TABLE file."""
    match = re.search(rf"ADD CONSTRAINT {name}\b(.*?);", text, re.DOTALL)
    assert match is not None, name
    return set(_quoted(match.group(1)))


def _table_check(text: str, name: str) -> set[str]:
    """The quoted values of one `CONSTRAINT <name> CHECK (...)` inside a CREATE TABLE."""
    match = re.search(rf"CONSTRAINT {name}\b(.*?)(?=\n\s+CONSTRAINT |\n\);)", text, re.DOTALL)
    assert match is not None, name
    return set(_quoted(match.group(1)))


def _migration() -> ModuleType:
    path = ALEMBIC / "versions/0042_v2_listing_health.py"
    spec = importlib.util.spec_from_file_location("migration_0042", path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


# ---- step 12: the widened CHECKs equal their Python and contract twins ----

UP12 = _read(STEP / "12_vocab_checks.up.sql")
DOWN12 = _read(STEP / "12_vocab_checks.down.sql")


@pytest.mark.parametrize(
    ("constraint", "expected"),
    [
        ("ck_job_runs_kind", {k.value for k in JobKind}),
        ("ck_job_runs_queue", set(QUEUES)),
        ("ck_job_runs_entity_type", set(jobs.ENTITY_TYPES)),
        ("ck_agent_runs_agent_name", set(get_args(AgentName))),
        ("ck_agent_runs_trigger", set(get_args(Trigger))),
        ("ck_agent_runs_run_reason", set(get_args(RunReason))),
        ("ck_validation_runs_source", {s.value for s in ErrorSource}),
    ],
)
def test_widened_check_equals_its_twin(constraint: str, expected: set[str]) -> None:
    assert _alter_check(UP12, constraint) == expected


def test_listing_issue_sources_gain_exactly_the_v2_sources() -> None:
    up = _alter_check(UP12, "ck_listing_issues_source")
    down = _alter_check(DOWN12, "ck_listing_issues_source")
    assert up - down == {ErrorSource.HEALTH.value, ErrorSource.MONITOR.value}
    assert up <= {s.value for s in ErrorSource}


def test_every_check_is_added_not_valid_then_validated() -> None:
    names = re.findall(r"ADD CONSTRAINT (\w+)", UP12)
    assert len(names) == 8
    for name in names:
        block = re.search(rf"ADD CONSTRAINT {name}\b(.*?);", UP12, re.DOTALL)
        assert block is not None and block.group(1).rstrip().endswith("NOT VALID"), name
        assert f"VALIDATE CONSTRAINT {name};" in UP12, name


@pytest.mark.parametrize(
    ("constraint", "head"),
    [
        ("ck_job_runs_entity_type", "0040/02_job_entity_type.up.sql"),
        ("ck_agent_runs_run_reason", "0036/02_agent_run_reason.up.sql"),
    ],
)
def test_down_restores_the_head_list(constraint: str, head: str) -> None:
    assert _alter_check(DOWN12, constraint) == _alter_check(_read(SQL / head), constraint)


def test_down_refuses_every_value_the_up_adds() -> None:
    """The 12 down file's GRD01 refusal names every value 12 up adds, so a downgrade never fails
    on a VALIDATE half-way or silently strands a row."""
    refusal = DOWN12.split("END\n$$;", 1)[0]
    guarded = set(_quoted(refusal))
    for name in re.findall(r"ADD CONSTRAINT (\w+)", UP12):
        added = _alter_check(UP12, name) - _alter_check(DOWN12, name)
        assert added, name
        assert added <= guarded, (name, added - guarded)


# ---- step 13 and step 00: the queue trigger and the budget indexes ----


def test_queue_trigger_matches_policies() -> None:
    body = _read(STEP / "13_queue_trigger.up.sql")
    routed: dict[str, str] = {}
    for kinds, queue in re.findall(r"WHEN NEW\.kind IN \(([^)]*)\) THEN '(\w+)'", body):
        for kind in _quoted(kinds):
            routed[kind] = queue
    default = re.search(r"ELSE '(\w+)'", body)
    assert default is not None
    for kind, policy in POLICIES.items():
        assert routed.get(kind.value, default.group(1)) == policy.queue, kind


def test_budget_index_predicates_match_reserving_kinds() -> None:
    migration = _migration()
    assert tuple(_quoted(migration.RESERVING)) == RESERVING_KINDS
    assert tuple(_quoted(migration.RESERVING_0025)) == RESERVING_KINDS[:3]
    assert JobKind.HEALTH_SCAN.value not in _quoted(migration.RESERVING_0025)


# ---- the table CHECKs equal the contract vocabularies ----

SCANS = _read(STEP / "05_health_scans.up.sql")
RESULTS = _read(STEP / "06_health_check_results.up.sql")
ISSUES = _read(STEP / "08_health_issues.up.sql")


@pytest.mark.parametrize(
    ("text", "constraint", "expected"),
    [
        (SCANS, "ck_health_scans_reason", set(SCAN_REASONS)),
        (SCANS, "ck_health_scans_status", set(SCAN_STATUSES)),
        (SCANS, "ck_health_scans_band", set(get_args(health.HealthBand))),
        (SCANS, "ck_health_scans_confidence", set(get_args(health.HealthConfidence))),
        (RESULTS, "ck_health_check_results_result", set(get_args(health.CheckResultKind))),
        (RESULTS, "ck_health_check_results_source", set(get_args(health.EvidenceSource))),
        (RESULTS, "ck_health_check_results_dimension", set(get_args(health.Dimension))),
        (ISSUES, "ck_health_issues_severity", set(get_args(health.HealthSeverity))),
        (ISSUES, "ck_health_issues_root_cause", set(get_args(health.RootCause))),
        (ISSUES, "ck_health_issues_label", set(get_args(health.IssueLabel))),
    ],
)
def test_table_check_equals_the_contract(text: str, constraint: str, expected: set[str]) -> None:
    assert _table_check(text, constraint) == expected


def test_check_result_bands_follow_the_contract_thresholds() -> None:
    block = re.search(
        r"CONSTRAINT ck_health_check_results_scored\b(.*?)\n  \),", RESULTS, re.DOTALL
    )
    assert block is not None
    assert f"score >= {health.PASS_MIN} THEN 'pass'" in block.group(1)
    assert f"score >= {health.WARN_MIN} THEN 'warn'" in block.group(1)


# ---- purge order (step 10), account purge (11), downgrade refusal (10 down) ----


def _purge_order(text: str) -> list[str]:
    body = re.search(r"RETURN ARRAY\[(.*?)\];", text, re.DOTALL)
    assert body is not None
    return _quoted(body.group(1))


def _references(table: str) -> set[str]:
    """The tenant tables `table`'s FKs reference (its 0042 CREATE TABLE file)."""
    path = next(STEP.glob(f"*_{table}.up.sql"))
    return set(re.findall(r"REFERENCES public\.(\w+)", _read(path))) - {"tenants"}


def test_purge_order_takes_each_new_table_before_what_it_references() -> None:
    order = _purge_order(_read(STEP / "10_purge_order.up.sql"))
    assert len(order) == len(set(order))
    for table in TENANT_TABLES:
        assert table in order
        for parent in _references(table) - {table}:
            assert parent in order, (table, parent)
            assert order.index(table) < order.index(parent), (table, parent)


def test_purge_order_down_is_the_up_without_the_new_tables() -> None:
    up = _purge_order(_read(STEP / "10_purge_order.up.sql"))
    down = _purge_order(_read(STEP / "10_purge_order.down.sql"))
    assert [t for t in up if t not in TENANT_TABLES] == down
    assert down == _purge_order(_read(SQL / "0040/03_purge_order.up.sql"))


def test_downgrade_refuses_while_any_new_tenant_row_exists() -> None:
    refusal = _read(STEP / "10_purge_order.down.sql").split("END\n$$;", 1)[0]
    for table in TENANT_TABLES:
        assert f"FROM public.{table})" in refusal, table


def test_account_purge_deletes_and_counts_each_new_table() -> None:
    body = _read(STEP / "11_account_purge.up.sql")
    for table in TENANT_TABLES:
        assert re.search(rf"DELETE FROM public\.{table}\b", body), table  # noqa: S608 - a regex
        assert f"jsonb_build_object('{table}', n)" in body, table


# ---- every new table: RLS template, append-only grants, a drop in its down file ----


@pytest.mark.parametrize("table", TENANT_TABLES)
def test_tenant_table_is_on_the_rls_template(table: str) -> None:
    text = _read(next(STEP.glob(f"*_{table}.up.sql")))
    assert f"ALTER TABLE public.{table} FORCE ROW LEVEL SECURITY;" in text
    assert f"CONSTRAINT uq_{table}_tenant_id_id UNIQUE (tenant_id, id)" in text
    assert f"CREATE POLICY t_tenant ON public.{table} TO app_rw" in text
    assert re.search(rf"REVOKE [A-Z, ]*\bDELETE\b[A-Z, ]* ON public\.{table} FROM app_rw;", text)
    # every FK to another tenant table is composite on tenant_id
    for fk in re.findall(r"FOREIGN KEY \(([^)]*)\)\s+REFERENCES public\.(\w+)", text):
        columns, parent = fk
        if parent in {"tenants", "marketplace_accounts"} and "tenant_id" not in columns:
            # the (account, marketplace) pair: the tenant FK on the account is beside it
            assert parent == "marketplace_accounts" and "marketplace" in columns, fk
            continue
        if parent == "listing_versions" and columns.startswith("listing_id"):
            continue  # pins the version to the row's listing; the tenant FK is beside it
        assert columns.startswith("tenant_id"), fk


@pytest.mark.parametrize("table", ["health_scans", "health_check_results"])
def test_append_only_tables_lose_update_and_delete(table: str) -> None:
    text = _read(next(STEP.glob(f"*_{table}.up.sql")))
    assert f"REVOKE UPDATE, DELETE, TRUNCATE ON public.{table} FROM app_rw;" in text
    assert not re.search(rf"GRANT [^;]*UPDATE[^;]* ON public\.{table}\b", text)
    guard = _read(STEP / "07_append_only_guard.up.sql")
    assert f"BEFORE UPDATE OR DELETE ON public.{table}" in guard
    assert f"BEFORE TRUNCATE ON public.{table}" in guard


@pytest.mark.parametrize("step", _migration().STEPS)
def test_each_step_has_a_down_file_dropping_what_it_creates(step: str) -> None:
    up, down = _read(STEP / f"{step}.up.sql"), _read(STEP / f"{step}.down.sql")
    for table in re.findall(r"CREATE TABLE public\.(\w+)", up):
        assert f"DROP TABLE public.{table}" in down, table
    for function in re.findall(r"CREATE FUNCTION public\.(\w+)", up):
        assert f"DROP FUNCTION public.{function}" in down, function
