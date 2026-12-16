"""The keyword part of a health report (v2-6, Week 2; V2-W2-0047-DESIGN 2.3, 6.5; 2.14 DOC:399).

The part is checked on its own, apart from the rest of the report (v2-6 D17: a failed check on
`keywords` drops that part only, never the paid scan), and engine-neutral: a report without the
part gives nothing and changes nothing.

What D17 covers in practice: the engine returns a typed `HealthReport` whose `keywords` is a
`KeywordIntel`, so a part that breaks the contract (no `source`, 31 terms, 6 clusters, a duplicate
term) raises inside the engine before the backend sees a report, and the scan fails at the seam.
The engine must validate its part and send `keywords=None` when it fails (CHANGELOG 3.0.0 AI
notice). The rules only the backend applies never fail a report: the demand trim, the
`external_demand` drop and the size bound. The contract re-check here is defence in depth, for a
report object that was built without validation.

- `split_keywords(raw)`: the report's JSON without `keywords`, and the raw part (None when absent).
  `trust.check_report` validates the core first, then the part through `trusted_keywords`.
- `trusted_keywords(raw)`: the part as `KeywordIntel`, or None. Before it is validated:
  - every demand value (`volume`, `trend`, `provider`, `fetched_at`) is emptied and every
    `external_demand` term is dropped: no demand data is kept until a provider is approved
    (design 9 Q7 default; 2.14 "never carry invented search volumes"), and the counts are logged
    (`health_scan.keywords_trimmed`);
  - then it must validate (`KeywordIntel`: a `source` on every term, the lane's caps), and its
    stored JSON must fit `MAX_KEYWORD_PART_BYTES`, under the table's 256 KiB CHECK. Anything else
    drops the whole part (`health_scan.keywords_dropped`, the reason only, never the text).
- `stored_part(intel)`: the `clusters` and `coverage` JSON the store hook writes.
"""

from __future__ import annotations

import json
from collections.abc import Mapping
from typing import Any, Final

from mkos_schemas.health import KEYWORD_DEMAND_FIELDS, MAX_KEYWORD_CLUSTERS, KeywordIntel
from pydantic import ValidationError

from app.core.logging import get_logger

__all__ = [
    "EXTERNAL_DEMAND",
    "MAX_KEYWORD_PART_BYTES",
    "split_keywords",
    "stored_part",
    "trusted_keywords",
]

log = get_logger(__name__)

PART: Final = "keywords"
EXTERNAL_DEMAND: Final = "external_demand"
# `ck_listing_keyword_sets_clusters` / `_coverage` cap each column at 256 KiB (pg_column_size).
# The text form is checked against a lower bound so jsonb's per-element headers never tip a
# set that passed here over the CHECK. A backstop only: the lane's caps (5 x 30 terms of 100
# characters, about 80 KB at most) cannot reach it, so it binds only if the caps are raised.
MAX_KEYWORD_PART_BYTES: Final = 200 * 1024


def split_keywords(raw: Mapping[str, Any]) -> tuple[dict[str, Any], Any]:
    """The report JSON without the keyword part, and the part (None when absent)."""
    core = {k: v for k, v in raw.items() if k != PART}
    return core, raw.get(PART)


def _trim(raw: Mapping[str, Any]) -> tuple[dict[str, Any], int, int]:
    """A copy with no demand value and no `external_demand` term; the two counts."""
    demand = external = 0
    clusters: list[Any] = []
    for cluster in raw.get("clusters") or []:
        if not isinstance(cluster, Mapping) or not isinstance(cluster.get("terms"), list):
            clusters.append(cluster)
            continue
        terms: list[Any] = []
        for term in cluster["terms"]:
            if not isinstance(term, Mapping):
                terms.append(term)
                continue
            if term.get("source") == EXTERNAL_DEMAND:
                external += 1
                continue
            kept = dict(term)
            for name in KEYWORD_DEMAND_FIELDS:
                if kept.get(name) is not None:
                    demand += 1
                    kept[name] = None
            terms.append(kept)
        clusters.append({**cluster, "terms": terms})
    return {**raw, "clusters": clusters}, demand, external


def _dropped(reason: str) -> None:
    log.info("health_scan.keywords_dropped", reason=reason)


def stored_part(intel: KeywordIntel) -> tuple[list[Any], list[Any]]:
    """The `clusters` and `coverage` JSON as `listing_keyword_sets` stores them."""
    dumped = intel.model_dump(mode="json")
    return list(dumped["clusters"]), list(dumped["coverage"])


def _size(intel: KeywordIntel) -> int:
    clusters, coverage = stored_part(intel)
    return max(
        len(json.dumps(part, ensure_ascii=False).encode("utf-8")) for part in (clusters, coverage)
    )


def trusted_keywords(raw: object) -> KeywordIntel | None:
    """The trusted keyword part, or None (absent, or dropped with its reason logged)."""
    if raw is None:
        return None
    if not isinstance(raw, Mapping):
        _dropped("schema")
        return None
    clusters = raw.get("clusters")
    if clusters is not None and not isinstance(clusters, list):
        _dropped("schema")
        return None
    if isinstance(clusters, list) and len(clusters) > MAX_KEYWORD_CLUSTERS:
        _dropped("clusters")
        return None
    trimmed, demand, external = _trim(raw)
    if demand or external:
        log.info("health_scan.keywords_trimmed", demand_values=demand, external_terms=external)
    try:
        intel = KeywordIntel.model_validate(trimmed)
    except (ValidationError, ValueError, TypeError):
        _dropped("schema")
        return None
    if _size(intel) > MAX_KEYWORD_PART_BYTES:
        _dropped("size")
        return None
    return intel
