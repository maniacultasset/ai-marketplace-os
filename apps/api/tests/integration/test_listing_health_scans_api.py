"""v2-3 T20, T21 (AC7, AC8; B8): the three scan ops over HTTP with real auth, as app_rw.

`POST /listing-health/scans`: 202 with one queued scan per target (one and many); an idempotent
replay answers the same body and queues nothing; the same key with another body is 409; 401,
403 for `reviewer` (no `product:import`); 422 for both/neither/duplicate targets and 201 targets
(`BATCH_TOO_LARGE`); a foreign id 404 with no job; the tenant's scan spend at its cap and a live
backlog past 200 are 429 `BUDGET_EXCEEDED` with no job; Listing Health off, `off`, or `pilot`
without the caller's tenant is 501 with no job, `pilot` with it 202.
`GET /listing-health/scans` (finished scans, keyset) and `GET /listing-health/scans/{scan_id}`
(a queued scan from its job with no report; a failed job with no row as `failed` and its code; a
succeeded scan with its report less `agent_runs`): every role with `tenant:read` reads them;
another tenant's scan is 404."""

from __future__ import annotations

import json
import types
import uuid
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any

import httpx
import pytest
from psycopg.types.json import Jsonb

from . import factories as f
from .conftest import LOCAL_HOSTS
from .generation_support import GenWorld, gen_world
from .jobs_support import bad_token, insert_job

__all__ = ["gen_world"]
pytestmark = pytest.mark.allow_hosts(LOCAL_HOSTS)

URL = "/api/v1/listing-health/scans"
OWNER, OPERATOR = "owner@acme.test", "operator@acme.test"
REVIEWER, ADMIN = "reviewer@acme.test", "admin@acme.test"
GOLDEN: dict[str, Any] = json.loads(
    (Path(__file__).resolve().parents[4] / "packages/schemas/fixtures/HealthReport.json").read_text(
        encoding="utf-8"
    )
)
NOW = datetime.now(UTC)


def _set(monkeypatch: pytest.MonkeyPatch, value: str, pilot: str = "") -> None:
    from app.core.config import get_settings

    monkeypatch.setenv("LISTING_HEALTH_ENABLED", value)
    monkeypatch.setenv("V2_PILOT_TENANT_IDS", pilot)
    get_settings.cache_clear()


@pytest.fixture(autouse=True)
def _on(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    from app.core.config import get_settings

    _set(monkeypatch, "on")
    yield
    get_settings.cache_clear()


def _read_headers(world: GenWorld, email: str) -> dict[str, str]:
    out = world.headers(email)
    out.pop("Idempotency-Key", None)
    return out


def _snapshot(world: GenWorld, slug: str = "acme") -> uuid.UUID:
    tenant = world.tenant(slug)
    account = world.scalar(
        "SELECT id FROM marketplace_accounts WHERE tenant_id = %s AND marketplace = 'amazon'"
        " AND status <> 'revoked' LIMIT 1",
        [tenant],
    ) or f.marketplace_account(
        world.conn, tenant, connected_by_user_id=world.user(f"owner@{slug}.test")
    )
    return f.listing_snapshot(world.conn, tenant, account)


def _jobs(world: GenWorld, slug: str = "acme") -> int:
    return int(
        world.scalar(
            "SELECT count(*) FROM job_runs WHERE tenant_id = %s AND kind = 'health_scan'",
            [world.tenant(slug)],
        )
    )


async def _create(
    api: httpx.AsyncClient, world: GenWorld, body: Any, email: str = OWNER, key: str | None = None
) -> httpx.Response:
    return await api.post(URL, json=body, headers=world.headers(email, key))


# ---- create ----


@pytest.mark.endpoint("listing_health_scans_create", case="success")
@pytest.mark.parametrize("n", [1, 3])
async def test_create_queues_one_scan_per_target(
    api: httpx.AsyncClient, gen_world: GenWorld, n: int
) -> None:
    snapshots = [_snapshot(gen_world) for _ in range(n)]
    response = await _create(
        api, gen_world, {"targets": [{"snapshot_id": str(s)} for s in snapshots]}
    )
    assert response.status_code == 202, response.text
    data = response.json()["data"]
    assert [d["snapshot_id"] for d in data] == [str(s) for s in snapshots]
    assert {d["status"] for d in data} == {"queued"}
    assert {d["reason"] for d in data} == {"manual" if n == 1 else "bulk"}
    assert _jobs(gen_world) == n
    assert gen_world.scalar("SELECT count(*) FROM health_scans") == 0


@pytest.mark.endpoint("listing_health_scans_create", case="conflict")
async def test_create_replay_and_key_reuse(api: httpx.AsyncClient, gen_world: GenWorld) -> None:
    snapshot, other = _snapshot(gen_world), _snapshot(gen_world)
    key = f"scan-{uuid.uuid4()}"
    first = await _create(api, gen_world, {"targets": [{"snapshot_id": str(snapshot)}]}, key=key)
    again = await _create(api, gen_world, {"targets": [{"snapshot_id": str(snapshot)}]}, key=key)
    assert first.status_code == again.status_code == 202
    assert again.json() == first.json() and _jobs(gen_world) == 1
    reused = await _create(api, gen_world, {"targets": [{"snapshot_id": str(other)}]}, key=key)
    assert reused.status_code == 409
    assert reused.json()["error"]["type"] == "IDEMPOTENCY_KEY_REUSED"


@pytest.mark.endpoint("listing_health_scans_create", case="missing_auth")
async def test_create_missing_auth(api: httpx.AsyncClient, gen_world: GenWorld) -> None:
    response = await api.post(URL, json={"targets": [{"snapshot_id": str(uuid.uuid4())}]},
                              headers={"Idempotency-Key": "k-1"})  # fmt: skip
    assert response.status_code == 401


@pytest.mark.endpoint("listing_health_scans_create", case="invalid_token", variant="expired")
@pytest.mark.endpoint("listing_health_scans_create", case="invalid_token", variant="bad_signature")
@pytest.mark.endpoint("listing_health_scans_create", case="invalid_token", variant="wrong_typ")
@pytest.mark.parametrize("variant", ["expired", "bad_signature", "wrong_typ"])
async def test_create_invalid_token(
    api: httpx.AsyncClient, gen_world: GenWorld, variant: str
) -> None:
    shim = types.SimpleNamespace(world=gen_world, tenant=gen_world.tenant)
    headers = {**bad_token(shim, variant), "Idempotency-Key": "k-2"}  # type: ignore[arg-type]
    response = await api.post(URL, json={"targets": [{"snapshot_id": str(uuid.uuid4())}]},
                              headers=headers)  # fmt: skip
    assert response.status_code == 401


@pytest.mark.endpoint("listing_health_scans_create", case="wrong_role")
async def test_create_reviewer_is_403(api: httpx.AsyncClient, gen_world: GenWorld) -> None:
    body = {"targets": [{"snapshot_id": str(_snapshot(gen_world))}]}
    response = await _create(api, gen_world, body, email=REVIEWER)
    assert response.status_code == 403 and _jobs(gen_world) == 0


@pytest.mark.endpoint("listing_health_scans_create", case="validation")
@pytest.mark.parametrize(
    "targets",
    [
        [{}],
        [{"listing_id": str(uuid.uuid4()), "snapshot_id": str(uuid.uuid4())}],
        [{"snapshot_id": "00000000-0000-4000-8000-000000000001"}] * 2,
        [],
        [{"snapshot_id": str(uuid.uuid4()), "tenant_id": str(uuid.uuid4())}],
    ],
)
async def test_create_bad_targets_are_422(
    api: httpx.AsyncClient, gen_world: GenWorld, targets: list[dict[str, str]]
) -> None:
    response = await _create(api, gen_world, {"targets": targets})
    assert response.status_code == 422
    assert response.json()["error"]["type"] == "VALIDATION_FAILED"


async def test_create_201_targets_is_batch_too_large(
    api: httpx.AsyncClient, gen_world: GenWorld
) -> None:
    body = {"targets": [{"snapshot_id": str(uuid.uuid4())} for _ in range(201)]}
    response = await _create(api, gen_world, body)
    assert response.status_code == 422
    assert response.json()["error"]["type"] == "BATCH_TOO_LARGE" and _jobs(gen_world) == 0


@pytest.mark.endpoint("listing_health_scans_create", case="not_found")
async def test_create_missing_listing_is_404(api: httpx.AsyncClient, gen_world: GenWorld) -> None:
    response = await _create(api, gen_world, {"targets": [{"listing_id": str(uuid.uuid4())}]})
    assert response.status_code == 404 and _jobs(gen_world) == 0


@pytest.mark.endpoint("listing_health_scans_create", case="wrong_tenant")
async def test_create_foreign_target_is_404_with_no_job(
    api: httpx.AsyncClient, gen_world: GenWorld
) -> None:
    mine, foreign = _snapshot(gen_world), _snapshot(gen_world, "bharat")
    body = {"targets": [{"snapshot_id": str(mine)}, {"snapshot_id": str(foreign)}]}
    response = await _create(api, gen_world, body)
    assert response.status_code == 404 and _jobs(gen_world) == 0


async def test_create_spent_scan_budget_is_429(api: httpx.AsyncClient, gen_world: GenWorld) -> None:
    now = datetime.now(UTC)  # the budget is per UTC day: `NOW` may be yesterday by this test
    tenant = gen_world.tenant("acme")
    spent = insert_job(gen_world.conn, tenant, kind="health_scan", entity_type="health_scan",
                       status="succeeded", started_at=now, finished_at=now,
                       payload_json={"scan_id": str(uuid.uuid4()), "reason": "manual"})  # fmt: skip
    f.agent_run(gen_world.conn, tenant, job_id=spent, agent_name="health", trigger="evaluate",
                cost_usd=Decimal("0.5"), started_at=now)  # fmt: skip
    response = await _create(
        api, gen_world, {"targets": [{"snapshot_id": str(_snapshot(gen_world))}]}
    )
    assert response.status_code == 429
    assert response.json()["error"]["type"] == "BUDGET_EXCEEDED" and _jobs(gen_world) == 1


async def test_create_live_backlog_overflow_is_429(
    api: httpx.AsyncClient, gen_world: GenWorld
) -> None:
    tenant = gen_world.tenant("acme")
    for _ in range(200):
        insert_job(gen_world.conn, tenant, kind="health_scan", entity_type="health_scan",
                   payload_json={"scan_id": str(uuid.uuid4()), "snapshot_id": str(uuid.uuid4()),
                                 "reason": "manual"})  # fmt: skip
    response = await _create(
        api, gen_world, {"targets": [{"snapshot_id": str(_snapshot(gen_world))}]}
    )
    assert response.status_code == 429 and _jobs(gen_world) == 200


@pytest.mark.parametrize(("value", "listed"), [("off", False), ("pilot", False), ("pilot", True)])
async def test_create_pilot_guard(
    api: httpx.AsyncClient,
    gen_world: GenWorld,
    monkeypatch: pytest.MonkeyPatch,
    value: str,
    listed: bool,
) -> None:
    """Guard-must-fail pair: `off` and `pilot` without the caller's tenant are 501 with no job
    and no row; `pilot` with it is 202."""
    other = "6a0f1e2d-3c4b-4a59-8e7f-1a2b3c4d5e6f"
    _set(monkeypatch, value, str(gen_world.tenant("acme")) if listed else other)
    response = await _create(
        api, gen_world, {"targets": [{"snapshot_id": str(_snapshot(gen_world))}]}
    )
    if listed:
        assert response.status_code == 202, response.text
        assert _jobs(gen_world) == 1
    else:
        assert response.status_code == 501
        assert response.json()["error"]["type"] == "NOT_IMPLEMENTED"
        assert _jobs(gen_world) == 0
    assert gen_world.scalar("SELECT count(*) FROM health_scans") == 0


# ---- list and get ----


def _finished(
    world: GenWorld,
    snapshot: uuid.UUID,
    slug: str = "acme",
    report: dict[str, Any] | None = None,
) -> uuid.UUID:
    if report is None:
        report = {k: v for k, v in GOLDEN.items() if k != "agent_runs"}
    quality = GOLDEN["content_quality"]
    return f.health_scan(
        world.conn,
        world.tenant(slug),
        snapshot_id=snapshot,
        status="succeeded",
        report=Jsonb(report),
        engine_version=GOLDEN["engine_version"],
        checks_version=GOLDEN["checks_version"],
        band=GOLDEN["overall"],
        coverage=quality["coverage"],
        confidence=quality["confidence"],
        score=quality["score"],
    )


@pytest.mark.endpoint("listing_health_scans_list", case="success")
@pytest.mark.parametrize("email", [OWNER, OPERATOR, REVIEWER, ADMIN])
async def test_list_pages_finished_scans(
    api: httpx.AsyncClient, gen_world: GenWorld, email: str
) -> None:
    snapshot = _snapshot(gen_world)
    ids = {_finished(gen_world, snapshot) for _ in range(3)}
    seen: list[str] = []
    cursor: str | None = None
    while True:
        params: dict[str, Any] = {"snapshot_id": str(snapshot), "limit": 2}
        if cursor:
            params["cursor"] = cursor
        response = await api.get(URL, params=params, headers=_read_headers(gen_world, email))
        assert response.status_code == 200, response.text
        body = response.json()
        seen += [d["id"] for d in body["data"]]
        cursor = body["page"]["next_cursor"]
        if not body["page"]["has_more"]:
            break
    assert sorted(seen) == sorted(str(i) for i in ids) and len(seen) == 3


@pytest.mark.endpoint("listing_health_scans_list", case="validation")
async def test_list_bad_cursor_is_422(api: httpx.AsyncClient, gen_world: GenWorld) -> None:
    response = await api.get(URL, params={"cursor": "!!"}, headers=_read_headers(gen_world, OWNER))
    assert response.status_code == 422


@pytest.mark.endpoint("listing_health_scans_list", case="missing_auth")
async def test_list_missing_auth(api: httpx.AsyncClient, gen_world: GenWorld) -> None:
    assert (await api.get(URL)).status_code == 401


@pytest.mark.endpoint("listing_health_scans_list", case="invalid_token", variant="expired")
@pytest.mark.endpoint("listing_health_scans_list", case="invalid_token", variant="bad_signature")
@pytest.mark.endpoint("listing_health_scans_list", case="invalid_token", variant="wrong_typ")
@pytest.mark.parametrize("variant", ["expired", "bad_signature", "wrong_typ"])
async def test_list_invalid_token(
    api: httpx.AsyncClient, gen_world: GenWorld, variant: str
) -> None:
    shim = types.SimpleNamespace(world=gen_world, tenant=gen_world.tenant)
    assert (await api.get(URL, headers=bad_token(shim, variant))).status_code == 401  # type: ignore[arg-type]


@pytest.mark.endpoint("listing_health_scans_list", case="wrong_tenant")
async def test_list_another_tenants_scans_never_show(
    api: httpx.AsyncClient, gen_world: GenWorld
) -> None:
    snapshot = _snapshot(gen_world)
    _finished(gen_world, snapshot)
    response = await api.get(URL, params={"snapshot_id": str(snapshot)},
                             headers=_read_headers(gen_world, "owner@bharat.test"))  # fmt: skip
    assert response.status_code == 200 and response.json()["data"] == []


@pytest.mark.endpoint("listing_health_scans_get", case="success")
@pytest.mark.parametrize("email", [OWNER, OPERATOR, REVIEWER, ADMIN])
async def test_get_finished_scan_with_its_report(
    api: httpx.AsyncClient, gen_world: GenWorld, email: str
) -> None:
    scan = _finished(gen_world, _snapshot(gen_world))
    response = await api.get(f"{URL}/{scan}", headers=_read_headers(gen_world, email))
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["status"] == "succeeded" and body["band"] == GOLDEN["overall"]
    assert "agent_runs" not in body["report"] and body["error_code"] is None
    assert body["report"]["content_quality"] == GOLDEN["content_quality"]


async def test_a_sentence_repeated_per_variant_reads_as_one_line(
    api: httpx.AsyncClient, gen_world: GenWorld
) -> None:
    """Prod, 24 Dec: the manufacturer line five times. The stored report keeps all five."""
    report = {k: v for k, v in json.loads(json.dumps(GOLDEN)).items() if k != "agent_runs"}
    check = next(c for d in report["dimensions"] for c in d["checks"] if c["source"] == "code")
    paths = ["facts.manufacturer", *(f"variants[K-{n}].facts.manufacturer" for n in range(1, 5))]
    text = "manufacturer is required to list the item on Amazon."
    check["evidence"] = [
        {"text": text, "source_type": "kuinn_draft", "field_path": path} for path in paths
    ]
    scan = _finished(gen_world, _snapshot(gen_world), report=report)
    response = await api.get(f"{URL}/{scan}", headers=_read_headers(gen_world, OWNER))
    assert response.status_code == 200, response.text
    checks = [c for d in response.json()["report"]["dimensions"] for c in d["checks"]]
    [shown] = [c for c in checks if c["id"] == check["id"]]
    assert [e["text"] for e in shown["evidence"]] == [
        f"{text} (on the product and 4 variants: K-1, K-2, K-3, K-4)"
    ]
    kept = gen_world.scalar("SELECT report FROM health_scans WHERE id = %s", [scan])
    [stored] = [c for d in kept["dimensions"] for c in d["checks"] if c["id"] == check["id"]]
    assert len(stored["evidence"]) == 5


class _Scores:
    """One listing of `acme` with scored scans at set minutes, and the changes the API answers."""

    def __init__(self, world: GenWorld) -> None:
        self.world, self.conn, self.tenant = world, world.conn, world.tenant("acme")
        self.owner = world.user(OWNER)
        self.account = f.marketplace_account(
            self.conn, self.tenant, connected_by_user_id=self.owner
        )
        self.listing = f.listing(self.conn, self.tenant, marketplace_account_id=self.account)
        self.draft, self.live = self.new_draft(), self.new_live(self.listing)

    def new_draft(self) -> dict[str, Any]:
        version = f.version(self.conn, self.tenant, self.listing, generated_by_user_id=self.owner)
        return {"listing_id": self.listing, "listing_version_id": version}

    def new_live(self, listing: uuid.UUID, sku: str | None = None) -> dict[str, Any]:
        """A stored row of the listing: its one SKU unless `sku` names another (a size)."""
        snapshot = f.listing_snapshot(
            self.conn,
            self.tenant,
            self.account,
            listing_id=listing,
            seller_sku=sku or f"SKU-OF-{listing}",
        )
        return {"snapshot_id": snapshot}

    def scan(self, minute: int, score: str | None, target: dict[str, Any], **columns: Any) -> str:
        values: dict[str, Any] = {
            "status": "failed",
            "created_at": NOW - timedelta(hours=1) + timedelta(minutes=minute),
            **target,
        }
        if score:
            values |= {
                "status": "succeeded",
                "score": Decimal(score),
                "band": "needs_work",
                "coverage": Decimal("0.9"),
                "confidence": "high",
                "checks_version": 3,
                "engine_version": "e1",
                "report": Jsonb({}),
                **columns,
            }
        return str(f.health_scan(self.conn, self.tenant, **values))

    async def answered(self, api: httpx.AsyncClient, expected: dict[str, int | None]) -> None:
        """The list and the single read both answer `expected`."""
        headers = _read_headers(self.world, OWNER)
        response = await api.get(URL, params={"limit": 50}, headers=headers)
        assert response.status_code == 200, response.text
        assert {d["id"]: d["score_change"] for d in response.json()["data"]} == expected
        for scan_id, change in expected.items():
            body = (await api.get(f"{URL}/{scan_id}", headers=headers)).json()
            assert body["score_change"] == change


async def test_score_change_is_against_the_previous_scored_scan_of_the_same_kind(
    api: httpx.AsyncClient, gen_world: GenWorld
) -> None:
    """Live with live and draft with draft, past a failed and an unrated scan; null for the first
    scan of a kind, for one that rated nothing, after a rubric change, and never read from another
    listing."""
    w = _Scores(gen_world)
    other = f.listing(w.conn, w.tenant, marketplace_account_id=w.account)
    e2 = {"checks_version": 4, "engine_version": "e2"}
    await w.answered(
        api,
        {
            w.scan(0, "64.00", w.draft): None,
            w.scan(1, "10.00", w.new_live(other)): None,
            w.scan(2, "72.00", w.live): None,
            w.scan(3, None, w.live): None,
            w.scan(4, "20.00", w.live, band="insufficient_data"): None,
            w.scan(5, "70.00", w.draft): 6,
            w.scan(6, "75.00", w.live): 3,
            w.scan(7, "90.00", w.live, checks_version=4): None,
            w.scan(8, "91.00", w.live, **e2): None,
            w.scan(9, "91.00", w.live, **e2): 0,
        },
    )


async def test_a_published_fix_shows_the_live_listings_own_rise(
    api: httpx.AsyncClient, gen_world: GenWorld
) -> None:
    """The fix draft's after-scan already scored 90: the verify scan of the live copy still says
    the live listing rose 20, not that nothing changed."""
    w = _Scores(gen_world)
    await w.answered(
        api,
        {
            w.scan(0, "70.00", w.live): None,
            w.scan(1, "90.00", w.new_draft(), reason="fix_verify"): None,
            w.scan(2, "90.00", w.new_live(w.listing), reason="fix_verify"): 20,
        },
    )


async def test_two_sizes_of_one_listing_are_never_compared(
    api: httpx.AsyncClient, gen_world: GenWorld
) -> None:
    """A listing with sizes has a stored row per SKU, and a scan lands on any of them: the score
    of one size against another is not the listing getting better or worse. The change is against
    the scan the history shows as the last, so after another size's scan there is none."""
    w = _Scores(gen_world)
    await w.answered(
        api,
        {
            w.scan(0, "78.00", w.live): None,
            w.scan(1, "66.00", w.new_live(w.listing, "SIZE-S")): None,
            w.scan(2, "80.00", w.new_live(w.listing)): None,
            w.scan(3, "83.00", w.new_live(w.listing)): 3,
            w.scan(4, "70.00", w.new_live(w.listing, "SIZE-S")): None,
        },
    )


async def test_a_rejected_fix_never_reads_as_a_drop_of_the_live_listing(
    api: httpx.AsyncClient, gen_world: GenWorld
) -> None:
    w = _Scores(gen_world)
    await w.answered(
        api,
        {
            w.scan(0, "70.00", w.live): None,
            w.scan(1, "90.00", w.new_draft(), reason="fix_verify"): None,
            w.scan(2, "70.00", w.live): 0,
        },
    )


async def test_get_scan_stored_before_v11_has_its_summary_and_no_report(
    api: httpx.AsyncClient, gen_world: GenWorld
) -> None:
    """A report stored in the v1.0 flat shape is served as null, never a 500 (contract 3.0.0)."""
    old = {
        k: v
        for k, v in GOLDEN.items()
        if k not in ("agent_runs", "content_quality", "compliance_status", "overall")
    }
    old.update(score="78.8", band="needs_work", coverage="1.0", confidence="high")
    scan = _finished(gen_world, _snapshot(gen_world), report=old)
    response = await api.get(f"{URL}/{scan}", headers=_read_headers(gen_world, OWNER))
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["status"] == "succeeded" and body["report"] is None
    assert body["band"] == GOLDEN["overall"]


async def test_get_queued_scan_has_no_report(api: httpx.AsyncClient, gen_world: GenWorld) -> None:
    created = await _create(
        api, gen_world, {"targets": [{"snapshot_id": str(_snapshot(gen_world))}]}
    )
    scan = created.json()["data"][0]["id"]
    response = await api.get(f"{URL}/{scan}", headers=_read_headers(gen_world, OWNER))
    assert response.status_code == 200
    body = response.json()
    assert (body["status"], body["report"], body["finished_at"]) == ("queued", None, None)


async def test_get_failed_job_without_row(api: httpx.AsyncClient, gen_world: GenWorld) -> None:
    scan = uuid.uuid4()
    insert_job(gen_world.conn, gen_world.tenant("acme"), kind="health_scan",
               entity_type="health_scan", entity_id=scan, status="failed", finished_at=NOW,
               error_code="NOT_FOUND", error_report_json={"status": "failed"},
               payload_json={"scan_id": str(scan), "snapshot_id": str(uuid.uuid4()),
                             "reason": "manual"})  # fmt: skip
    response = await api.get(f"{URL}/{scan}", headers=_read_headers(gen_world, OWNER))
    assert response.status_code == 200
    body = response.json()
    assert (body["status"], body["error_code"], body["report"]) == ("failed", "NOT_FOUND", None)


@pytest.mark.endpoint("listing_health_scans_get", case="validation")
async def test_get_bad_scan_id_is_422(api: httpx.AsyncClient, gen_world: GenWorld) -> None:
    response = await api.get(f"{URL}/not-a-uuid", headers=_read_headers(gen_world, OWNER))
    assert response.status_code == 422


@pytest.mark.endpoint("listing_health_scans_get", case="missing_auth")
async def test_get_missing_auth(api: httpx.AsyncClient, gen_world: GenWorld) -> None:
    assert (await api.get(f"{URL}/{uuid.uuid4()}")).status_code == 401


@pytest.mark.endpoint("listing_health_scans_get", case="invalid_token", variant="expired")
@pytest.mark.endpoint("listing_health_scans_get", case="invalid_token", variant="bad_signature")
@pytest.mark.endpoint("listing_health_scans_get", case="invalid_token", variant="wrong_typ")
@pytest.mark.parametrize("variant", ["expired", "bad_signature", "wrong_typ"])
async def test_get_invalid_token(api: httpx.AsyncClient, gen_world: GenWorld, variant: str) -> None:
    shim = types.SimpleNamespace(world=gen_world, tenant=gen_world.tenant)
    response = await api.get(f"{URL}/{uuid.uuid4()}", headers=bad_token(shim, variant))  # type: ignore[arg-type]
    assert response.status_code == 401


@pytest.mark.endpoint("listing_health_scans_get", case="not_found")
async def test_get_missing_scan_is_404(api: httpx.AsyncClient, gen_world: GenWorld) -> None:
    response = await api.get(f"{URL}/{uuid.uuid4()}", headers=_read_headers(gen_world, OWNER))
    assert response.status_code == 404


@pytest.mark.endpoint("listing_health_scans_get", case="wrong_tenant")
async def test_get_another_tenants_scan_is_404(api: httpx.AsyncClient, gen_world: GenWorld) -> None:
    scan = _finished(gen_world, _snapshot(gen_world))
    response = await api.get(f"{URL}/{scan}", headers=_read_headers(gen_world, "owner@bharat.test"))
    assert response.status_code == 404
