"""The stub report's keyword part (v2-6; `HealthReport.keywords`): small, valid, deterministic.

The words come from the request only: the product type (else the category) names the product, and
the seller's facts (`HealthListing.facts`: material, fit, style or occasion) each add one term with
`source: facts`. The demand fields stay empty. A listing with no product type and no category has
no part (None).

- `primary`: `<product> online` (high), `<product> for daily wear` (medium);
- `material`, `fit`, `style`: `<fact> <product>` (high), only for a fact that was sent;
- `wrong_intent`: `<product> sewing pattern` (wrong), a term the apply must refuse.

`covered` and `coverage` say where the listing's own text already holds the whole term.
"""

from __future__ import annotations

from typing import Final

from mkos_schemas.health import (
    MAX_KEYWORD_TERM,
    ClusterCoverage,
    EvaluateRequest,
    HealthListing,
    KeywordCluster,
    KeywordIntel,
    KeywordIntelTerm,
    KeywordPlacement,
    KeywordRelevance,
)
from mkos_schemas.marketplace_config import ClusterKind, KeywordSource

FACT_KINDS: Final[tuple[tuple[ClusterKind, tuple[str, ...]], ...]] = (
    ("material", ("material", "fabric")),
    ("fit", ("fit_type", "fit")),
    ("style", ("style", "occasion")),
)


def _fold(text: str) -> str:
    return " ".join(text.split()).casefold()


def _texts(listing: HealthListing) -> dict[KeywordPlacement, str]:
    return {
        "title": _fold(listing.title or ""),
        "bullets": _fold(" ".join(listing.bullets or [])),
        "description": _fold(listing.description or ""),
        "backend": _fold(" ".join(listing.backend_terms or [])),
    }


def _term(
    text: str,
    source: KeywordSource,
    relevance: KeywordRelevance,
    texts: dict[KeywordPlacement, str],
) -> KeywordIntelTerm:
    term = _fold(text)[:MAX_KEYWORD_TERM].strip()
    return KeywordIntelTerm(
        term=term,
        source=source,
        relevance=relevance,
        placements=[] if relevance == "wrong" else ["backend"],
        covered=any(term in t for t in texts.values()),
    )


def keyword_part(request: EvaluateRequest) -> KeywordIntel | None:
    """The part for this request, or None (module docstring)."""
    listing = request.listing
    product = _fold((listing.product_type or request.ref.category or "").replace("_", " "))
    if not product:
        return None
    texts = _texts(listing)
    clusters = [
        KeywordCluster(
            kind="primary",
            terms=[
                _term(f"{product} online", "category_seed", "high", texts),
                _term(f"{product} for daily wear", "category_seed", "medium", texts),
            ],
        )
    ]
    facts = listing.facts or {}
    for kind, keys in FACT_KINDS:
        value = next((v for k in keys if isinstance(v := facts.get(k), str) and v.strip()), None)
        if value is not None:
            term = _term(f"{value} {product}", "facts", "high", texts)
            clusters.append(KeywordCluster(kind=kind, terms=[term]))
    pattern = _term(f"{product} sewing pattern", "keyword_writer", "wrong", texts)
    clusters.append(KeywordCluster(kind="wrong_intent", terms=[pattern]))
    coverage = [
        ClusterCoverage(
            kind=c.kind,
            covered_in=[p for p, text in texts.items() if any(t.term in text for t in c.terms)],
        )
        for c in clusters
    ]
    return KeywordIntel(clusters=clusters, coverage=coverage)
