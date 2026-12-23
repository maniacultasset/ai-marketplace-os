"""The Inbox mirror of a scan (v2-3 T14, T15; AC9, AC10; D15, B2, B3, CD7, CD8, CD9; V2:379).

Only Critical and High issues of a manual or bulk scan of a Kuinn listing reach the Inbox, as
`listing_issues` rows with source `health`: Critical as `error`, High as `warning` (so the seller
can dismiss a High). Medium and Low stay on the health page; an imported listing, the creation
gate, a monitor or a fix-verify scan never mirrors, and neither does C01 (the marketplace status,
already shown by the status sync).

`plan_mirror` (pure) builds the rows:
- the check is the issue's first check id (sorted; trust guarantees one);
- the code: a backend-owned check's source item code (`FindingSet.items`), else `MIRROR_CODE`,
  else `HEALTH_CONTENT_WEAK`. C02 (the marketplace's own issues) has no source item: it is
  `MARKETPLACE_UNKNOWN_ERROR` with `retry_class` `user_action`;
- the field (CD9): a backend-owned check's source item field, then the fix target, then the
  dimension's field; an engine-only check: the fix target, then the source item field, then the
  dimension's field;
- skipped when another source already has that `(field, code)` open (no Inbox double), or when
  the seller dismissed that key and it did not rise to Critical (CD7);
- C02 has its own skip instead: when the marketplace's own rows are already open
  (`marketplace_open`, the severities of the live adapter rows). They carry their own field and
  code, so the `(field, code)` skip would miss them. An open warning does not hide a Critical
  C02. The order matters, as for that skip: when the status sync opens its row after the scan,
  both rows stay open until the next scan;
- the row is advisory: `retry_class` `ai_correct` (C02: `user_action`), no `fix_action`, never
  auto-fixable, no `rule_id` or `marketplace_code` (B2, B3: never `classify`, so no auto-fix
  picks it up); its message is the check's fixed action sentence (`CHECK_ACTION`): never the
  check's name, which reads as a pass, and never the model's own words, which stay on the health
  page (L11, DV8);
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
    "CHECK_ACTION",
    "DEFAULT_ACTION",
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
# the keys a scan's mirror owns (`mirror_key`); a fix's verify row is `...|fix:<id>` (v2-5)
CHECK_KEYS_LIKE: Final = f"{MIRROR_SOURCE}|%|check:%"
MIRROR_CODE: Final[Mapping[str, ErrorCode]] = MappingProxyType(
    {
        "T06": ErrorCode.UNSUPPORTED_CLAIM,
        "S07": ErrorCode.UNSUPPORTED_CLAIM,
        "A06": ErrorCode.CATEGORY_MISMATCH,
        "A05": ErrorCode.CROSS_FIELD_MISMATCH,
        "A04": ErrorCode.FACT_MISMATCH,
        "C02": ErrorCode.MARKETPLACE_UNKNOWN_ERROR,
    }
)
# what the seller does about the check, true for a failed check and for a weak one. Every check of
# `evaluation_checks.json` that can be mirrored has a line (a unit test pins it).
CHECK_ACTION: Final[Mapping[str, str]] = MappingProxyType(
    {
        "T01": "Say clearly in the title what the product is.",
        "T02": "Put the main search word near the start of the title.",
        "T03": "Add key product details to the title, such as material, fit and colour.",
        "T04": "Use the words shoppers search for in the title.",
        "T05": "Rewrite the title so it is easy to read.",
        "T06": "Check the title. Remove anything your product facts do not support.",
        "T07": "Check the length of the title. Keep it within the recommended length.",
        "T08": "Remove repeated words from the title. Say what makes this product different.",
        "S01": "Say in the description what the product is and who it is for.",
        "S02": "Add the product details that matter for this category to the description.",
        "S03": "Explain in the description how the features help the buyer.",
        "S04": "Answer common buyer questions in the description, such as when to use the product.",
        "S05": "Make the description easier to read, with short and clear points.",
        "S06": "Use search words naturally in the description. Do not repeat them too often.",
        "S07": "Make the description match your product facts, the title and the product details.",
        "A01": "Fill in the required product details.",
        "A02": "Fill in the recommended product details.",
        "A03": "Check the product details. Use only values and formats the marketplace allows.",
        "A04": "Correct the product details that do not match your product facts.",
        "A05": "Make the title, the description and the product details agree with each other.",
        "A06": "Check the category and product type. Change them if they are wrong.",
        "A07": "Check the size and colour options. Fix any that are wrong or repeated.",
        "A08": "Check the product barcode. Add a valid barcode or a barcode exemption.",
        "K01": "Add the main search words for this product to the title and bullets.",
        "K02": "Add more search words to the listing, such as material, fit and style.",
        "K03": "Describe the product with the words shoppers use on the marketplace.",
        "K04": "Remove search words that belong to a different product.",
        "K05": "Remove search words that are repeated too often.",
        "K06": "Improve the backend search terms with useful words the listing does not use yet.",
        "C02": "The marketplace reports a problem with this listing. Check it and fix it.",
        "C03": "Fix the part of the listing that breaks a rule, such as its length or a banned word.",
        "C04": "Check that you have approval to sell this category and brand.",
        "C05": "Fix the product details that do not meet the marketplace's requirements.",
    }
)
# a check a later definition set adds before it has a line here
DEFAULT_ACTION: Final = "Open the health page of this listing to see what to fix."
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
MARKETPLACE_ISSUES_CHECK: Final = "C02"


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
    marketplace_open: Collection[str] = (),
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
        if check_id == MARKETPLACE_ISSUES_CHECK:  # said already, at least as severely
            held_elsewhere = "error" in marketplace_open or level in marketplace_open
        else:
            held_elsewhere = (path, code.value) in open_other
        if held_elsewhere:
            continue
        key = mirror_key(path, code, check_id)
        if key in dismissed and rf.severity(issue) != "critical":
            continue
        new = NewIssue(
            listing_id=listing.id,
            marketplace=listing.marketplace,
            source=MIRROR_SOURCE,
            field_path=path,
            error_code=code.value,
            error_class=_error_class(code),
            retry_class="user_action" if check_id == MARKETPLACE_ISSUES_CHECK else "ai_correct",
            severity=level,
            message=CHECK_ACTION.get(check_id, DEFAULT_ACTION),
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
