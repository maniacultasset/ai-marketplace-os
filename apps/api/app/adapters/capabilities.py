"""The adapter contract's `capabilities()` (Week 1 item 6; DOC 2.11, :335; design 2.7).

Pure: `mkos_schemas` and the stdlib only, no database and no network. The matrix is read
through a `CapabilitySource` port, which `app.repositories.capabilities.CapabilityRepository`
satisfies as it is (its `current(marketplace)`), so `app.adapters.base` never imports a
repository (`pure-mapping-no-io` forbids sqlalchemy below `app.adapters.registry`).

- `CapabilityMatrix`: one marketplace's current cells. A capability with no current row reads as
  `unsupported` with access `no` (fail closed, DOC:335). A cell is `usable` when its access is
  `yes` and its status is anything but `unsupported`.
- `CHECK_CAPABILITIES`: what each marketplace-observed check needs (C01 the listing read, C02 the
  issues read, C04 catalog search (DOC:241; "category and brand approval in place" needs a
  restrictions read that no scan makes, so a usable cell still leaves C04 `no_data`), C05 a schema
  source, K06 a backend search terms field).
- `unsupported_checks(matrix, check_ids)`: check id -> the reason text of each named check whose
  capability is not usable, so the scan sends it as `no_data` with that reason.

The matrix gates V2 Listing Health only. It never gates a V1 path: publish, create, update and
status sync never read it (`test_capabilities_never_gate_v1` walks their imports), and no cell
decides whether Kuinn may publish (Amazon `write` is seeded `api_validated`).
"""

from __future__ import annotations

from collections.abc import Collection, Mapping
from dataclasses import dataclass, field
from types import MappingProxyType
from typing import Final, Protocol, get_args

from mkos_schemas.enums import Marketplace
from mkos_schemas.marketplace_config import Capability, CapabilityRow, SupportLevel

__all__ = [
    "CAPABILITIES",
    "CHECK_CAPABILITIES",
    "CapabilityMatrix",
    "CapabilitySource",
    "read_capabilities",
    "unsupported_checks",
    "unsupported_reason",
]

CAPABILITIES: Final[tuple[Capability, ...]] = get_args(Capability)
UNSUPPORTED: Final[SupportLevel] = "unsupported"
CHECK_CAPABILITIES: Final[Mapping[str, tuple[Capability, ...]]] = MappingProxyType(
    {
        "C01": ("read_listing",),
        "C02": ("read_issues",),
        "C04": ("catalog_search",),  # DOC:241; not measured yet (no scan reads restrictions)
        "C05": ("schema_source",),
        "K06": ("search_terms_field",),
    }
)
_LABELS: Final[Mapping[str, str]] = MappingProxyType(
    {
        "read_listing": "reading the live listing",
        "read_issues": "reading marketplace issues",
        "read_offer": "reading the price and offer",
        "write": "writing listings",
        "validate_dry_run": "a validation dry run",
        "schema_source": "a product schema source",
        "search_terms_field": "a backend search terms field",
        "catalog_search": "catalog search",
        "reports": "listing reports",
    }
)


class CapabilitySource(Protocol):
    """The current capability rows of one marketplace (`CapabilityRepository.current`)."""

    async def current(self, marketplace: str) -> Mapping[str, CapabilityRow]: ...


@dataclass(frozen=True)
class CapabilityMatrix:
    marketplace: Marketplace
    rows: Mapping[str, CapabilityRow] = field(default_factory=lambda: MappingProxyType({}))

    def __post_init__(self) -> None:
        known = {k: v for k, v in self.rows.items() if k in CAPABILITIES and k == v.capability}
        object.__setattr__(self, "rows", MappingProxyType(known))

    def support(self, capability: Capability) -> SupportLevel:
        """The cell's status; `unsupported` when the cell is missing."""
        row = self.rows.get(capability)
        return UNSUPPORTED if row is None else row.status

    def usable(self, capability: Capability) -> bool:
        row = self.rows.get(capability)
        return row is not None and row.access == "yes" and row.status != UNSUPPORTED

    def missing(self, capabilities: Collection[Capability]) -> tuple[Capability, ...]:
        """The named capabilities that are not usable, in matrix order."""
        return tuple(c for c in CAPABILITIES if c in capabilities and not self.usable(c))


async def read_capabilities(
    source: CapabilitySource, marketplace: Marketplace | str
) -> CapabilityMatrix:
    market = Marketplace(marketplace)
    return CapabilityMatrix(market, dict(await source.current(market.value)))


def unsupported_reason(matrix: CapabilityMatrix, capability: Capability) -> str:
    """The plain reason a check that needs `capability` is not measured."""
    name = matrix.marketplace.value.capitalize()
    row = matrix.rows.get(capability)
    if row is not None and row.access == "role_pending":
        why = "the access is still pending"
    else:
        why = "it is not supported yet"
    return f"Not measured: {name} {_LABELS[capability]} is not available ({why})"


def unsupported_checks(matrix: CapabilityMatrix, check_ids: Collection[str]) -> dict[str, str]:
    """check id -> reason for each named check whose capability is not usable (sorted)."""
    out: dict[str, str] = {}
    for check_id in sorted(set(check_ids)):
        missing = matrix.missing(CHECK_CAPABILITIES.get(check_id, ()))
        if missing:
            out[check_id] = unsupported_reason(matrix, missing[0])
    return out
