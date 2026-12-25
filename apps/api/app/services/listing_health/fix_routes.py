"""How a health issue is fixed (v2-5 T7, T8; PLAN D10, D11, D22). Pure: no I/O, no clock.

- `FIX_ROUTES`: every registry check id (TL 2.3: T01-T08, S01-S07, K01-K06, A01-A08, C01-C05) to
  the V1 fix route it takes. Title, structure and keyword checks are rewritten by the AI on their
  field only (`AI_FIELD`); a missing or unclear attribute is asked of the seller (`ASK`, with the
  `missing_fact` question where the fact is known); A03 and the compliance checks are never fixed
  here (`None`). The V1 auto-fix table (`auto_fix.policy.POLICY`) is read for its types only and
  never changed.
- `CHECK_TARGETS`: the fields a check's issue rewrites when the issue names no fix field. K06 is
  the backend keywords: both keyword lists feed the one marketplace value (CODE-PLAN B9).
- `route_issue`: an issue's route is the strictest of its checks' (`None` > `ASK` > `AI_FIELD`;
  an unknown check id is `None`), and never a rewrite when the report leaves a wrong fact to the
  seller (root cause `wrong_fact`, `effort` above 1). Engine 0.13.0 reports T06 with S07 so
  ("Confirm the fact with the seller"), though each check alone is a rewrite. An engine that gives
  that issue effort 1 has it rewritten again (`docs/runbooks/ENGINE-PIN.md`). The effort of any
  other issue is not read: 0.13.0 gives a group one fixed effort, also when the product holds the
  facts and only the copy leaves them out (S02 with T03).
- `plan_fix`: which issues a fix request covers and the fields it rewrites (T8).

Every issue field is read through `report_fields`.
"""

from __future__ import annotations

from collections.abc import Callable, Collection, Mapping, Sequence
from dataclasses import dataclass
from typing import Final

from mkos_schemas.health import HealthIssue, HealthReport
from mkos_schemas.jobs import MAX_TARGET_FIELDS

from app.services.auto_fix.policy import MISSING_FACT, Route, Routing
from app.services.auto_fix.policy import fact_key as policy_fact_key
from app.services.listing_health import report_fields as rf
from app.services.resolution.merge import mergeable
from app.services.sections import covered

__all__ = [
    "CHECK_TARGETS",
    "FIX_ROUTES",
    "FIX_SKIP_REASONS",
    "FixPlan",
    "PlannedAsk",
    "PlannedSkip",
    "backed_keys",
    "plan_fix",
    "route_issue",
    "unbacked_claims",
]

FIX_SKIP_REASONS: Final = ("locked", "not_fixable", "below_threshold", "over_cap")

_AI: Final = Routing(Route.AI_FIELD)
_ASK_FACT: Final = Routing(Route.ASK, task_kind=MISSING_FACT)
_ASK: Final = Routing(Route.ASK)


def _ids(letter: str, count: int) -> list[str]:
    return [f"{letter}{n:02d}" for n in range(1, count + 1)]


FIX_ROUTES: Final[Mapping[str, Routing | None]] = {
    **dict.fromkeys(_ids("T", 8), _AI),
    **dict.fromkeys(_ids("S", 7), _AI),
    **dict.fromkeys(_ids("K", 6), _AI),
    "A01": _ASK_FACT,
    "A02": _ASK_FACT,
    "A03": None,
    "A04": _ASK_FACT,
    "A05": _ASK,
    "A06": _ASK,
    "A07": _ASK,
    "A08": _ASK,
    **dict.fromkeys(_ids("C", 5)),
}

_TITLE: Final = ("content.title",)
_STRUCTURE: Final = ("content.description", "content.bullets")
_KEYWORDS: Final = ("content.title", "content.bullets")
_BACKEND: Final = ("keywords.search_terms", "keywords.hidden_terms")
CHECK_TARGETS: Final[Mapping[str, tuple[str, ...]]] = {
    **dict.fromkeys(_ids("T", 8), _TITLE),
    **dict.fromkeys(_ids("S", 7), _STRUCTURE),
    **dict.fromkeys(_ids("K", 5), _KEYWORDS),
    "K06": _BACKEND,
}
WRONG_WORD_CHECK: Final = "K04"
WRONG_WORD_KEY: Final = "wrong_intent_keyword:"

# strictness: a check that cannot be fixed here beats a question, which beats a rewrite
_RANK: Final[Mapping[Route | None, int]] = {Route.AI_FIELD: 0, Route.ASK: 1, None: 2}
# DOC 2.6 effort: 1 Kuinn can fix it now, 2 the seller must answer, 3 new assets are needed
KUINN_EFFORT: Final = 1
WRONG_FACT: Final = "wrong_fact"


def route_issue(issue: HealthIssue) -> Routing | None:
    """The strictest route among the issue's checks; an unknown check id is not fixable. A wrong
    fact the report leaves to the seller is asked, never rewritten."""
    chosen: Routing | None = _AI
    for check in rf.check_ids(issue):
        routing = FIX_ROUTES.get(check)
        if (
            _RANK[None if routing is None else routing.route]
            > _RANK[None if chosen is None else chosen.route]
        ):
            chosen = routing
    left_to_seller = rf.root_cause(issue) == WRONG_FACT and rf.effort(issue) > KUINN_EFFORT
    if chosen == _AI and left_to_seller:
        return _ASK
    return chosen


# ---- T8: plan_fix ----

_SEVERITY_RANK: Final[Mapping[str, int]] = {"critical": 0, "high": 1, "medium": 2, "low": 3}
_DEFAULT_SEVERITIES: Final = frozenset({"critical", "high", "medium"})


@dataclass(frozen=True, slots=True)
class PlannedAsk:
    """An issue the fix asks the seller about; `fact_key` names the fact when one is known."""

    issue_key: str
    check_ids: tuple[str, ...]
    fact_key: str | None


@dataclass(frozen=True, slots=True)
class PlannedSkip:
    issue_key: str
    reason: str  # one of FIX_SKIP_REASONS


@dataclass(frozen=True, slots=True)
class FixPlan:
    targets: tuple[str, ...]
    issue_keys: tuple[str, ...]
    asks: tuple[PlannedAsk, ...]
    skipped: tuple[PlannedSkip, ...]


def _selected(report: HealthReport, issue_keys: Sequence[str] | None) -> list[HealthIssue]:
    """D22: no keys -> every critical, high and medium issue; named keys -> those (a low issue
    only when named). The caller refuses an unknown named key first."""
    issues = rf.issues(report)
    if issue_keys is None:
        return issues
    named = set(issue_keys)
    return [i for i in issues if rf.issue_key(i) in named]


def _order(issue: HealthIssue) -> tuple[int, object, str]:
    return (_SEVERITY_RANK[rf.severity(issue)], -rf.issue_priority(issue), rf.issue_key(issue))


def _candidates(issue: HealthIssue) -> tuple[str, ...] | None:
    """The fields an AI issue rewrites: its fix field, else its checks' defaults (in check
    order, once each); None when a named fix field is not one a rewrite may touch."""
    field = rf.fix_field(issue)
    if field is not None:
        return (field,) if mergeable(field) else None
    out: list[str] = []
    for check in rf.check_ids(issue):
        for path in CHECK_TARGETS.get(check, ()):
            if path not in out:
                out.append(path)
    return tuple(out) or None


def _wrong_word_fields(report: HealthReport, issue: HealthIssue) -> list[str]:
    """Every field that carries a word of a different product (K04), when `issue` is K04's. The
    issue names the first one only, and the check fails again while the word stands in another."""
    found = rf.check_results(report).get(WRONG_WORD_CHECK)
    if found is None or WRONG_WORD_CHECK not in rf.check_ids(issue):
        return []
    out: list[str] = []
    for item in found.evidence:
        if item.field_path and (item.finding_key or "").startswith(WRONG_WORD_KEY):
            # the engine reads both keyword lists as one, under the first one's path
            out.extend(_BACKEND if item.field_path == _BACKEND[0] else (item.field_path,))
    return [path for path in dict.fromkeys(out) if mergeable(path)]


def _words(value: object) -> list[str]:
    """Case-folded words of a text (or of a list of texts), split on anything not a letter or a
    digit."""
    if isinstance(value, list | tuple):
        value = " ".join(str(v) for v in value)
    if not isinstance(value, str):
        return []
    cleaned = "".join(ch if ch.isalnum() else " " for ch in value.casefold())
    return cleaned.split()


def _at(words: Sequence[str], phrase: Sequence[str]) -> list[int]:
    """Every index where `phrase` occurs in `words` as whole words."""
    n = len(phrase)
    if n == 0:
        return []
    return [i for i in range(len(words) - n + 1) if list(words[i : i + n]) == list(phrase)]


# A claim cue every key shares: "Made in IN" states a country of origin.
_SHARED_CUES: Final = (("made", "in"),)


def _weak(option: Sequence[str]) -> bool:
    """A one-word value of two characters or fewer, or a bare number (sizes S/M/L and 26-44,
    country codes IN/IT/US): ordinary text holds it by chance ("Men's" gives "s", "in it")."""
    return len(option) == 1 and (len(option[0]) <= 2 or option[0].isdigit())


def _cues(key: str) -> tuple[tuple[str, ...], ...]:
    """The words that make a weak value a claim when they come right before it: each word of the
    key of three or more letters, or its plural ("size", "sizes", "origin"), and `_SHARED_CUES`."""
    words = [w for w in key.casefold().split("_") if len(w) > 2]
    return (*((w,) for w in words), *((f"{w}s",) for w in words), *_SHARED_CUES)


# Projection keys (`for_rules`) that hold an attribute dictionary key under another name: the
# variant cell's size and colour (`size_key`/`colour_key`). The dictionary stores `size`/`color`
# in `attributes` with no column, so its storage mapping cannot name these.
_PROJECTION_ALIASES: Final[Mapping[str, str]] = {"size_key": "size", "colour_key": "color"}


def backed_keys(product: Mapping[str, object]) -> frozenset[str]:
    """B10: the fact keys the product holds a value for, read from the Rules Engine's product
    projection (`for_rules`) at any depth: an `attributes` key and a column fact such as
    `compliance.country_of_origin` alike. A blank value, an empty list or map is not backed. A
    projection key named apart from its dictionary key backs the dictionary key too
    (`_PROJECTION_ALIASES`: a variant's `size_key` backs `size`)."""
    out: set[str] = set()

    def walk(node: Mapping[str, object], top: bool) -> None:
        for key, value in node.items():
            if isinstance(value, Mapping):
                walk(value, False)
                if value and not top:  # a party (manufacturer, ...) is a fact; a section is not
                    out.add(key)
            elif value not in (None, "", [], ()):
                out.add(key)

    walk(product, True)
    out |= {_PROJECTION_ALIASES[k] for k in out if k in _PROJECTION_ALIASES}
    return frozenset(out)


def unbacked_claims(
    text_at: Callable[[str], object],
    vocabulary: Mapping[str, Sequence[str]],
    backed: Collection[str],
    fields: Collection[str] = (),
) -> Callable[[str], str | None]:
    """B10's `unbacked_critical` for `plan_fix`: the claim vocabulary is, per critical fact key,
    the values the category template allows for it (`vocabulary`). A path whose current text
    (`text_at(path)`) states one of those values as whole words, for a key the product has no
    backed value for, gives that key (first by key order); else None.

    - A weak value (`_weak`: "S", "IN", "30") states its key only right after a cue (`_cues`:
      "Size M", "Made in IN", "Country of origin: IT"), never alone ("Men's", "in it").
    - A value that starts the name of a field in `fields` is that field's label, not a value
      ("Net Quantity" names `net_quantity`; it does not state the fabric "Net")."""
    phrases = {
        key: [w for w in (_words(v) for v in values) if w]
        for key, values in sorted(vocabulary.items())
        if key not in backed
    }
    labels = [tuple(f.casefold().split("_")) for f in sorted(fields)]

    def states(words: list[str], key: str, option: list[str]) -> bool:
        for i in _at(words, option):
            if any(
                len(label) > len(option) and list(words[i : i + len(label)]) == list(label)
                for label in labels
            ):
                continue
            if not _weak(option) or any(
                i >= len(cue) and tuple(words[i - len(cue) : i]) == cue for cue in _cues(key)
            ):
                return True
        return False

    def check(path: str) -> str | None:
        words = _words(text_at(path))
        if not words:
            return None
        for key, options in phrases.items():
            if any(states(words, key, option) for option in options):
                return key
        return None

    return check


def plan_fix(
    report: HealthReport,
    issue_keys: Sequence[str] | None,
    *,
    locked: Sequence[str],
    factual: Mapping[str, bool],
    unbacked_critical: Callable[[str], str | None],
) -> FixPlan:
    """Which issues a fix covers, the fields it rewrites (at most `MAX_TARGET_FIELDS`, by
    priority), the questions it asks and the issues it skips.

    - A wrong fact the report leaves to the seller is asked, whatever its checks
      (`route_issue`); the other issues of the request are still rewritten.
    - A rewrite target that holds a fact the product records as factual (`factual[key]`) is asked
      instead (D11); one under a lock is skipped `locked`; one whose current text states a
      critical fact the product lacks (`unbacked_critical(path)` gives its key) asks for that
      fact first and is not rewritten (B10: the AI never drops a true claim).
    - Issues are taken by severity, then priority, then key; an issue whose targets all fall past
      the cap is skipped `over_cap`.
    """
    asks: list[PlannedAsk] = []
    skipped: list[PlannedSkip] = []
    targets: list[str] = []
    kept: list[str] = []
    named = issue_keys is not None
    for issue in sorted(_selected(report, issue_keys), key=_order):
        key, checks = rf.issue_key(issue), tuple(rf.check_ids(issue))
        if not named and rf.severity(issue) not in _DEFAULT_SEVERITIES:
            skipped.append(PlannedSkip(key, "below_threshold"))
            continue
        routing = route_issue(issue)
        if routing is None:
            skipped.append(PlannedSkip(key, "not_fixable"))
            continue
        if routing.route is Route.ASK:
            field = rf.fix_field(issue)
            fact = policy_fact_key(field) if field and routing.task_kind == MISSING_FACT else None
            asks.append(PlannedAsk(key, checks, fact))
            continue
        candidates = _candidates(issue)
        if candidates is None:
            skipped.append(PlannedSkip(key, "not_fixable"))
            continue
        candidates = tuple(dict.fromkeys((*candidates, *_wrong_word_fields(report, issue))))
        mine: list[str] = []
        ask_fact: str | None = None
        any_locked = False
        for path in candidates:
            fact = policy_fact_key(path)
            if fact is not None and factual.get(fact, False):
                ask_fact = ask_fact or fact
                continue
            if covered(path, locked):
                any_locked = True
                continue
            claim = unbacked_critical(path)
            if claim is not None:
                ask_fact = ask_fact or claim
                continue
            mine.append(path)
        if ask_fact is not None:
            asks.append(PlannedAsk(key, checks, ask_fact))
        if not mine:
            if ask_fact is None:
                skipped.append(PlannedSkip(key, "locked" if any_locked else "not_fixable"))
            continue
        fresh = [p for p in mine if p not in targets][: MAX_TARGET_FIELDS - len(targets)]
        if not fresh and not any(p in targets for p in mine):
            skipped.append(PlannedSkip(key, "over_cap"))
            continue
        targets.extend(fresh)
        kept.append(key)
    return FixPlan(tuple(targets), tuple(kept), tuple(asks), tuple(skipped))
