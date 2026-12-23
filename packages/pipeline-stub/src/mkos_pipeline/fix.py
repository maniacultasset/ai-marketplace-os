"""The stub `propose_fix` (v2-5 T4): deterministic, no clock, no I/O.

For each of the request's `target_fields` it rewrites the listing's value and returns one
`FixChange` (`before` is the request listing's value) and one `FixRequest`:

- `content.title`: the health markers `[weak-title]` and `[hard-gate]` removed and the
  whitespace collapsed; a title with no marker gets the fixed suffix " - stub fix" (added once).
  The report's suggested title is not used: it may state a claim the product's facts do not back;
- `content.bullets`, `content.bullets[<i>]`, `content.description`: the text with the fixed
  suffix " - stub fix" (added once), cut to the field's cap;
- `keywords.search_terms`, `keywords.hidden_terms`: repeats dropped (case-blind), order kept;
- `attributes.<key>`: the targeted issue's suggested value when one names the key, else as is.

A retry (`failed_rounds` is set) never repeats the refused text: each earlier round adds one
" again" to a rewritten title, bullet or description, before the fixed suffix when there is one.
Keywords and attributes have one answer and stay the same.

Title markers drive the backend's edge cases:

- `[fix-raise]`: raises `RuntimeError`;
- `[fix-off-target]`: one extra change on `content.description`, which is never a target;
- `[fix-noop]`: every `after` equals its `before`;
- `[fix-drop-claim]`: the word "cotton" is removed from each targeted bullet (a dropped claim).

One run record: agent `health`, trigger `correct`, prompt `health/fix-stub`, cost 0, its id
derived from the request id. `LAST_FIX_REQUEST` keeps the last request for tests.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime
from typing import Final

from mkos_schemas.agent import AgentRunRecord
from mkos_schemas.health import (
    FixChange,
    FixConstraints,
    FixRequest,
    HealthIssue,
    ProposeFixRequest,
    ProposeFixResult,
)
from mkos_schemas.jobs import ModelCredentials
from mkos_schemas.listing import CanonicalListing

PROMPT_VERSION: Final = "health/fix-stub"
SUFFIX: Final = " - stub fix"
RETRY: Final = " again"  # once per failed round; a word, so no number the facts do not back
TITLE_MARKERS: Final = ("[weak-title]", "[hard-gate]")
OFF_TARGET: Final = "content.description"
NAMESPACE: Final = uuid.UUID("5f0b6a52-6f7e-4f39-9d55-0d1f7c2b9a10")
# No clock: the backend stamps the record's times from the job (`stamp_health_record`).
STAMP: Final = datetime(2026, 1, 1, tzinfo=UTC)
CAPS: Final = {"content.title": 500, "content.description": 5_000, "content.bullets": 1_000}
MAX_REQUIRED_CHANGES: Final = 10
MAX_CHANGE_TEXT: Final = 300
_BULLETS: Final = "content.bullets["

LAST_FIX_REQUEST: ProposeFixRequest | None = None


def _bullet_index(path: str) -> int | None:
    """`content.bullets[<i>]` -> i (no regex: the stub's purity allowlist has no `re`)."""
    if not (path.startswith(_BULLETS) and path.endswith("]")):
        return None
    digits = path[len(_BULLETS) : -1]
    return int(digits) if digits.isdigit() and len(digits) <= 3 else None


def _collapse(text: str) -> str:
    return " ".join(text.split())


def _drop_cotton(text: str) -> str:
    return " ".join(w for w in text.split() if w.strip(".,;:!?").casefold() != "cotton")


def _value(listing: CanonicalListing, path: str) -> object:
    content, keywords = listing.content, listing.keywords
    if path == "content.title":
        return content.title
    if path == "content.description":
        return content.description
    if path == "content.bullets":
        return list(content.bullets)
    index = _bullet_index(path)
    if index is not None:
        return content.bullets[index] if index < len(content.bullets) else None
    if path == "keywords.search_terms":
        return list(keywords.search_terms)
    if path == "keywords.hidden_terms":
        return list(keywords.hidden_terms)
    if path.startswith("attributes."):
        value = listing.attributes.get(path.split(".", 1)[1])
        return list(value) if isinstance(value, list | tuple) else value
    return None


def _suggested(issues: list[HealthIssue], path: str) -> str | None:
    for issue in issues:
        if issue.fix is not None and issue.fix.target == path and issue.fix.suggested_value:
            return issue.fix.suggested_value
    return None


def _text(value: str, cap: int, *, drop_claim: bool) -> str:
    text = _collapse(_drop_cotton(value) if drop_claim else value)
    if not text.endswith(SUFFIX):
        text = (
            (text[: cap - len(SUFFIX)] + SUFFIX) if len(text) + len(SUFFIX) > cap else text + SUFFIX
        )
    return text[:cap]


def _retried(text: str, cap: int, rounds: int) -> str:
    """`text` with one RETRY per failed round, still ending with SUFFIX when it did."""
    if rounds == 0:
        return text
    tail = SUFFIX if text.endswith(SUFFIX) else ""
    body = text[: len(text) - len(tail)]
    tail = RETRY * rounds + tail
    return body[: cap - len(tail)] + tail


def _title(value: str) -> str:
    text = value
    for marker in TITLE_MARKERS:
        text = text.replace(marker, " ")
    text = _collapse(text)
    if text == _collapse(value):
        return _text(value, CAPS["content.title"], drop_claim=False)
    return text[: CAPS["content.title"]]


def _dedupe(terms: list[str]) -> list[str]:
    seen: set[str] = set()
    out: list[str] = []
    for term in terms:
        key = term.strip().casefold()
        if key not in seen:
            seen.add(key)
            out.append(term)
    return out


def _retry(path: str, after: object, rounds: int) -> object:
    if path == "content.bullets" and isinstance(after, list):
        return [_retried(str(b), CAPS[path], rounds) for b in after]
    cap = CAPS["content.bullets"] if _bullet_index(path) is not None else CAPS.get(path)
    return _retried(after, cap, rounds) if cap is not None and isinstance(after, str) else after


def _rewrite(path: str, before: object, issues: list[HealthIssue], drop_claim: bool) -> object:
    if path == "content.title" and isinstance(before, str):
        return _title(before)
    if path == "content.description" and isinstance(before, str):
        return _text(before, CAPS[path], drop_claim=False)
    if path == "content.bullets" and isinstance(before, list):
        cap = CAPS["content.bullets"]
        return [_text(str(b), cap, drop_claim=drop_claim) for b in before]
    if _bullet_index(path) is not None and isinstance(before, str):
        return _text(before, CAPS["content.bullets"], drop_claim=drop_claim)
    if path.startswith("keywords.") and isinstance(before, list):
        return _dedupe([str(t) for t in before])
    if path.startswith("attributes."):
        suggested = _suggested(issues, path)
        return suggested if suggested is not None else before
    return before


def _score(request: ProposeFixRequest) -> int:
    score = request.report.content_quality.score
    return 0 if score is None else max(0, min(100, int(score)))


def _record(request: ProposeFixRequest) -> AgentRunRecord:
    return AgentRunRecord(
        id=uuid.uuid5(NAMESPACE, request.request_id),
        tenant_id=request.tenant_id,
        listing_id=request.listing.listing_id,
        request_id=request.request_id,
        agent_name="health",
        trigger="correct",
        model_used="stub",
        prompt_version=PROMPT_VERSION,
        status="completed",
        started_at=STAMP,
        created_at=STAMP,
    )


async def propose_fix(
    request: ProposeFixRequest, credentials: ModelCredentials
) -> ProposeFixResult:
    """Rewrite the request's target fields (see the module docstring)."""
    global LAST_FIX_REQUEST
    LAST_FIX_REQUEST = request
    title = request.listing.content.title
    if "[fix-raise]" in title:
        raise RuntimeError("stub propose_fix raised on purpose")
    noop = "[fix-noop]" in title
    drop_claim = "[fix-drop-claim]" in title
    named = set(request.issue_keys)
    issues = [i for i in request.report.issues if i.issue_key in named]
    recommendations = [i.recommendation[:MAX_CHANGE_TEXT] for i in issues][:MAX_REQUIRED_CHANGES]
    changes: list[FixChange] = []
    fix_requests: list[FixRequest] = []
    for path in request.target_fields:
        before = _value(request.listing, path)
        after = before if noop else _rewrite(path, before, issues, drop_claim)
        if not noop:
            after = _retry(path, after, len(request.failed_rounds))
        if after is None:
            continue
        changes.append(
            FixChange.model_validate({"field_path": path, "before": before, "after": after})
        )
        fix_requests.append(
            FixRequest(
                target=path,
                current_score=_score(request),
                required_changes=recommendations or ["Improve this field"],
                constraints=FixConstraints(marketplace_compliance=True, no_unsupported_claims=True),
                issue_keys=sorted(named),
            )
        )
    if "[fix-off-target]" in title and OFF_TARGET not in request.target_fields:
        before = request.listing.content.description
        changes.append(FixChange(field_path=OFF_TARGET, before=before, after=before + SUFFIX))
    return ProposeFixResult(
        fix_requests=fix_requests[:10], changes=changes[:10], agent_runs=[_record(request)]
    )
