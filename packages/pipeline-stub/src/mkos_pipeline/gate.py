"""The stub `creation_gate_plan` (M5-01): pure and deterministic.

The engine names the draft fields that fail the creation gate. The stub names only the issues its
own title markers raise (`mkos_pipeline.health`: `[weak-title]`, `[hard-gate]`), so an ordinary
stub draft is never rewritten. `attempt` counts from 0; none is left at `max_attempts`.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Final

from mkos_schemas.health import HealthReport

MAX_GATE_ATTEMPTS: Final = 2
TITLE: Final = "content.title"
MARKED: Final = (":weak_title", ":hard_gate")


@dataclass(frozen=True, slots=True)
class GatePlan:
    target_fields: tuple[str, ...]
    issue_keys: tuple[str, ...]
    should_regenerate: bool


def creation_gate_plan(
    report: HealthReport, *, attempt: int, max_attempts: int = MAX_GATE_ATTEMPTS
) -> GatePlan:
    """Whether the draft's failing fields are worth a rewrite, and which ones."""
    keys = tuple(
        i.issue_key
        for i in report.issues
        if i.check_ids[0].startswith("T") and i.issue_key.endswith(MARKED)
    )
    if attempt >= max_attempts or not keys:
        return GatePlan((), (), False)
    return GatePlan((TITLE,), keys, True)
