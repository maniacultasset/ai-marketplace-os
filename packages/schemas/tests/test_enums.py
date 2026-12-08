"""Vocabulary tests against Canon sources."""

from __future__ import annotations

import re
from enum import StrEnum

import mkos_schemas.enums as enums_mod
from mkos_schemas.enums import (
    ADAPTER_MARKETPLACES,
    PUBLISHABLE_SLOTS,
    ErrorClass,
    ErrorSource,
    FixAction,
    Gate,
    ImageSlot,
    ItemMarketplaceState,
    JobKind,
    JobState,
    ListingStatus,
    Marketplace,
    MarketplaceState,
    PipelineStage,
    RetryClass,
    Severity,
)

from . import canon_sources

DELETED_A18 = {
    "loading_context",
    "retrieving_brand",
    "generating",
    "merging",
    "validating_schema",
    "validating_rules",
    "validating_vision",
    "correcting",
    "scoring",
    "awaiting_approval",
    "timeout",
}


def _values(cls: type[StrEnum]) -> set[str]:
    return {member.value for member in cls.__members__.values()}


def _enum_block_values(block: str, class_name: str) -> list[str]:
    out: list[str] = []
    in_class = False
    for line in block.splitlines():
        if f"class {class_name}" in line:
            in_class = True
            continue
        if in_class:
            if line.startswith("class ") or (line.strip() and not line[0].isspace()):
                break
            m = re.match(r'\s+\w+\s*=\s*"([^"]+)"', line)
            if m:
                out.append(m.group(1))
    if not out:
        raise ValueError(f"no values parsed for {class_name}")
    return out


def test_enum_listing_status_matches_canon() -> None:
    expected = set(canon_sources.canon_row_values("Listing status — persisted vocabulary"))
    assert _values(ListingStatus) == expected


def test_enum_pipeline_stage_matches_canon() -> None:
    block = canon_sources.addendum_block("18")
    from_block = set(_enum_block_values(block, "PipelineStage"))
    canon = set(
        canon_sources.canon_row_values("Pipeline stage — transient vocabulary and where it lives")
    )
    assert _values(PipelineStage) == from_block == canon


def test_enum_job_state_matches_canon() -> None:
    block = canon_sources.addendum_block("18")
    from_block = set(_enum_block_values(block, "JobState"))
    canon = set(canon_sources.canon_row_values("JobState vocabulary (wire + DB, lowercase)"))
    assert _values(JobState) == from_block == canon


def test_enum_error_source_matches_canon() -> None:
    block = canon_sources.addendum_block("19")
    sql = block[block.find("(") : block.rfind(")") + 1]
    expected = set(re.findall(r"'([^']+)'", sql))
    assert _values(ErrorSource) == expected


def test_enum_image_slot_matches_canon() -> None:
    row = canon_sources.database_cell_values("main\\|secondary\\|lifestyle")
    assert _values(ImageSlot) == set(row)


def test_enum_marketplace_matches_draft() -> None:
    block = canon_sources.draft_block("enums.py — the shared vocabularies")
    body = block[block.find("class Marketplace(") :]
    body = body[: body.find("\nclass ", 1)]
    expected = set(re.findall(r'= "([^"]+)"', body))
    assert expected == {"amazon", "flipkart"}
    # 3.0.0 (v1.1, DOC:134): three contract-only members; the draft's two are the adapter ones
    assert {m.value for m in ADAPTER_MARKETPLACES} == expected
    assert _values(Marketplace) == expected | {"myntra", "meesho", "nykaa"}


def test_enum_severity_matches_rules_check() -> None:
    row = canon_sources.database_cell_values("error\\|warning")
    assert _values(Severity) == set(row)


def test_enum_error_class_matches_rev3() -> None:
    row = canon_sources.database_cell_values("missing_data\\|invalid_value")
    assert _values(ErrorClass) == set(row)


def test_enum_retry_class_matches_rev3() -> None:
    row = canon_sources.database_cell_values("auto_retry\\|ai_correct")
    assert _values(RetryClass) == set(row)


def test_enum_fix_action_matches_rev3() -> None:
    row = canon_sources.database_cell_values("remap_value\\|reformat")
    assert _values(FixAction) == set(row)


def test_enum_marketplace_state_matches_rev3() -> None:
    row = canon_sources.database_cell_values("partially_live")
    assert _values(MarketplaceState) == set(row)


def test_enum_item_marketplace_state_is_seven_values() -> None:
    assert _values(ItemMarketplaceState) == _values(MarketplaceState) - {"partially_live"}


def test_enum_job_kind_matches_rev3() -> None:
    row = canon_sources.database_cell_values("listing_generate\\|listing_publish")
    assert _values(JobKind) == set(row)


def test_locale_is_en_in_only() -> None:
    assert enums_mod.Locale.__args__ == ("en-IN",)  # type: ignore[attr-defined]


def test_deleted_names_absent() -> None:
    assert not (_values(JobState) & DELETED_A18)
    assert not (_values(PipelineStage) & DELETED_A18)
    assert "timeout" not in _values(JobState)
    assert "rules" not in _values(ErrorSource)
    assert "swatch" not in _values(ImageSlot)
    assert "awaiting_approval" not in _values(PipelineStage)
    assert "publish" not in _values(PipelineStage)


def test_no_tenth_listing_status() -> None:
    assert "rejected" not in _values(ListingStatus)
    assert "partially_published" not in _values(ListingStatus)


def test_vocabulary_values_are_lowercase() -> None:
    for cls in (
        Marketplace,
        Severity,
        ErrorSource,
        JobState,
        ListingStatus,
        PipelineStage,
        ImageSlot,
        ErrorClass,
        RetryClass,
        FixAction,
        Gate,
        MarketplaceState,
        ItemMarketplaceState,
        JobKind,
    ):
        for v in _values(cls):
            assert v == v.lower(), cls


def test_publishable_slots_exclude_packaging_label() -> None:
    assert ImageSlot.PACKAGING_LABEL not in PUBLISHABLE_SLOTS
    assert len(PUBLISHABLE_SLOTS) == len(ImageSlot) - 1


def test_gate_is_the_nine_quality_gates_in_spec_order() -> None:
    # Spec "Quality Gates Before Submission" (docs/source/system-arch-llms-full.txt L1388-1424);
    # a closed set, so it is complete in 1.2.0 (docs/RULES.md §11).
    assert [g.value for g in Gate] == [
        "identity",
        "classification",
        "attributes",
        "variants",
        "media",
        "content",
        "compliance",
        "commercial",
        "submission",
    ]


# SI7 (AC1): the image-edit work adds no member to a closed vocabulary. A failure here means a MAJOR
# change slipped in; it waits for a contract window (docs/RULES.md §11). SI10's three codes are the
# recorded one-time MAJOR exception (CHANGELOG 2.1.0), pinned apart so nothing else slips in.
_SI10_CODES = frozenset({"AI_CREDIT_EXHAUSTED", "AI_PROVIDER_KEY_INVALID", "TENANT_SUSPENDED"})
# 3.0.0 (V2 foundation, v2-0 T4a): the seven V2 codes, the second recorded MAJOR exception.
_V2_CODES = frozenset(
    {
        "LISTING_SUPPRESSED",
        "CONTENT_DRIFT",
        "HEALTH_SCORE_DROP",
        "HEALTH_CONTENT_WEAK",
        "FIX_VERIFY_FAILED",
        "LISTING_NOT_IN_KUINN",
        "LISTING_NOT_BUYABLE",
    }
)
_ERROR_CODES_SHA256 = "d1ae0d6934372d9ffc006378cfb1a7ee2583a1c4e8073d6a3ffc6b7c067071a0"


def test_si7_closed_vocabularies_are_unchanged() -> None:
    import hashlib
    import typing

    from mkos_schemas.agent import AgentName, Trigger
    from mkos_schemas.codes import ErrorCode, ImageIssueCode

    # V2 (3.0.0, recorded out-of-window MAJOR; v2-0 CODE-PLAN A2, A11): the members below are
    # the only additions since SI7, and migration 0042 widens the matching CHECKs.
    assert _values(JobKind) == {
        "brand_embed",
        "bulk_import",
        "image_compliance",
        "listing_generate",
        "listing_publish",
        "listing_status_sync",
        "health_scan",
        "monitor_pass",
    }
    assert set(typing.get_args(AgentName)) == {
        "content",
        "keyword",
        "attribute",
        "image",
        "correction",
        "embedding",
        "quality",
        "health",
    }
    assert set(typing.get_args(Trigger)) == {"generate", "correct", "embed", "vision", "evaluate"}
    assert _values(ErrorSource) == {
        "schema",
        "rules_engine",
        "vision_model",
        "ai_model",
        "amazon_adapter",
        "flipkart_adapter",
        "system",
        "health",
        "monitor",
    }
    assert _values(ImageIssueCode) == {
        "BACKGROUND_OFF",
        "CORRUPT",
        "FILE_TOO_LARGE",
        "FILL_RATIO_LOW",
        "FORMAT_UNSUPPORTED",
        "LOGO_PROHIBITED",
        "RESOLUTION_LOW",
        "TEXT_DETECTED",
        "WATERMARK",
        "WRONG_ASPECT",
    }
    every = {member.value for member in ErrorCode}
    assert every >= _SI10_CODES | _V2_CODES and len(every) == 88
    codes = sorted(every - _SI10_CODES - _V2_CODES)
    assert len(codes) == 78
    assert hashlib.sha256("\n".join(codes).encode()).hexdigest() == _ERROR_CODES_SHA256
