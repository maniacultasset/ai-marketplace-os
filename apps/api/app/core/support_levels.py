"""W3C-17: the launch matrix's category availability and marketplace support levels as runtime
data.

`core/data/support_levels.json` is a copy of `docs/v2/launch-matrix.json` (16 categories x 5
marketplaces) without the notes: `docs/` is not in the image, so the app reads this file. Its
values are identical to the matrix (a parity test, `tests/meta/test_launch_matrix.py`); Lakshya
and founder A3 own them, and a change is made in the matrix (with its evidence) and copied here.
Nothing writes it at runtime.

Each cell keeps the matrix's own `unknown` (nothing known yet); `availability` is the contract's
`CategoryAvailability` or `unknown`, a support cell the contract's `SupportLevel` or `unknown`.
The resolver (`category_support`) reads `unknown` as nothing claimed.

`support_levels()` reads and validates the file once; `parse(data)` validates any table (a
fixture in tests); `cell(table, category)` is a category's row, or None.

Stdlib, pydantic and the contract only.
"""

from __future__ import annotations

import json
import re
from collections.abc import Mapping
from functools import lru_cache
from pathlib import Path
from types import MappingProxyType
from typing import Any, Final, Literal

from mkos_schemas.enums import Marketplace
from mkos_schemas.marketplace_config import CategoryAvailability, SupportLevel
from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    field_serializer,
    field_validator,
    model_validator,
)

__all__ = [
    "SUPPORT_LEVELS_PATH",
    "UNKNOWN",
    "CategoryLevels",
    "SupportTable",
    "cell",
    "load_file",
    "parse",
    "support_levels",
]

SUPPORT_LEVELS_PATH: Final = Path(__file__).resolve().parent / "data" / "support_levels.json"
UNKNOWN: Final = "unknown"
SLUG: Final = re.compile(r"^[a-z0-9_]{2,64}$")
MARKETPLACES: Final = tuple(m.value for m in Marketplace)

Availability = CategoryAvailability | Literal["unknown"]
Level = SupportLevel | Literal["unknown"]


class _Frozen(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid", strict=True)


class CategoryLevels(_Frozen):
    id: str
    availability: Availability
    support: Mapping[str, Level]

    @field_validator("id")
    @classmethod
    def _id(cls, value: str) -> str:
        if not SLUG.fullmatch(value):
            raise ValueError(f"category id {value!r} must match {SLUG.pattern}")
        return value

    @field_validator("support")
    @classmethod
    def _support(cls, support: Mapping[str, Level]) -> Mapping[str, Level]:
        if tuple(support) != MARKETPLACES:
            raise ValueError(f"support must name {MARKETPLACES} in that order")
        return MappingProxyType(dict(support))

    @field_serializer("support")
    def _dump(self, support: Mapping[str, Level]) -> dict[str, Level]:
        return dict(support)


class SupportTable(_Frozen):
    version: int = Field(ge=1)
    source: str
    as_of: str
    marketplaces: tuple[str, ...]
    categories: tuple[CategoryLevels, ...] = Field(min_length=1)

    @model_validator(mode="after")
    def _whole(self) -> SupportTable:
        if self.marketplaces != MARKETPLACES:
            raise ValueError(f"marketplaces must be {MARKETPLACES}")
        ids = [c.id for c in self.categories]
        repeats = sorted({i for i in ids if ids.count(i) > 1})
        if repeats:
            raise ValueError(f"category ids repeat: {repeats}")
        return self


def _no_constant(token: str) -> Any:
    raise ValueError(f"{token} is not allowed in the support levels")


def _no_repeats(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    keys = [k for k, _ in pairs]
    repeats = sorted({k for k in keys if keys.count(k) > 1})
    if repeats:
        raise ValueError(f"repeated key in the support levels: {repeats}")
    return dict(pairs)


def parse(data: Any) -> SupportTable:
    """A validated table; a bad one raises `ValueError` (pydantic's, naming the rule)."""
    return SupportTable.model_validate_json(json.dumps(data, allow_nan=False))


def load_file(path: Path) -> SupportTable:
    """Read and validate a table file (NaN tokens and repeated keys are refused)."""
    data = json.loads(
        path.read_text(encoding="utf-8"),
        parse_constant=_no_constant,
        object_pairs_hook=_no_repeats,
    )
    return parse(data)


@lru_cache(maxsize=1)
def support_levels() -> SupportTable:
    """The shipped table, read once from `SUPPORT_LEVELS_PATH`."""
    return load_file(SUPPORT_LEVELS_PATH)


def cell(table: SupportTable, category: str | None) -> CategoryLevels | None:
    """The category's row, or None for an unknown or empty slug."""
    return next((c for c in table.categories if c.id == category), None) if category else None
