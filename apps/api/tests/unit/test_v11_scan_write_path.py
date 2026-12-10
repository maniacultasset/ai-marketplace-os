"""Week 1 item 3, lane 1b (0046): a scan writes the v1.1 summary columns, and every stored
`agent_runs` record carries its cost tags.

- `report_fields.compliance_columns`: Content Quality's band and the compliance section, paired
  the way `ck_health_scans_compliance` requires; a report without the parts gives NULLs.
- `store.store_report`: the four report columns plus the request's category pack version reach
  `add_finished`; a reused copy keeps its source's pack version.
- `app.core.run_tags`: every tag is normalised to what the 0046 CHECKs accept (unknown -> None),
  and a writer overwrites whatever the pipeline sent.
- `stamp_health_record`: the job's tags, and still no `product_id` (the SKU is its own tag).
"""

from __future__ import annotations

import ast
import json
import re
import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace
from typing import Any, get_args

import pytest
from app.core import run_tags as rt
from app.repositories.agent_runs import _row
from app.services.listing_health import report_fields as rf
from app.services.listing_health import store
from app.services.listing_health.findings import FindingSet
from app.services.listing_health.trust import stamp_health_record
from mkos_schemas.agent import AgentRunRecord, RunFeature
from mkos_schemas.enums import Marketplace
from mkos_schemas.health import HealthReport

FIXTURES = Path(__file__).resolve().parents[4] / "packages" / "schemas" / "fixtures"
FEATURE_SHAPE = re.compile(r"^[a-z][a-z0-9_]{0,31}$")  # ck_agent_runs_feature
BANDS = {"healthy", "needs_work", "at_risk", "critical"}  # ck_health_scans_content_band
STATES = {"clear", "issues", "blocked"}  # ck_health_scans_compliance_state


def _fixture(name: str) -> dict[str, Any]:
    raw: dict[str, Any] = json.loads((FIXTURES / f"{name}.json").read_text(encoding="utf-8"))
    return raw


def _report(name: str = "HealthReport") -> HealthReport:
    return HealthReport.model_validate(_fixture(name))


def _record(**update: Any) -> AgentRunRecord:
    """The fixture record without its tags, then `update`."""
    base = AgentRunRecord.model_validate(_fixture("AgentRunRecord"))
    untagged = {"marketplace": None, "feature": None, "sku": None}
    return base.model_copy(update={**untagged, **update})


def _pairing_holds(columns: dict[str, Any]) -> bool:
    """`ck_health_scans_compliance`, in Python."""
    state, coverage, score = (
        columns["compliance_state"],
        columns["compliance_coverage"],
        columns["compliance_score"],
    )
    return (state is None) == (coverage is None) and (score is None or state is not None)


# ---- the summary columns ----


@pytest.mark.parametrize("name", ["HealthReport", "HealthReport.critical"])
def test_compliance_columns_read_the_v11_report(name: str) -> None:
    report = _report(name)
    columns = rf.compliance_columns(report)
    section = report.compliance_status
    assert columns == {
        "content_band": report.content_quality.band,
        "compliance_score": section.score,
        "compliance_state": section.state,
        "compliance_coverage": section.coverage,
    }
    assert columns["content_band"] in BANDS
    assert columns["compliance_state"] in STATES
    assert _pairing_holds(columns)


@pytest.mark.parametrize("name", ["HealthReport", "HealthReport.critical"])
def test_summary_columns_carry_the_v11_columns(name: str) -> None:
    report = _report(name)
    columns = rf.summary_columns(report)
    assert {k: columns[k] for k in rf.compliance_columns(report)} == rf.compliance_columns(report)
    # `band` keeps meaning overall; the pack version is the request's, never the report's
    assert columns["band"] == report.overall
    assert "category_pack_version" not in columns


@pytest.mark.parametrize(
    ("content", "state", "overall"),
    [("healthy", "blocked", "critical"), ("needs_work", "issues", "at_risk")],
)
def test_content_band_is_content_quality_and_band_is_overall(
    content: str, state: str, overall: str
) -> None:
    """The fixtures have the content band equal to overall and the state `clear`: here all three
    differ, so a swap of `content_band` and `band`, or `overall` written twice, fails."""
    report = _report()
    quality = report.content_quality.model_copy(update={"band": content})
    section = report.compliance_status.model_copy(update={"state": state})
    mixed = report.model_copy(
        update={"content_quality": quality, "compliance_status": section, "overall": overall}
    )
    columns = dict(rf.summary_columns(mixed))
    assert (columns["content_band"], columns["band"]) == (content, overall)
    assert columns["compliance_state"] == state
    assert columns["compliance_coverage"] == section.coverage
    assert _pairing_holds(columns)


def test_a_compliance_section_without_a_score_keeps_state_and_coverage() -> None:
    report = _report()
    section = report.compliance_status.model_copy(update={"score": None})
    columns = rf.compliance_columns(report.model_copy(update={"compliance_status": section}))
    assert columns["compliance_score"] is None
    assert columns["compliance_state"] == section.state
    assert columns["compliance_coverage"] == section.coverage
    assert _pairing_holds(columns)


def test_a_report_without_the_parts_writes_nulls() -> None:
    columns = rf.compliance_columns(SimpleNamespace())
    assert set(columns.values()) == {None}
    assert _pairing_holds(columns)


@pytest.mark.parametrize(
    ("state", "coverage", "score"),
    [
        ("pending", Decimal("0.5"), Decimal("80")),  # outside the CHECK (0049 took unknown)
        ("clear", None, Decimal("80")),  # no coverage: the pair is broken
        ("clear", Decimal("1.5"), Decimal("80")),  # coverage out of 0..1
        (None, Decimal("0.5"), None),  # no state
    ],
)
def test_a_broken_compliance_section_writes_no_half_pair(
    state: Any, coverage: Any, score: Any
) -> None:
    section = SimpleNamespace(state=state, coverage=coverage, score=score)
    report = SimpleNamespace(
        content_quality=SimpleNamespace(band="nonsense"), compliance_status=section
    )
    columns = rf.compliance_columns(report)
    assert columns == dict.fromkeys(columns)  # every value None
    assert _pairing_holds(columns)


def test_a_score_out_of_range_is_dropped_but_the_pair_stays() -> None:
    section = SimpleNamespace(state="issues", coverage=Decimal("0.6"), score=Decimal("101"))
    columns = rf.compliance_columns(
        SimpleNamespace(content_quality=SimpleNamespace(band="at_risk"), compliance_status=section)
    )
    assert columns == {
        "content_band": "at_risk",
        "compliance_score": None,
        "compliance_state": "issues",
        "compliance_coverage": Decimal("0.6"),
    }


# ---- the store ----


@dataclass
class _Scans:
    finished: list[dict[str, Any]] = field(default_factory=list)

    async def get(self, _scan_id: uuid.UUID) -> None:
        return None

    async def add_finished(self, scan_id: uuid.UUID, **columns: Any) -> uuid.UUID:
        self.finished.append(columns)
        return scan_id


class _Rows:
    async def add_many(self, rows: list[Any]) -> None:
        return None


@dataclass
class _Uow:
    health_scans: _Scans = field(default_factory=_Scans)
    health_check_results: _Rows = field(default_factory=_Rows)
    health_issues: _Rows = field(default_factory=_Rows)


def _target() -> store.ScanTarget:
    return store.ScanTarget(
        scan_id=uuid.uuid4(), job_id=uuid.uuid4(), reason="manual", snapshot_id=uuid.uuid4()
    )


async def _stored(report: HealthReport, pack: Any) -> dict[str, Any]:
    uow = _Uow()
    written = await store.store_report(
        uow,  # type: ignore[arg-type]  # the three repositories the store touches
        _target(),
        report,
        digest=b"\x00" * 32,
        cost_usd=Decimal("0"),
        found=FindingSet(findings=()),
        mirror=None,
        category_pack_version=pack,
    )
    assert written is True
    [columns] = uow.health_scans.finished
    return columns


async def test_store_report_writes_the_v11_columns_and_the_pack_version() -> None:
    report = _report("HealthReport.critical")
    columns = await _stored(report, 3)
    assert columns["status"] == "succeeded"
    assert columns["category_pack_version"] == 3
    for key, value in rf.compliance_columns(report).items():
        assert columns[key] == value


@pytest.mark.parametrize("pack", [None, 0, -1, True, "2", store.PG_INT_MAX + 1])
async def test_store_report_writes_no_invalid_pack_version(pack: Any) -> None:
    columns = await _stored(_report(), pack)
    assert columns["category_pack_version"] is None


async def test_store_report_keeps_the_largest_pg_integer() -> None:
    columns = await _stored(_report(), store.PG_INT_MAX)
    assert columns["category_pack_version"] == store.PG_INT_MAX == 2**31 - 1


async def test_every_summary_key_is_a_health_scans_column() -> None:
    """The fake store takes any key; the real `add_finished` refuses one that is not a column."""
    from app.db.models.listing_health import HealthScan

    columns = await _stored(_report("HealthReport.critical"), 3)
    table = {c.key for c in HealthScan.__table__.columns}
    refused = {"id", "tenant_id", "created_at", "reason", "status", "job_run_id"}
    summary = set(columns) - {"status", "reason", "job_run_id", "listing_id",
                              "listing_version_id", "snapshot_id"}  # fmt: skip
    assert summary <= table - refused
    assert {"content_band", "compliance_score", "compliance_state", "compliance_coverage",
            "category_pack_version"} <= summary  # fmt: skip


async def test_copy_reused_keeps_the_source_pack_version() -> None:
    report = _report()
    source = SimpleNamespace(
        id=uuid.uuid4(),
        report=rf.stored_report(report),
        input_digest=b"\x01" * 32,
        category_pack_version=2,
    )
    uow = _Uow()
    await store.copy_reused(
        uow,  # type: ignore[arg-type]
        _target(),
        source,  # type: ignore[arg-type]
        found=FindingSet(findings=()),
        mirror=None,
    )
    [columns] = uow.health_scans.finished
    assert columns["category_pack_version"] == 2
    assert columns["previous_scan_id"] == source.id
    assert columns["compliance_state"] == report.compliance_status.state


# ---- the run tags ----


def test_features_are_the_contract_list_and_fit_the_check() -> None:
    assert frozenset(get_args(RunFeature)) == rt.FEATURES
    assert {rt.CREATION, rt.HEALTH_SCAN, rt.FIX, rt.BULK} == rt.FEATURES
    assert all(FEATURE_SHAPE.fullmatch(f) for f in rt.FEATURES)
    assert set(rt.HELPER_FEATURE.values()) <= rt.FEATURES


@pytest.mark.parametrize(
    ("value", "want"),
    [
        ("amazon", Marketplace.AMAZON),
        (Marketplace.NYKAA, Marketplace.NYKAA),
        ("ebay", None),
        ("", None),
        (None, None),
        (3, None),
    ],
)
def test_normal_marketplace(value: Any, want: Marketplace | None) -> None:
    assert rt.normal_marketplace(value) is want


@pytest.mark.parametrize(
    ("value", "want"),
    [("bulk", "bulk"), ("health_scan", "health_scan"), ("monitor", None), ("", None), (1, None)],
)
def test_normal_feature(value: Any, want: str | None) -> None:
    assert rt.normal_feature(value) == want


@pytest.mark.parametrize(
    ("value", "want"),
    [
        ("KU-TSHIRT-01", "KU-TSHIRT-01"),
        ("x" * rt.SKU_MAX, "x" * rt.SKU_MAX),
        ("x" * (rt.SKU_MAX + 1), None),
        ("", None),
        ("   ", None),
        (None, None),
        (12, None),
    ],
)
def test_normal_sku(value: Any, want: str | None) -> None:
    assert rt.normal_sku(value) == want


def test_scan_reason_feature_covers_every_scan_reason() -> None:
    from app.repositories.listing_health import SCAN_REASONS

    assert set(rt.SCAN_REASON_FEATURE) == SCAN_REASONS
    assert set(rt.SCAN_REASON_FEATURE.values()) <= rt.FEATURES


@pytest.mark.parametrize(
    ("reason", "want"),
    [
        ("manual", "health_scan"),
        ("bulk", "health_scan"),
        ("monitor", "health_scan"),
        ("creation_gate", "creation"),
        ("fix_verify", "fix"),
        ("unknown", "health_scan"),
        (None, "health_scan"),
    ],
)
def test_scan_feature_follows_the_reason(reason: Any, want: str) -> None:
    assert rt.scan_feature(reason) == want


def test_generation_feature_is_bulk_only_in_a_batch() -> None:
    assert rt.generation_feature(None) == "creation"
    assert rt.generation_feature(uuid.uuid4()) == "bulk"


def test_a_writer_overwrites_what_the_pipeline_sent() -> None:
    sent = _record(marketplace=Marketplace.FLIPKART, feature="bulk", sku="PIPE-1")
    assert rt.NO_TAGS.apply(sent).model_dump(include={"marketplace", "feature", "sku"}) == {
        "marketplace": None,
        "feature": None,
        "sku": None,
    }
    tagged = rt.RunTags.of("fix", "amazon", "KU-1").apply(sent)
    assert (tagged.marketplace, tagged.feature, tagged.sku) == (Marketplace.AMAZON, "fix", "KU-1")


def test_run_tags_of_normalises_unknowns_to_none() -> None:
    assert rt.RunTags.of("unknown", "ebay", "") == rt.NO_TAGS


def test_the_row_stores_the_tags_as_the_checks_take_them() -> None:
    row = _row(_record(marketplace=Marketplace.AMAZON, feature="health_scan", sku="KU-1"))
    assert (row["marketplace"], row["feature"], row["sku"]) == ("amazon", "health_scan", "KU-1")
    untagged = _row(_record())
    assert (untagged["marketplace"], untagged["feature"], untagged["sku"]) == (None, None, None)


def test_the_row_never_carries_a_value_its_check_refuses() -> None:
    # `model_copy` does not validate: the row is the backstop
    bad = _record().model_copy(update={"marketplace": "ebay", "feature": "Bad!", "sku": ""})
    row = _row(bad)
    assert (row["marketplace"], row["feature"], row["sku"]) == (None, None, None)


def test_stamp_health_record_sets_the_tags_and_no_product() -> None:
    now = datetime.now(UTC)
    listing_id, product_id = uuid.uuid4(), uuid.uuid4()
    sent = _record(product_id=product_id, feature="bulk", started_at=now)
    stamped = stamp_health_record(
        sent,
        tenant_id=uuid.uuid4(),
        job_id=uuid.uuid4(),
        request_id="req-1",
        listing_id=listing_id,
        claim_started_at=now - timedelta(seconds=5),
        now=now + timedelta(seconds=1),
        tags=rt.RunTags.of(rt.HEALTH_SCAN, "flipkart", "SELLER-9"),
    )
    assert stamped.product_id is None
    assert stamped.listing_id == listing_id
    assert (stamped.marketplace, stamped.feature, stamped.sku) == (
        Marketplace.FLIPKART,
        "health_scan",
        "SELLER-9",
    )


# ---- the SKU reads ----


@dataclass
class _ById:
    rows: dict[uuid.UUID, Any]
    reads: list[uuid.UUID] = field(default_factory=list)

    async def get_by_id(self, key: uuid.UUID) -> Any:
        self.reads.append(key)
        return self.rows.get(key)

    async def get(self, key: uuid.UUID) -> Any:
        return await self.get_by_id(key)


@dataclass
class _Session:
    """`begin_nested` as a counted no-op (the SAVEPOINT a SKU read runs in)."""

    savepoints: int = 0

    @asynccontextmanager
    async def begin_nested(self) -> AsyncIterator[None]:
        self.savepoints += 1
        yield


def _sku_uow(
    products: dict[uuid.UUID, Any],
    listings: dict[uuid.UUID, Any] | None = None,
    snapshots: dict[uuid.UUID, Any] | None = None,
) -> Any:
    return SimpleNamespace(
        session=_Session(),
        products=_ById(products),
        listings=_ById(listings or {}),
        listing_snapshots=_ById(snapshots or {}),
    )


async def test_scan_sku_is_the_listing_product_sku_else_the_seller_sku() -> None:
    from app.services.run_tagging import scan_sku

    product, listing, kuinn_snap, imported = (uuid.uuid4() for _ in range(4))
    uow = _sku_uow(
        {product: SimpleNamespace(sku="KU-1")},
        {listing: SimpleNamespace(product_id=product)},
        {
            kuinn_snap: SimpleNamespace(listing_id=listing, seller_sku="SELLER-K"),
            imported: SimpleNamespace(listing_id=None, seller_sku="SELLER-9"),
        },
    )
    assert await scan_sku(uow, listing_id=listing, snapshot_id=None) == "KU-1"
    assert await scan_sku(uow, listing_id=None, snapshot_id=kuinn_snap) == "KU-1"
    assert await scan_sku(uow, listing_id=None, snapshot_id=imported) == "SELLER-9"
    assert await scan_sku(uow, listing_id=None, snapshot_id=uuid.uuid4()) is None
    assert await scan_sku(uow, listing_id=uuid.uuid4(), snapshot_id=None) is None


async def test_tag_records_reads_each_product_once_and_overwrites_the_tags() -> None:
    from app.services.run_tagging import tag_records

    product = uuid.uuid4()
    uow = _sku_uow({product: SimpleNamespace(sku="KU-2")})
    records = [
        _record(product_id=product, feature="bulk"),
        _record(product_id=product, sku="PIPE"),
        _record(product_id=None, marketplace=Marketplace.AMAZON),
    ]
    tagged = await tag_records(uow, records, feature=rt.CREATION)
    assert [(r.marketplace, r.feature, r.sku) for r in tagged] == [
        (None, "creation", "KU-2"),
        (None, "creation", "KU-2"),
        (None, "creation", None),
    ]
    assert uow.products.reads == [product]
    assert uow.session.savepoints == 1  # each read in its own SAVEPOINT


class _Broken(_ById):
    async def get_by_id(self, key: uuid.UUID) -> Any:
        self.reads.append(key)
        raise RuntimeError("the read was refused")


async def test_a_failed_sku_read_keeps_the_record_with_no_sku() -> None:
    """The read runs inside the records-first transaction: it may never cost the paid call's
    row, so an error stores the SKU as NULL (the DB half: the SAVEPOINT, in the DB test)."""
    from app.services.run_tagging import tag_records

    product = uuid.uuid4()
    uow = _sku_uow({})
    uow.products = _Broken({})
    records = [_record(product_id=product), _record(product_id=product)]
    tagged = await tag_records(uow, records, feature=rt.CREATION, marketplace="amazon")
    assert [(r.marketplace, r.feature, r.sku) for r in tagged] == [
        (Marketplace.AMAZON, "creation", None)
    ] * 2
    assert [r.id for r in tagged] == [r.id for r in records]
    assert uow.products.reads == [product]  # a failed read is not tried again


async def test_a_product_id_that_is_not_a_uuid_is_never_read() -> None:
    from app.services.run_tagging import tag_records

    uow = _sku_uow({})
    # `model_copy` does not validate, so a record may carry any value here
    odd = _record().model_copy(update={"product_id": "not-a-uuid"})
    (tagged,) = await tag_records(uow, [odd], feature=rt.CREATION)
    assert tagged.sku is None and uow.products.reads == []


async def test_scan_sku_reads_the_same_listing_once() -> None:
    """A snapshot of the scan's own listing, whose product is gone: the listing is not read a
    second time, and the snapshot's `seller_sku` is the SKU."""
    from app.services.run_tagging import scan_sku

    listing, snap = uuid.uuid4(), uuid.uuid4()
    uow = _sku_uow(
        {},
        {listing: SimpleNamespace(product_id=uuid.uuid4())},
        {snap: SimpleNamespace(listing_id=listing, seller_sku="SELLER-7")},
    )
    assert await scan_sku(uow, listing_id=listing, snapshot_id=snap) == "SELLER-7"
    assert uow.listings.reads == [listing]


# ---- the scan's salvaged records ----


async def test_salvaged_records_carry_the_scan_tags(monkeypatch: pytest.MonkeyPatch) -> None:
    """An untrusted report's records are kept (invariant 7) with the tags read before the seam,
    and still no `product_id`."""
    from app.workers import health_jobs

    inserted: list[AgentRunRecord] = []

    class _Runs:
        async def insert(self, record: AgentRunRecord, **_: Any) -> None:
            inserted.append(record)

    @asynccontextmanager
    async def fake_uow(*_: Any, **__: Any) -> AsyncIterator[Any]:
        yield SimpleNamespace(agent_runs=_Runs())

    monkeypatch.setattr(health_jobs, "tenant_uow", fake_uow)
    now = datetime.now(UTC)
    ctx = SimpleNamespace(tenant_id=uuid.uuid4(), job_run_id=uuid.uuid4(), request_id="req-s")
    target = store.ScanTarget(
        scan_id=uuid.uuid4(), job_id=ctx.job_run_id, reason="manual", snapshot_id=uuid.uuid4()
    )
    sent = _record(product_id=uuid.uuid4(), feature="bulk", sku="PIPE", started_at=now)
    report = SimpleNamespace(agent_runs=[sent.model_dump(mode="json")])
    tags = rt.RunTags.of(rt.scan_feature("manual"), "amazon", "KU-9")
    await health_jobs._salvage(
        ctx,  # type: ignore[arg-type]
        target,
        report,
        now - timedelta(seconds=5),
        tags,
    )
    (row,) = inserted
    assert (row.marketplace, row.feature, row.sku) == (Marketplace.AMAZON, "health_scan", "KU-9")
    assert row.product_id is None and row.job_id == ctx.job_run_id


# ---- the embedding row ----


@pytest.mark.parametrize(
    ("tags", "want"),
    [
        (None, (None, "creation", None)),
        (rt.RunTags.of(rt.BULK, "amazon", "KU-3"), (Marketplace.AMAZON, "bulk", "KU-3")),
    ],
)
async def test_an_embedding_row_carries_the_calling_job_tags(
    monkeypatch: pytest.MonkeyPatch, tags: rt.RunTags | None, want: tuple[Any, ...]
) -> None:
    from app.services import embeddings

    rows: list[AgentRunRecord] = []

    async def capture(record: AgentRunRecord) -> None:
        rows.append(record)

    monkeypatch.setattr(embeddings, "record_agent_run", capture)
    await embeddings.embed_query(
        embeddings.HashEmbedder("text-embedding-3-small"),
        "cotton kurta",
        tenant_id=uuid.uuid4(),
        job_id=uuid.uuid4(),
        attempt=1,
        request_id="req-embed",
        tags=tags,
    )
    [row] = rows
    assert (row.marketplace, row.feature, row.sku) == want


async def test_a_failed_embedding_row_carries_the_tags_too(monkeypatch: pytest.MonkeyPatch) -> None:
    from app.services import embeddings
    from mkos_schemas.codes import ErrorCode

    rows: list[AgentRunRecord] = []

    async def capture(record: AgentRunRecord) -> None:
        rows.append(record)

    class _Failing:
        model = "text-embedding-3-small"

        async def embed(self, _texts: Any) -> Any:
            raise embeddings.EmbeddingFailed(ErrorCode.MODEL_UNAVAILABLE, retryable=True)

    monkeypatch.setattr(embeddings, "record_agent_run", capture)
    with pytest.raises(embeddings.EmbeddingFailed):
        await embeddings.embed_query(
            _Failing(),
            "cotton kurta",
            tenant_id=uuid.uuid4(),
            job_id=uuid.uuid4(),
            attempt=1,
            request_id="req-embed",
            tags=rt.RunTags.of(rt.CREATION, "amazon", "KU-4"),
        )
    [row] = rows
    assert row.status == "failed"
    assert (row.marketplace, row.feature, row.sku) == (Marketplace.AMAZON, "creation", "KU-4")


async def test_a_generation_retrieval_tags_its_embedding_row(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The wiring generation -> `BackendPipelineDeps(run_tags)` -> `embed_query(tags=)`: one
    retrieval's embedding row carries the job's tags."""
    from app.core.config import Settings
    from app.services import embeddings, pipeline_deps
    from app.services.pipeline_deps import BackendPipelineDeps, _ModelConfig
    from app.services.rules_loader import LoadedRules
    from mkos_schemas.rules import RuleSet

    class _Chunks:
        async def has_active(self) -> bool:
            return True

        async def search(self, *_: Any, **__: Any) -> list[Any]:
            return []

    @asynccontextmanager
    async def fake_uow(*_: Any, **__: Any) -> AsyncIterator[Any]:
        yield SimpleNamespace(brand_chunks=_Chunks())

    rows: list[AgentRunRecord] = []

    async def capture(record: AgentRunRecord) -> None:
        rows.append(record)

    monkeypatch.setattr(pipeline_deps, "tenant_uow", fake_uow)
    monkeypatch.setattr(embeddings, "record_agent_run", capture)
    cfg = Settings(_env_file=None, app_env="local", database_url="postgresql+psycopg://x@h/db")
    tags = rt.RunTags.of(rt.BULK, "amazon", "KU-5")
    deps = BackendPipelineDeps(
        tenant_id=uuid.uuid4(),
        job_id=uuid.uuid4(),
        user_id=None,
        marketplace=Marketplace.AMAZON,
        rules=LoadedRules(
            ruleset=RuleSet(marketplace="amazon", category="kurta", loaded_at=datetime.now(UTC)),
            template=None,
        ),
        product=None,
        image_reports={},
        embedder=embeddings.HashEmbedder("text-embedding-3-small"),
        models=_ModelConfig.from_settings(cfg),
        critical_keys=frozenset(),
        rejections={},
        run_tags=tags,
    )
    assert await deps.retrieve_brand_chunks(deps._tenant_id, "kurta", 8) == []
    [row] = rows
    assert (row.marketplace, row.feature, row.sku) == (Marketplace.AMAZON, "bulk", "KU-5")


# ---- every writer tags its records ----

APP = Path(__file__).resolve().parents[2] / "app"
TAGGING = {"app.core.run_tags", "app.services.run_tagging"}
# the sink itself: its only caller (`embeddings`) tags each record before it
SINKS = {APP / "services" / "telemetry.py", APP / "repositories" / "agent_runs.py"}


def _writes_records(tree: ast.AST) -> bool:
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        func = node.func
        if isinstance(func, ast.Name) and func.id == "record_agent_run":
            return True
        if (
            isinstance(func, ast.Attribute)
            and func.attr == "insert"
            and isinstance(func.value, ast.Attribute)
            and func.value.attr == "agent_runs"
        ):
            return True
    return False


def _imports_tagging(tree: ast.AST) -> bool:
    return any(
        isinstance(node, ast.ImportFrom) and node.module in TAGGING for node in ast.walk(tree)
    )


def test_every_agent_runs_writer_uses_the_run_tags() -> None:
    """A module that stores `agent_runs` records (`uow.agent_runs.insert`, `record_agent_run`)
    tags them: it imports `app.core.run_tags` or `app.services.run_tagging`. A writer added
    later by another lane without tags fails here instead of storing NULL tags."""
    writers = {
        path: tree
        for path in sorted(APP.rglob("*.py"))
        if path not in SINKS
        and _writes_records(tree := ast.parse(path.read_text(encoding="utf-8")))
    }
    assert len(writers) >= 10  # the scan, fix, generation, embeddings and the helper workers
    untagged = sorted(
        str(p.relative_to(APP)) for p, t in writers.items() if not _imports_tagging(t)
    )
    assert untagged == []


def _dict_keys(tree: ast.AST) -> dict[str, set[str]]:
    """Each `name = {...}` dict literal's string keys."""
    out: dict[str, set[str]] = {}
    for node in ast.walk(tree):
        target: ast.expr | None = None
        if isinstance(node, ast.Assign) and len(node.targets) == 1:
            target = node.targets[0]
        elif isinstance(node, ast.AnnAssign):
            target = node.target
        value = getattr(node, "value", None)
        if isinstance(target, ast.Name) and isinstance(value, ast.Dict):
            keys = {k.value for k in value.keys if isinstance(k, ast.Constant)}
            out.setdefault(target.id, set()).update(str(k) for k in keys)
    return out


def test_every_persist_plan_with_records_names_its_run_tags() -> None:
    """`PersistPlan.run_tags` defaults to `NO_TAGS` (all NULL): a plan that carries records must
    pass its job's tags, directly or through the `**` dict it is built from."""
    seen = 0
    missing: list[str] = []
    for path in sorted(APP.rglob("*.py")):
        tree = ast.parse(path.read_text(encoding="utf-8"))
        dicts = _dict_keys(tree)
        for node in ast.walk(tree):
            if not (
                isinstance(node, ast.Call)
                and isinstance(node.func, ast.Name)
                and node.func.id == "PersistPlan"
            ):
                continue
            seen += 1
            names = {kw.arg for kw in node.keywords if kw.arg is not None}
            for kw in node.keywords:
                if kw.arg is None and isinstance(kw.value, ast.Name):
                    names |= dicts.get(kw.value.id, set())
            if "records" in names and "run_tags" not in names:
                missing.append(f"{path.relative_to(APP)}:{node.lineno}")
    assert seen >= 5
    assert missing == []


def test_the_writer_scan_sees_a_seeded_untagged_writer() -> None:
    """Guard-must-fail for the two scans above."""
    untagged = ast.parse("async def f(uow, r):\n    await uow.agent_runs.insert(r)\n")
    assert _writes_records(untagged) and not _imports_tagging(untagged)
    tagged = ast.parse("from app.services.run_tagging import tag_records\n")
    assert _imports_tagging(tagged)
    plan = ast.parse("base = {'job_id': 1}\nPersistPlan(**base, records=())\n")
    call = next(n for n in ast.walk(plan) if isinstance(n, ast.Call))
    names = {kw.arg for kw in call.keywords if kw.arg} | _dict_keys(plan)["base"]
    assert "records" in names and "run_tags" not in names
