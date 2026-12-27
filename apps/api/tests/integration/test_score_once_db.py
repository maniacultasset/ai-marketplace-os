"""An unchanged draft is judged once: the engine calls and the stored judge runs of real jobs, as
app_rw, with the stub engine (two paid runs per call).

Each test drafts and scores through the real job wrapper (`CREATION_GATE_MODE=score`), then asks
for a scan through the API and runs its job. With keywords on, the score made with the draft keeps
its free keyword part, so the first scan copies both.

- Copied at no cost: the first scan, one asked for again, each draft of a bulk scan, and a scan
  after a change the engine never reads.
- Judged again: an edit, a changed fact, another engine version, a score over a day old.
- One paid scan, then copies: no score was stored with the draft, it was made before keywords went
  on, or its keyword set was refused."""

from __future__ import annotations

import uuid
from typing import Any

import httpx
import pytest
from app.services import category_pack_index
from app.services.listing_health import keyword_store
from app.services.listing_health.keyword_part import stored_part, trusted_keywords
from app.workers import health_seam
from psycopg.types.json import Jsonb
from structlog.testing import capture_logs

from . import factories as f
from .conftest import LOCAL_HOSTS
from .generation_support import GenWorld, gen_world
from .health_support import demo_defs
from .photo_support import photo_fact, seller_fact
from .review_support import Made, edited, generated, run_job
from .test_creation_gate_db import (
    OWNER,
    URL,
    _job,
    _mode,
    _scan_by_hand,
    _scans,
    engine,
)

__all__ = ["demo_defs", "engine", "gen_world"]
pytestmark = pytest.mark.allow_hosts(LOCAL_HOSTS)


def _judge_runs(world: GenWorld, listing_id: uuid.UUID) -> int:
    return int(
        world.scalar(
            "SELECT count(*) FROM agent_runs WHERE listing_id = %s AND agent_name = 'health'"
            " AND trigger = 'evaluate'",
            [listing_id],
        )
    )


def _sets(world: GenWorld, listing_id: uuid.UUID) -> list[tuple[Any, ...]]:
    rows = world.conn.execute(
        "SELECT k.scan_id, k.listing_version_id, k.clusters, k.coverage FROM listing_keyword_sets k"
        " JOIN health_scans s ON s.id = k.scan_id WHERE k.listing_id = %s"
        " ORDER BY s.created_at, s.id",
        [listing_id],
    ).fetchall()
    return [tuple(r) for r in rows]


async def _keywords(
    api: httpx.AsyncClient, world: GenWorld, made: Made, email: str = OWNER
) -> dict[str, Any]:
    """The seller's keyword screen."""
    got = await api.get(f"/api/v1/keywords/listings/{made.listing_id}", headers=_read(world, email))
    assert got.status_code == 200, got.text
    return got.json()  # type: ignore[no-any-return]


def _read(world: GenWorld, email: str = OWNER) -> dict[str, str]:
    headers = world.headers(email)
    headers.pop("Idempotency-Key", None)
    return headers


def _text(world: GenWorld, version_id: Any) -> Any:
    return world.scalar(
        "SELECT content_json->'content' FROM listing_versions WHERE id = %s", [version_id]
    )


@pytest.mark.stub_only  # its expected set is the stub's keyword part
@pytest.mark.parametrize("keywords", ["off", "on"])
@pytest.mark.parametrize("pack", ["pack", "no_pack"])
async def test_the_first_scan_of_a_new_draft_reuses_its_score(
    api: httpx.AsyncClient,
    gen_world: GenWorld,
    monkeypatch: pytest.MonkeyPatch,
    demo_defs: str,
    engine: list[Any],
    keywords: str,
    pack: str,
) -> None:
    from mkos_pipeline.health_keywords import keyword_part

    if pack == "no_pack":
        monkeypatch.setattr(category_pack_index, "pack_version", lambda category, as_of: None)
    _mode(monkeypatch, "score", KEYWORDS_ENABLED=keywords)
    made = await generated(gen_world)
    assert len(engine) == 1 and _judge_runs(gen_world, made.listing_id) == 2
    scan = await _scan_by_hand(api, gen_world, made)
    assert scan["status"] == "succeeded"
    first, second = _scans(gen_world, made.listing_id)
    assert (first[1], second[1]) == ("creation_gate", "manual")
    assert first[7] == second[7]  # the same input digest: nothing the engine reads has changed
    calls, runs = len(engine), _judge_runs(gen_world, made.listing_id)
    assert (calls, runs) == (1, 2), f"judged again: {calls} engine calls, {runs} judge runs"
    assert second[6] == 0 and second[8] == first[0]
    again = await _scan_by_hand(api, gen_world, made)  # Scan again
    assert again["status"] == "succeeded"
    assert (len(engine), _judge_runs(gen_world, made.listing_id)) == (1, 2)
    ids = [s[0] for s in _scans(gen_world, made.listing_id)]
    sets = _sets(gen_world, made.listing_id)
    if keywords == "off":
        assert sets == []
        return
    wanted = stored_part(_trusted(keyword_part(engine[0])))
    assert sets == [(scan_id, made.version_id, *wanted) for scan_id in ids]
    shown = await _keywords(api, gen_world, made)
    assert shown["keyword_set"]["scan_id"] == again["id"]
    assert shown["keyword_set"]["stale"] is False
    assert shown["keyword_set"]["clusters"] == wanted[0]


def _trusted(part: Any) -> Any:
    kept = trusted_keywords(part.model_dump(mode="json"))
    assert kept is not None
    return kept


@pytest.mark.parametrize("keywords", ["off", "on"])
async def test_a_scan_of_many_reuses_the_score_of_each_draft(
    api: httpx.AsyncClient,
    gen_world: GenWorld,
    monkeypatch: pytest.MonkeyPatch,
    demo_defs: str,
    engine: list[Any],
    keywords: str,
) -> None:
    """Scan selected: two new drafts, one request."""
    _mode(monkeypatch, "score", KEYWORDS_ENABLED=keywords)
    drafts = [await generated(gen_world) for _ in range(2)]
    assert len(engine) == 2
    created = await api.post(
        URL,
        json={"targets": [{"listing_id": str(d.listing_id)} for d in drafts]},
        headers=gen_world.headers(OWNER),
    )
    assert created.status_code == 202, created.text
    for one in created.json()["data"]:
        assert one["reason"] == "bulk"
        await run_job(
            gen_world.scalar(
                "SELECT id FROM job_runs WHERE entity_id = %s AND kind = 'health_scan'", [one["id"]]
            )
        )
    assert [len(_scans(gen_world, d.listing_id)) for d in drafts] == [2, 2]
    assert len(engine) == 2, f"judged again: {len(engine)} engine calls for 2 drafts"


@pytest.mark.parametrize("refused", [False, True], ids=["open_question", "marketplace_refusal"])
async def test_a_scan_after_an_answer_with_no_text_change(
    api: httpx.AsyncClient,
    gen_world: GenWorld,
    monkeypatch: pytest.MonkeyPatch,
    demo_defs: str,
    engine: list[Any],
    refused: bool,
) -> None:
    """The judges read the seller's facts, so an answer is another input, whatever the text."""
    _mode(monkeypatch, "score")
    made = await generated(gen_world)
    tenant = gen_world.tenant("acme")
    product = gen_world.scalar("SELECT product_id FROM listings WHERE id = %s", [made.listing_id])
    task = f.human_task(
        gen_world.conn,
        tenant,
        product_id=product,
        target_path="facts.attributes.fiber_composition",
        expected_answer={"kind": "percent_composition"},
    )
    if refused:
        f.listing_issue(
            gen_world.conn,
            tenant,
            made.listing_id,
            source="amazon_adapter",
            field_path="attributes.fiber_composition",
            error_code="MISSING_ATTRIBUTE",
            human_task_id=task,
            listing_version_id=made.version_id,
        )
    answered = await api.post(
        f"/api/v1/tasks/{task}/answer",
        headers=gen_world.headers(OWNER),
        json={"value": "100% cotton"},
    )
    assert answered.status_code == 200, answered.text
    version = gen_world.listing(made.listing_id)["current_version_id"]
    assert _text(gen_world, version) == _text(gen_world, made.version_id)
    assert (version != made.version_id) is refused
    await _scan_by_hand(api, gen_world, Made(made.listing_id, version, made.job_id))
    first, second = _scans(gen_world, made.listing_id)
    assert first[7] != second[7]
    assert len(engine) == 2


# ---- what is judged again ----


async def _changed(world: GenWorld, made: Made, change: str) -> None:
    product = world.scalar("SELECT product_id FROM listings WHERE id = %s", [made.listing_id])
    if change == "photo_added":
        f.image(world.conn, world.tenant("acme"), product)
        return
    if change == "price":
        world.conn.execute("UPDATE products SET selling_price = 899 WHERE id = %s", [product])
        return
    key, fact = "color", seller_fact("red")
    if change != "fact":
        by = {"confirmed_by": str(uuid.uuid4()), "confirmed_at": "2026-12-01T00:00:00Z"}
        confirmed = by if change == "photo_value_confirmed" else {}
        key, fact = "pattern", photo_fact("Floral", uuid.uuid4(), **confirmed)
    world.conn.execute(
        "UPDATE products SET attributes = attributes || jsonb_build_object(%s::text, %s::jsonb)"
        " WHERE id = %s",
        [key, Jsonb(fact), product],
    )


@pytest.mark.parametrize(
    ("change", "judged"),
    [
        ("fact", True),
        ("photo_value_confirmed", True),
        ("photo_value", False),
        ("photo_added", False),
        ("price", False),
    ],
)
async def test_a_change_is_judged_again_only_when_the_engine_reads_it(
    api: httpx.AsyncClient,
    gen_world: GenWorld,
    monkeypatch: pytest.MonkeyPatch,
    demo_defs: str,
    engine: list[Any],
    change: str,
    judged: bool,
) -> None:
    """A draft's request holds no price and no photo, and a value read from a photo only once the
    seller has confirmed it (`seller_truth`)."""
    _mode(monkeypatch, "score")
    made = await generated(gen_world)
    await _changed(gen_world, made, change)
    await _scan_by_hand(api, gen_world, made)
    first, second = _scans(gen_world, made.listing_id)
    assert (first[7] != second[7]) is judged
    assert len(engine) == (2 if judged else 1)
    await _scan_by_hand(api, gen_world, made)
    assert len(engine) == (2 if judged else 1)
    assert (await _keywords(api, gen_world, made))["keyword_set"]["stale"] is False


async def test_an_edited_draft_is_judged_again_with_its_own_keywords(
    api: httpx.AsyncClient,
    gen_world: GenWorld,
    monkeypatch: pytest.MonkeyPatch,
    demo_defs: str,
    engine: list[Any],
) -> None:
    _mode(monkeypatch, "score")
    made = await generated(gen_world)
    later = await edited(api, gen_world, made)
    assert later.version_id != made.version_id
    assert (await _keywords(api, gen_world, later))["keyword_set"]["stale"] is True
    scan = await _scan_by_hand(api, gen_world, later)
    assert len(engine) == 2
    shown = (await _keywords(api, gen_world, later))["keyword_set"]
    assert (shown["scan_id"], shown["stale"]) == (scan["id"], False)
    assert [s[1] for s in _sets(gen_world, made.listing_id)] == [made.version_id, later.version_id]


@pytest.mark.parametrize("why", ["another_engine", "over_a_day_old", "under_a_day_old"])
async def test_the_score_is_reused_for_a_day_by_the_engine_that_made_it(
    api: httpx.AsyncClient,
    gen_world: GenWorld,
    monkeypatch: pytest.MonkeyPatch,
    demo_defs: str,
    engine: list[Any],
    why: str,
) -> None:
    _mode(monkeypatch, "score")
    made = await generated(gen_world)
    if why == "another_engine":
        monkeypatch.setattr(health_seam, "engine_version", lambda: "health-next")
    else:
        age = "24 hours 1 minute" if why == "over_a_day_old" else "23 hours 50 minutes"
        with gen_world.conn.transaction():
            gen_world.conn.execute("SET LOCAL session_replication_role = replica")  # append-only
            gen_world.conn.execute(
                "UPDATE health_scans SET created_at = now() - %s::interval WHERE listing_id = %s",
                [age, made.listing_id],
            )
    await _scan_by_hand(api, gen_world, made)
    assert len(engine) == (1 if why == "under_a_day_old" else 2)
    assert (await _keywords(api, gen_world, made))["keyword_set"]["stale"] is False


# ---- one paid scan, then copies ----


@pytest.mark.parametrize("why", ["raised", "too_little_data"])
async def test_a_draft_whose_score_was_not_stored_pays_for_one_scan(
    api: httpx.AsyncClient,
    gen_world: GenWorld,
    monkeypatch: pytest.MonkeyPatch,
    demo_defs: str,
    engine: list[Any],
    why: str,
) -> None:
    _mode(monkeypatch, "score")
    real = health_seam.call_evaluate_listing

    async def broken(request: Any, credentials: Any) -> Any:
        report = await real(request, credentials)
        if why == "raised":
            raise RuntimeError("boom")
        assert report is not None
        return report.model_copy(update={"overall": "insufficient_data"})

    with monkeypatch.context() as patch:
        patch.setattr(health_seam, "call_evaluate_listing", broken)
        made = await generated(gen_world)
    assert _scans(gen_world, made.listing_id) == [] and _sets(gen_world, made.listing_id) == []
    assert (await _keywords(api, gen_world, made))["keyword_set"] is None
    engine.clear()
    for _ in range(2):
        await _scan_by_hand(api, gen_world, made)
        assert len(engine) == 1
    assert (await _keywords(api, gen_world, made))["keyword_set"]["stale"] is False


async def test_a_draft_from_before_keywords_went_on_pays_for_one_scan(
    api: httpx.AsyncClient,
    gen_world: GenWorld,
    monkeypatch: pytest.MonkeyPatch,
    demo_defs: str,
    engine: list[Any],
) -> None:
    _mode(monkeypatch, "score", KEYWORDS_ENABLED="off")
    made = await generated(gen_world)
    assert "keywords" not in _job(gen_world, made.job_id)[2]
    _mode(monkeypatch, "score")
    for _ in range(2):
        await _scan_by_hand(api, gen_world, made)
        assert len(engine) == 2
    assert (await _keywords(api, gen_world, made))["keyword_set"]["stale"] is False


async def test_a_refused_keyword_set_keeps_the_draft_and_its_score_and_is_looked_for_once(
    api: httpx.AsyncClient,
    gen_world: GenWorld,
    monkeypatch: pytest.MonkeyPatch,
    demo_defs: str,
    engine: list[Any],
) -> None:
    _mode(monkeypatch, "score")
    six = [{"kind": "primary", "terms": []}] * 6  # ck_listing_keyword_sets_clusters refuses it
    with monkeypatch.context() as patch, capture_logs() as logs:
        patch.setattr(keyword_store, "stored_part", lambda _intel: (six, []))
        made = await generated(gen_world)
    assert any(e["event"] == "keyword_set.write_failed" for e in logs)
    assert gen_world.listing(made.listing_id)["status"] == "validated"
    assert [s[1] for s in _scans(gen_world, made.listing_id)] == ["creation_gate"]
    assert _sets(gen_world, made.listing_id) == []
    for _ in range(2):
        await _scan_by_hand(api, gen_world, made)
        assert len(engine) == 2
    assert (await _keywords(api, gen_world, made))["keyword_set"]["stale"] is False


# ---- the rest ----


async def test_a_draft_the_engine_gives_no_keywords_has_a_free_first_scan(
    api: httpx.AsyncClient,
    gen_world: GenWorld,
    monkeypatch: pytest.MonkeyPatch,
    demo_defs: str,
    engine: list[Any],
) -> None:
    """The answer is in the draft's job, and the missing part is logged as a scan logs it."""
    _mode(monkeypatch, "score")
    real = health_seam.call_evaluate_listing

    async def without(request: Any, credentials: Any) -> Any:
        report = await real(request, credentials)
        assert report is not None
        return report.model_copy(update={"keywords": None})

    monkeypatch.setattr(health_seam, "call_evaluate_listing", without)
    with capture_logs() as logs:
        made = await generated(gen_world)
        said = _job(gen_world, made.job_id)[2]["keywords"]
        assert said == {"answer": "none", "listing_version_id": str(made.version_id)}
        for _ in range(2):
            await _scan_by_hand(api, gen_world, made)
            assert len(engine) == 1
    [gate, *_] = _scans(gen_world, made.listing_id)
    [line] = [e for e in logs if e["event"] == "health_scan.keywords_missing"]
    assert (line["scan_id"], line["listing_id"]) == (str(gate[0]), str(made.listing_id))
    shown = await _keywords(api, gen_world, made)
    assert shown["keyword_set"] is None and shown["scanned_without_keywords"] is True


async def test_a_scan_asked_for_while_a_new_draft_is_scored(
    api: httpx.AsyncClient,
    gen_world: GenWorld,
    monkeypatch: pytest.MonkeyPatch,
    demo_defs: str,
    engine: list[Any],
) -> None:
    """The first draft has no version to scan yet. While a whole new draft is scored, a scan reads
    the saved one, and each version keeps its own score."""
    _mode(monkeypatch, "score")
    real = health_seam.call_evaluate_listing
    asked: list[httpx.Response] = []

    async def meanwhile(request: Any, credentials: Any) -> Any:
        asked.append(
            await api.post(
                URL,
                json={"targets": [{"listing_id": str(request.ref.listing_id)}]},
                headers=gen_world.headers(OWNER),
            )
        )
        return await real(request, credentials)

    with monkeypatch.context() as patch:
        patch.setattr(health_seam, "call_evaluate_listing", meanwhile)
        made = await generated(gen_world)
        assert asked[0].status_code == 404, asked[0].text
        response = await api.post(
            f"/api/v1/listings/{made.listing_id}/regenerate",
            headers=gen_world.headers(OWNER),
            json={"instructions": "Say more about the fabric."},
        )
        assert response.status_code == 202, response.text
        await run_job(uuid.UUID(response.json()["job_id"]))
    assert asked[1].status_code == 202, asked[1].text
    assert len(engine) == 2
    during = asked[1].json()["data"][0]["id"]
    await run_job(
        gen_world.scalar(
            "SELECT id FROM job_runs WHERE entity_id = %s AND kind = 'health_scan'", [during]
        )
    )
    now = gen_world.listing(made.listing_id)["current_version_id"]
    assert now != made.version_id
    await _scan_by_hand(api, gen_world, Made(made.listing_id, now, made.job_id))
    assert len(engine) == 2
    assert [s[3] for s in _scans(gen_world, made.listing_id)] == [
        made.version_id,
        now,
        made.version_id,
        now,
    ]


async def test_two_brands_never_share_a_score_or_keywords(
    api: httpx.AsyncClient,
    gen_world: GenWorld,
    monkeypatch: pytest.MonkeyPatch,
    demo_defs: str,
    engine: list[Any],
) -> None:
    _mode(monkeypatch, "score")
    ours = await generated(gen_world)
    theirs = await generated(gen_world, email="owner@bharat.test")
    assert len(engine) == 2
    await _scan_by_hand(api, gen_world, ours)
    assert len(engine) == 2
    for made, slug in ((ours, "acme"), (theirs, "bharat")):
        assert {s[5] for s in _scans(gen_world, made.listing_id)} == {gen_world.tenant(slug)}
    [gate] = _scans(gen_world, theirs.listing_id)
    assert gate[7] != _scans(gen_world, ours.listing_id)[0][7]
    seen = await _keywords(api, gen_world, theirs, "owner@bharat.test")
    assert seen["keyword_set"]["scan_id"] == str(gate[0])
    hidden = await api.get(
        f"/api/v1/keywords/listings/{theirs.listing_id}", headers=_read(gen_world)
    )
    assert hidden.status_code == 404
