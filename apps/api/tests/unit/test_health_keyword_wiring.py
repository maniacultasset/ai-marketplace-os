"""v2-6 (Week 2; V2-W2-0047-DESIGN 6.5; CODE-PLAN CD7): how `run_health_scan` wires the keyword
hook, on a faked job world (no database; the DB proof is
`tests/integration/test_keyword_set_store.py`).

- `KEYWORDS_ENABLED` is asked for the job's own tenant; while it is off the listing is never read,
  the report's part is not checked and both writers get no target;
- on, a fresh scan's target (the scanned draft version) reaches `store_report`, and
  `check_report` is told to check the part;
- on, for a category with a pack, only a scan that looked for keywords is asked for reuse
  (`need_answer`); without a pack, or off, any scan is. A reused scan is no seam call, no
  reservation, and `copy_reused` gets the same target;
- the job's result says what the look found, a copy as its source, and never "none" for a scan
  that read too little to tell; a scan that should have
  found keywords but got no part logs one line.
"""

from __future__ import annotations

import dataclasses
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from types import SimpleNamespace
from typing import Any
from uuid import UUID, uuid4

import pytest
from app.db.platform_loads import load_check_file
from app.services.listing_health.keyword_store import KeywordTarget
from app.workers import health_jobs, health_seam
from app.workers.registry import JobContext
from mkos_schemas.enums import JobKind
from mkos_schemas.jobs import ModelCredentials
from structlog.testing import capture_logs
from tests.unit.test_checks_seed_scan import LISTING, TENANT, _inputs

JOB = UUID("55555555-5555-5555-5555-555555555555")
CURRENT = UUID("66666666-6666-6666-6666-666666666666")
PAIR = load_check_file()[0]


@dataclass
class _World:
    keywords: bool
    reuse: Any = None
    asked: list[tuple[str, UUID]] = field(default_factory=list)
    listing_reads: list[UUID] = field(default_factory=list)
    seam_calls: int = 0
    reserved: int = 0
    checked: list[dict[str, Any]] = field(default_factory=list)
    stored: list[dict[str, Any]] = field(default_factory=list)
    copied: list[dict[str, Any]] = field(default_factory=list)
    job: Any = None
    part: Any = None  # the engine's keyword part
    source_set: Any = None  # the reused scan's keyword set
    source_job: Any = None  # the reused scan's job
    overall: str = "good"
    category_check: str = "pass"
    asked_reuse: list[tuple[Any, ...]] = field(default_factory=list)

    def on(self, flag: str, tenant_id: UUID, _settings: Any) -> bool:
        self.asked.append((flag, tenant_id))
        return flag == "LISTING_HEALTH_ENABLED" or (flag == "KEYWORDS_ENABLED" and self.keywords)

    @asynccontextmanager
    async def uow(self, tenant_id: UUID) -> AsyncIterator[Any]:
        assert tenant_id == TENANT

        async def job(job_id: UUID) -> Any:
            return self.job if job_id == JOB else self.source_job

        async def nothing(*_a: Any) -> None:
            return None

        async def reusable(*a: Any) -> Any:
            self.asked_reuse.append(a)
            return self.reuse

        async def for_scan(_scan_id: UUID) -> Any:
            return self.source_set

        async def listing(listing_id: UUID) -> Any:
            self.listing_reads.append(listing_id)
            return SimpleNamespace(id=listing_id, current_version_id=CURRENT)

        yield SimpleNamespace(
            job_runs=SimpleNamespace(get_by_id=job),
            health_scans=SimpleNamespace(get=nothing, reusable=reusable),
            listings=SimpleNamespace(get=listing),
            keyword_sets=SimpleNamespace(for_scan=for_scan),
        )


@pytest.fixture
def make(monkeypatch: pytest.MonkeyPatch) -> Any:
    from app.services import pipeline_deps
    from app.workers import budget

    def build(*, keywords: bool, reuse: Any = None) -> _World:
        w = _World(keywords=keywords, reuse=reuse)
        monkeypatch.setattr(health_jobs, "tenant_uow", w.uow)
        monkeypatch.setattr(health_jobs, "v2_feature_on", w.on)

        async def none(*_a: Any, **_k: Any) -> None:
            return None

        monkeypatch.setattr(health_jobs, "_mirror_target", none)
        monkeypatch.setattr(health_jobs, "scan_sku", none)
        monkeypatch.setattr(
            pipeline_deps,
            "health_credentials",
            lambda _s: ModelCredentials(provider="openai", api_key="sk-test-not-real", model="m"),
        )

        async def reserve(*_a: Any, **_k: Any) -> bool:
            w.reserved += 1
            return True

        monkeypatch.setattr(budget, "reserve", reserve)

        async def seam(*_a: Any) -> Any:
            w.seam_calls += 1
            return SimpleNamespace(keywords=w.part)  # what check_report (faked) gets

        monkeypatch.setattr(health_seam, "call_evaluate_listing", seam)

        def check(_report: Any, _request: Any, **kw: Any) -> Any:
            w.checked.append(kw)
            return SimpleNamespace(
                agent_runs=[],
                overall=w.overall,
                keywords=w.part,
                engine_version="health-1",
                dimensions=[
                    SimpleNamespace(checks=[SimpleNamespace(id="A06", status=w.category_check)])
                ],
            )

        monkeypatch.setattr(health_jobs, "check_report", check)

        async def records(*_a: Any) -> int:
            return 0

        monkeypatch.setattr(health_jobs, "_insert_records", records)

        async def store(*_a: Any, **kw: Any) -> bool:
            w.stored.append(kw)
            return True

        async def copy(*_a: Any, **kw: Any) -> None:
            w.copied.append(kw)

        monkeypatch.setattr(health_jobs, "store_report", store)
        monkeypatch.setattr(health_jobs, "copy_reused", copy)
        return w

    return build


def _source() -> Any:
    return SimpleNamespace(id=uuid4(), job_run_id=uuid4())


async def _run(
    w: _World, monkeypatch: pytest.MonkeyPatch, pack: int | None = 1, **listing: Any
) -> Any:
    scan_id, version = uuid4(), uuid4()
    w.job = SimpleNamespace(
        entity_type="health_scan", entity_id=scan_id, listing_id=LISTING, started_at=None
    )

    async def inputs(_uow: Any, _listing: UUID, version_id: UUID) -> Any:
        inputs = _inputs(PAIR, version_id)
        return dataclasses.replace(
            inputs,
            listing=inputs.listing.model_copy(update={"category_pack_version": pack, **listing}),
        )

    monkeypatch.setattr(health_jobs, "draft_scan_inputs", inputs)
    payload = {"scan_id": str(scan_id), "listing_version_id": str(version), "reason": "manual"}
    ctx = JobContext(
        job_run_id=JOB,
        tenant_id=TENANT,
        kind=JobKind.HEALTH_SCAN,
        request_id="req-v2-6",
        payload=payload,
        attempt=1,
    )
    outcome = await health_jobs.run_health_scan(ctx)
    assert outcome.persist is not None
    await outcome.persist(SimpleNamespace())  # type: ignore[arg-type]
    return outcome, version


async def test_switch_off_reads_no_listing_checks_no_part_and_passes_no_target(
    make: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    w = make(keywords=False)
    await _run(w, monkeypatch)
    assert ("KEYWORDS_ENABLED", TENANT) in w.asked
    assert w.listing_reads == []
    assert [c["keywords"] for c in w.checked] == [False]
    assert [s["keywords"] for s in w.stored] == [None]


async def test_switch_on_the_scanned_version_reaches_the_store(
    make: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    w = make(keywords=True)
    _outcome, version = await _run(w, monkeypatch)
    assert ("KEYWORDS_ENABLED", TENANT) in w.asked
    assert w.listing_reads == [LISTING]
    assert [c["keywords"] for c in w.checked] == [True]
    # a draft scan's set names the version it scanned, not the listing's current one
    assert [s["keywords"] for s in w.stored] == [KeywordTarget(LISTING, version, None)]
    assert w.seam_calls == 1 and w.reserved == 1


async def test_a_reusable_scan_is_reused_at_no_cost(
    make: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    source = _source()
    w = make(keywords=True, reuse=source)
    outcome, version = await _run(w, monkeypatch)
    assert outcome.result["reused_scan_id"] == str(source.id)
    assert w.seam_calls == 0 and w.reserved == 0 and w.checked == [] and w.stored == []
    assert [c["keywords"] for c in w.copied] == [KeywordTarget(LISTING, version, None)]


@pytest.mark.parametrize(
    ("keywords", "pack", "need"), [(True, 1, True), (True, None, False), (False, 1, False)]
)
async def test_a_scan_that_never_looked_is_not_asked_for_with_a_pack(
    make: Any, monkeypatch: pytest.MonkeyPatch, keywords: bool, pack: int | None, need: bool
) -> None:
    w = make(keywords=keywords)
    await _run(w, monkeypatch, pack)
    ((*_, need_answer),) = w.asked_reuse
    assert need_answer is need


@pytest.mark.parametrize(
    ("part", "overall", "answer"),
    [
        ({"clusters": []}, "good", "found"),
        (None, "good", "none"),
        # too thin to rate: it never replaces a set, but keywords were sent, so never "none"
        ({"clusters": []}, "insufficient_data", "thin"),
        (None, "insufficient_data", "none"),
    ],
)
async def test_the_job_says_what_the_look_found(
    make: Any, monkeypatch: pytest.MonkeyPatch, part: Any, overall: str, answer: str
) -> None:
    w = make(keywords=True)
    w.part, w.overall = part, overall
    outcome, version = await _run(w, monkeypatch)
    assert outcome.result["keywords"] == {"answer": answer, "listing_version_id": str(version)}


@pytest.mark.parametrize("part", [{"clusters": []}, None])
async def test_a_scan_that_read_no_copy_never_says_none(
    make: Any, monkeypatch: pytest.MonkeyPatch, part: Any
) -> None:
    """A rated scan too: the seller would read that another scan will not help."""
    w = make(keywords=True)
    w.part = part
    outcome, version = await _run(w, monkeypatch, title=None)
    assert outcome.result["keywords"] == {"answer": "thin", "listing_version_id": str(version)}
    assert [s["keywords"] for s in w.stored] == [KeywordTarget(LISTING, version, None, False)]


@pytest.mark.parametrize("field", ["title", "bullets", "description"])
async def test_any_copy_counts_as_read(
    make: Any, monkeypatch: pytest.MonkeyPatch, field: str
) -> None:
    w = make(keywords=True)
    value = ["Soft cotton"] if field == "bullets" else "Soft cotton"
    copy: dict[str, Any] = {"title": None, field: value}
    _outcome, version = await _run(w, monkeypatch, **copy)
    assert [s["keywords"] for s in w.stored] == [KeywordTarget(LISTING, version, None, True)]


@pytest.mark.parametrize(
    ("source_set", "said", "answer"),
    [
        (object(), "found", "found"),
        (object(), "thin", "found"),  # a first set, from a scan too thin to rate
        (None, "none", "none"),
        (None, "thin", "thin"),
        (None, None, "none"),  # a category without a pack: that scan never looked
    ],
)
async def test_a_copy_says_what_its_source_found(
    make: Any, monkeypatch: pytest.MonkeyPatch, source_set: Any, said: str | None, answer: str
) -> None:
    # guard-must-fail: a copy that said nothing would make the scan after it a paid one
    w = make(keywords=True, reuse=_source())
    w.source_set = source_set
    w.source_job = SimpleNamespace(result_json={"keywords": {"answer": said}} if said else {})
    outcome, version = await _run(w, monkeypatch)
    assert outcome.result["keywords"] == {"answer": answer, "listing_version_id": str(version)}


@pytest.mark.parametrize("reuse", [None, _source()], ids=["fresh", "copy"])
async def test_switch_off_the_job_says_nothing(
    make: Any, monkeypatch: pytest.MonkeyPatch, reuse: Any
) -> None:
    outcome, _version = await _run(make(keywords=False, reuse=reuse), monkeypatch)
    assert "keywords" not in outcome.result


@pytest.mark.parametrize(
    ("keywords", "pack", "part", "lines"),
    [
        (True, 1, None, 1),
        (True, 1, {"clusters": []}, 0),
        (True, None, None, 0),  # no pack: no keywords are expected
        (False, 1, None, 0),
    ],
)
async def test_a_scan_that_should_have_keywords_and_got_none_logs_one_line(
    make: Any,
    monkeypatch: pytest.MonkeyPatch,
    keywords: bool,
    pack: int | None,
    part: Any,
    lines: int,
) -> None:
    w = make(keywords=keywords)
    w.part, w.category_check = part, "fail"
    with capture_logs() as logs:
        await _run(w, monkeypatch, pack)
    found = [e for e in logs if e["event"] == "health_scan.keywords_missing"]
    assert len(found) == lines
    if lines:
        assert found[0]["category_check"] == "fail"  # filed under the wrong category
        assert found[0]["category_pack_version"] == 1 and found[0]["listing_id"] == str(LISTING)
