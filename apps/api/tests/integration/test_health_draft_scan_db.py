"""v2-3 T17a draft half, T18 draft branch, T30 draft leg (AC1-AC3, AC9): a scan of a Kuinn draft
version through the real job wrapper, the real rules and the stub pipeline, as app_rw.

- A generated draft scans `succeeded`: one row naming the listing and the version, the report's
  ref `kuinn_draft`, C01/C02/C04 `not_applicable` and the backend's C03 echoed.
- The manual-scan draft (a seller title over the template's length; a human edit skips the fix
  pass) fails our own C03, the stub echoes it, so the band is `critical` with C03 a hard gate,
  and its C03 issue is not mirrored again: the same field and code are already open under
  `rules_engine`.
- `[weak-title]` on the current version (no snapshot yet) mirrors one `HEALTH_CONTENT_WEAK`
  warning to the Inbox; the same scan of an older version mirrors nothing (CD8), nor does a
  scan whose version stops being current while the engine runs (CD8 is decided at store time).
- Through the API: `POST /listing-health/scans` with the listing id scans its current version
  (no snapshot yet) and history lists it.
- A version whose content is not a listing fails `INTERNAL_ERROR` with a `failed` row; a draft
  in a category with no definitions fails `CATEGORY_NOT_MAPPED`.
- P0-1: a draft V1 blocks on a missing barcode, with no PTD stored, scans A08 and C05 failed,
  Compliance not clear and `overall` not healthy (the marketplace check runs as V1 runs it).
- M5-01: the request built for a draft before its save has the `input_digest` a scan of the saved
  version has, also when the save itself writes the facts a photo read found.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime
from typing import Any

import httpx
import pytest

from . import factories as f
from .conftest import LOCAL_HOSTS
from .family_support import family
from .generation_support import CATEGORY, GenWorld, gen_world
from .health_support import demo_defs, enqueue_scan, seed_defs, switch
from .photo_support import PhotoWorld, generate, photo_world
from .review_support import Made, generated, run_job

__all__ = ["demo_defs", "gen_world", "photo_world"]
pytestmark = pytest.mark.allow_hosts(LOCAL_HOSTS)

URL = "/api/v1/listing-health/scans"


def _job(world: GenWorld, job: uuid.UUID) -> tuple[Any, ...]:
    row = world.conn.execute(
        "SELECT status, error_code, cost_reserved_usd, result_json FROM job_runs WHERE id = %s",
        [job],
    ).fetchone()
    assert row is not None
    return tuple(row)


def _scan(world: GenWorld, scan_id: uuid.UUID) -> dict[str, Any] | None:
    row = world.conn.execute(
        "SELECT status, listing_id, listing_version_id, snapshot_id, band, hard_gates, report"
        " FROM health_scans WHERE id = %s",
        [scan_id],
    ).fetchone()
    if row is None:
        return None
    keys = ("status", "listing_id", "version_id", "snapshot_id", "band", "hard_gates", "report")
    return dict(zip(keys, row, strict=True))


def _results(world: GenWorld, scan_id: uuid.UUID) -> dict[str, tuple[Any, Any]]:
    rows = world.conn.execute(
        "SELECT check_id, result, status FROM health_check_results WHERE scan_id = %s", [scan_id]
    ).fetchall()
    return {r[0]: (r[1], r[2]) for r in rows}


async def _scan_draft(world: GenWorld, made: Made) -> tuple[uuid.UUID, uuid.UUID]:
    job, scan_id = await enqueue_scan(
        world.tenant("acme"), version=made.version_id, listing=made.listing_id
    )
    await run_job(job)
    return job, scan_id


async def test_generated_draft_scan_stores_the_report(
    gen_world: GenWorld, monkeypatch: pytest.MonkeyPatch, demo_defs: str
) -> None:
    switch(monkeypatch)
    made = await generated(gen_world)
    job, scan_id = await _scan_draft(gen_world, made)
    status, code, reserved, result = _job(gen_world, job)
    assert (status, code, reserved) == ("succeeded", None, 0), result
    assert result == {"status": "succeeded", "scan_id": str(scan_id)}
    row = _scan(gen_world, scan_id)
    assert row is not None and row["status"] == "succeeded"
    assert (row["listing_id"], row["version_id"], row["snapshot_id"]) == (
        made.listing_id,
        made.version_id,
        None,
    )
    ref = row["report"]["listing_ref"]
    assert ref["source"] == "kuinn_draft" and ref["listing_version_id"] == str(made.version_id)
    results = _results(gen_world, scan_id)
    for check_id in ("C01", "C02", "C04"):
        assert results[check_id][0] == "not_applicable", check_id
    assert results["C03"][0] == "score"


async def test_manual_scan_draft_echoes_c03_and_mirrors_no_duplicate(
    api: httpx.AsyncClient, gen_world: GenWorld, monkeypatch: pytest.MonkeyPatch, demo_defs: str
) -> None:
    from .products_support import bearer_for

    switch(monkeypatch)
    made = await generated(gen_world)
    # a seller title over the template's length: a human edit skips the fix pass
    response = await api.patch(
        f"/api/v1/listings/{made.listing_id}/content",
        headers={**bearer_for(gen_world, "owner@acme.test"), "If-Match": f'"{made.version_id}"'},
        json={
            "content": {
                "title": "Cotton Kurta Set " + "with hand block print " * 20,
                "bullets": ["Soft cotton fabric"],
                "description": "A cotton kurta set with a straight fit.",
            }
        },
    )
    assert response.status_code == 200, response.text
    version = uuid.UUID(response.json()["current_version_id"])
    open_rules = gen_world.conn.execute(
        "SELECT field_path, error_code FROM listing_issues WHERE listing_id = %s"
        " AND source = 'rules_engine' AND status = 'open' AND severity = 'error'",
        [made.listing_id],
    ).fetchall()
    assert ("content.title",) in {(r[0],) for r in open_rules}, open_rules
    _job_id, scan_id = await _scan_draft(gen_world, Made(made.listing_id, version, made.job_id))
    row = _scan(gen_world, scan_id)
    assert row is not None and row["status"] == "succeeded"
    assert row["band"] == "critical" and "C03" in row["hard_gates"]
    assert _results(gen_world, scan_id)["C03"] == ("score", "fail")
    health_rows = gen_world.conn.execute(
        "SELECT field_path, error_code FROM listing_issues WHERE listing_id = %s"
        " AND source = 'health' AND status = 'open'",
        [made.listing_id],
    ).fetchall()
    assert not set(map(tuple, health_rows)) & set(map(tuple, open_rules)), health_rows
    # the stub did raise its C03 issue: the scan keeps it, unlinked, as the Inbox already has it
    c03 = gen_world.conn.execute(
        "SELECT listing_issue_id FROM health_issues WHERE scan_id = %s AND issue_key = 'c03:hard_gate'",
        [scan_id],
    ).fetchall()
    assert c03 == [(None,)], c03


async def _edit_title(api: httpx.AsyncClient, world: GenWorld, made: Made, title: str) -> Made:
    from .products_support import bearer_for

    response = await api.patch(
        f"/api/v1/listings/{made.listing_id}/content",
        headers={**bearer_for(world, "owner@acme.test"), "If-Match": f'"{made.version_id}"'},
        json={
            "content": {
                "title": title,
                "bullets": ["Soft cotton fabric"],
                "description": "A cotton kurta set with a straight fit.",
            }
        },
    )
    assert response.status_code == 200, response.text
    return Made(made.listing_id, uuid.UUID(response.json()["current_version_id"]), made.job_id)


def _health_rows(world: GenWorld, listing: uuid.UUID) -> list[tuple[Any, ...]]:
    return world.conn.execute(
        "SELECT severity, error_code, field_path FROM listing_issues WHERE listing_id = %s"
        " AND source = 'health' AND status = 'open'",
        [listing],
    ).fetchall()


@pytest.mark.stub_only
async def test_weak_title_on_the_current_draft_mirrors_one_warning(
    api: httpx.AsyncClient, gen_world: GenWorld, monkeypatch: pytest.MonkeyPatch, demo_defs: str
) -> None:
    switch(monkeypatch)
    made = await generated(gen_world)
    weak = await _edit_title(api, gen_world, made, "Cotton Kurta Set [weak-title]")
    _job_id, scan_id = await _scan_draft(gen_world, weak)
    assert (row := _scan(gen_world, scan_id)) is not None and row["status"] == "succeeded"
    assert [r[:2] for r in _health_rows(gen_world, made.listing_id)] == [
        ("warning", "HEALTH_CONTENT_WEAK")
    ]


@pytest.mark.stub_only
async def test_an_older_version_is_never_mirrored(
    api: httpx.AsyncClient, gen_world: GenWorld, monkeypatch: pytest.MonkeyPatch, demo_defs: str
) -> None:
    switch(monkeypatch)
    made = await generated(gen_world)
    weak = await _edit_title(api, gen_world, made, "Cotton Kurta Set [weak-title]")
    await _edit_title(api, gen_world, weak, "Cotton Kurta Set")
    _job_id, scan_id = await _scan_draft(gen_world, weak)  # no longer the current version
    assert (row := _scan(gen_world, scan_id)) is not None and row["status"] == "succeeded"
    assert _health_rows(gen_world, made.listing_id) == []


@pytest.mark.stub_only
async def test_an_edit_during_the_engine_call_is_never_mirrored(
    api: httpx.AsyncClient, gen_world: GenWorld, monkeypatch: pytest.MonkeyPatch, demo_defs: str
) -> None:
    from app.workers import health_seam

    switch(monkeypatch)
    made = await generated(gen_world)
    weak = await _edit_title(api, gen_world, made, "Cotton Kurta Set [weak-title]")
    real = health_seam.call_evaluate_listing

    async def edit_then_answer(request: Any, credentials: Any) -> Any:
        # the seller edits while the engine runs: the scanned version is no longer current
        await _edit_title(api, gen_world, weak, "Cotton Kurta Set")
        return await real(request, credentials)

    monkeypatch.setattr(health_seam, "call_evaluate_listing", edit_then_answer)
    before = _every_health_row(gen_world, made.listing_id)
    _job_id, scan_id = await _scan_draft(gen_world, weak)
    assert (row := _scan(gen_world, scan_id)) is not None and row["status"] == "succeeded"
    assert row["version_id"] == weak.version_id
    assert _every_health_row(gen_world, made.listing_id) == before  # none written or closed


def _every_health_row(world: GenWorld, listing: uuid.UUID) -> list[tuple[Any, ...]]:
    return world.conn.execute(
        "SELECT id, status, severity, error_code, field_path FROM listing_issues"
        " WHERE listing_id = %s AND source = 'health' ORDER BY id",
        [listing],
    ).fetchall()


async def test_scan_a_listing_through_the_api_scans_its_current_draft(
    api: httpx.AsyncClient, gen_world: GenWorld, monkeypatch: pytest.MonkeyPatch, demo_defs: str
) -> None:
    switch(monkeypatch)
    made = await generated(gen_world)
    created = await api.post(
        URL,
        json={"targets": [{"listing_id": str(made.listing_id)}]},
        headers=gen_world.headers("owner@acme.test"),
    )
    assert created.status_code == 202, created.text
    summary = created.json()["data"][0]
    assert summary["listing_version_id"] == str(made.version_id)
    job = gen_world.scalar(
        "SELECT id FROM job_runs WHERE entity_id = %s AND kind = 'health_scan'", [summary["id"]]
    )
    await run_job(job)
    read = gen_world.headers("owner@acme.test")
    read.pop("Idempotency-Key", None)
    got = await api.get(f"{URL}/{summary['id']}", headers=read)
    assert got.status_code == 200, got.text
    body = got.json()
    assert body["status"] == "succeeded" and body["report"] is not None
    assert body["report"]["listing_ref"]["source"] == "kuinn_draft"
    assert "agent_runs" not in body["report"]
    history = await api.get(URL, params={"listing_id": str(made.listing_id)}, headers=read)
    assert history.status_code == 200, history.text
    assert [d["id"] for d in history.json()["data"]] == [summary["id"]]


async def test_unreadable_version_fails_with_a_failed_row(
    gen_world: GenWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    switch(monkeypatch)
    tenant = gen_world.tenant("acme")
    category = seed_defs(gen_world.conn)
    listing = f.listing(gen_world.conn, tenant, category=category)
    version = f.version(gen_world.conn, tenant, listing)  # content {"title": "A title"}
    job, scan_id = await enqueue_scan(tenant, version=version, listing=listing)
    await run_job(job)
    status, code, reserved, _ = _job(gen_world, job)
    assert (status, code, reserved) == ("failed", "INTERNAL_ERROR", 0)
    row = _scan(gen_world, scan_id)
    assert row is not None and row["status"] == "failed" and row["version_id"] == version


async def test_draft_without_definitions_is_category_not_mapped(
    gen_world: GenWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    switch(monkeypatch)
    tenant = gen_world.tenant("acme")
    listing = f.listing(gen_world.conn, tenant, category=f"nodefs_{uuid.uuid4().hex[:10]}")
    content = {
        "content": {"title": "Kurta", "bullets": ["Soft"], "description": "A kurta."},
        "attributes": {"color": "Navy"},
    }
    version = f.version(gen_world.conn, tenant, listing, content_json=content)
    job, scan_id = await enqueue_scan(tenant, version=version, listing=listing)
    await run_job(job)
    status, code, _reserved, _ = _job(gen_world, job)
    assert (status, code) == ("failed", "CATEGORY_NOT_MAPPED")
    row = _scan(gen_world, scan_id)
    assert row is not None and row["status"] == "failed"


async def _no_barcode_product(world: GenWorld) -> str:
    """A product exactly like `review_support.new_product`, but with no barcode and no GTIN
    exemption: V1's marketplace check blocks its Amazon draft on IDENTIFIER_MISSING."""
    from decimal import Decimal

    from app.services.products import NewProduct, create_product

    sku = f"P01-{uuid.uuid4().hex[:10].upper()}"
    await create_product(
        world.principal("operator@acme.test"),
        NewProduct(
            sku=sku,
            title="Cotton Kurta Set",
            category=CATEGORY,
            images=(),
            attributes={"color": "blue", "fabric_type": "cotton", "style": "Straight"},
            mrp=Decimal("1499.00"),
            selling_price=Decimal("999.00"),
            gender="women",
        ),
    )
    return sku


async def test_barcode_blocked_draft_scans_a08_failed_and_not_healthy(
    gen_world: GenWorld, monkeypatch: pytest.MonkeyPatch, demo_defs: str
) -> None:
    """P0-1 (W1 prod audit): with no Product Type Definition stored (as in prod), a draft V1
    blocks on a missing barcode scans A08 and C05 failed, Compliance not clear and `overall` not
    healthy. Before the fix the scan skipped the marketplace check with no PTD, so A08 passed
    and the report read Compliance clear, overall healthy."""
    from app.db.seed_templates import KURTA_PRODUCT_TYPE

    switch(monkeypatch)
    # Prod has no KURTA PTD. The shared test database may hold one another test seeded
    # (`ptd_support`), so the count is scoped to this product type and only shown in the assert messages: a missing
    # barcode is a blocking IDENTIFIER_MISSING with or without a stored schema, so every assert
    # below holds on both paths (the no-PTD path is pinned by the unit tests through the real
    # `check_source`).
    stored = gen_world.conn.execute(
        "SELECT count(*) FROM product_type_definitions"
        " WHERE is_current AND product_type = %s AND requirements = 'LISTING'",
        [KURTA_PRODUCT_TYPE],
    ).fetchone()
    assert stored is not None
    made = await generated(gen_world, sku=await _no_barcode_product(gen_world))
    assert gen_world.listing(made.listing_id)["status"] == "blocked"
    v1 = gen_world.conn.execute(
        "SELECT error_code FROM listing_issues WHERE listing_id = %s AND status = 'open'"
        " AND severity = 'error'",
        [made.listing_id],
    ).fetchall()
    assert ("IDENTIFIER_MISSING",) in set(map(tuple, v1)), v1
    job, scan_id = await _scan_draft(gen_world, made)
    status, code, _reserved, result = _job(gen_world, job)
    assert (status, code) == ("succeeded", None), result
    row = _scan(gen_world, scan_id)
    assert row is not None and row["status"] == "succeeded"
    results = _results(gen_world, scan_id)
    assert results["A08"] == ("score", "fail"), stored
    assert results["C05"] == ("score", "fail"), stored
    report = row["report"]
    assert report["compliance_status"]["state"] != "clear"
    assert report["overall"] != "healthy"
    a08 = next(c for d in report["dimensions"] for c in d["checks"] if c["id"] == "A08")
    paths = [e.get("field_path") or "" for e in a08["evidence"]]
    assert any(p.endswith("facts.identifier") for p in paths), a08


# ---- M5-01: the same request before and after the save ----


def _digest(inputs: Any, tenant: uuid.UUID) -> bytes:
    from app.services.listing_health.inputs import evaluate_request
    from app.services.listing_health.store import input_digest

    assert inputs is not None
    now = datetime.now(UTC)
    return input_digest(evaluate_request(inputs, request_id="r", tenant_id=tenant, as_of=now))


def _before_save(monkeypatch: pytest.MonkeyPatch) -> list[bytes]:
    """The digest of each draft a generation job is about to save, read just before its save."""
    from app.repositories.listings import SourceVersion
    from app.repositories.uow import tenant_uow
    from app.services.generation_persist import make_persist as real
    from app.services.listing_health.inputs import unsaved_draft_inputs
    from app.services.photo_facts import family_with_photo_writes
    from app.workers import generation

    seen: list[bytes] = []

    def spy(plan: Any) -> Any:
        async def persist(uow: Any) -> None:
            async with tenant_uow(plan.tenant_id) as read:
                listing = await read.listings.get(plan.listing_id)
                family = None
                if plan.photo is not None:
                    stored = (plan.pre_facts, tuple(plan.pre_children))
                    family = family_with_photo_writes(stored, plan.photo)
                version = SourceVersion(
                    plan.version_id, 1, plan.listing.model_dump(mode="json"), plan.pins.template_id
                )
                seen.append(
                    _digest(
                        await unsaved_draft_inputs(read, listing, version, family=family),
                        plan.tenant_id,
                    )
                )
            await real(plan)(uow)

        return persist

    monkeypatch.setattr(generation, "make_persist", spy)
    return seen


async def _after_save(world: GenWorld, tenant: uuid.UUID, listing_id: uuid.UUID) -> bytes:
    from app.repositories.uow import tenant_uow
    from app.services.listing_health.inputs import draft_scan_inputs

    version = world.listing(listing_id)["current_version_id"]
    async with tenant_uow(tenant) as uow:
        return _digest(await draft_scan_inputs(uow, listing_id, version), tenant)


async def test_an_unsaved_draft_sends_what_its_saved_version_sends(
    gen_world: GenWorld, monkeypatch: pytest.MonkeyPatch, demo_defs: str
) -> None:
    seen = _before_save(monkeypatch)
    made = await generated(gen_world)
    assert seen == [await _after_save(gen_world, gen_world.tenant("acme"), made.listing_id)]


@pytest.mark.parametrize("family", [False, True], ids=["standalone", "style_with_sizes"])
async def test_an_unsaved_draft_with_a_photo_colour_sends_the_same(
    photo_world: PhotoWorld, demo_defs: str, monkeypatch: pytest.MonkeyPatch, family: bool
) -> None:
    """The colour (and the other photo facts) reach the product only in the save."""
    pw = photo_world
    pw.conn.execute(
        "UPDATE products SET attributes = attributes - 'color' WHERE id = %s", [pw.product_id]
    )
    if family:  # the child reads the style's facts, so it gains them in the save too
        pw.conn.execute(
            "UPDATE products SET variation_theme = 'size', size_run = '{m}',"
            " provenance = provenance - 'identifier',"
            " identifier_type = NULL, identifier_value = NULL, identifier_status = NULL"
            " WHERE id = %s",
            [pw.product_id],
        )
        with pw.conn.transaction():
            size = f.product(
                pw.conn,
                pw.tenant,
                "child",
                parent=pw.product_id,
                category=CATEGORY,
                variant_attributes={"size": "m"},
                attributes={"size": f.fact(value="M", normalized="m")},
            )
            f.cell(
                pw.conn,
                pw.tenant,
                pw.product_id,
                size_key="m",
                availability="available",
                unavailable_reason=None,
                variant_product_id=size,
            )
    seen = _before_save(monkeypatch)
    accepted = await generate(pw, "photo_ok")
    read = pw.attributes()["neckline" if family else "color"]  # a style's photos name no colour
    assert read["source"] == "ai"
    assert seen == [await _after_save(pw.world, pw.world.tenant("acme"), accepted.listing_id)]


async def test_a_family_whose_variants_hold_the_colour_passes_a01(
    gen_world: GenWorld, demo_defs: str
) -> None:
    """Prod, 24 Dec: a family's main listing holds no colour of its own (each variant does), and
    its report read "Required attribute color is missing" as Critical."""
    from app.repositories.uow import tenant_uow
    from app.services.listing_health.inputs import draft_scan_inputs

    tenant = gen_world.tenant("acme")
    sku = f"FAMC-{uuid.uuid4().hex[:6].upper()}"
    family(gen_world.conn, tenant, sku, category=CATEGORY)
    made = await generated(gen_world, sku=sku)
    with gen_world.conn.transaction():
        gen_world.conn.execute("SET LOCAL session_replication_role = replica")
        gen_world.conn.execute(  # as the engine writes a family: no colour or size of its own
            "UPDATE listing_versions SET content_json ="
            " content_json #- '{attributes,color}' #- '{attributes,size}' WHERE id = %s",
            [made.version_id],
        )
    async with tenant_uow(tenant) as uow:
        inputs = await draft_scan_inputs(uow, made.listing_id, made.version_id)
    assert inputs is not None and "color" not in inputs.listing.attributes
    [a01] = [f for f in inputs.finding_set.findings if f.check_id == "A01"]
    assert (a01.result, a01.score) == ("score", 100), a01.evidence
