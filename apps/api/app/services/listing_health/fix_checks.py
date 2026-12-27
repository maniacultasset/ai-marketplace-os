"""The four safety checks of a proposed fix (tech-lead doc v1.1 2.13; design 0046 2.6). Pure:
no I/O, so every verdict is a function of its inputs.

Every proposed fix passes these, in order, before a person sees it; the first that fails stops
the round and the rest are `not_run` (`FixValidation`'s own rules):

1. `deterministic_check`: the changed fields through V1's Rules Engine and the code checks. Fails
   on an error-level rules item on a changed path, a changed critical fact
   (`attributes.<critical key>`) or a claim the product's facts do not back that the change
   introduced. The job adds the trust refusals of the engine's answer here too (off target,
   stale `before`, over a cap, nothing changed).
2. `marketplace`: `fix_market.marketplace_validate` (the adapter's `validate()`).
3. `rescore_check`: every issue the fix targets is resolved (gone from the new report) or
   improved (its checks score higher, or the issue's severity dropped).
4. `regression_check`: before against after, check by check. Fails when a check the fix did not
   target drops by more than `REGRESSION_DROP_POINTS`, a new Medium-or-worse issue or a new hard
   gate appears, an issue the fix did not target worsens to Medium or worse, or a changed path is
   outside the fix's targets (a preserved field changed). An issue is new by its checks, not by
   its key: the engine lists the rest of a half-solved group on another key (T06 with S07 is
   `wrong_fact`; T06 left alone is `t06:fail`), and that is no new issue while none of its checks
   fell (`_known_before`). A judge scores the same copy a little differently from call to call, so
   a judge check that reads only fields the fix left as they were, with no finding on a changed
   field, may fall by one finding (`_judge_noise`).

A round that fails is retried until `MAX_FIX_ROUNDS` (the first try and at most 2 retry rounds,
DOC 2.13 "at most 2 rounds"); then the fix is dropped and the seller reads `UNSAFE` and the
first reasons (`failure_reasons`).

`rollback_checks` is steps 3 and 4 of a rollback (a fix that puts back the text an earlier fix
replaced); the first two steps are the same as for any fix. The checks above never read it.
"""

from __future__ import annotations

from collections.abc import Callable, Collection, Iterable, Mapping, Sequence
from typing import Final

from mkos_schemas.errors import ErrorReport
from mkos_schemas.health import (
    FIX_CHECK_ORDER,
    FixCheck,
    FixCheckName,
    FixValidation,
    HealthIssue,
    HealthReport,
    path_covers,
)

from app.services.listing_health import report_fields as rf
from app.services.listing_health.fix_trust import blamed_path, touches

__all__ = [
    "JUDGE_NOISE_POINTS",
    "MAX_FIX_ROUNDS",
    "MAX_REASONS",
    "REGRESSION_DROP_POINTS",
    "REGRESSION_SEVERITIES",
    "UNSAFE",
    "UNSAFE_ROLLBACK",
    "deterministic_check",
    "draft_unscorable",
    "failed",
    "failure_reasons",
    "passed",
    "regression_check",
    "rescore_check",
    "rollback_checks",
    "unavailable_rescore",
    "validation_of",
]

# DOC 2.13 "retried (at most 2 rounds)": the first try plus at most 2 retry rounds, so `round`
# runs 1..3 (design 0046 open question 3: the code constant decides the cap)
MAX_FIX_ROUNDS: Final = 3
# DOC 2.13 step 4: another check dropping by more than this many points is a regression
REGRESSION_DROP_POINTS: Final = 5
# one finding of a model-scored check (the engine takes 20 points for each): the most a check may
# fall and still be read as noise (`_judge_noise`)
JUDGE_NOISE_POINTS: Final = 20
# DOC 2.13 step 4: a new issue of these severities is a regression
REGRESSION_SEVERITIES: Final = frozenset({"medium", "high", "critical"})
UNSAFE: Final = "Kuinn couldn't fix this safely"
UNSAFE_ROLLBACK: Final = "Kuinn couldn't put the earlier text back safely"
MAX_REASONS: Final = 20
REASON_MAX: Final = 300
# a check's declared inputs (`CheckDef.required_inputs`) that are listing copy, by their path. A
# check that reads anything else (facts, attributes) is never called noise.
_COPY_INPUTS: Final = {
    "title": "content.title",
    "bullets": "content.bullets",
    "description": "content.description",
}
_CLUSTERS: Final = "keyword_clusters"
_SEVERITY_RANK: Final = {"low": 0, "medium": 1, "high": 2, "critical": 3}


def _reasons(texts: Iterable[str]) -> list[str]:
    out: list[str] = []
    for text in texts:
        one = " ".join(str(text).split())[:REASON_MAX]
        if one and one not in out:
            out.append(one)
        if len(out) == MAX_REASONS:
            break
    return out


def passed(name: FixCheckName, reasons: Sequence[str] = ()) -> FixCheck:
    return FixCheck(check=name, outcome="passed", reasons=_reasons(reasons))


def failed(name: FixCheckName, reasons: Sequence[str]) -> FixCheck:
    found = _reasons(reasons) or [f"The {name} check failed."]
    return FixCheck(check=name, outcome="failed", reasons=found)


def unavailable_rescore() -> FixCheck:
    """The re-score could not run or could not be trusted: the fix fails closed."""
    return FixCheck(
        check="rescore",
        outcome="unavailable",
        reasons=["Kuinn could not score the fixed listing."],
    )


def validation_of(checks: Sequence[FixCheck]) -> FixValidation:
    """The round's `FixValidation`: the checks that ran, in order, then `not_run` for the rest
    after the first that stopped the fix."""
    by_name = {c.check: c for c in checks}
    out: list[FixCheck] = []
    stopped = False
    for name in FIX_CHECK_ORDER:
        check = by_name.get(name)
        if stopped or check is None:
            out.append(FixCheck(check=name, outcome="not_run"))
            stopped = True
            continue
        out.append(check)
        stopped = check.outcome not in ("passed", "not_validated")
    return FixValidation(checks=out, passed=not stopped)


def failure_reasons(validation: FixValidation) -> list[str]:
    """Why the round failed: the reasons of the check that stopped it."""
    for check in validation.checks:
        if check.outcome in ("failed", "unavailable"):
            return list(check.reasons)
    return []


def deterministic_check(
    rules: ErrorReport,
    paths: Sequence[str],
    *,
    critical: Collection[str],
    claim_before: Callable[[str], str | None],
    claim_after: Callable[[str], str | None],
) -> FixCheck:
    """Step 1 on the changed paths (module docstring). `claim_before` / `claim_after` give the
    unbacked critical key a path's text states, before and after the change (`unbacked_claims`)."""
    reasons: list[str] = []
    for item in rules.blocking:
        if blamed_path(item, paths) is not None:
            reasons.append(f"{item.field}: {item.message}")
    for path in paths:
        if path.startswith("attributes.") and path.split(".", 1)[1] in critical:
            reasons.append(f"{path}: the fix changed a critical product fact.")
    for path in paths:
        key = claim_after(path)
        if key is not None and claim_before(path) != key:
            reasons.append(f"{path}: the fix states a {key} the product's facts do not back.")
    return failed("deterministic", reasons) if reasons else passed("deterministic")


def _issues(report: HealthReport) -> dict[str, HealthIssue]:
    return {rf.issue_key(i): i for i in rf.issues(report)}


def _scores(report: HealthReport) -> dict[str, int]:
    out: dict[str, int] = {}
    for check_id, result in rf.check_results(report).items():
        score = rf.result_score(result)
        if score is not None:
            out[check_id] = score
    return out


def rescore_check(before: HealthReport, after: HealthReport, issue_keys: Sequence[str]) -> FixCheck:
    """Step 3: each targeted issue is resolved or improved (module docstring)."""
    old, new = _issues(before), _issues(after)
    old_scores, new_scores = _scores(before), _scores(after)
    reasons: list[str] = []
    for key in issue_keys:
        was, now = old.get(key), new.get(key)
        if now is None:
            # Resolved only if every check behind the issue was measured again: a judge that timed
            # out (no_data) or a check left out raises no issue either, so the fix is not verified.
            unmeasured = [c for c in rf.check_ids(was) if c not in new_scores] if was else []
            if unmeasured:
                reasons.append(
                    f"{key}: {', '.join(unmeasured)} could not be measured again, "
                    "so the fix is not verified."
                )
            continue
        if was is None:
            reasons.append(f"{key}: the issue is still there.")
            continue
        ids = [c for c in rf.check_ids(was) if c in old_scores and c in new_scores]
        better = any(new_scores[c] > old_scores[c] for c in ids)
        worse = any(new_scores[c] < old_scores[c] for c in ids)
        milder = _SEVERITY_RANK[rf.severity(now)] < _SEVERITY_RANK[rf.severity(was)]
        if (better and not worse) or milder:
            continue
        reasons.append(f"{key}: the fix did not resolve or improve the issue.")
    return failed("rescore", reasons) if reasons else passed("rescore")


def _judge_noise(
    before: HealthReport,
    after: HealthReport,
    paths: Sequence[str],
    judges: Mapping[str, Collection[str]],
) -> frozenset[str]:
    """The judge checks whose new score the fix cannot have caused. `judges` holds the declared
    inputs of each judge check. All of these must hold, else the drop counts:

    - every declared input is listing copy, and the fix changed none of it. The keyword clusters may
      be read too when both reports hold the same keyword map: the engine builds the clusters from
      the category pack and the attributes, never from the copy;
    - the check names at least one finding, and none is on a changed field or without a field
      (the judge sees the whole listing, so a title check can fault the new description);
    - it fell by no more than one finding (`JUDGE_NOISE_POINTS`): a larger fall is a real one, as
      when the new description contradicts the title and the judge blames the title;
    - the fix changed no attribute and no keyword (the engine reports a finding on the attributes as
      a title one, and K03 judges the search terms without declaring them).
    """
    if touches("attributes", paths) or touches("keywords", paths):
        return frozenset()
    same_keywords = before.keywords is not None and before.keywords == after.keywords
    old, new = _scores(before), _scores(after)
    out: set[str] = set()
    for check_id, result in rf.check_results(after).items():
        inputs = judges.get(check_id)
        if check_id not in old or check_id not in new:
            continue
        if old[check_id] - new[check_id] > JUDGE_NOISE_POINTS:
            continue
        copy = [i for i in inputs or () if not (i == _CLUSTERS and same_keywords)]
        if not copy or any(i not in _COPY_INPUTS for i in copy):
            continue
        if any(touches(_COPY_INPUTS[i], paths) for i in copy):
            continue
        found = [item.field_path for item in result.evidence if item.penalised]
        if found and all(f is not None and not touches(f, paths) for f in found):
            out.add(check_id)
    return frozenset(out)


def _known_before(issue: HealthIssue, before: HealthReport, after: HealthReport) -> bool:
    """Whether `issue`, on a key the old report does not have, is an old problem on a new key:
    issues of the old report named every one of its checks, none of those checks scores lower
    now (by any amount, targeted or not), and it is no more severe than those issues were."""
    ids = rf.check_ids(issue)
    held = [old for old in rf.issues(before) if set(rf.check_ids(old)) & set(ids)]
    if not ids or not set(ids) <= {check for old in held for check in rf.check_ids(old)}:
        return False
    was, now = _scores(before), _scores(after)
    if any(c not in was or c not in now or now[c] < was[c] for c in ids):
        return False
    worst = max(_SEVERITY_RANK[rf.severity(old)] for old in held)
    return _SEVERITY_RANK[rf.severity(issue)] <= worst


def regression_check(
    before: HealthReport,
    after: HealthReport,
    issue_keys: Sequence[str],
    paths: Sequence[str],
    targets: Sequence[str],
    judges: Mapping[str, Collection[str]] | None = None,
    restored: Sequence[str] = (),
) -> FixCheck:
    """Step 4: before against after, check by check (module docstring). `judges`: the judge
    checks' declared inputs; without them every drop counts. `restored`: fields that differ from
    the base though the fix did not ask for it (an adopted listing's published text kept)."""
    noise = _judge_noise(before, after, [*paths, *restored], judges) if judges else frozenset()
    old_issues = _issues(before)
    targeted: set[str] = set()
    for key in issue_keys:
        issue = old_issues.get(key)
        if issue is not None:
            targeted.update(rf.check_ids(issue))
    reasons: list[str] = []
    old_scores, new_scores = _scores(before), _scores(after)
    for check_id in sorted((set(old_scores) & set(new_scores)) - targeted - noise):
        drop = old_scores[check_id] - new_scores[check_id]
        if drop > REGRESSION_DROP_POINTS:
            reasons.append(f"{check_id} dropped by {drop} points.")
    for key, issue in _issues(after).items():
        severity = rf.severity(issue)
        if severity not in REGRESSION_SEVERITIES:
            continue
        ids = rf.check_ids(issue)
        if ids and noise.issuperset(ids):
            continue
        was = old_issues.get(key)
        if was is None:
            if not _known_before(issue, before, after):
                reasons.append(f"{key}: a new {severity} issue.")
        elif key not in issue_keys and _SEVERITY_RANK[severity] > _SEVERITY_RANK[rf.severity(was)]:
            reasons.append(f"{key}: an issue the fix did not target got worse ({severity}).")
    for gate in sorted(set(rf.hard_gates(after)) - set(rf.hard_gates(before))):
        reasons.append(f"{gate}: a new hard gate.")
    for path in paths:
        if not any(path_covers(t, path) for t in targets):
            reasons.append(f"{path}: a field the fix had to keep changed.")
    return failed("regression", reasons) if reasons else passed("regression")


def _quality_drop(current: HealthReport, after: HealthReport) -> list[str]:
    old, new = current.content_quality.score, after.content_quality.score
    if old is None or new is None or new >= old:
        return []
    return [f"The health score goes down from {old} to {new}."]


def draft_unscorable(drafted: HealthReport | None, code: Collection[str]) -> frozenset[str]:
    """The code checks a draft of this listing cannot be scored on. `drafted`: the report of the
    version the undone fix wrote, a draft of the same listing; `code`: the checks code alone scores.

    Such a check reads something only the marketplace's copy carries: A06 reads the product type,
    which no draft names, and A04 may have only the marketplace's attributes to read. Code gives
    the same answer for the same input, so `no_data` there says "not on a draft". A model check
    is never one of them: it reads the copy, and its `no_data` can be a call that failed. Without
    the report, none."""
    if drafted is None:
        return frozenset()
    results = rf.check_results(drafted)
    return frozenset(c for c in code if c in results and rf.result_kind(results[c]) == "no_data")


def rollback_checks(
    earlier: HealthReport,
    current: HealthReport,
    after: HealthReport,
    paths: Sequence[str],
    targets: Sequence[str],
    judges: Mapping[str, Collection[str]] | None = None,
    restored: Sequence[str] = (),
    unscorable: Collection[str] = (),
) -> list[FixCheck]:
    """Steps 3 and 4 of a rollback. `earlier`: the report of the version the undone fix started
    from; `current`: the report of the text the rollback replaces; `after`: the re-score.

    - **rescore**: no issue is targeted, so it passes when every check the `earlier` or `current`
      report scored was scored again, or no longer applies (a draft has no live status), or is one
      no draft of this listing can be scored on (`unscorable`, from `draft_unscorable`: the two
      reports are often of the live listing, the re-score is always of a draft).
    - **regression**: `after` against `current`. The seller chose the earlier text, so a lower
      score, and an issue or a hard gate that text already had, pass and are kept as the check's
      reasons. A Medium-or-worse issue or a hard gate the earlier text did not have still fails
      it, and so does a changed field outside the rollback's targets.

    The earlier text "had" an issue when a Medium-or-worse issue of it named every check behind
    this one: an issue's key also holds how badly its check failed, so the key alone would call
    the same problem new."""
    was_scores, new_scores = _scores(current), _scores(after)
    results = rf.check_results(after)
    # a check only the earlier report knows was retired since: nothing can measure it now
    known = set(results) | set(rf.check_results(current))
    unmeasured = [
        c
        for c in sorted(set(was_scores) | (set(_scores(earlier)) & known))
        if c not in new_scores
        and (c not in results or rf.result_kind(results[c]) != "not_applicable")
        and not (c in unscorable and c in results)
    ]
    if unmeasured:
        text = f"{', '.join(unmeasured)} could not be measured on the earlier text."
        return [failed("rescore", [text])]
    noise = _judge_noise(current, after, [*paths, *restored], judges) if judges else frozenset()
    notes = _quality_drop(current, after)
    reasons: list[str] = []
    for check_id in sorted((set(was_scores) & set(new_scores)) - noise):
        drop = was_scores[check_id] - new_scores[check_id]
        if drop > REGRESSION_DROP_POINTS:
            notes.append(f"{check_id} dropped by {drop} points.")
    had = {
        c
        for i in rf.issues(earlier)
        if rf.severity(i) in REGRESSION_SEVERITIES
        for c in rf.check_ids(i)
    }
    now = _issues(current)
    for key, issue in _issues(after).items():
        severity, ids = rf.severity(issue), rf.check_ids(issue)
        if severity not in REGRESSION_SEVERITIES or (ids and noise.issuperset(ids)):
            continue
        was = now.get(key)
        if was is not None and _SEVERITY_RANK[severity] <= _SEVERITY_RANK[rf.severity(was)]:
            continue
        if ids and had.issuperset(ids):
            notes.append(f"{key}: the earlier text had this {severity} issue.")
        elif was is None:
            reasons.append(f"{key}: a new {severity} issue.")
        else:
            reasons.append(f"{key}: an issue the fix did not target got worse ({severity}).")
    for gate in sorted(set(rf.hard_gates(after)) - set(rf.hard_gates(current))):
        if gate in rf.hard_gates(earlier):
            notes.append(f"{gate}: the earlier text failed this hard gate.")
        else:
            reasons.append(f"{gate}: a new hard gate.")
    for path in paths:
        if not any(path_covers(t, path) for t in targets):
            reasons.append(f"{path}: a field the fix had to keep changed.")
    regression = failed("regression", reasons) if reasons else passed("regression", notes)
    return [passed("rescore"), regression]
