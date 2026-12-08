"""The pure item rules of a bulk draft (v2-2 T12; AC2; D5, D15, B3).

- `expand(products, marketplaces)`: each product collapses to its style
  (`coalesce(parent_product_id, id)`), deduplicated; an archived style is skipped (`archived`);
  one item per style and marketplace, sorted by `(product_id, marketplace)`, so a run always
  walks the same list in the same order (the resume reads which items were sent, never a cursor).
  `split(products, marketplaces)` is the same walk with the archived styles' items kept apart
  (Week 1 item 5: the per-row driver writes them as `skipped` rows, so every run reads them).
- `classify(status, paused, archived)`: what to do with an item's listing. No listing, or one
  still `created` → `generate`; `failed` → `regenerate` (D5); `generating` → `skip:busy`; a
  paused or archived listing, and any other status → `skip:not_draftable`.
- `chunks(items, size)`: the run's chunks of `CHUNK_ITEMS` (D15).
"""

from __future__ import annotations

from collections import Counter
from collections.abc import Iterable, Iterator, Sequence
from dataclasses import dataclass
from typing import Final, Literal
from uuid import UUID

from app.repositories.products import ProductFacts as ProductFacts

CHUNK_ITEMS: Final = 100

Action = Literal["generate", "regenerate", "skip:busy", "skip:not_draftable"]


@dataclass(frozen=True, order=True)
class DraftItem:
    product_id: UUID  # the style (a standalone product, or a variant's parent)
    marketplace: str


def split(
    products: Iterable[ProductFacts], marketplaces: Sequence[str]
) -> tuple[list[DraftItem], list[DraftItem]]:
    """The run's items and the archived styles' items, each sorted (module docstring)."""
    if not marketplaces:
        raise ValueError("a bulk draft needs at least one marketplace")
    rows = list(products)
    by_id = {p.id: p for p in rows}
    styles: dict[UUID, bool] = {}  # style id -> archived
    for product in rows:
        style_id = product.parent_product_id or product.id
        style = by_id.get(style_id)
        # a variant whose style is not in the read counts as live: the style read is by id
        archived = (style.archived_at is not None) if style is not None else False
        styles[style_id] = styles.get(style_id, False) or archived
    items: list[DraftItem] = []
    archived_items: list[DraftItem] = []
    for style_id, archived in styles.items():
        into = archived_items if archived else items
        into.extend(DraftItem(style_id, market) for market in dict.fromkeys(marketplaces))
    return sorted(items), sorted(archived_items)


def expand(
    products: Iterable[ProductFacts], marketplaces: Sequence[str]
) -> tuple[list[DraftItem], Counter[str]]:
    """The run's items, one per style and marketplace, and the skipped counts by reason."""
    items, archived = split(products, marketplaces)
    skipped: Counter[str] = Counter()
    if archived:
        skipped["archived"] += len(archived)
    return items, skipped


def classify(status: str | None, paused: bool, archived: bool) -> Action:
    """What a run does with one item's listing (module docstring)."""
    if paused or archived:
        return "skip:not_draftable"
    if status is None or status == "created":
        return "generate"
    if status == "failed":
        return "regenerate"
    if status == "generating":
        return "skip:busy"
    return "skip:not_draftable"


def chunks[T](items: Sequence[T], size: int = CHUNK_ITEMS) -> Iterator[Sequence[T]]:
    """`items` in order, `size` at a time."""
    if size < 1:
        raise ValueError("a chunk holds at least one item")
    for start in range(0, len(items), size):
        yield items[start : start + size]
