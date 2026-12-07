"""v2-3 T15 (AC9, AC10): the Inbox mirror against the database as app_rw. A first scan opens
the rows, a repeat opens none, a cleaner scan closes what it no longer reports, a severity change
closes and reopens; the returned ids are the rows; another tenant's listing gets nothing."""

from __future__ import annotations

import copy
import json
import types
import uuid
from pathlib import Path
from typing import Any

import pytest
from app.core.errors import ConflictError
from app.repositories.uow import tenant_uow
from app.services.listing_health.findings import FindingSet
from app.services.listing_health.mirror import apply_mirror, plan_mirror
from mkos_schemas.health import HealthReport

from . import factories as f
from .conftest import LOCAL_HOSTS
from .jobs_support import JobWorld, jobs_db

__all__ = ["jobs_db"]
pytestmark = pytest.mark.allow_hosts(LOCAL_HOSTS)

FIXTURE = Path(__file__).resolve().parents[4] / "packages/schemas/fixtures/HealthReport.json"
BASE: dict[str, Any] = json.loads(FIXTURE.read_text(encoding="utf-8"))


def _report(*issues: tuple[str, str, str]) -> HealthReport:
    data = copy.deepcopy(BASE)
    data["issues"] = [
        {
            "issue_key": key,
            "check_ids": [check],
            "severity": severity,
            "impact": "0.5",
            "confidence": "0.8",
            "effort": 1,
            "priority": "0.4",
            "label": "content_quality",
            "recommendation": "Make it better",
        }
        for key, check, severity in issues
    ]
    return HealthReport.model_validate(data)


async def _mirror(tenant: uuid.UUID, listing: Any, report: HealthReport) -> dict[str, uuid.UUID]:
    async with tenant_uow(tenant) as uow:
        plan = plan_mirror(
            report,
            FindingSet(findings=()),
            reason="manual",
            kuinn=True,
            mirror_target=True,
            open_other=await uow.listing_issues.open_field_codes(listing.id, ("health",)),
            dismissed=set(),
            listing=listing,
            version_id=None,
            check_names={},
        )
        return await apply_mirror(uow, listing, plan)


def _open(jw: JobWorld, listing_id: uuid.UUID) -> list[tuple[str, str]]:
    rows = jw.conn.execute(
        "SELECT dedupe_key, severity FROM listing_issues"
        " WHERE listing_id = %s AND source = 'health' AND status = 'open' ORDER BY dedupe_key",
        (listing_id,),
    ).fetchall()
    return [(r[0], r[1]) for r in rows]


async def test_open_repeat_close_and_reclassify(jobs_db: JobWorld) -> None:
    tenant = jobs_db.tenant("acme")
    listing_id = f.listing(jobs_db.conn, tenant)
    listing = types.SimpleNamespace(id=listing_id, marketplace="amazon")
    first = _report(("t02:a", "T02", "critical"), ("t03:b", "T03", "high"))
    ids = await _mirror(tenant, listing, first)
    opened = _open(jobs_db, listing_id)
    assert [s for _, s in opened] == ["error", "warning"]
    stored = {
        r[0]
        for r in jobs_db.conn.execute(
            "SELECT id FROM listing_issues WHERE listing_id = %s", (listing_id,)
        ).fetchall()
    }
    assert set(ids) == {"t02:a", "t03:b"} and set(ids.values()) <= stored
    # a repeat opens nothing new
    again = await _mirror(tenant, listing, first)
    assert again == ids and _open(jobs_db, listing_id) == opened
    # a severity change closes the row and opens its new verdict
    await _mirror(tenant, listing, _report(("t02:a", "T02", "high"), ("t03:b", "T03", "high")))
    assert [s for _, s in _open(jobs_db, listing_id)] == ["warning", "warning"]
    # a cleaner scan closes what it no longer reports
    await _mirror(tenant, listing, _report())
    assert _open(jobs_db, listing_id) == []


async def test_another_tenants_listing_gets_nothing(jobs_db: JobWorld) -> None:
    acme, bharat = jobs_db.tenant("acme"), jobs_db.tenant("bharat")
    listing_id = f.listing(jobs_db.conn, acme)
    listing = types.SimpleNamespace(id=listing_id, marketplace="amazon")
    with pytest.raises(ConflictError, match="fk_listing_issues_listing_id"):
        await _mirror(bharat, listing, _report(("t02:a", "T02", "critical")))
    assert _open(jobs_db, listing_id) == []
