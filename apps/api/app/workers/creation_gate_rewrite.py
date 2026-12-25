"""The rewrite rules of the creation gate (M5-01, `CREATION_GATE_MODE=fix`). Pure: no I/O; the
round itself is `creation_gate._rewrite`.

- `fix_request`: the engine names the issues that fail the gate (`health_seam.gate_issue_keys`) and
  `fix_routes.plan_fix`, the plan of Fix with Kuinn, gives the fields: never a locked path, a
  product fact, or text that states a critical fact the product lacks.
- `settled`: the answer merged on the draft's own fields only, then finished and judged as the
  generation did its draft (`Rewrite.settle`). Refused when it changes nothing, is over a field's
  limit, breaks a rule, states an unbacked claim or would give the draft another status.
- `proved`: the second score resolves or improves every targeted issue with no regression
  (`fix_checks`), and the marketplace check reads as it did.

A refusal is a `Refusal`; None means the rewrite stands. `proved` also says why, by check and
issue key and never with listing text: it goes to the log and the job's internal result.
"""

from __future__ import annotations

from collections.abc import Callable, Sequence
from dataclasses import dataclass
from typing import Final, Literal
from uuid import UUID

from mkos_schemas.errors import ErrorReport
from mkos_schemas.health import (
    CheckDef,
    HealthReport,
    ProposeFixRequest,
    ProposeFixResult,
)
from mkos_schemas.jobs import CategoryTemplate
from mkos_schemas.listing import CanonicalListing

from app.core.resolved_facts import ProductFacts, for_prompt, for_rules
from app.services.generation_result import Move
from app.services.listing_health import fix_checks as fc
from app.services.listing_health import report_fields as rf
from app.services.listing_health.findings import FindingSet
from app.services.listing_health.fix_apply import apply_changes, changed_paths
from app.services.listing_health.fix_routes import backed_keys, plan_fix, unbacked_claims
from app.services.listing_health.fix_trust import value_at

MARKET_CHECK: Final = "C05"

Refusal = Literal["no_target", "no_change", "over_limit", "rules", "status", "regressed"]


@dataclass(frozen=True, slots=True)
class Rewrite:
    """What a rewrite of the draft may touch and is judged on. `facts`: the product's, as the save
    will leave them. `settle`: the generation's own finish of a listing, with its rules report and
    the status it would get; `move` is the draft's."""

    locked: tuple[str, ...]
    critical: frozenset[str]
    facts: ProductFacts
    template: CategoryTemplate | None
    move: Move
    settle: Callable[[CanonicalListing], tuple[CanonicalListing, ErrorReport, Move]]


@dataclass(frozen=True, slots=True)
class Settled:
    """A rewritten draft with its own rules report and the paths that changed."""

    listing: CanonicalListing
    report: ErrorReport
    paths: tuple[str, ...]


def _claims(rules: Rewrite, listing: CanonicalListing) -> Callable[[str], str | None]:
    specs = {} if rules.template is None else rules.template.specs
    vocabulary = {
        key: tuple(specs[key].allowed_values or ())
        for key in sorted(rules.critical)
        if key in specs
    }
    return unbacked_claims(
        lambda path: value_at(listing, path),
        vocabulary,
        backed_keys(for_rules(rules.facts)),
        fields=rules.critical,
    )


def fix_request(
    rules: Rewrite,
    draft: CanonicalListing,
    report: HealthReport,
    issue_keys: Sequence[str],
    *,
    request_id: str,
    tenant_id: UUID,
) -> ProposeFixRequest | None:
    """The one `propose_fix` request of the round, or None when no field may be rewritten."""
    plan = plan_fix(
        report,
        issue_keys,
        locked=rules.locked,
        factual=dict.fromkeys(rules.critical, True),
        unbacked_critical=_claims(rules, draft),
    )
    if not plan.targets:
        return None
    return ProposeFixRequest(
        request_id=request_id,
        tenant_id=tenant_id,
        listing=draft,
        product=for_prompt(rules.facts),
        report=report,
        issue_keys=list(plan.issue_keys),
        target_fields=list(plan.targets),
        locked_paths=list(rules.locked),
        checks_version=rf.checks_version(report),
    )


def settled(rules: Rewrite, draft: CanonicalListing, answer: ProposeFixResult) -> Settled | Refusal:
    try:
        merged = apply_changes(draft, answer.changes, rules.locked)
    except ValueError:  # a pydantic ValidationError is a ValueError
        return "over_limit"
    listing, report, move = rules.settle(merged)
    paths = changed_paths(draft, listing, [c.field_path for c in answer.changes])
    if not paths:
        return "no_change"
    if move != rules.move:
        return "status"
    checked = fc.deterministic_check(
        report,
        paths,
        critical=rules.critical,
        claim_before=_claims(rules, draft),
        claim_after=_claims(rules, listing),
    )
    return Settled(listing, report, paths) if checked.outcome == "passed" else "rules"


def _market(found: FindingSet) -> list[tuple[str, str | None]]:
    return [(f.result, f.status) for f in found.findings if f.check_id == MARKET_CHECK]


def proved(
    request: ProposeFixRequest,
    paths: Sequence[str],
    checks: Sequence[CheckDef],
    *,
    before: tuple[HealthReport, FindingSet],
    after: tuple[HealthReport, FindingSet],
) -> tuple[Refusal, tuple[str, ...]] | None:
    """`before` and `after`: each score with the backend findings it was given."""
    if _market(before[1]) != _market(after[1]):  # the save's own check could change the status
        return "status", ()
    judges = {c.check_id: tuple(c.required_inputs) for c in checks if c.check_type == "judge"}
    verdicts = (
        fc.rescore_check(before[0], after[0], request.issue_keys),
        fc.regression_check(
            before[0], after[0], request.issue_keys, paths, request.target_fields, judges
        ),
    )
    if all(v.outcome == "passed" for v in verdicts):
        return None
    return "regressed", tuple(reason for v in verdicts for reason in v.reasons)
