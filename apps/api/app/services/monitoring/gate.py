"""The v2-4 gate rule (PLAN "Week 2 slice", D17; CODE-PLAN "one gate rule for every v2-4 caller").

Monitoring is on for a tenant only when `v2_feature_on("MONITORING_ENABLED", ...)` and
`v2_feature_on("LISTING_HEALTH_ENABLED", ...)` are both true. `monitoring_gate` also says which
switch stopped it, because the pass records `stopped=switch_off` or `stopped=health_off`
(AC2). Routes pass the principal's `tid`, the pass its job row's tenant. No setting is read here
except through `v2_feature_on`.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Final, Literal
from uuid import UUID

from app.core.flags import v2_feature_on, v2_pilot_tenants

if TYPE_CHECKING:
    from app.core.config import Settings

__all__ = [
    "HEALTH_OFF",
    "SWITCH_OFF",
    "GateStop",
    "monitoring_gate",
    "monitoring_on",
    "monitoring_possible",
]

SWITCH_OFF: Final = "switch_off"
HEALTH_OFF: Final = "health_off"
GateStop = Literal["switch_off", "health_off"]


def monitoring_gate(tenant_id: UUID, settings: Settings) -> GateStop | None:
    """None when monitoring is on for `tenant_id`; else the stop value. `MONITORING_ENABLED` is
    asked first, so a tenant with both off reads `switch_off`."""
    if not v2_feature_on("MONITORING_ENABLED", tenant_id, settings):
        return "switch_off"
    if not v2_feature_on("LISTING_HEALTH_ENABLED", tenant_id, settings):
        return "health_off"
    return None


def monitoring_on(tenant_id: UUID, settings: Settings) -> bool:
    """Is monitoring on for `tenant_id` (both switches)?"""
    return monitoring_gate(tenant_id, settings) is None


ANY_TENANT: Final = UUID(int=0)
"""A tenant id outside every pilot list: monitoring is on for it only when both switches are
`on`."""


def monitoring_possible(settings: Settings) -> bool:
    """Is monitoring on for at least one tenant? True when both switches are `on`, or when a
    `pilot` switch has a pilot tenant monitoring is on for. The daily scheduler asks this before
    any cross-tenant read, so with monitoring off everywhere it reads nothing."""
    return any(monitoring_on(t, settings) for t in (ANY_TENANT, *v2_pilot_tenants(settings)))
