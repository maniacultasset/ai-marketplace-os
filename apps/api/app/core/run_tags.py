"""The `agent_runs` cost tags (0046; v1.1 DOC:412, 462): `marketplace`, `feature` and `sku`.

The backend decides all three for every record it stores, never the pipeline: each writer
overwrites them through `tag_record` (unknown -> None). Every value is normalised to what the
0046 CHECKs accept (`ck_agent_runs_marketplace`, `_feature`, `_sku`), so a tag can never fail the
records-first insert and lose a paid call's row: a value outside them becomes None (NULL).

Feature choices (the contract's closed `RunFeature` list; the V1 helper rows are this lane's
reading of DOC:412, not confirmed):
- a listing generation is `creation`, or `bulk` when its job belongs to a bulk-draft batch;
- a health scan counts under its reason (`SCAN_REASON_FEATURE`): a creation-gate scan is part
  of creation (DOC 2.8, M5-01), a fix-verify scan part of the fix, any other `health_scan`; a
  health fix (its proposal and its re-score) is `fix`;
- the V1 helper calls (`HELPER_FEATURE`) serve creation, except the import column map, which
  serves the bulk sheet import.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from types import MappingProxyType
from typing import Final, get_args

from mkos_schemas.agent import AgentRunRecord, RunFeature
from mkos_schemas.enums import Marketplace

__all__ = [
    "BULK",
    "CREATION",
    "FEATURES",
    "FIX",
    "HEALTH_SCAN",
    "HELPER_FEATURE",
    "NO_TAGS",
    "SCAN_REASON_FEATURE",
    "SKU_MAX",
    "RunTags",
    "generation_feature",
    "normal_feature",
    "normal_marketplace",
    "normal_sku",
    "scan_feature",
    "tag_record",
]

CREATION: Final[RunFeature] = "creation"
HEALTH_SCAN: Final[RunFeature] = "health_scan"
FIX: Final[RunFeature] = "fix"
BULK: Final[RunFeature] = "bulk"
FEATURES: Final[frozenset[str]] = frozenset(get_args(RunFeature))
# `ck_agent_runs_sku`: char_length 1..200, as `listing_snapshots.seller_sku`
SKU_MAX: Final = 200

# The V1 helper calls (each worker's key) -> the feature their cost counts under (unconfirmed).
HELPER_FEATURE: Final[Mapping[str, RunFeature]] = MappingProxyType(
    {
        "category_suggestion": CREATION,
        "category_draft": CREATION,
        "photo_read": CREATION,
        "photo_match": CREATION,
        "size_chart_read": CREATION,
        "image_edit": CREATION,
        "error_diagnosis": CREATION,
        "embedding": CREATION,
        "column_map": BULK,
    }
)


# A health scan's reason (`health_scans.reason`, `SCAN_REASONS`) -> the feature its cost counts
# under (unconfirmed): the creation gate's scan is the draft's cost, a fix-verify scan the fix's.
SCAN_REASON_FEATURE: Final[Mapping[str, RunFeature]] = MappingProxyType(
    {
        "creation_gate": CREATION,
        "manual": HEALTH_SCAN,
        "bulk": HEALTH_SCAN,
        "monitor": HEALTH_SCAN,
        "fix_verify": FIX,
    }
)


def normal_marketplace(value: object) -> Marketplace | None:
    """One of the five contract marketplaces, else None."""
    if isinstance(value, Marketplace):
        return value
    if isinstance(value, str):
        try:
            return Marketplace(value)
        except ValueError:
            return None
    return None


def normal_feature(value: object) -> RunFeature | None:
    """A `RunFeature` value, else None."""
    if isinstance(value, str) and value in FEATURES:
        return value  # type: ignore[return-value]  # checked against the Literal's values
    return None


def normal_sku(value: object) -> str | None:
    """A SKU of 1..`SKU_MAX` characters that is not blank, else None (stored as given)."""
    if not isinstance(value, str) or not value.strip() or len(value) > SKU_MAX:
        return None
    return value


def generation_feature(batch_id: object) -> RunFeature:
    """A listing generation's feature: `bulk` when its job carries a bulk-draft batch."""
    return CREATION if batch_id is None else BULK


def scan_feature(reason: object) -> RunFeature:
    """A health scan's feature from its reason (`SCAN_REASON_FEATURE`; else `health_scan`)."""
    if isinstance(reason, str):
        return SCAN_REASON_FEATURE.get(reason, HEALTH_SCAN)
    return HEALTH_SCAN


def tag_record(
    record: AgentRunRecord,
    *,
    feature: object,
    marketplace: object = None,
    sku: object = None,
) -> AgentRunRecord:
    """`record` with all three tags overwritten (normalised; unknown -> None)."""
    return record.model_copy(
        update={
            "marketplace": normal_marketplace(marketplace),
            "feature": normal_feature(feature),
            "sku": normal_sku(sku),
        }
    )


@dataclass(frozen=True, slots=True)
class RunTags:
    """The three tags one job stamps on each record it stores (None: not known)."""

    feature: RunFeature | None
    marketplace: Marketplace | None = None
    sku: str | None = None

    @classmethod
    def of(cls, feature: object, marketplace: object = None, sku: object = None) -> RunTags:
        """Normalised (unknown -> None)."""
        return cls(normal_feature(feature), normal_marketplace(marketplace), normal_sku(sku))

    def apply(self, record: AgentRunRecord) -> AgentRunRecord:
        return tag_record(record, feature=self.feature, marketplace=self.marketplace, sku=self.sku)


# No tag known: a writer that stamps this still overwrites whatever the pipeline sent.
NO_TAGS: Final = RunTags(None)
