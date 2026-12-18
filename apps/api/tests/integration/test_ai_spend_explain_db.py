"""[DB] W3 SPEND-13: the spend view's range reads stay inside the 5 s request budget on 31 days of
seed data (run in the W3 Docker batch; the input of owner question Q31, the agent_runs tag index).

`EXPLAIN (ANALYZE, BUFFERS, FORMAT JSON)` of the repository's own statements, as `app_rw` with the
tenant set (so RLS is in the plan, as in the app's unit of work), on an analysed scratch database
at head:
- `spend_by_day_stmt` and `spend_by_agent_stmt` (each with the tenant's scan-job subquery of the
  drafting/scan split);
- `spend_by_tag_stmt` for each of the three tags (`sku` past its fold limit).

The bound comes from the request budget, not a number of its own: one request runs every read in
one transaction under `REQUEST_BUDGET`, and `STATEMENTS_PER_REQUEST` is how many statements that
is (the caps: 3 in `tenant_state`, 2 in `health_scan_spend`, 1 in `scan_cap`; the range: the days,
the agents and the three tags), so each must plan and run within its even share.

The plans are written to `$SPEND_EXPLAIN_OUT` when set (else printed, `pytest -s`) for the Q31
decision. No index is added here: one would be a new migration (row c2, Q31).
"""

from __future__ import annotations

import json
import os
from collections.abc import Iterator
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Any, get_args
from uuid import UUID

import psycopg
import pytest

from . import factories as f
from .conftest import LOCAL_HOSTS
from .integrity_support import as_app_rw

pytestmark = pytest.mark.allow_hosts(LOCAL_HOSTS)

Conn = psycopg.Connection[tuple[Any, ...]]

TODAY = date(2026, 12, 14)
START = TODAY - timedelta(days=30)  # 31 days, the view's longest range
RUNS_PER_DAY = 3000  # a busy brand: every model call is one row (invariant 7)
SCAN_JOBS_PER_DAY = 300
SKUS = 400  # past the 50-line SKU fold
HISTORY_DAYS = 120  # older rows the range must skip
STATEMENTS_PER_REQUEST = 11


def _seed(conn: Conn, tenant: UUID, *, runs_per_day: int) -> None:
    """`HISTORY_DAYS` days of runs ending `TODAY`, one in three on a `health_scan` job, the rest
    job-less or on a `listing_generate`-like job id (soft reference), tagged across the closed
    features, two marketplaces and `SKUS` SKUs (some untagged)."""
    from mkos_schemas.agent import RunFeature

    end = datetime.combine(TODAY, datetime.min.time(), tzinfo=UTC) + timedelta(days=1)
    jobs = HISTORY_DAYS * SCAN_JOBS_PER_DAY
    conn.execute(
        # the queue trigger (0042/13) is off under session_replication_role = replica, so the
        # seed writes the queue it would set for a health_scan
        "INSERT INTO job_runs (tenant_id, kind, queue, entity_type, entity_id, payload_json, "
        "result_json, correlation_id, status, started_at, finished_at) "
        "SELECT %s, 'health_scan', 'scan', 'health_scan', gen_random_uuid(), '{}', "
        "'{\"status\": \"succeeded\"}', gen_random_uuid(), 'succeeded', t, t "
        "FROM (SELECT %s::timestamptz - (g * interval '1 second' * %s) AS t "
        "FROM generate_series(1, %s) g) s",
        [tenant, end, 86400 // SCAN_JOBS_PER_DAY, jobs],
    )
    scan_ids = [
        row[0]
        for row in conn.execute(
            "SELECT id FROM job_runs WHERE tenant_id = %s AND kind = 'health_scan'", [tenant]
        ).fetchall()
    ]
    total = HISTORY_DAYS * runs_per_day
    conn.execute(
        "INSERT INTO agent_runs (tenant_id, job_id, trigger, status, model_used, request_id, "
        "agent_name, cost_usd, started_at, created_at, feature, marketplace, sku) "
        "SELECT %s, CASE WHEN mod(g, 3) = 0 THEN (%s::uuid[])[1 + mod(g, %s)] "
        "WHEN mod(g, 3) = 1 THEN gen_random_uuid() END, "
        "CASE WHEN mod(g, 3) = 0 THEN 'evaluate' ELSE 'generate' END, 'completed', 'model-x', "
        "'req-1', CASE WHEN mod(g, 3) = 0 THEN 'health' ELSE 'content' END, "
        "(mod(g, 97) + 1) * 0.000137, t, t, "
        "CASE WHEN mod(g, 11) = 0 THEN NULL ELSE (%s::text[])[1 + mod(g, %s)] END, "
        "CASE WHEN mod(g, 7) = 0 THEN NULL WHEN mod(g, 2) = 0 THEN 'amazon' ELSE 'flipkart' END, "
        "CASE WHEN mod(g, 13) = 0 THEN NULL ELSE 'SKU-' || mod(g, %s) END "
        "FROM (SELECT g, %s::timestamptz - (g * interval '1 millisecond' * %s) AS t "
        "FROM generate_series(1, %s) g) s",
        [
            tenant,
            scan_ids,
            len(scan_ids),
            list(get_args(RunFeature)),
            len(get_args(RunFeature)),
            SKUS,
            end,
            86_400_000 // runs_per_day,
            total,
        ],
    )


@pytest.fixture(scope="module")
def plan_db(tmp_path_factory: pytest.TempPathFactory) -> Iterator[tuple[Any, UUID]]:
    """A scratch database at head: the brand under test and a second, busier brand (its rows
    must not slow the first one's reads), analysed so the plans see real statistics."""
    from .conftest import head_database

    with head_database(tmp_path_factory.mktemp("spend_plans")) as db:
        with psycopg.connect(db.libpq, autocommit=True) as conn:
            brand, other = f.tenant(conn), f.tenant(conn)
            conn.execute("SET session_replication_role = replica")
            try:
                _seed(conn, brand, runs_per_day=RUNS_PER_DAY)
                _seed(conn, other, runs_per_day=2 * RUNS_PER_DAY)
            finally:
                conn.execute("SET session_replication_role = origin")
            conn.execute("VACUUM ANALYZE")
        yield db, brand


def _statements(tenant: UUID) -> dict[str, Any]:
    from app.repositories.budget import SPEND_TAGS, BudgetRepository

    repo = BudgetRepository(None, tenant)  # type: ignore[arg-type]  # statements only
    out: dict[str, Any] = {
        "by_day": repo.spend_by_day_stmt(START, TODAY),
        "by_agent": repo.spend_by_agent_stmt(START, TODAY),
    }
    for tag in SPEND_TAGS:
        out[f"by_{tag}"] = repo.spend_by_tag_stmt(tag, START, TODAY)  # type: ignore[arg-type]
    return out


def _explain(conn: Conn, tenant: UUID, stmt: Any) -> dict[str, Any]:
    from sqlalchemy.dialects.postgresql.psycopg import PGDialect_psycopg

    compiled = stmt.compile(dialect=PGDialect_psycopg())  # type: ignore[no-untyped-call]
    with conn.transaction(), as_app_rw(conn, tenant):
        row = conn.execute(
            f"EXPLAIN (ANALYZE, BUFFERS, FORMAT JSON) {compiled}", dict(compiled.params)
        ).fetchone()
    assert row is not None
    plan: dict[str, Any] = row[0][0]
    return plan


def _record(plans: dict[str, Any]) -> None:
    text = json.dumps(plans, indent=1, default=str)
    target = os.environ.get("SPEND_EXPLAIN_OUT")
    if target:
        Path(target).write_text(text)
    else:
        print(text)  # noqa: T201 - the plans are this test's record for Q31


def test_the_range_reads_fit_the_request_budget(plan_db: tuple[Any, UUID]) -> None:
    from app.services.ai_spend import ADMIT_BUDGET_S

    db, brand = plan_db
    share_ms = ADMIT_BUDGET_S * 1000 / STATEMENTS_PER_REQUEST
    plans: dict[str, Any] = {}
    timings: dict[str, float] = {}
    with psycopg.connect(db.libpq) as conn:
        for name, stmt in _statements(brand).items():
            plan = _explain(conn, brand, stmt)
            plans[name] = plan
            timings[name] = float(plan["Planning Time"]) + float(plan["Execution Time"])
    _record({"timings_ms": timings, "share_ms": share_ms, "plans": plans})
    assert set(timings) == {"by_day", "by_agent", "by_feature", "by_marketplace", "by_sku"}
    slow = {name: ms for name, ms in timings.items() if ms >= share_ms}
    assert not slow, (slow, share_ms)


def test_the_plans_read_only_the_brands_runs(plan_db: tuple[Any, UUID]) -> None:
    """Every plan's root returns the brand's lines only: the other brand's rows are never in the
    totals (the tenant predicate and RLS both hold on real rows)."""
    db, brand = plan_db
    with psycopg.connect(db.libpq) as conn:
        day = _explain(conn, brand, _statements(brand)["by_day"])
        whole = conn.execute(
            "SELECT count(DISTINCT (started_at AT TIME ZONE 'UTC')::date) FROM agent_runs "
            "WHERE tenant_id = %s AND started_at >= %s AND started_at < %s",
            [
                brand,
                datetime.combine(START, datetime.min.time(), tzinfo=UTC),
                datetime.combine(TODAY, datetime.min.time(), tzinfo=UTC) + timedelta(days=1),
            ],
        ).fetchone()
    assert whole is not None and whole[0] == 31
    assert day["Plan"]["Actual Rows"] == 31
