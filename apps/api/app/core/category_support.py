"""W3C-18: the pure support resolver. One function, `resolve`, answers for one category on one
marketplace, with no marketplace branch:

- `availability` (`CategoryAvailability`): the launch matrix's availability, backed by what the
  app has, as the W3C-11 meta check reads it. `draft` and `available` both need a registry row
  (its V1 template drafts the category); `available` also needs a released category pack in
  effect, and reads as `draft` without one. No registry row, `not_available`, `unknown` and a
  category the matrix does not name are `not_available`.
- `support_level` (`SupportLevel`): the matrix cell for the marketplace; `unknown`, a missing
  cell and any category that is not available are `unsupported`.
- `can_draft_score`: the category is `draft` or `available`.
- `can_publish`: it can be drafted and the level is `live_tested`. Nothing is `live_tested`
  today, so this is false everywhere, Amazon T-shirts and kurta sets included (they publish in
  V1 at `api_validated`). Nothing enforces it yet: the publish guard (W3C-21) is built
  unreachable in prod.

The inputs are plain values (the row of `support_levels`, whether the registry has the
category, whether a pack is released), so the caller reads the shipped data and this stays
pure.

W3C-19 (Q18, approved): one mapping for the Amazon send state, the stored product type
definition and the support level, kept as two separate axes.

- `needs_definition(send)`: `unguarded` sends with or without a stored definition; `cleared`
  and `guarded` do not send without one. The adapter's `PTD_REQUIRED_PRODUCT_TYPES` is the
  registry's types for which this is true.
- `awaits_definition(send, has_definition, dry_run=...)` (W3C-20, PLAN D5): the three-state
  guard the Amazon adapter applies. `unguarded` never waits; `cleared` waits until its own
  definition is stored; `guarded` is refused even with a stored definition, except as a dry run
  (Amazon's VALIDATION_PREVIEW), which, like `cleared`, needs the stored definition. A type the
  registry does not name reads `guarded` (`category_registry.send_state`). No shipped type is
  `guarded`: the bottomwear types stay `cleared` (owner: no bottomwear publish guard).
- `allowed_actions(send, has_definition, level, enforce_level=...)`: `draft` always; `check` and
  `publish` when the definition axis allows a send that is not a dry run; with `enforce_level`
  (the W3C-21 publish guard, unreachable in prod) `publish` also needs `live_tested`. The level
  never gates `check` or the send itself, and with `enforce_level` off (today) it changes
  nothing: SHIRT and KURTA publish, PANTS, SHORTS and SKIRT are refused until their own
  definition is stored.

Stdlib and the contract only, plus the registry's `Send` and the runtime table's row type.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Final, Literal

from mkos_schemas.marketplace_config import CategoryAvailability, SupportLevel

from app.core.category_registry import Send
from app.core.support_levels import UNKNOWN, CategoryLevels

__all__ = [
    "ACTIONS",
    "LIVE_TESTED",
    "NOTHING",
    "Action",
    "Support",
    "allowed_actions",
    "awaits_definition",
    "needs_definition",
    "resolve",
]

Action = Literal["draft", "check", "publish"]
ACTIONS: Final[tuple[Action, ...]] = ("draft", "check", "publish")

LIVE_TESTED: Final = "live_tested"
UNSUPPORTED: Final = "unsupported"


@dataclass(frozen=True, slots=True)
class Support:
    availability: CategoryAvailability
    support_level: SupportLevel
    can_draft_score: bool
    can_publish: bool


NOTHING: Final = Support("not_available", UNSUPPORTED, can_draft_score=False, can_publish=False)


def _availability(levels: CategoryLevels, *, has_row: bool, released: bool) -> CategoryAvailability:
    if not has_row or levels.availability not in ("draft", "available"):
        return "not_available"  # no V1 template drafts it, or the matrix offers nothing
    return "available" if levels.availability == "available" and released else "draft"


def resolve(
    levels: CategoryLevels | None, marketplace: str, *, has_row: bool, released: bool
) -> Support:
    """What Kuinn may do with the category on `marketplace` (module docstring). `levels` is
    the category's runtime row (`support_levels.cell`), None when the matrix does not name it;
    `has_row`: the category registry has it; `released`: a released pack is in effect."""
    if levels is None:
        return NOTHING
    availability = _availability(levels, has_row=has_row, released=released)
    if availability == "not_available":
        return NOTHING
    cell = levels.support.get(marketplace, UNKNOWN)
    level: SupportLevel = UNSUPPORTED if cell == UNKNOWN else cell
    return Support(
        availability=availability,
        support_level=level,
        can_draft_score=True,
        can_publish=level == LIVE_TESTED,
    )


def needs_definition(send: Send) -> bool:
    """Whether a product type with this send state waits for its own stored definition."""
    return send != "unguarded"


def awaits_definition(send: Send, has_definition: bool, *, dry_run: bool = False) -> bool:
    """Whether the Amazon definition guard refuses a send of this state (W3C-20, module
    docstring). `has_definition`: a stored LISTING definition of the type itself; `dry_run`:
    Amazon's VALIDATION_PREVIEW, which never lists anything."""
    if not needs_definition(send):
        return False
    if send == "guarded" and not dry_run:
        return True
    return not has_definition


def allowed_actions(
    send: Send, has_definition: bool, level: SupportLevel, *, enforce_level: bool = False
) -> frozenset[Action]:
    """What may be done with a listing of this send state, definition and support level
    (module docstring, W3C-19). `enforce_level` stays false until W3C-21 (off in prod)."""
    allowed: set[Action] = {"draft"}
    if not awaits_definition(send, has_definition):
        allowed |= {"check", "publish"}
    if enforce_level and level != LIVE_TESTED:
        allowed.discard("publish")
    return frozenset(allowed)
