"""The Inbox mirror of a scan (v2-3 T14, T15; AC9, AC10; D15, B2, B3, CD7, CD8, CD9; V2:379).

Only Critical and High issues of a manual or bulk scan of a Kuinn listing reach the Inbox, as
`listing_issues` rows with source `health`: Critical as `error`, High as `warning` (so the seller
can dismiss a High). Medium and Low stay on the health page; an imported listing, the creation
gate, a monitor or a fix-verify scan never mirrors, and neither does C01 (the marketplace status,
already shown by the status sync).

`plan_mirror` (pure) builds the rows:
- the check is the issue's first check id (sorted; trust guarantees one);
- the code: a backend-owned check's source item code (`FindingSet.items`), else `MIRROR_CODE`,
  else `HEALTH_CONTENT_WEAK`;
- the field (CD9): a backend-owned check's source item field, then the fix target, then the
  dimension's field; an engine-only check: the fix target, then the source item field, then the
  dimension's field;
- skipped when another source already has that `(field, code)` open (no Inbox double), or when
  the seller dismissed that key and it did not rise to Critical (CD7);
- the row is advisory: `retry_class` `ai_correct`, no `fix_action`, never auto-fixable, no
  `rule_id` or `marketplace_code` (B2, B3: never `classify`, so no auto-fix picks it up); its
  message is the check's name (the model's own words stay on the health page, L11);
- key `health|<field>|<code>|check:<id>`, the `source|field|code|` prefix `li_key_prefix` reads.

`apply_mirror` syncs the rows through `issues.sync_rows` (source `health`): a repeat opens
nothing, a cleaner scan closes what it no longer reports, and a severity change closes and
reopens. Every report field is read through `report_fields`.
"""

from __future__ import annotations

import uuid
from collections.abc import Collection, Mapping
from dataclasses import dataclass, field
from types import MappingProxyType
from typing import TYPE_CHECKING, Any, Final

from mkos_schemas.codes import ERROR_CODE_META, ErrorCode

from app.repositories.listing_issues import NewIssue
from app.services.listing_health import report_fields as rf
from app.services.listing_health.findings import BE_FINDING_CHECKS, FindingSet

if TYPE_CHECKING:
    from mkos_schemas.health import HealthReport

    from app.repositories.uow import TenantUnitOfWork

__all__ = [
    "DIMENSION_FIELD",
    "MIRROR_CODE",
    "MIRROR_REASONS",
    "MIRROR_SOURCE",
    "MirrorPlan",
    "apply_mirror",
    "plan_mirror",
]

MIRROR_SOURCE: Final = "health"
MIRROR_REASONS: Final = frozenset({"manual", "bulk"})
SEVERITY: Final = MappingProxyType({"critical": "error", "high": "warning"})
NOT_MIRRORED_CHECKS: Final = frozenset({"C01"})
MESSAGE_MAX: Final = 200
# the keys a scan's mirror owns (`mirror_key`); a fix's verify row is `...|fix:<id>` (v2-5)
CHECK_KEYS_LIKE: Final = f"{MIRROR_SOURCE}|%|check:%"
MIRROR_CODE: Final[Mapping[str, ErrorCode]] = MappingProxyType(
    {
        "T06": ErrorCode.UNSUPPORTED_CLAIM,
        "S07": ErrorCode.UNSUPPORTED_CLAIM,
        "A06": ErrorCode.CATEGORY_MISMATCH,
        "A05": ErrorCode.CROSS_FIELD_MISMATCH,
        "A04": ErrorCode.FACT_MISMATCH,
    }
)
DIMENSION_FIELD: Final[Mapping[str, str]] = MappingProxyType(
    {
        "T": "content.title",
        "S": "content.bullets",
        "A": "attributes",
        "K": "keywords.search_terms",
        "C": "listing",
    }
)
FALLBACK_CODE: Final = ErrorCode.HEALTH_CONTENT_WEAK


@dataclass(frozen=True, slots=True)
class MirrorPlan:
    """`applies`: this scan owns the listing's `health` rows (a sync runs, closing what it no
    longer reports); `rows` by dedupe key; `link`: each mirrored issue's key -> its dedupe key."""

    applies: bool
    rows: Mapping[str, NewIssue] = field(default_factory=dict)
    link: Mapping[str, str] = field(default_factory=dict)


def _code(check_id: str, found: FindingSet) -> ErrorCode:
    item = found.items.get(check_id) if check_id in BE_FINDING_CHECKS else None
    if item is not None:
        return item.error_code
    return MIRROR_CODE.get(check_id, FALLBACK_CODE)


def _field(check_id: str, fix_target: str | None, found: FindingSet) -> str:
    item = found.items.get(check_id)
    item_field = None if item is None else item.field
    order = (item_field, fix_target) if check_id in BE_FINDING_CHECKS else (fix_target, item_field)
    for candidate in order:
        if candidate:
            return candidate
    return DIMENSION_FIELD[check_id[0]]


def _error_class(code: ErrorCode) -> str:
    meta = ERROR_CODE_META.get(code)
    if meta is None or meta.error_class is None:
        return "unknown"
    return str(meta.error_class.value)


def mirror_key(field_path: str, code: ErrorCode, check_id: str) -> str:
    return f"{MIRROR_SOURCE}|{field_path}|{code.value}|check:{check_id}"


def plan_mirror(
    report: HealthReport,
    found: FindingSet,
    *,
    reason: str,
    kuinn: bool,
    mirror_target: bool,
    open_other: Collection[tuple[str, str]],
    dismissed: Collection[str],
    listing: Any,
    version_id: uuid.UUID | None,
    check_names: Mapping[str, str],
) -> MirrorPlan:
    """The Inbox rows of one trusted report (module docstring)."""
    if reason not in MIRROR_REASONS or not kuinn or not mirror_target:
        return MirrorPlan(applies=False)
    rows: dict[str, NewIssue] = {}
    link: dict[str, str] = {}
    for issue in rf.issues(report):
        level = SEVERITY.get(rf.severity(issue))
        if level is None:
            continue
        check_id = sorted(rf.check_ids(issue))[0]
        if check_id in NOT_MIRRORED_CHECKS:
            continue
        code = _code(check_id, found)
        path = _field(check_id, rf.fix_field(issue), found)
        if (path, code.value) in open_other:
            continue
        key = mirror_key(path, code, check_id)
        if key in dismissed and rf.severity(issue) != "critical":
            continue
        name = check_names.get(check_id) or f"Listing health check {check_id}"
        new = NewIssue(
            listing_id=listing.id,
            marketplace=listing.marketplace,
            source=MIRROR_SOURCE,
            field_path=path,
            error_code=code.value,
            error_class=_error_class(code),
            retry_class="ai_correct",
            severity=level,
            message=name[:MESSAGE_MAX],
            dedupe_key=key,
            listing_version_id=version_id,
            auto_fixable=False,
            fix_action=None,
            rule_id=None,
            marketplace_code=None,
        )
        held = rows.get(key)
        if held is None or (held.severity != "error" and level == "error"):
            rows[key] = new
        link[rf.issue_key(issue)] = key
    return MirrorPlan(applies=True, rows=MappingProxyType(rows), link=MappingProxyType(link))


async def apply_mirror(
    uow: TenantUnitOfWork, listing: Any, plan: MirrorPlan
) -> dict[str, uuid.UUID]:
    """Sync the planned rows (source `health`); the Inbox row id of each mirrored issue key."""
    from app.services.issues import sync_rows

    if not plan.applies:
        return {}
    # B7 (v2-5 CR5e): a scan closes only its own `check:` rows, never a fix's verify row
    _result, ids = await sync_rows(
        uow, listing, MIRROR_SOURCE, plan.rows, cause="revalidated", close_like=CHECK_KEYS_LIKE
    )
    return {issue_key: ids[key] for issue_key, key in plan.link.items() if key in ids}
