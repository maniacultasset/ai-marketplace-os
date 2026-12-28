"""A health fix of the keywords is fitted to the byte limit without AI, in its first round, as a
written draft is: whole terms dropped, only from the lists the answer changed, with a note on the
version. A fix that no answer could fit is refused before anything is reserved. The job's reads,
its model seams and its save are stand-ins; the merge, the fit, the rules and the deterministic
check are real."""

from __future__ import annotations

import types
import uuid
from decimal import Decimal
from typing import Any

import pytest
from app.services import pipeline_deps
from app.services.listing_health import fix_checks as fc
from app.services.listing_health import report_fields as rf
from app.services.publish_rules import keep_published_text
from app.services.rules_engine import evaluate
from app.workers import fix_market
from app.workers import health_fix_job as job
from app.workers.errors import JobFailed
from app.workers.payloads import HealthFixPayload
from mkos_schemas.codes import ErrorCode
from mkos_schemas.health import FixChange
from mkos_schemas.listing import CanonicalListing
from tests.unit.test_health_fix_apply import _apply_ctx, _EventUow, _passing
from tests.unit.test_health_fix_rounds import CREDS, _ctx, _listing, _Req
from tests.unit.test_sent_keywords import HIDDEN, SEARCH, _loaded, draft, sent, terms

FITS = draft(terms("a", 10), terms("b", 10))  # 199 bytes
LONG_SEARCH, LONG_HIDDEN = terms("s", 15), terms("h", 14)  # 149 + 1 + 139 = 289 together


def _change(path: str, after: list[str]) -> FixChange:
    return FixChange(field_path=path, after=after)


BOTH = (_change(SEARCH, LONG_SEARCH), _change(HIDDEN, LONG_HIDDEN))


def _base(base: CanonicalListing, *, locked: tuple[str, ...] = (), **over: Any) -> Any:
    fields: dict[str, Any] = {
        "listing": _listing("generating"),
        "defs": types.SimpleNamespace(checks=[], checks_version=1, dimensions=[]),
        "base": base,
        "base_version_id": uuid.uuid4(),
        "locked": locked,
        "published": None,
        "product": {},
        "report": object(),
        "rules": _loaded(),
        "family": (object(), object()),
        "rejections": {},
        "created_by": uuid.uuid4(),
        "deferred": False,
        "critical": frozenset(),
        "vocabulary": {},
        "backed": frozenset(),
        "undone": None,
    }
    return types.SimpleNamespace(**{**fields, **over})


@pytest.fixture
def world(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    state: dict[str, Any] = {"changes": BOTH, "proposed": 0, "reserved": 0, "plans": []}

    async def load(*_a: Any) -> Any:
        return state["loaded"]

    async def reserve(*_a: Any) -> None:
        state["reserved"] += 1

    async def nothing(*_a: Any) -> None:
        return None

    async def propose(*_a: Any) -> Any:
        state["proposed"] += 1
        answer: Any = types.SimpleNamespace(changes=list(state["changes"]))
        return job._Proposal(answer, Decimal("0.01"))

    async def market(*_a: Any) -> Any:
        return fc.passed("marketplace")

    async def rescore(_ctx: Any, _loaded: Any, merged: Any, *_a: Any) -> Any:
        state["scored"] = merged
        return types.SimpleNamespace(
            report=object(),
            cost=Decimal("0.02"),
            target=types.SimpleNamespace(scan_id=uuid.uuid4()),
            digest=b"d" * 32,
        )

    def save(plan: Any) -> Any:
        state["plans"].append(plan)
        return nothing

    monkeypatch.setattr(job, "v2_feature_on", lambda *_a: True)
    monkeypatch.setattr(job, "_load", load)
    monkeypatch.setattr(pipeline_deps, "health_credentials", lambda _s: CREDS)
    monkeypatch.setattr(job, "ProposeFixRequest", _Req)
    monkeypatch.setattr(rf, "checks_version", lambda _r: 1)
    monkeypatch.setattr(job, "_reserve", reserve)
    monkeypatch.setattr(job, "_extend_reservation", nothing)
    monkeypatch.setattr(job, "_record_failed", nothing)
    monkeypatch.setattr(job, "_propose", propose)
    monkeypatch.setattr(job, "_rescore", rescore)
    monkeypatch.setattr(job, "_rules", lambda loaded, one: evaluate(one, loaded.rules.ruleset))
    monkeypatch.setattr(fix_market, "marketplace_validate", market)
    monkeypatch.setattr(fc, "rescore_check", lambda *_a: fc.passed("rescore"))
    monkeypatch.setattr(fc, "regression_check", lambda *_a, **_k: fc.passed("regression"))
    monkeypatch.setattr(job, "make_persist", save)
    monkeypatch.setattr(job, "listing_facts_digest", lambda *_a: b"")
    return state


def _asked(*targets: str) -> Any:
    return _ctx(target_fields=list(targets))


async def test_a_long_answer_is_fitted_in_the_first_round_with_a_note(
    world: dict[str, Any],
) -> None:
    world["loaded"] = _base(FITS)
    outcome: Any = await job.run_health_fix(_asked(SEARCH, HIDDEN))
    assert (world["proposed"], world["reserved"]) == (1, 1)
    assert outcome.result["status"] == "needs_review" and outcome.result["round"] == 1
    (plan,) = world["plans"]
    assert plan.listing.keywords.search_terms == LONG_SEARCH
    assert plan.listing.keywords.hidden_terms == LONG_HIDDEN[:10]
    assert sent(plan.listing) == 249 and world["scored"] == plan.listing
    (note,) = plan.fixes
    assert "dropped whole terms from the end, from 289 to 249 bytes" in note.action_taken


async def test_an_old_long_draft_the_answer_only_shortens_is_fitted_too(
    world: dict[str, Any],
) -> None:
    world["loaded"] = _base(draft(LONG_SEARCH, LONG_HIDDEN))
    world["changes"] = (_change(HIDDEN, LONG_HIDDEN[:12]),)  # 269 bytes together
    await job.run_health_fix(_asked(HIDDEN))
    (plan,) = world["plans"]
    assert world["proposed"] == 1 and sent(plan.listing) == 249
    assert plan.listing.keywords.search_terms == LONG_SEARCH


async def test_the_apply_job_drafts_the_same_text_with_the_same_note(
    world: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """A fix of a listing in review or live is drafted by its second job, from the answer."""
    ctx = _apply_ctx()
    payload = HealthFixPayload.model_validate(ctx.payload)
    event = types.SimpleNamespace(
        id=payload.checked_event_id,
        kind="validation",
        passed=True,
        fix_id=payload.fix_id,
        version_id=None,
        round=1,
        validation=_passing().model_dump(mode="json"),
        changes=[c.model_dump(mode="json") for c in BOTH],
        report={},
        cost_usd=Decimal("0.03"),
    )

    async def findings(*_a: Any) -> Any:
        return object()

    world["loaded"] = _base(FITS)
    monkeypatch.setattr(job, "tenant_uow", lambda _t: _EventUow(event))
    monkeypatch.setattr(job, "HealthReport", types.SimpleNamespace(model_validate=lambda _r: {}))
    monkeypatch.setattr(job, "market_findings", findings)
    outcome: Any = await job.run_health_fix(ctx)
    (plan,) = world["plans"]
    assert outcome.result["status"] == "needs_review"
    assert sent(plan.listing) == 249 and len(plan.fixes) == 1


@pytest.mark.parametrize(("held", "written"), [(SEARCH, HIDDEN), (HIDDEN, SEARCH)])
@pytest.mark.parametrize("locked", [False, True])
def test_only_the_list_the_answer_wrote_gives_way(
    world: dict[str, Any], held: str, written: str, locked: bool
) -> None:
    base = draft(terms("a", 14), terms("b", 10))
    loaded = _base(base, locked=(held,) if locked else ())
    out, fixes = job._fitted(loaded, [_change(written, terms("n", 20))])
    name = held.split(".")[1]
    assert getattr(out.keywords, name) == getattr(base.keywords, name)
    assert 230 < sent(out) <= 250 and len(fixes) == 1


def test_an_adopted_listing_keeps_a_list_its_save_would_put_back(world: dict[str, Any]) -> None:
    live = draft(terms("a", 10), terms("b", 3))
    loaded = _base(live, published=live)
    out, fixes = job._fitted(
        loaded, [_change(SEARCH, terms("s", 27)), _change(HIDDEN, terms("h", 3))]
    )
    assert keep_published_text(live, out) == out  # the text that is checked is the text saved
    assert out.keywords.hidden_terms == terms("h", 3)
    assert out.keywords.search_terms == terms("s", 22) and sent(out) == 249
    assert len(fixes) == 1
    # nothing left to give: no fit and no note, so the round fails on the real length
    full = [_change(SEARCH, ["s" * 200]), _change(HIDDEN, ["h" * 200])]
    out, fixes = job._fitted(loaded, full)
    assert sent(out) == 401 and fixes == ()


async def test_an_answer_that_fits_only_as_the_old_text_ends_after_one_round(
    world: dict[str, Any],
) -> None:
    base = draft(LONG_SEARCH, LONG_HIDDEN[:10])  # 249 bytes: no room for one term more
    world["loaded"] = _base(base)
    world["changes"] = (_change(HIDDEN, LONG_HIDDEN),)
    with pytest.raises(JobFailed) as caught:
        await job.run_health_fix(_asked(HIDDEN))
    assert world["proposed"] == 1
    assert caught.value.report.errors[0].message == job.NO_CHANGE


@pytest.mark.parametrize(
    ("held", "written", "name"),
    [(SEARCH, HIDDEN, "search terms"), (HIDDEN, SEARCH, "hidden search terms")],
)
@pytest.mark.parametrize("also", [(), ("content.title",)])
async def test_a_kept_list_over_the_limit_is_refused_before_anything_is_reserved(
    world: dict[str, Any], held: str, written: str, name: str, also: tuple[str, ...]
) -> None:
    lists = {SEARCH: ["one term"], HIDDEN: ["one term"], held: terms("k", 26)}
    world["loaded"] = _base(draft(lists[SEARCH], lists[HIDDEN]), locked=(held,))
    with pytest.raises(JobFailed) as caught:
        await job.run_health_fix(_asked(SEARCH, HIDDEN, *also))
    assert (world["proposed"], world["reserved"]) == (0, 0)
    assert caught.value.report.error_code is ErrorCode.GENERATION_FAILED
    assert caught.value.report.errors[0].message == (
        f"The {name} alone are 259 bytes and this fix may not change them. The limit is 250 bytes"
        " for both keyword lists together. Shorten them in Review, then scan and fix again."
    )


def test_a_fix_with_room_or_with_no_keyword_target_is_not_refused(world: dict[str, Any]) -> None:
    over = draft(terms("k", 26), ["one term"])
    assert job._no_room(_base(over), [HIDDEN]) is not None  # not asked for counts as kept
    assert job._no_room(_base(over), [SEARCH]) is None
    assert job._no_room(_base(over), [SEARCH, HIDDEN]) is None
    assert job._no_room(_base(over), ["content.title"]) is None
    assert job._no_room(_base(draft(terms("k", 20), ["x"])), [HIDDEN]) is None
