"""M4-03, M5-01: the creation gate through the real job wrapper, the real rules, the stub pipeline
and the real schema, as app_rw.

- `score`: a new draft has exactly one `health_scans` row, of its version and its job, on the
  existing scan and listing reads; its run records are committed with the job's cost tags.
- A scan of the same draft is a free copy of it; the score of a later draft compares with it.
- It writes no Inbox row and no alert, whatever the switches. With keywords on, it stores the
  draft's keyword set, and a scan by hand copies both (more in `test_score_once_db.py`).
- Whatever goes wrong, the draft is the one the gate-less job saves, and paid runs stay recorded,
  the pipeline's own too when the worker stops during the score.
- A score that counted on photo facts the save did not write is not stored.
- A replayed terminal write, a discarded version and the jobs that are not whole generations
  store no scan.
- A bulk run near the brand's cap drafts every row and drops scores.
- `fix`: a title that fails the gate is rewritten once and scored again; the saved draft differs on
  that field only, and a rewrite that is not kept leaves the first draft with its own scan."""

from __future__ import annotations

import asyncio
import uuid
from collections import Counter
from collections.abc import Iterator
from datetime import UTC, datetime
from decimal import Decimal
from typing import Any

import httpx
import pytest
from app.core.config import get_settings
from app.repositories.uow import tenant_uow
from app.services.monitoring.inbox import MONITOR_SOURCE
from app.workers import creation_gate, health_seam
from mkos_schemas.agent import AgentRunRecord

from .bulk_draft_support import imported
from .conftest import LOCAL_HOSTS
from .generation_support import GenWorld, gen_world, make_generating
from .health_support import assert_scan_builds_again, demo_defs
from .imports_support import imports_db
from .jobs_support import JobWorld
from .photo_support import PhotoWorld, generate, photo_world
from .review_support import Made, edited, generated, new_product, run_job
from .test_bulk_rows_driver import generations, rows, run, run_until_idle, start
from .test_health_draft_scan_db import _no_barcode_product

__all__ = ["demo_defs", "gen_world", "imports_db", "photo_world"]
pytestmark = pytest.mark.allow_hosts(LOCAL_HOSTS)
URL = "/api/v1/listing-health/scans"
OWNER = "owner@acme.test"
CALL = Decimal("0.0003")
# a version's own ids and time: never the same on two drafts
OWN = ("listing_id", "product_id", "created_at", "generated_by_agent_run_id")


def _mode(monkeypatch: pytest.MonkeyPatch, mode: str, **env: str) -> None:
    for name, value in {
        "LISTING_HEALTH_ENABLED": "on",
        "MONITORING_ENABLED": "on",
        "KEYWORDS_ENABLED": "on",
        "CREATION_GATE_MODE": mode,
        **env,
    }.items():
        monkeypatch.setenv(name, value)
    get_settings.cache_clear()


@pytest.fixture
def engine(monkeypatch: pytest.MonkeyPatch) -> Iterator[list[Any]]:
    """The stub engine with two paid runs per scan; the requests it was sent."""
    seen: list[Any] = []
    real = health_seam.call_evaluate_listing

    async def call(request: Any, credentials: Any) -> Any:
        seen.append(request)
        report = await real(request, credentials)
        assert report is not None
        return report.model_copy(update={"agent_runs": [_paid(), _paid()]})

    monkeypatch.setattr(health_seam, "call_evaluate_listing", call)
    yield seen
    get_settings.cache_clear()


def _paid() -> AgentRunRecord:
    now = datetime.now(UTC)
    return AgentRunRecord(
        id=uuid.uuid4(),
        tenant_id=uuid.uuid4(),
        request_id="engine",
        agent_name="health",
        trigger="evaluate",
        model_used="judge",
        cost_usd=CALL,
        status="completed",
        started_at=now,
        created_at=now,
    )


def _scans(world: Any, listing_id: uuid.UUID) -> list[tuple[Any, ...]]:
    return world.conn.execute(  # type: ignore[no-any-return]
        "SELECT id, reason, status, listing_version_id, job_run_id, tenant_id, cost_usd,"
        " input_digest, previous_scan_id FROM health_scans WHERE listing_id = %s"
        " ORDER BY created_at, id",
        [listing_id],
    ).fetchall()


def _runs(world: Any, job_id: uuid.UUID) -> list[tuple[Any, ...]]:
    return world.conn.execute(  # type: ignore[no-any-return]
        "SELECT cost_usd, feature, marketplace, sku, status, run_reason, listing_id"
        " FROM agent_runs WHERE job_id = %s AND agent_name = 'health'",
        [job_id],
    ).fetchall()


def _job(world: Any, job_id: uuid.UUID) -> tuple[Any, ...]:
    row = world.conn.execute(
        "SELECT status, cost_reserved_usd, result_json FROM job_runs WHERE id = %s", [job_id]
    ).fetchone()
    assert row is not None
    return tuple(row)


def _read(world: GenWorld) -> dict[str, str]:
    headers = world.headers(OWNER)
    headers.pop("Idempotency-Key", None)
    return headers


async def _scan_by_hand(api: httpx.AsyncClient, world: GenWorld, made: Made) -> dict[str, Any]:
    created = await api.post(
        URL,
        json={"targets": [{"listing_id": str(made.listing_id)}]},
        headers=world.headers(OWNER),
    )
    assert created.status_code == 202, created.text
    scan_id = created.json()["data"][0]["id"]
    await run_job(
        world.scalar(
            "SELECT id FROM job_runs WHERE entity_id = %s AND kind = 'health_scan'", [scan_id]
        )
    )
    got = await api.get(f"{URL}/{scan_id}", headers=_read(world))
    assert got.status_code == 200, got.text
    return got.json()  # type: ignore[no-any-return]


# ---- the score ----


async def test_a_new_draft_has_one_scan_on_the_reads(
    api: httpx.AsyncClient,
    gen_world: GenWorld,
    monkeypatch: pytest.MonkeyPatch,
    demo_defs: str,
    engine: list[Any],
) -> None:
    _mode(monkeypatch, "score")
    made = await generated(gen_world)
    assert gen_world.listing(made.listing_id)["status"] == "validated"
    [scan] = _scans(gen_world, made.listing_id)
    scan_id, reason, status, version, job, tenant, cost, _digest, _previous = scan
    assert (reason, status, version, job) == (
        "creation_gate",
        "succeeded",
        made.version_id,
        made.job_id,
    )
    assert tenant == gen_world.tenant("acme") and cost == 2 * CALL
    await assert_scan_builds_again(tenant, scan_id)  # so Fix with Kuinn accepts it as its base
    sku = gen_world.scalar(
        "SELECT p.sku FROM products p JOIN listings l ON l.product_id = p.id WHERE l.id = %s",
        [made.listing_id],
    )
    run_row = (CALL, "creation", "amazon", sku, "completed", "generate", made.listing_id)
    assert _runs(gen_world, made.job_id) == [run_row, run_row]
    state, reserved, result = _job(gen_world, made.job_id)
    assert (state, reserved) == ("succeeded", 0)
    assert result["health_gate"]["cause"] is None and result["health_gate"]["score"]
    # the reads the web uses
    page = await api.get(URL, params={"listing_id": str(made.listing_id)}, headers=_read(gen_world))
    [summary] = page.json()["data"]
    assert (summary["id"], summary["reason"]) == (str(scan_id), "creation_gate")
    assert summary["score_change"] is None
    one = await api.get(f"{URL}/{scan_id}", headers=_read(gen_world))
    assert one.json()["report"]["listing_ref"]["listing_version_id"] == str(made.version_id)
    listing = await api.get(f"/api/v1/listings/{made.listing_id}", headers=_read(gen_world))
    latest = listing.json()["latest_health"]
    assert latest["scan_id"] == str(scan_id)
    other = gen_world.headers("owner@bharat.test")
    other.pop("Idempotency-Key", None)
    assert (await api.get(f"{URL}/{scan_id}", headers=other)).status_code == 404


async def test_a_scan_of_the_same_draft_is_a_free_copy_and_a_later_draft_compares(
    api: httpx.AsyncClient,
    gen_world: GenWorld,
    monkeypatch: pytest.MonkeyPatch,
    demo_defs: str,
    engine: list[Any],
) -> None:
    """The gate scored exactly what a scan of the saved draft sends: the same digest."""
    _mode(monkeypatch, "score", KEYWORDS_ENABLED="off")
    made = await generated(gen_world)
    [gate] = _scans(gen_world, made.listing_id)
    again = await _scan_by_hand(api, gen_world, made)
    assert len(engine) == 1  # no second engine call
    assert again["status"] == "succeeded" and again["score_change"] == 0
    copy = _scans(gen_world, made.listing_id)[1]
    assert (copy[1], copy[6], copy[7], copy[8]) == ("manual", 0, gate[7], gate[0])

    # another draft of the listing, a point better
    real = health_seam.call_evaluate_listing

    async def better(request: Any, credentials: Any) -> Any:
        report = await real(request, credentials)
        assert report is not None
        quality = report.content_quality
        assert quality.score is not None
        raised = quality.model_copy(update={"score": quality.score + 1})
        return report.model_copy(update={"content_quality": raised})

    monkeypatch.setattr(health_seam, "call_evaluate_listing", better)
    changed = await _scan_by_hand(api, gen_world, await edited(api, gen_world, made))
    assert changed["score_change"] == 1, changed


@pytest.mark.stub_only
async def test_a_creation_scan_writes_its_keyword_set_but_no_inbox_row_or_alert(
    gen_world: GenWorld,
    monkeypatch: pytest.MonkeyPatch,
    demo_defs: str,
    engine: list[Any],
) -> None:
    _mode(monkeypatch, "score")
    real = health_seam.call_evaluate_listing

    async def weak(request: Any, credentials: Any) -> Any:
        titled = request.listing.model_copy(update={"title": "Cotton Kurta Set [weak-title]"})
        return await real(request.model_copy(update={"listing": titled}), credentials)

    monkeypatch.setattr(health_seam, "call_evaluate_listing", weak)
    made = await generated(gen_world)
    [scan] = _scans(gen_world, made.listing_id)
    assert gen_world.count("health_issues", "scan_id = %s", [scan[0]]) > 0
    assert gen_world.count("health_issues", "listing_issue_id IS NOT NULL") == 0
    assert gen_world.count("listing_issues", "source IN ('health', %s)", [MONITOR_SOURCE]) == 0
    assert gen_world.count("listing_keyword_sets", "scan_id = %s", [scan[0]]) == 1
    assert gen_world.count("listing_keyword_sets") == 1
    assert gen_world.count("job_runs", "kind <> 'listing_generate'") == 0


async def test_with_keywords_on_the_draft_has_its_set_and_each_scan_by_hand_copies_it(
    api: httpx.AsyncClient,
    gen_world: GenWorld,
    monkeypatch: pytest.MonkeyPatch,
    demo_defs: str,
    engine: list[Any],
) -> None:
    from .test_keyword_set_store import _sending

    _mode(monkeypatch, "score")
    _sending(monkeypatch)
    made = await generated(gen_world)
    [gate] = _scans(gen_world, made.listing_id)
    assert gen_world.count("listing_keyword_sets") == 1
    first = await _scan_by_hand(api, gen_world, made)
    assert first["score_change"] == 0 and len(engine) == 1
    second = await _scan_by_hand(api, gen_world, made)
    assert second["score_change"] == 0 and len(engine) == 1
    sets = gen_world.conn.execute(
        "SELECT scan_id, listing_version_id FROM listing_keyword_sets ORDER BY created_at, id"
    ).fetchall()
    assert [(str(s), v) for s, v in sets] == [
        (str(gate[0]), made.version_id),
        (first["id"], made.version_id),
        (second["id"], made.version_id),
    ]


# ---- never in the draft's way ----


async def _boom(*_: Any) -> Any:
    raise RuntimeError("boom")


async def _late(*_: Any) -> Any:
    raise TimeoutError


async def _foreign(request: Any, credentials: Any) -> Any:
    from mkos_pipeline import evaluate_listing

    report = await evaluate_listing(request, credentials)
    return report.model_copy(update={"checks_version": 999, "agent_runs": [_paid()]})


def _saved(world: GenWorld, made: Made) -> dict[str, Any]:
    """What a person sees of the draft, without the ids of its own rows."""
    row = world.listing(made.listing_id)
    content = world.scalar(
        "SELECT content_json FROM listing_versions WHERE id = %s", [made.version_id]
    )
    return {
        "status": (row["status"], row["status_reason"]),
        "content": {k: v for k, v in content.items() if k not in OWN},
        "issues": world.conn.execute(
            "SELECT source, field_path, error_code, severity, status FROM listing_issues"
            " WHERE listing_id = %s ORDER BY 1, 2, 3",
            [made.listing_id],
        ).fetchall(),
        "runs": world.count("validation_runs", "listing_id = %s", [made.listing_id]),
    }


@pytest.mark.parametrize("scenario", [None, "stub:blocked"])
async def test_every_failure_saves_the_draft_the_job_already_had(
    gen_world: GenWorld,
    monkeypatch: pytest.MonkeyPatch,
    demo_defs: str,
    engine: list[Any],
    scenario: str | None,
) -> None:
    _mode(monkeypatch, "off")
    plain = await generated(gen_world, scenario=scenario)
    wanted = _saved(gen_world, plain)
    assert engine == [] and _scans(gen_world, plain.listing_id) == []
    assert "health_gate" not in _job(gen_world, plain.job_id)[2]

    async def no_room(*_: Any) -> bool:
        return False

    _mode(monkeypatch, "score")
    scored = await generated(gen_world, scenario=scenario)
    assert _saved(gen_world, scored) == wanted and len(engine) == 1
    cases: list[tuple[str, Any, str, Any, Decimal]] = [
        ("raised", health_seam, "call_evaluate_listing", _boom, creation_gate.SCORE_USD),
        ("timeout", health_seam, "call_evaluate_listing", _late, creation_gate.SCORE_USD),
        ("untrusted", health_seam, "call_evaluate_listing", _foreign, CALL),
        ("no_room", creation_gate, "gate_has_room", no_room, Decimal(0)),
        ("adopted", creation_gate, "is_adopted", _yes, Decimal(0)),
        ("error", creation_gate, "unsaved_draft_inputs", _boom, Decimal(0)),
        ("error", creation_gate, "store_report", _boom, 2 * CALL),
    ]
    for cause, module, name, broken, cost in cases:
        with monkeypatch.context() as patch:
            patch.setattr(module, name, broken)
            made = await generated(gen_world, scenario=scenario)
        assert _saved(gen_world, made) == wanted, cause
        assert _scans(gen_world, made.listing_id) == [], cause
        status, reserved, result = _job(gen_world, made.job_id)
        assert (status, reserved) == ("succeeded", 0), cause
        assert result["health_gate"]["cause"] == cause
        spent = sum((r[0] for r in _runs(gen_world, made.job_id)), Decimal(0))
        assert spent == cost, cause


async def _yes(*_: Any) -> bool:
    return True


async def test_a_category_without_checks_is_not_scored(
    gen_world: GenWorld, monkeypatch: pytest.MonkeyPatch, engine: list[Any]
) -> None:
    _mode(monkeypatch, "score")
    made = await generated(gen_world)
    assert _job(gen_world, made.job_id)[2]["health_gate"]["cause"] == "no_definitions"
    assert engine == [] and _scans(gen_world, made.listing_id) == []


async def test_a_store_refused_by_the_database_keeps_the_draft(
    gen_world: GenWorld, monkeypatch: pytest.MonkeyPatch, demo_defs: str, engine: list[Any]
) -> None:
    """Half the scan's rows are written when a statement fails: the savepoint takes them back."""
    from app.repositories.listing_health import HealthIssueRepository

    async def refused(self: Any, _rows: Any) -> None:
        from sqlalchemy import text

        await self.db.execute(text("SELECT 1 / 0"))

    _mode(monkeypatch, "score")
    monkeypatch.setattr(HealthIssueRepository, "add_many", refused)
    made = await generated(gen_world)
    assert gen_world.listing(made.listing_id)["status"] == "validated"
    assert _scans(gen_world, made.listing_id) == []
    assert gen_world.count("health_check_results") == 0
    assert len(_runs(gen_world, made.job_id)) == 2


async def test_runs_the_database_refuses_never_lose_the_draft_or_its_scan(
    gen_world: GenWorld, monkeypatch: pytest.MonkeyPatch, demo_defs: str, engine: list[Any]
) -> None:
    """A finished run with no model breaks a CHECK, in the gate's write and again in the save."""
    _mode(monkeypatch, "score")
    whole = _paid()
    monkeypatch.setitem(globals(), "_paid", lambda: whole.model_copy(update={"model_used": None}))
    made = await generated(gen_world)
    assert gen_world.listing(made.listing_id)["status"] == "validated"
    assert len(_scans(gen_world, made.listing_id)) == 1
    assert _runs(gen_world, made.job_id) == []


async def test_runs_the_gate_could_not_store_are_stored_with_the_draft(
    gen_world: GenWorld, monkeypatch: pytest.MonkeyPatch, demo_defs: str, engine: list[Any]
) -> None:
    from contextlib import asynccontextmanager

    @asynccontextmanager
    async def down(tenant: Any, **kwargs: Any) -> Any:
        if engine:  # the reads worked, the write after the engine call does not
            raise ConnectionError("gone")
        async with tenant_uow(tenant, **kwargs) as uow:
            yield uow

    _mode(monkeypatch, "score")
    monkeypatch.setattr(creation_gate, "tenant_uow", down)
    made = await generated(gen_world)
    assert len(_scans(gen_world, made.listing_id)) == 1
    assert [r[:2] for r in _runs(gen_world, made.job_id)] == [(CALL, "creation")] * 2


def _all_runs(world: GenWorld, job_id: uuid.UUID) -> list[tuple[Any, ...]]:
    """Every paid run of a job, without its id and version."""
    return world.conn.execute(
        "SELECT agent_name, trigger, cost_usd, feature, marketplace, sku, run_reason, run_scope"
        " FROM agent_runs WHERE job_id = %s ORDER BY 1, 2, 3",
        [job_id],
    ).fetchall()


async def test_a_worker_stopped_during_the_score_keeps_the_pipelines_runs(
    gen_world: GenWorld, monkeypatch: pytest.MonkeyPatch, demo_defs: str, engine: list[Any]
) -> None:
    """The draft is written again by the next run; what the first one paid for stays recorded."""
    from app.workers import generation
    from mkos_pipeline import run_listing_pipeline as real

    async def paid(gctx: Any, deps: Any) -> Any:
        """The stub's runs as a real engine gives them: a cost, and new ids on every call."""
        result = await real(gctx, deps)
        runs = [
            r.model_copy(update={"id": uuid.uuid4(), "cost_usd": CALL}) for r in result.agent_runs
        ]
        return result.model_copy(update={"agent_runs": runs})

    monkeypatch.setattr(generation, "run_listing_pipeline", paid)
    _mode(monkeypatch, "off")
    sku = await new_product(gen_world)
    plain = await make_generating(gen_world, sku=sku, marketplace="flipkart")
    await run_job(plain.job_id)
    drafted = [(*r[:4], *r[5:]) for r in _all_runs(gen_world, plain.job_id)]
    assert sum(r[2] for r in drafted) > 0

    _mode(monkeypatch, "score")
    accepted = await make_generating(gen_world, sku=sku)
    entered = asyncio.Event()

    async def hangs(*_: Any) -> Any:
        entered.set()
        await asyncio.sleep(3600)

    with monkeypatch.context() as patch:
        patch.setattr(health_seam, "call_evaluate_listing", hangs)
        task = asyncio.create_task(run_job(accepted.job_id))
        await asyncio.wait_for(entered.wait(), 30)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
    assert _job(gen_world, accepted.job_id)[0] == "queued"
    assert gen_world.listing(accepted.listing_id)["current_version_id"] is None

    def pipeline_runs() -> list[tuple[Any, ...]]:
        runs = _all_runs(gen_world, accepted.job_id)
        return [(*r[:4], *r[5:]) for r in runs if r[0] != "health"]

    assert pipeline_runs() == drafted
    assert [r[0] for r in _runs(gen_world, accepted.job_id)] == [creation_gate.SCORE_USD]

    await run_job(accepted.job_id)
    assert _job(gen_world, accepted.job_id)[0] == "succeeded"
    assert gen_world.count("listing_versions", "listing_id = %s", [accepted.listing_id]) == 1
    [scan] = _scans(gen_world, accepted.listing_id)
    assert scan[3] == gen_world.listing(accepted.listing_id)["current_version_id"]
    assert Counter(pipeline_runs()) == Counter(drafted * 2)
    assert len(_runs(gen_world, accepted.job_id)) == 3


async def test_a_stopped_worker_whose_runs_cannot_be_stored_still_requeues_the_draft(
    gen_world: GenWorld, monkeypatch: pytest.MonkeyPatch, demo_defs: str, engine: list[Any]
) -> None:
    from app.workers import generation

    async def stopped(*_: Any, **__: Any) -> Any:
        raise asyncio.CancelledError

    _mode(monkeypatch, "score")
    accepted = await make_generating(gen_world, sku=await new_product(gen_world))
    with monkeypatch.context() as patch:
        patch.setattr(creation_gate, "run_gate", stopped)
        patch.setattr(generation, "insert_records", _boom)
        with pytest.raises(asyncio.CancelledError):
            await run_job(accepted.job_id)
    assert _job(gen_world, accepted.job_id)[0] == "queued"


# ---- the photo facts it counted on ----


@pytest.mark.parametrize("newer", [None, "the same", "nothing"])
async def test_a_photo_draft_keeps_its_scan_only_when_it_holds_for_what_was_saved(
    photo_world: PhotoWorld,
    monkeypatch: pytest.MonkeyPatch,
    demo_defs: str,
    engine: list[Any],
    newer: str | None,
) -> None:
    """`newer`: what the product's Flipkart run read from the same photos and saved during the
    score. This draft's own photo values are then never written."""
    from app.workers import generation
    from mkos_pipeline import run_listing_pipeline as pipeline

    pw, world = photo_world, photo_world.world
    _mode(monkeypatch, "score")
    pw.conn.execute(
        "UPDATE products SET attributes = attributes - 'color' WHERE id = %s", [pw.product_id]
    )
    score = health_seam.call_evaluate_listing

    async def reads(gctx: Any, deps: Any) -> Any:
        result = await pipeline(gctx, deps)
        if gctx.marketplace.value == "flipkart" and newer == "nothing":
            return result.model_copy(update={"photo_observations": []})
        return result

    async def meanwhile(request: Any, credentials: Any) -> Any:
        if newer is not None:
            await generate(pw, "photo_ok", marketplace="flipkart")
        return await score(request, credentials)

    monkeypatch.setattr(generation, "run_listing_pipeline", reads)
    monkeypatch.setattr(health_seam, "call_evaluate_listing", meanwhile)
    accepted = await generate(pw, "photo_ok")

    status, _reserved, result = _job(world, accepted.job_id)
    assert status == "succeeded" and result["listing_version_id"]
    assert (result["photo_read"]["written"] > 0) is (newer is None)
    assert ("color" in pw.attributes()) is (newer != "nothing")
    assert len(engine) == 1 and len(_runs(world, accepted.job_id)) == 2
    scans = _scans(world, accepted.listing_id)
    if newer == "nothing":
        assert scans == [] and result["health_gate"]["cause"] == "stale"
    else:
        assert result["health_gate"]["cause"] is None
        [scan] = scans
        await assert_scan_builds_again(world.tenant("acme"), scan[0])


# ---- once, and only for a saved whole draft ----


async def test_a_repeated_terminal_write_stores_one_scan(
    gen_world: GenWorld, monkeypatch: pytest.MonkeyPatch, demo_defs: str, engine: list[Any]
) -> None:
    _mode(monkeypatch, "score")
    kept: list[Any] = []
    real = creation_gate.with_scan

    def spy(persist: Any, gate: Any, result: dict[str, Any]) -> Any:
        kept.append((gate, dict(result)))
        return real(persist, gate, result)

    monkeypatch.setattr(creation_gate, "with_scan", spy)
    made = await generated(gen_world)
    [(gate, result)] = kept

    async def nothing(_uow: Any) -> None:
        return None

    async with tenant_uow(gen_world.tenant("acme")) as uow:
        await real(nothing, gate, result)(uow)
    assert len(_scans(gen_world, made.listing_id)) == 1
    assert len(_runs(gen_world, made.job_id)) == 2
    await run_job(made.job_id)  # a duplicate delivery of the ended job
    assert len(_scans(gen_world, made.listing_id)) == 1 and len(engine) == 1


async def test_a_discarded_version_stores_no_scan_but_its_runs(
    gen_world: GenWorld, monkeypatch: pytest.MonkeyPatch, demo_defs: str, engine: list[Any]
) -> None:
    from .generation_support import set_status

    _mode(monkeypatch, "score")
    accepted = await make_generating(gen_world, sku=await new_product(gen_world))
    real = health_seam.call_evaluate_listing

    async def taken(request: Any, credentials: Any) -> Any:
        set_status(gen_world, accepted.listing_id, "needs_review")
        return await real(request, credentials)

    monkeypatch.setattr(health_seam, "call_evaluate_listing", taken)
    await run_job(accepted.job_id)
    result = _job(gen_world, accepted.job_id)[2]
    assert result["discarded"] is True and result["listing_version_id"] is None
    assert result["health_gate"]["cause"] == "discarded"
    assert _scans(gen_world, accepted.listing_id) == []
    assert len(_runs(gen_world, accepted.job_id)) == 2


async def test_a_whole_regenerate_is_scored_and_a_section_is_not(
    api: httpx.AsyncClient,
    gen_world: GenWorld,
    monkeypatch: pytest.MonkeyPatch,
    demo_defs: str,
    engine: list[Any],
) -> None:
    _mode(monkeypatch, "score")
    made = await generated(gen_world)

    async def regenerate(body: dict[str, Any]) -> uuid.UUID:
        response = await api.post(
            f"/api/v1/listings/{made.listing_id}/regenerate",
            headers=gen_world.headers("operator@acme.test"),
            json=body,
        )
        assert response.status_code == 202, response.text
        job = uuid.UUID(response.json()["job_id"])
        await run_job(job)
        assert _job(gen_world, job)[0] == "succeeded"
        return job

    section = await regenerate({"sections": ["title"]})
    assert len(engine) == 1 and "health_gate" not in _job(gen_world, section)[2]
    whole = await regenerate({"instructions": "Say more about the fabric."})
    assert len(engine) == 2
    scans = _scans(gen_world, made.listing_id)
    assert [s[4] for s in scans] == [made.job_id, whole]
    assert _runs(gen_world, whole)[0][5] == "regenerate"
    await assert_scan_builds_again(gen_world.tenant("acme"), scans[1][0])


async def test_a_draft_its_own_save_blocks_keeps_a_scan_of_what_was_saved(
    gen_world: GenWorld, monkeypatch: pytest.MonkeyPatch, demo_defs: str, engine: list[Any]
) -> None:
    """The marketplace check blocks it inside the save (no barcode): the scan holds that finding
    and still has the digest of a later scan."""
    _mode(monkeypatch, "score")
    made = await generated(gen_world, sku=await _no_barcode_product(gen_world))
    assert gen_world.listing(made.listing_id)["status"] == "blocked"
    [scan] = _scans(gen_world, made.listing_id)
    failed = gen_world.conn.execute(
        "SELECT check_id FROM health_check_results WHERE scan_id = %s AND status = 'fail'",
        [scan[0]],
    ).fetchall()
    assert {("A08",), ("C05",)} <= set(failed)
    await assert_scan_builds_again(gen_world.tenant("acme"), scan[0])


# ---- a bulk run ----


@pytest.fixture
def stub_models(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    from .generation_support import no_model_keys

    with no_model_keys(monkeypatch):
        yield


async def test_a_bulk_run_is_scored_as_bulk_and_near_a_cap_drafts_every_row(
    imports_db: JobWorld,
    api: httpx.AsyncClient,
    monkeypatch: pytest.MonkeyPatch,
    demo_defs: str,
    stub_models: None,
    engine: list[Any],
) -> None:
    jw = imports_db
    _mode(monkeypatch, "score")
    batch, driver = await start(jw, api, await imported(jw, api, n=3))
    await run(driver)
    await run_until_idle(jw, batch)
    assert {r["state"] for r in rows(jw, batch)} == {"drafted"} and len(engine) == 3
    for job, listing_id, *_ in generations(jw, batch):
        assert [r[1] for r in _runs(jw, job)] == ["bulk", "bulk"]
        assert [s[4] for s in _scans(jw, listing_id)] == [job]
    assert {r["cost_usd"] for r in rows(jw, batch)} == {2 * CALL}

    # room for the headroom, a claim and the queued drafts, not for a score on top
    spent = 3 * 2 * CALL
    _mode(
        monkeypatch,
        "score",
        LLM_TENANT_DAILY_BUDGET_USD=str(spent + Decimal("0.2") + Decimal("0.0205")),
    )
    batch, driver = await start(jw, api, await imported(jw, api, n=7))  # the 3 above are skipped
    await run(driver)
    await run_until_idle(jw, batch)
    assert Counter(r["state"] for r in rows(jw, batch)) == {"skipped": 3, "drafted": 4}
    causes = [_job(jw, job)[2]["health_gate"]["cause"] for job, *_ in generations(jw, batch)]
    assert causes == ["no_room"] * 4 and len(engine) == 3


# ---- the rewrite (mode `fix`) ----


@pytest.fixture
def marked(monkeypatch: pytest.MonkeyPatch) -> dict[str, str]:
    """The pipeline's drafts with `marked["title"]` put at the end of the title."""
    from app.workers import generation
    from mkos_pipeline import run_listing_pipeline as real

    marker = {"title": ""}

    async def pipeline(gctx: Any, deps: Any) -> Any:
        result = await real(gctx, deps)
        assert result.listing is not None
        content = result.listing.content
        titled = content.model_copy(update={"title": f"{content.title}{marker['title']}"})
        listing = result.listing.model_copy(update={"content": titled})
        return result.model_copy(update={"listing": listing})

    monkeypatch.setattr(generation, "run_listing_pipeline", pipeline)
    return marker


@pytest.fixture
def fixes(monkeypatch: pytest.MonkeyPatch) -> list[Any]:
    """The requests `propose_fix` was sent; each answer carries one paid run."""
    from app.workers import fix_seam

    seen: list[Any] = []
    real = fix_seam.call_propose_fix

    async def call(request: Any, credentials: Any) -> Any:
        seen.append(request)
        answer = await real(request, credentials)
        assert answer is not None
        runs = [
            r.model_copy(update={"id": uuid.uuid4(), "cost_usd": CALL}) for r in answer.agent_runs
        ]
        return answer.model_copy(update={"agent_runs": runs})

    monkeypatch.setattr(fix_seam, "call_propose_fix", call)
    return seen


FIX = {"LISTING_HEALTH_FIXES_ENABLED": "on"}


def _title(world: GenWorld, made: Made) -> str:
    return str(
        world.scalar(
            "SELECT content_json->'content'->>'title' FROM listing_versions WHERE id = %s",
            [made.version_id],
        )
    )


@pytest.mark.stub_only
async def test_a_failing_title_is_rewritten_and_the_scan_is_of_the_saved_text(
    gen_world: GenWorld,
    monkeypatch: pytest.MonkeyPatch,
    demo_defs: str,
    engine: list[Any],
    marked: dict[str, str],
    fixes: list[Any],
) -> None:
    _mode(monkeypatch, "off")
    wanted = _saved(gen_world, await generated(gen_world))
    marked["title"] = " [weak-title]"
    _mode(monkeypatch, "fix", **FIX)
    made = await generated(gen_world)
    # the stub's rewrite drops the marker: the draft is the one an unmarked title gives
    assert _saved(gen_world, made) == wanted
    [request] = fixes
    assert request.target_fields == ["content.title"]
    assert "[weak-title]" in request.listing.content.title
    assert request.report.keywords is None  # kept beside the report, never sent to the rewrite
    assert len(engine) == 2
    [scan] = _scans(gen_world, made.listing_id)
    assert gen_world.count("listing_keyword_sets", "scan_id = %s", [scan[0]]) == 1
    assert (scan[3], scan[6]) == (made.version_id, 2 * CALL)
    assert gen_world.count("health_issues", "issue_key LIKE '%%weak_title'") == 0
    await assert_scan_builds_again(gen_world.tenant("acme"), scan[0])
    runs = _runs(gen_world, made.job_id)
    assert [r[:2] for r in runs] == [(CALL, "creation")] * 5
    gate = _job(gen_world, made.job_id)[2]["health_gate"]
    assert gate["mode"] == "fix" and Decimal(gate["cost_usd"]) == 5 * CALL
    assert gate["rewrite"] == {"cause": None, "before": gate["score"], "paths": ["content.title"]}


@pytest.mark.stub_only
async def test_a_rewrite_that_is_not_kept_leaves_the_first_draft_and_its_scan(
    gen_world: GenWorld,
    monkeypatch: pytest.MonkeyPatch,
    demo_defs: str,
    engine: list[Any],
    marked: dict[str, str],
    fixes: list[Any],
) -> None:
    from app.workers import fix_seam

    _mode(monkeypatch, "fix", **FIX)

    def retitled(title: str) -> Any:
        real = fix_seam.call_propose_fix

        async def call(request: Any, credentials: Any) -> Any:
            answer = await real(request, credentials)
            assert answer is not None
            changes = [c.model_copy(update={"after": title}) for c in answer.changes]
            return answer.model_copy(update={"changes": changes})

        return call

    scored, refused = 2 * CALL, 3 * CALL
    cases: list[tuple[str, str, str | None, Decimal, int]] = [
        ("no_change", " [fix-noop]", None, refused, 1),
        ("raised", " [fix-raise]", None, scored + creation_gate.REWRITE_USD, 1),
        ("untrusted", " [fix-off-target]", None, refused, 1),
        ("status", "", "Kurta " * 60, refused, 1),  # over the title rule: it would be blocked
        ("regressed", "", "Another Cotton Kurta Set [weak-title]", 5 * CALL, 2),
    ]
    for cause, extra, answer, cost, scores in cases:
        engine.clear()
        marked["title"] = f" [weak-title]{extra}"
        with monkeypatch.context() as patch:
            if answer is not None:
                patch.setattr(fix_seam, "call_propose_fix", retitled(answer))
            made = await generated(gen_world)
        # the first draft as it was: the longer marks take its title over the 75 aim
        kept = "needs_review" if len(_title(gen_world, made)) > 75 else "validated"
        assert gen_world.listing(made.listing_id)["status"] == kept, cause
        assert kept == ("needs_review" if extra else "validated"), cause
        assert _title(gen_world, made).endswith(marked["title"]), cause
        gate = _job(gen_world, made.job_id)[2]["health_gate"]
        assert (gate["cause"], gate["rewrite"]["cause"]) == (None, cause)
        assert gate["rewrite"]["paths"] == [] and len(engine) == scores, cause
        # why the second score refused it, by check and issue key: only this cause has reasons
        assert bool(gate["rewrite"].get("reasons")) is (cause == "regressed"), gate["rewrite"]
        [scan] = _scans(gen_world, made.listing_id)
        await assert_scan_builds_again(gen_world.tenant("acme"), scan[0])
        spent = sum((r[0] for r in _runs(gen_world, made.job_id)), Decimal(0))
        assert spent == cost, cause


@pytest.mark.stub_only
async def test_a_locked_title_is_never_sent_to_a_rewrite(
    api: httpx.AsyncClient,
    gen_world: GenWorld,
    monkeypatch: pytest.MonkeyPatch,
    demo_defs: str,
    engine: list[Any],
    marked: dict[str, str],
    fixes: list[Any],
) -> None:
    _mode(monkeypatch, "fix", **FIX)
    made = await generated(gen_world)
    assert fixes == [] and "rewrite" not in _job(gen_world, made.job_id)[2]["health_gate"]
    gen_world.conn.execute(
        "UPDATE listings SET locked_paths = ARRAY['content.title'] WHERE id = %s",
        [made.listing_id],
    )
    marked["title"] = " [weak-title]"
    real = creation_gate._prepare

    async def weak(ctx: Any, draft: Any) -> Any:
        """The locked title itself fails the gate."""
        prepared = await real(ctx, draft)
        title = f"{prepared.request.listing.title} [weak-title]"
        listing = prepared.request.listing.model_copy(update={"title": title})
        request = prepared.request.model_copy(update={"listing": listing})
        return creation_gate._Prepared(request, prepared.found)

    monkeypatch.setattr(creation_gate, "_prepare", weak)
    response = await api.post(
        f"/api/v1/listings/{made.listing_id}/regenerate",
        headers=gen_world.headers("operator@acme.test"),
        json={"instructions": "Say more about the fabric."},
    )
    assert response.status_code == 202, response.text
    job = uuid.UUID(response.json()["job_id"])
    await run_job(job)
    state, _reserved, result = _job(gen_world, job)
    assert state == "succeeded" and fixes == []
    assert result["health_gate"]["rewrite"]["cause"] == "no_target"
    assert len(_scans(gen_world, made.listing_id)) == 2
