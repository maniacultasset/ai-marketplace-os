"""The marketplace account purge and the daily maintenance run (Amazon DPP 1.7; migration 0011b),
without a database: the due-account query's shape, the purge transaction's order (objects deleted
before the commit, a failed delete rolls back), the pass's failure isolation and the run's exit
code. The SQL function itself is covered by tests/integration/test_0011b_account_purge.py."""

from __future__ import annotations

import re
import uuid
from collections.abc import AsyncIterator, Sequence
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

import pytest
from app.repositories import account_purge
from app.workers import maintenance, periodic
from sqlalchemy.dialects import postgresql

ALEMBIC_SQL = Path(account_purge.__file__).resolve().parents[2] / "alembic/sql"
# purge_marketplace_account: 0042 restates 0011b's body with the V2 deletes, 0046 restates 0042's
# with the fix-event delete, 0047 restates 0046's with the keyword-set delete, 0050 restates 0047's
# with the comparables delete (test_0050_sql_parity.py pins that step), and 0054 (the head) restates
# 0050's, finding a refresh job by its account too (test_0054_sql_parity.py).
SQL = ALEMBIC_SQL / "0042/11_account_purge.up.sql"
SQL_0046 = ALEMBIC_SQL / "0046/09_account_purge.up.sql"
SQL_0047 = ALEMBIC_SQL / "0047/03_account_purge.up.sql"
HEAD_SQL = ALEMBIC_SQL / "0054/02_account_purge.up.sql"
SQL_0011B = ALEMBIC_SQL / "0011b/01_account_purge.up.sql"


def test_window_matches_the_sql_literal() -> None:
    """20 days in Python and in `purge_marketplace_account`, both statuses; with the 7-day
    backups the last copy is gone inside DPP 1.7's 30 days, and the tombstone says 7 days."""
    text = HEAD_SQL.read_text(encoding="utf-8")
    assert re.findall(r"interval '(\d+) days'", text) == ["20", "20", "7"]
    assert account_purge.PURGE_AFTER_DAYS == 20 and account_purge.BACKUP_DAYS == 7
    assert account_purge.PURGE_AFTER_DAYS + account_purge.BACKUP_DAYS < 30
    assert "'backups_expire_by', now() + interval '7 days'" in text


def test_due_query_covers_revoked_and_disconnected_only() -> None:
    class Capture:
        stmt: Any = None

        async def execute(self, stmt: Any) -> Any:
            Capture.stmt = stmt

            class Rows:
                def all(self) -> list[Any]:
                    return []

            return Rows()

    import asyncio

    asyncio.run(account_purge.due_accounts(Capture(), limit=7))
    sql = str(Capture.stmt.compile(dialect=postgresql.dialect()))  # type: ignore[no-untyped-call]
    assert "marketplace_accounts.status = " in sql
    assert "marketplace_accounts.revoked_at <= " in sql
    assert "marketplace_accounts.needs_reconnect_since <= " in sql
    assert "token_enc" not in sql  # never reads a credential column
    assert "LIMIT" in sql


class FakeTransaction:
    def __init__(self, log: list[str], row: dict[str, Any]) -> None:
        self.log = log
        self.row = row

    async def __aenter__(self) -> FakeTransaction:
        self.log.append("begin")
        return self

    async def __aexit__(self, exc_type: Any, *_: Any) -> None:
        self.log.append("rollback" if exc_type else "commit")

    async def execute(self, stmt: Any, params: dict[str, Any]) -> Any:
        self.log.append(f"purge {params['t']} {params['a']}")
        row = self.row

        class Result:
            def scalar_one(self) -> dict[str, Any]:
                return row

        return Result()


class FakeEngine:
    def __init__(self, row: dict[str, Any]) -> None:
        self.log: list[str] = []
        self.row = row

    def begin(self) -> FakeTransaction:
        return FakeTransaction(self.log, self.row)


ROW: dict[str, Any] = {
    "row_counts": {"listings": 2, "listing_submissions": 3, "marketplace_accounts": 1},
    "object_keys": ["t/submissions/s1/payload.json", "t/submissions/s1/raw.jsonl"],
}


async def test_objects_are_deleted_before_the_commit() -> None:
    engine = FakeEngine(ROW)
    deleted: list[str] = []

    async def delete(keys: Sequence[str]) -> None:
        engine.log.append("delete")
        deleted.extend(keys)

    t, a = uuid.uuid4(), uuid.uuid4()
    result = await account_purge.Purger(engine).purge(t, a, delete)  # type: ignore[arg-type]
    assert engine.log == ["begin", f"purge {t} {a}", "delete", "commit"]
    assert deleted == ROW["object_keys"]
    assert result == account_purge.PurgeResult(row_counts=ROW["row_counts"], objects=2)


async def test_a_failed_object_delete_rolls_the_purge_back() -> None:
    engine = FakeEngine(ROW)

    async def delete(keys: Sequence[str]) -> None:
        raise RuntimeError("storage down")

    with pytest.raises(RuntimeError):
        await account_purge.Purger(engine).purge(uuid.uuid4(), uuid.uuid4(), delete)  # type: ignore[arg-type]
    assert engine.log[-1] == "rollback"


async def test_no_objects_means_no_delete_call() -> None:
    engine = FakeEngine({"row_counts": {"marketplace_accounts": 1}, "object_keys": []})

    async def delete(keys: Sequence[str]) -> None:
        raise AssertionError("no delete expected")

    result = await account_purge.Purger(engine).purge(uuid.uuid4(), uuid.uuid4(), delete)  # type: ignore[arg-type]
    assert result.objects == 0 and engine.log[-1] == "commit"


def test_purger_needs_the_migrator_url(monkeypatch: pytest.MonkeyPatch) -> None:
    class S:
        alembic_database_url = None

    monkeypatch.setattr(account_purge, "get_settings", lambda: S())

    async def open_it() -> None:
        async with account_purge.purger():
            pass

    import asyncio

    with pytest.raises(RuntimeError, match="ALEMBIC_DATABASE_URL"):
        asyncio.run(open_it())


# ---- the daily pass ----


class FakeStorage:
    def __init__(self) -> None:
        self.deleted: list[tuple[str, str]] = []

    async def delete(self, bucket: str, key: str) -> None:
        self.deleted.append((bucket, key))


@asynccontextmanager
async def _scope() -> AsyncIterator[object]:
    yield object()


def _wire(
    monkeypatch: pytest.MonkeyPatch, due: list[tuple[uuid.UUID, uuid.UUID]], bad: set[uuid.UUID]
) -> tuple[FakeStorage, list[str]]:
    storage = FakeStorage()
    opened: list[str] = []

    async def fake_due(session: Any, *, limit: int) -> list[tuple[uuid.UUID, uuid.UUID]]:
        assert limit == periodic.ACCOUNT_PURGE_BATCH
        return due

    class FakePurger:
        async def purge(self, t: uuid.UUID, a: uuid.UUID, delete: Any) -> Any:
            if a in bad:
                raise RuntimeError("GRD01")
            await delete([f"{t}/submissions/{a}/raw.jsonl"])
            return account_purge.PurgeResult(row_counts={"listings": 1}, objects=1)

    @asynccontextmanager
    async def fake_purger() -> AsyncIterator[FakePurger]:
        opened.append("purger")
        yield FakePurger()

    monkeypatch.setattr(periodic, "platform_scope", _scope)
    monkeypatch.setattr(account_purge, "due_accounts", fake_due)
    monkeypatch.setattr(account_purge, "purger", fake_purger)
    monkeypatch.setattr(periodic, "get_storage", lambda: storage)
    monkeypatch.setattr(periodic, "submissions_bucket", lambda: "subs-bucket")
    return storage, opened


async def test_one_bad_account_never_blocks_the_others(monkeypatch: pytest.MonkeyPatch) -> None:
    t = uuid.uuid4()
    bad, good = uuid.uuid4(), uuid.uuid4()
    storage, opened = _wire(monkeypatch, [(t, bad), (t, good)], {bad})
    counts = await periodic.purge_disconnected_accounts()
    assert counts == {"purged": 1, "failed": 1, "objects": 1}
    assert storage.deleted == [("subs-bucket", f"{t}/submissions/{good}/raw.jsonl")]
    assert opened == ["purger"]


async def test_nothing_due_opens_no_migrator_connection(monkeypatch: pytest.MonkeyPatch) -> None:
    _, opened = _wire(monkeypatch, [], set())
    assert await periodic.purge_disconnected_accounts() == {"purged": 0, "failed": 0, "objects": 0}
    assert opened == []


# ---- the maintenance run ----


async def test_run_goes_on_after_a_failed_step(monkeypatch: pytest.MonkeyPatch) -> None:
    ran: list[str] = []
    disposed: list[bool] = []

    async def dispose() -> None:
        disposed.append(True)

    def step(name: str, fail: bool = False) -> Any:
        async def call() -> None:
            ran.append(name)
            if fail:
                raise RuntimeError(name)

        return call

    monkeypatch.setattr(maintenance, "dispose_engine", dispose)
    steps = (("a", step("a")), ("b", step("b", fail=True)), ("c", step("c")))
    assert await maintenance.run(steps) == 1
    assert ran == ["a", "b", "c"] and disposed == [True]
    assert await maintenance.run((("a", step("a")),)) == 0


async def test_an_incomplete_purge_fails_the_run_at_error_level(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """V1 hardening #3: a purge that could not finish an account exits 1 with an ERROR line (the
    Sentry event), so a DPP 20-day miss never passes as a green run."""

    async def dispose() -> None:
        return None

    async def purge() -> dict[str, int]:
        return {"purged": 2, "failed": 1, "objects": 3}

    async def clean() -> dict[str, int]:
        return {"purged": 2, "failed": 0, "objects": 3}

    monkeypatch.setattr(maintenance, "dispose_engine", dispose)
    from structlog.testing import capture_logs

    with capture_logs() as logs:
        assert await maintenance.run((("account_purge", purge),)) == 1
    (line,) = [x for x in logs if x["event"] == "maintenance.step_incomplete"]
    assert line["log_level"] == "error" and line["failed"] == 1
    assert await maintenance.run((("account_purge", clean),)) == 0


def test_run_order_puts_the_purge_before_the_listing_health_prune() -> None:
    """The DPP purge never waits on the listing-health prune (readiness Q7), which runs last."""
    assert [name for name, _ in maintenance.STEPS] == [
        "oauth_states",
        "idempotency_keys",
        "login_flows",
        "retention",
        "account_purge",
        "listing_health_prune",
    ]
    assert maintenance.STEPS[-2][1] is periodic.purge_disconnected_accounts
    assert maintenance.STEPS[-1][1] is periodic.prune_listing_health


def test_purge_scope_is_the_account_listings_only() -> None:
    """Submissions are chosen by listing alone: a listing a reconnect moved to the new account
    keeps its history, and a stale `running` job (lease expired) never blocks the purge."""
    text = HEAD_SQL.read_text(encoding="utf-8")
    assert "s.marketplace_account_id = a OR" not in text
    assert "WHERE s.tenant_id = t AND s.listing_id = ANY (doomed);" in text
    assert "WHERE r.tenant_id = t AND r.listing_id = ANY (doomed);" in text
    assert "j.status = 'running'\n                AND j.lease_expires_at > now()" in text


def test_head_purge_is_0011b_plus_the_listing_health_deletes() -> None:
    """0042 (V2): the head body is 0011b's with only the listing-health deletes added, all before
    `listing_issues` (and so before the jobs, versions, listings and account they reference), in
    FK order, each counted; the 0042 down file restores 0011b's body."""
    head = SQL.read_text(encoding="utf-8")
    parent = SQL_0011B.read_text(encoding="utf-8")
    body = parent[parent.index("CREATE FUNCTION public.purge_marketplace_account") :]
    v2 = head[head.index("  -- 0042 (V2)") : head.index("  DELETE FROM public.listing_issues")]
    restored = head.replace(v2, "").replace("  scans uuid[];\n", "")
    assert restored[restored.index("CREATE OR REPLACE FUNCTION") :] == body.replace(
        "CREATE FUNCTION", "CREATE OR REPLACE FUNCTION", 1
    )
    order = [
        "public.optimization_versions",
        "public.health_check_results",
        "public.health_issues",
        "public.health_scans",
        "public.listing_snapshots",
    ]
    positions = [v2.index(" ".join(("DELETE", "FROM", table))) for table in order]
    assert positions == sorted(positions)
    for table in order:
        assert f"jsonb_build_object('{table.removeprefix('public.')}', n)" in v2
    down = (SQL.parent / "11_account_purge.down.sql").read_text(encoding="utf-8")
    assert down[down.index("CREATE OR REPLACE FUNCTION") :] == body.replace(
        "CREATE FUNCTION", "CREATE OR REPLACE FUNCTION", 1
    )


def test_purge_takes_scans_chained_after_and_fixes_naming_a_doomed_scan() -> None:
    """v2-0c round 1 (R1-1): a snapshot may name a listing of another account, so a kept fix or a
    kept scan can point at one of the account's scans. The doomed scans are a closure over
    `previous_scan_id` (the append-only guard forbids nulling the link), and a fix goes when any
    of its three scan columns names one of them (those FKs are not deferrable). The DB test is
    `test_0011b_account_purge.py::test_purge_takes_a_fix_and_a_chain_on_the_accounts_scans`."""
    v2 = SQL.read_text(encoding="utf-8")
    v2 = v2[v2.index("  -- 0042 (V2)") : v2.index("  DELETE FROM public.listing_issues")]
    closure = v2[v2.index("WITH RECURSIVE doomed_scans") : v2.index("INTO scans")]
    assert "UNION\n" in closure and "UNION ALL" not in closure  # a cycle still terminates
    assert "JOIN doomed_scans d ON h.previous_scan_id = d.id" in closure
    fixes = v2[v2.index("DELETE FROM public.optimization_versions") :]
    fixes = fixes[: fixes.index(";")]
    for column in (
        "listing_id = ANY (doomed)",
        "before_scan_id",
        "after_scan_id",
        "verify_scan_id",
    ):
        assert column in fixes, column
    for column in ("before_scan_id", "after_scan_id", "verify_scan_id"):
        assert f"o.{column} = ANY (scans)" in fixes, column


def test_0046_purge_is_0042_plus_the_fix_event_delete() -> None:
    """0046 (V2 v1.1): the 0046 body is 0042's with one counted `fix_events` DELETE right before
    the fix DELETE (the events' fix FK is NO ACTION), covering the doomed fixes and every event of
    a doomed listing; the 0046 down file restores 0042's body."""
    parent = SQL.read_text(encoding="utf-8")
    body = parent[parent.index("CREATE OR REPLACE FUNCTION") :]
    head = SQL_0046.read_text(encoding="utf-8")
    added = head[
        head.index("  -- 0046:") : head.index("  DELETE FROM public.optimization_versions")
    ]
    assert head[head.index("CREATE OR REPLACE FUNCTION") :].replace(added, "") == body
    assert "e.listing_id = ANY (doomed)" in added
    for column in (
        "listing_id = ANY (doomed)",
        "before_scan_id",
        "after_scan_id",
        "verify_scan_id",
    ):
        assert f"o.{column}" in added, column
    assert "jsonb_build_object('fix_events', n)" in added
    down = (SQL_0046.parent / "09_account_purge.down.sql").read_text(encoding="utf-8")
    assert down[down.index("CREATE OR REPLACE FUNCTION") :] == body


def test_0047_purge_is_0046_plus_the_keyword_set_delete() -> None:
    """0047 (V2 Week 2): the 0047 body is 0046's with one counted `listing_keyword_sets` DELETE
    right after the doomed scans are collected and before the fix events (the sets' scan,
    snapshot, version and listing FKs are NO ACTION), covering the sets of every doomed listing,
    doomed scan and account snapshot; the 0047 down file restores 0046's body byte for byte."""
    parent = SQL_0046.read_text(encoding="utf-8")
    body = parent[parent.index("CREATE OR REPLACE FUNCTION") :]
    head = SQL_0047.read_text(encoding="utf-8")
    added = head[head.index("  -- 0047:") : head.index("  -- 0046:")]
    assert head[head.index("CREATE OR REPLACE FUNCTION") :].replace(added, "") == body
    assert head.index("INTO scans FROM doomed_scans d;") < head.index("  -- 0047:")
    for clause in (
        "k.listing_id = ANY (doomed)",
        "k.scan_id = ANY (scans)",
        "ls.marketplace_account_id = a",
    ):
        assert clause in added, clause
    assert "jsonb_build_object('listing_keyword_sets', n)" in added
    down = (SQL_0047.parent / "03_account_purge.down.sql").read_text(encoding="utf-8")
    assert down[down.index("CREATE OR REPLACE FUNCTION") :] == body


def test_reconnect_repoints_submission_history() -> None:
    """`_adopt_revoked` moves the listings' submissions with them, and ls_guard allows only that
    move (0011b/02, with the one-column grant)."""
    from app.services import marketplaces

    source = Path(marketplaces.__file__).read_text(encoding="utf-8")
    adopt = source[source.index("async def _adopt_revoked") :]
    adopt = adopt[: adopt.index("\nasync def ")]
    assert adopt.index("uow.listings.repoint_account") < adopt.index(
        "uow.submissions.repoint_account(moved, revoked, account_id)"
    )
    guard = (SQL_0011B.parent / "02_ls_guard_repoint.up.sql").read_text(encoding="utf-8")
    assert "GRANT UPDATE (marketplace_account_id) ON public.listing_submissions TO app_rw;" in guard
    assert guard.index("NEW.marketplace_account_id IS DISTINCT FROM") < guard.index(
        "submission % is terminal"
    )


def test_backup_days_match_the_deploy_settings() -> None:
    root = SQL.parents[5]
    env = (root / "scripts/deploy/gcp/prod.env").read_text(encoding="utf-8")
    assert f"SQL_PITR_DAYS={account_purge.BACKUP_DAYS}\n" in env
    deploy = (root / "scripts/deploy/gcp/deploy.sh").read_text(encoding="utf-8")
    assert f"--retained-backups-count={account_purge.BACKUP_DAYS} " in deploy


def test_listing_health_rows_are_kept_until_a_purge() -> None:
    """0042 (V2): app_rw holds no DELETE on the five listing-health tenant tables, so the app_rw
    retention pass never names them; the migrator step `prune_listing_health`
    (`app.repositories.health_retention`, test_health_retention.py) prunes them instead, and
    `optimization_versions` (the fixes) is kept until the tenant or account purge."""
    from app.repositories.retention import PRUNED_TABLES

    v2 = {
        "listing_snapshots",
        "health_scans",
        "health_check_results",
        "health_issues",
        "optimization_versions",
    }
    assert v2.isdisjoint(PRUNED_TABLES)
