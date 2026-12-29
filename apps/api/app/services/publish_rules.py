"""Pure publish rules (S21 T4; DATABASE.md :862, :875, :1390-1398; PLAN D1, D2; CP9). No I/O.

- `submission_key`: the marketplace idempotency key of one submission, hex sha256 over the tenant,
  listing, version, marketplace, attempt and payload digest (DATABASE.md:862). A transport retry
  reuses the row and so the key; a new attempt gets a new key.
- `choose_operation`: `patch` for a field retry (the failed paths), `update` once a version of the
  listing was accepted, else `create`.
- `report_retryable`: an ErrorReport may be retried as is (`retryable_condition`) only when its
  flag is set **and** every blocking item is retryable: the same rule as `ls_guard` (0008).
- `choose_justification` (CP9): `human_resolution` (a task linked to an issue of the previous
  attempt was applied after it resolved), else `retryable_condition`, else
  `marketplace_transition`, else None (409 DUPLICATE_SUBMISSION_BLOCKED). v1 never writes
  `changed_input`: an edit makes a new version, which starts at attempt 1.
- `publish_event` / `mode_for`: the listing event a publish request writes, from the listing's
  status and reason (None = not publishable), and the job mode (D2: a publish of a
  `failed/publish_partial` listing is a field retry, never a whole re-push, L12033).
- `adopted_patch_paths` (v2-5 W2-A T25; PLAN D6, CD15): the only paths an adopted listing (one
  Kuinn did not create) is ever sent: the listing text that differs between the published and
  the approved version, at adapter level. `blocks_adopted` says whether an approve-gate item still
  blocks such a listing (PLAN D8).
- `sku_rule`: what is done with one seller SKU, from the history of its sends and one marketplace
  read just before the send.
"""

from __future__ import annotations

import hashlib
import re
import unicodedata
import uuid
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Final, Literal

from mkos_schemas.enums import Severity
from mkos_schemas.listing import CanonicalListing

from app.adapters.base import submitted_fields

Operation = Literal["create", "update", "patch"]
Justification = Literal["retryable_condition", "marketplace_transition", "human_resolution"]
PublishEvent = Literal["publish", "retry_publish", "resume_publish"]
Mode = Literal["publish", "retry_fields", "resume"]
SkuStep = Literal["stop_exists", "whole", "changes", "whole_again", "stop_gone", "later"]

RETRY_REASONS: Final = frozenset({"publish_failed", "publish_partial", "marketplace_rejected"})
RESUME_REASON: Final = "marketplace_action_required"
RETRYABLE_OUTCOMES: Final = frozenset({"partially_accepted", "rejected"})


def submission_key(
    tenant_id: uuid.UUID,
    listing_id: uuid.UUID,
    version_id: uuid.UUID,
    marketplace: str,
    attempt: int,
    payload_sha256: bytes,
) -> str:
    if not 1 <= attempt <= 3 or isinstance(attempt, bool):
        raise ValueError("attempt must be 1..3")
    if len(payload_sha256) != 32:
        raise ValueError("payload_sha256 must be a 32-byte digest")
    raw = "|".join(
        (
            str(tenant_id),
            str(listing_id),
            str(version_id),
            marketplace,
            str(attempt),
            payload_sha256.hex(),
        )
    )
    return hashlib.sha256(raw.encode("ascii")).hexdigest()


def sku_rule(*, accepted: bool, shown: bool | None, adopted: bool = False) -> SkuStep:
    """The step for one seller SKU. `accepted`: the marketplace ever accepted it from Kuinn, by the
    history of sends (never by what the item reads today). `shown`: the marketplace has it now;
    None when the read failed or cannot be understood. `adopted`: the listing was brought in.

    - `stop_exists`: an item Kuinn did not make; nothing is sent.
    - `whole`: the first send of the whole item.
    - `changes`: only what changed.
    - `whole_again`: Kuinn's item is gone; the whole item, once a person who was told approved it.
    - `stop_gone`: a brought in item is gone; nothing is sent.
    - `later`: nothing is sent and the read is tried again.
    """
    if shown is None:
        return "later"
    if adopted:
        return "changes" if shown else "stop_gone"
    if accepted:
        return "changes" if shown else "whole_again"
    return "stop_exists" if shown else "whole"


def choose_operation(*, previously_accepted: bool, retry_paths: Sequence[str] = ()) -> Operation:
    if retry_paths:
        return "patch"
    return "update" if previously_accepted else "create"


def resends_failed_only(
    mode: Mode, last_operation: str | None, last_outcome: str | None, *, partly_applied: bool
) -> bool:
    """Whether the next attempt of a version sends only its failed fields, when it has any
    (invariant 10, L12033): a field retry, the attempt after a patch, and any attempt once the
    version is partly applied (`partly_applied`: an earlier attempt was partially accepted).
    `last_*`: the version's last attempt, None without one."""
    return (
        mode == "retry_fields"
        or last_operation == "patch"
        or partly_applied
        or last_outcome == "partially_accepted"
    )


def report_retryable(report: Mapping[str, Any] | None) -> bool:
    """The stored report's own flag and every blocking item retryable (0008 `ls_guard`)."""
    if not report or report.get("retryable") is not True:
        return False
    errors = report.get("errors")
    if not isinstance(errors, list):
        return False
    return all(
        item.get("retryable") is True
        for item in errors
        if isinstance(item, Mapping) and item.get("severity", Severity.ERROR.value) == "error"
    )


@dataclass(frozen=True, slots=True)
class PreviousAttempt:
    outcome: str
    error_report: Mapping[str, Any] | None
    resolved_at: datetime | None


def choose_justification(
    prev: PreviousAttempt, *, applied_task_after: bool, marketplace_changed_after: bool
) -> Justification | None:
    """CP9, for a previous attempt that is already resolved (a `pending` one is resolved first)."""
    if prev.resolved_at is None or prev.outcome not in {"error", *RETRYABLE_OUTCOMES}:
        return None
    if applied_task_after:
        return "human_resolution"
    if prev.outcome == "error":
        if prev.error_report is not None and prev.error_report.get("retryable") is True:
            return "retryable_condition"
    elif report_retryable(prev.error_report):
        return "retryable_condition"
    if marketplace_changed_after:
        return "marketplace_transition"
    return None


def publish_event(status: str, reason: str | None) -> PublishEvent | None:
    if status == "approved":
        return "publish"
    if status == "failed" and reason in RETRY_REASONS:
        return "retry_publish"
    if status == "blocked" and reason == RESUME_REASON:
        return "resume_publish"
    return None


def mode_for(status: str, reason: str | None) -> Mode:
    if status == "failed" and reason == "publish_partial":
        return "retry_fields"
    if status == "blocked" and reason == RESUME_REASON:
        return "resume"
    return "publish"


# ---- v2-5 W2-A: adopted listings (PLAN D6, D8; CODE-PLAN T24, T25, CD14, CD15) ----

TEXT_PATHS: Final = ("content.title", "content.bullets", "content.description")
KEYWORD_PATHS: Final = ("keywords.search_terms", "keywords.hidden_terms")
_TEXT_ROOTS: Final = ("content.", "keywords.", "attributes.")
_INDEX: Final = re.compile(r"\[[0-9]+\]$")


def _nfc(value: Any) -> Any:
    if isinstance(value, str):
        return unicodedata.normalize("NFC", value)
    if isinstance(value, list):
        return [_nfc(v) for v in value]
    return value


def _text_values(listing: CanonicalListing) -> dict[str, Any]:
    """The listing text an adopted PATCH may carry, by adapter-level path (bullets whole)."""
    values: dict[str, Any] = {
        "content.title": listing.content.title,
        "content.bullets": list(listing.content.bullets),
        "content.description": listing.content.description,
        "keywords.search_terms": list(listing.keywords.search_terms),
        "keywords.hidden_terms": list(listing.keywords.hidden_terms),
    }
    values.update({f"attributes.{k}": v for k, v in listing.attributes.items()})
    return {path: _nfc(value) for path, value in values.items()}


def adopted_patch_paths(
    published: CanonicalListing | None, approved: CanonicalListing
) -> tuple[str, ...]:
    """The sorted adapter-level paths whose text differs from `published` to `approved`.

    Paths are `content.title`, `content.description`, `content.bullets` (any bullet change, order
    or count is the whole path, as the adapter maps it), the keyword paths and `attributes.<k>`;
    the result is always inside `submitted_fields(approved)` minus images, so it never holds an
    image path, a `[n]` index, a `facts.*` path or a price. Strings compare after NFC. `published`
    None (no published version: never expected for an adopted listing) treats every text path as
    changed, the strictest gate. Pure.

    Provisional (CODE-PLAN T25 says both "a removed attribute gives its path" and "the result is
    inside `submitted_fields(approved)`"; the adapter's PATCH sends `replace` ops only, no
    `delete`): an attribute or keyword list the approved version removed is not in this diff;
    `adopted_removed_paths` names it and the approve and publish refuse it."""
    allowed = {f for f in submitted_fields(approved) if f.startswith(_TEXT_ROOTS)}
    after = _text_values(approved)
    before = {} if published is None else _text_values(published)
    changed = {
        path
        for path in allowed
        if path in after and (published is None or before.get(path) != after[path])
    }
    return tuple(sorted(changed))


ADOPTED_REMOVAL_MESSAGE: Final = (
    "The approved version removes text the marketplace still shows. An adopted listing is only "
    "sent changed text, so a removal cannot reach the marketplace: keep the text or change it."
)


def _blank(value: Any) -> bool:
    """None, a blank string or a list of only blank values (the adapters send none of them)."""
    if value is None:
        return True
    if isinstance(value, str):
        return not value.strip()
    if isinstance(value, list):
        return all(_blank(v) for v in value)
    return False


def adopted_removed_paths(
    published: CanonicalListing | None, approved: CanonicalListing
) -> tuple[str, ...]:
    """The sorted text paths `published` holds (not blank) that `approved` removes or blanks
    (review finding 2 of W2-A). An adopted PATCH sends `replace` ops only, never a `delete`, so
    such a path would stay on the marketplace while the ledger moved to a version without it:
    the approve and the publish refuse it (fail closed; a provisional choice until the owner
    rules on removals). `published` None -> (). Pure."""
    if published is None:
        return ()
    before, after = _text_values(published), _text_values(approved)
    return tuple(sorted(p for p, v in before.items() if not _blank(v) and _blank(after.get(p))))


def keep_published_text(
    published: CanonicalListing | None, generated: CanonicalListing
) -> CanonicalListing:
    """`generated` with every text path it removes or blanks (`adopted_removed_paths`) given back
    its `published` value. A generation of an adopted listing (a regenerate or a health fix)
    writes only what its agents returned, so text they left out (search terms, an imported
    attribute) would read as a removal the PATCH cannot send and the approve would refuse it
    with nothing the reviewer can do. The PATCH leaves that text on the marketplace, so the
    saved version keeps it. Text the generation changed is kept as generated. Pure."""
    removed = adopted_removed_paths(published, generated)
    if published is None or not removed:
        return generated
    content: dict[str, Any] = {}
    keywords: dict[str, Any] = {}
    attributes = dict(generated.attributes)
    for path in removed:
        root, _, key = path.partition(".")
        if root == "content":
            content[key] = getattr(published.content, key)
        elif root == "keywords":
            keywords[key] = list(getattr(published.keywords, key))
        else:
            attributes[key] = published.attributes[key]
    return generated.model_copy(
        update={
            "content": generated.content.model_copy(update=content),
            "keywords": generated.keywords.model_copy(update=keywords),
            "attributes": attributes,
        }
    )


RESEND: Final = "resend"
"""V2 week 2 T66: marks a version that is a copy of the last sent one, made to send chosen fields
again. The marks are in its `changed_paths`, so they can never change."""


def resend_marks(only: Mapping[str, Iterable[str]]) -> list[str]:
    """`only` (seller SKU -> field paths) as `changed_paths`. The SKU is last: it may hold `|`."""
    return sorted(f"{RESEND}|{path}|{sku}" for sku, paths in only.items() for path in set(paths))


def resend_only(changed_paths: Iterable[str] | None) -> dict[str, tuple[str, ...]]:
    """The only paths this version may send, by seller SKU; empty for any other version."""
    out: dict[str, set[str]] = {}
    for mark in changed_paths or ():
        if mark.startswith(f"{RESEND}|"):
            _, path, sku = mark.split("|", 2)
            out.setdefault(sku, set()).add(path)
    return {sku: tuple(sorted(paths)) for sku, paths in sorted(out.items())}


def resend_paths(changed_paths: Iterable[str] | None) -> frozenset[str]:
    """`resend_only`, whatever the SKU."""
    return frozenset(path for paths in resend_only(changed_paths).values() for path in paths)


def _base_path(field: str) -> str:
    return _INDEX.sub("", field)


def blocks_adopted(field: str, changed: frozenset[str]) -> bool:
    """D8 on an adopted listing: does an approve-gate item on `field` still block?

    - an image path (`images`, `images[n]`) or a seller fact (`facts.*`: price, MRP, origin,
      manufacturer) never blocks: neither is managed nor sent for an adopted listing (the plan
      default, CODE-PLAN T24: an item outside `changed` does not block);
    - a listing-text path blocks only when it is in `changed` (`content.bullets[2]` matches
      `content.bullets`); the two keyword lists are one marketplace value (Amazon
      `generic_keyword`, Flipkart `keywords`: the adapter's PATCH sends both when either
      changed), so a keyword item blocks when either list is in `changed`;
    - any other field (`listing`, `variants`) keeps blocking. Provisional, a deviation from the
      plan default: an item on the whole listing (e.g. `CATEGORY_NOT_MAPPED`) refuses the PATCH
      too, so approving past it would only fail the publish."""
    base = _base_path(field)
    if base == "images" or base.startswith("facts."):
        return False
    if base in KEYWORD_PATHS:
        return any(path in changed for path in KEYWORD_PATHS)
    if base.startswith(_TEXT_ROOTS):
        return base in changed
    return True
