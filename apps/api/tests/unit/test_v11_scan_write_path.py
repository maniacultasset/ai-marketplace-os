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

import json
import re
import uuid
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
        ("unknown", Decimal("0.5"), Decimal("80")),  # a state outside the CHECK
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


@pytest.mark.parametrize("pack", [None, 0, -1, True, "2"])
async def test_store_report_writes_no_invalid_pack_version(pack: Any) -> None:
    columns = await _stored(_report(), pack)
    assert columns["category_pack_version"] is None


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


def _sku_uow(
    products: dict[uuid.UUID, Any],
    listings: dict[uuid.UUID, Any] | None = None,
    snapshots: dict[uuid.UUID, Any] | None = None,
) -> Any:
    return SimpleNamespace(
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
