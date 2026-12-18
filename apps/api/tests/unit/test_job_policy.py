"""S13 A1 (AC4; PLAN Decisions 5-6): the per-kind job policy, backoff and the body registry."""

from __future__ import annotations

import pytest
from app.workers import policy, registry
from app.workers.policy import LEASE_GRACE_S, POLICIES, JobPolicy, backoff_s, lease_s
from hypothesis import given
from hypothesis import strategies as st
from mkos_schemas.enums import JobKind

# PLAN Decision 5, written out: kind -> (queue, timeout_s, max_attempts, retry_transport).
PD5: dict[str, tuple[str, int, int, bool]] = {
    "listing_generate": ("default", 300, 1, False),
    "listing_publish": ("publish", 600, 3, True),
    "listing_status_sync": ("publish", 120, 3, True),
    "bulk_import": ("default", 1800, 3, True),
    "image_compliance": ("default", 300, 3, True),
    "brand_embed": ("default", 300, 3, True),
    # V2 (v2-0 CODE-PLAN B4): a scan is one paid judge call (generation's rule: one attempt, no
    # transport retry); a monitor pass reads the marketplace only. Both run on `scan`.
    "health_scan": ("scan", 300, 1, False),
    "monitor_pass": ("scan", 900, 3, True),
}


def test_policies_literal_table() -> None:
    got = {
        kind.value: (p.queue, p.timeout_s, p.max_attempts, p.retry_transport)
        for kind, p in POLICIES.items()
    }
    assert got == PD5
    assert all(p.kind is kind for kind, p in POLICIES.items())


def test_generation_max_attempts_1() -> None:
    assert POLICIES[JobKind.LISTING_GENERATE].max_attempts == 1


def test_policy_queue_matches_trigger() -> None:
    # job_runs_set_queue() (revision 0003, widened by 0042): the publish family runs on `publish`,
    # the V2 scan kinds on `scan`, the rest on `default`.
    for kind, p in POLICIES.items():
        if kind in {JobKind.LISTING_PUBLISH, JobKind.LISTING_STATUS_SYNC}:
            expected = "publish"
        elif kind in {JobKind.HEALTH_SCAN, JobKind.MONITOR_PASS}:
            expected = "scan"
        else:
            expected = "default"
        assert p.queue == expected, kind


def test_one_policy_row_per_job_kind() -> None:
    assert set(POLICIES) == set(JobKind)


def test_v2_scan_kinds_policy() -> None:
    """V2 (CODE-PLAN B4): both on `scan`; a scan never retries its paid call; neither takes a
    procrastinate lock or a priority in v2-0 (the per-tenant `scan:<tenant>` lock is v2-3)."""
    from uuid import uuid4

    from app.db.queue import QUEUES

    scan, monitor = POLICIES[JobKind.HEALTH_SCAN], POLICIES[JobKind.MONITOR_PASS]
    assert (scan.queue, monitor.queue) == ("scan", "scan")
    assert "scan" in QUEUES
    assert scan.max_attempts == 1 and scan.retry_transport is False
    for kind in (JobKind.HEALTH_SCAN, JobKind.MONITOR_PASS):
        assert policy.priority_for(kind) == 0
    # v2-3 T13 (was None in v2-0): a tenant's scans run one at a time; a monitor pass is unlocked
    tenant = uuid4()
    assert policy.lock_for(JobKind.HEALTH_SCAN, "health_scan", tenant) == f"scan:{tenant}"
    assert policy.lock_for(JobKind.MONITOR_PASS, "health_scan", tenant) is None
    with pytest.raises(ValueError, match="tenant"):
        policy.lock_for(JobKind.HEALTH_SCAN, "health_scan", None)


def test_lease_is_timeout_plus_60() -> None:
    assert LEASE_GRACE_S == 60
    for p in POLICIES.values():
        assert lease_s(p) == p.timeout_s + 60


def test_backoff_doubles_and_caps_60() -> None:
    # rand = 1.0 is the top of the jitter band: the undisturbed 1 s doubling, capped at 60 s.
    assert [backoff_s(a, 1.0) for a in range(1, 9)] == [1, 2, 4, 8, 16, 32, 60, 60]
    assert backoff_s(3, 0.0) == 2.0


@given(st.integers(min_value=1, max_value=50), st.floats(min_value=0.0, max_value=1.0))
def test_backoff_within_jitter_bounds(attempt: int, rand: float) -> None:
    base = min(60, 2 ** (attempt - 1))
    assert base * 0.5 <= backoff_s(attempt, rand) <= base


def test_backoff_rejects_bad_input() -> None:
    with pytest.raises(ValueError, match="attempt"):
        backoff_s(0, 0.5)
    with pytest.raises(ValueError, match="rand"):
        backoff_s(1, 1.5)


def test_job_policy_is_frozen() -> None:
    p = POLICIES[JobKind.BULK_IMPORT]
    assert isinstance(p, JobPolicy)
    with pytest.raises(AttributeError):
        p.timeout_s = 1  # type: ignore[misc]
    with pytest.raises(TypeError):
        policy.POLICIES[JobKind.BULK_IMPORT] = p  # type: ignore[index]


def test_register_rejects_unknown_kind() -> None:
    async def body(ctx: registry.JobContext) -> registry.Outcome:
        return registry.Outcome("succeeded")

    with pytest.raises(ValueError, match="unknown job kind"):
        registry.register("not_a_kind", body)  # type: ignore[arg-type]


def test_register_and_lookup(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(registry, "REGISTRY", {})

    async def body(ctx: registry.JobContext) -> registry.Outcome:
        return registry.Outcome("partial", {"n": 1})

    registry.register(JobKind.BRAND_EMBED, body)
    assert registry.REGISTRY[JobKind.BRAND_EMBED] is body
    assert registry.body_for(JobKind.BRAND_EMBED) is body
    assert registry.body_for(JobKind.BULK_IMPORT) is None


def test_outcome_status_is_success_only() -> None:
    with pytest.raises(ValueError, match="succeeded or partial"):
        registry.Outcome("failed")  # type: ignore[arg-type]


# ---- SI7 T11 (design §2.2): a candidate job runs under its tenant's own lock ----


def test_candidate_jobs_take_a_tenant_lock() -> None:
    import uuid

    tenant = uuid.uuid4()
    got = policy.lock_for(JobKind.IMAGE_COMPLIANCE, "image_candidate", tenant)
    assert got == f"image_candidate:{tenant}"
    # V1 hardening #9: an upload image job locks its own tenant only
    assert (
        policy.lock_for(JobKind.IMAGE_COMPLIANCE, "image", tenant) == f"image_compliance:{tenant}"
    )
    with pytest.raises(ValueError):
        policy.lock_for(JobKind.IMAGE_COMPLIANCE)
    assert policy.lock_for(JobKind.LISTING_GENERATE, "image_candidate", tenant) is None
    with pytest.raises(ValueError):
        policy.lock_for(JobKind.IMAGE_COMPLIANCE, "image_candidate", None)


# ---- SI12 T16 (PLAN D4): a size-chart read takes the same per-tenant AI image lock ----


def test_size_chart_read_takes_the_tenant_lock() -> None:
    import uuid

    from app.workers.budget import SIZE_CHART_READ_RESERVATION_USD

    tenant = uuid.uuid4()
    got = policy.lock_for(JobKind.IMAGE_COMPLIANCE, "size_chart_read", tenant)
    assert got == f"image_candidate:{tenant}"
    assert policy.SIZE_CHART_READ_ENTITY == "size_chart_read"
    assert (
        policy.lock_for(JobKind.IMAGE_COMPLIANCE, "image", tenant) == f"image_compliance:{tenant}"
    )
    assert policy.lock_for(JobKind.LISTING_GENERATE, "size_chart_read", tenant) is None
    with pytest.raises(ValueError):
        policy.lock_for(JobKind.IMAGE_COMPLIANCE, "size_chart_read", None)
    assert str(SIZE_CHART_READ_RESERVATION_USD) == "0.02"


@pytest.mark.parametrize("entity", ["category_suggestion", "column_map"])
def test_si14_jobs_take_the_tenant_lock(entity: str) -> None:
    """SI14: a classification and a column map hold the brand's AI lock, as a size-chart read."""
    import uuid

    tenant = uuid.uuid4()
    assert entity in policy.TENANT_LOCKED_ENTITIES
    assert policy.lock_for(JobKind.IMAGE_COMPLIANCE, entity, tenant) == f"image_candidate:{tenant}"


# ---- G2: every sheet photo download shares one platform-wide lock (at most one runs) ----


def test_photo_link_jobs_share_one_platform_lock() -> None:
    import uuid

    one, two = uuid.uuid4(), uuid.uuid4()
    assert policy.lock_for(JobKind.IMAGE_COMPLIANCE, "photo_links", one) == "photo_link"
    assert policy.lock_for(JobKind.IMAGE_COMPLIANCE, "photo_links", two) == "photo_link"
    assert policy.lock_for(JobKind.IMAGE_COMPLIANCE, "photo_links", None) == "photo_link"
    assert policy.lock_for(JobKind.LISTING_GENERATE, "photo_links", one) is None


# ---- v2-1 T22 (D9): every catalog import shares one platform-wide lock ----


@pytest.mark.parametrize("tenant", [None, "t1", "t2"])
def test_catalog_imports_share_one_platform_lock(tenant: str | None) -> None:
    assert policy.lock_for(JobKind.BULK_IMPORT, "catalog_import", tenant) == "catalog_import"


@pytest.mark.parametrize("entity", [None, "import", "import_draft", "fee_estimate"])
def test_every_other_bulk_import_stays_unlocked(entity: str | None) -> None:
    """Guard: a spreadsheet import or a bulk draft never waits on a catalog import."""
    assert policy.lock_for(JobKind.BULK_IMPORT, entity, "t1") is None


# ---- v2-6 W3CA-25 (PLAN D6): every competitor refresh shares one platform-wide lock ----


@pytest.mark.parametrize("tenant", [None, "t1", "t2"])
def test_competitor_refreshes_share_one_platform_lock(tenant: str | None) -> None:
    assert policy.MARKET_READ_LOCK == "market_read"
    assert policy.lock_for(JobKind.BULK_IMPORT, "competitor_refresh", tenant) == "market_read"


def test_market_read_lock_is_only_for_a_bulk_import() -> None:
    """Guard: the entity name on another kind never takes the market lock, and the catalog
    import keeps its own lock (the two never wait on each other)."""
    for kind in JobKind:
        if kind is JobKind.BULK_IMPORT:
            continue
        tenant = "t1"
        assert policy.lock_for(kind, "competitor_refresh", tenant) != "market_read"
    assert policy.lock_for(JobKind.BULK_IMPORT, "catalog_import", "t1") == "catalog_import"
