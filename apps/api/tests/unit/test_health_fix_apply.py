"""Tech-lead doc v1.1 2.13, the deferred fix's apply job and what it writes.

Once the check job hands a deferred fix over, the listing is `generating` and there is no edge
back (design 0046 2.8 is not built), so the apply job refuses as little as it can: it does not
re-read the switch, and a deterministic re-check that no longer passes drafts the version
`blocked` instead of failing (a failure would move the listing to `failed`). Also pinned here:
the persist order the fix guard needs (`set_after`, the passing event of the version, then
`validated`), the shape of a `validation` event against the 0046 CHECKs, and the marketplace
seam's branches. Proved over the DB in `tests/integration/test_health_fix_safety_db.py`.
"""

from __future__ import annotations

import types
import uuid
from decimal import Decimal
from typing import Any

import pytest
from app.services.adapter_check import CHECK_FAILED_MESSAGE
from app.services.generation_result import BLOCKED
from app.services.listing_health import fix_checks as fc
from app.services.listing_health import report_fields as rf
from app.workers import fix_market
from app.workers import health_fix_job as job
from app.workers.errors import JobFailed
from app.workers.payloads import HealthFixPayload
from app.workers.registry import JobContext
from mkos_schemas.codes import ErrorCode
from mkos_schemas.enums import ErrorSource, JobKind
from mkos_schemas.errors import ErrorItem
from mkos_schemas.health import FixCheck

TENANT = uuid.uuid4()


def _passing() -> Any:
    return fc.validation_of(
        [
            fc.passed("deterministic"),
            _not_validated(),
            fc.passed("rescore"),
            fc.passed("regression"),
        ]
    )


def _not_validated() -> FixCheck:
    return FixCheck(check="marketplace", outcome="not_validated", reasons=[fix_market.NO_DRY_RUN])


def _apply_ctx() -> JobContext:
    payload = {
        "mode": "health_fix",
        "listing_id": str(uuid.uuid4()),
        "fix_id": str(uuid.uuid4()),
        "scan_id": str(uuid.uuid4()),
        "base_version_id": str(uuid.uuid4()),
        "issue_keys": ["t03:title_missing_fit"],
        "target_fields": ["content.title"],
        "checked_event_id": str(uuid.uuid4()),
        "version_id": str(uuid.uuid4()),
        "after_scan_id": str(uuid.uuid4()),
        "after_digest": "ab" * 32,
    }
    return JobContext(uuid.uuid4(), TENANT, JobKind.LISTING_GENERATE, "req-apply", payload)


def _loaded() -> Any:
    listing = types.SimpleNamespace(
        id=uuid.uuid4(), marketplace="amazon", status="generating", category="kurta"
    )
    rules = types.SimpleNamespace(
        template_id=None,
        template_version=1,
        template=None,
        ruleset=types.SimpleNamespace(rules_version=1),
    )
    return types.SimpleNamespace(
        listing=listing,
        defs=None,  # gone since the check: the apply job still drafts
        base=object(),
        base_version_id=uuid.uuid4(),
        locked=(),
        published=None,
        rules=rules,
        family=(object(), object()),
        rejections=(),
        created_by=uuid.uuid4(),
        deferred=False,
    )


class _EventUow:
    def __init__(self, event: Any) -> None:
        self.event = event

    async def __aenter__(self) -> Any:
        async def get_by_id(_id: Any) -> Any:
            return self.event

        return types.SimpleNamespace(fix_events=types.SimpleNamespace(get_by_id=get_by_id))

    async def __aexit__(self, *_a: Any) -> None:
        return None


@pytest.fixture
def apply(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    """The apply job with its I/O stubbed; `state["det"]` is today's deterministic outcome."""
    ctx = _apply_ctx()
    payload = HealthFixPayload.model_validate(ctx.payload)
    event = types.SimpleNamespace(
        id=payload.checked_event_id,
        kind="validation",
        passed=True,
        fix_id=payload.fix_id,
        version_id=None,
        round=2,
        validation=_passing().model_dump(mode="json"),
        changes=[{"field_path": "content.title"}],
        report={"stand": "in"},
        cost_usd=Decimal("0.03"),
    )
    state: dict[str, Any] = {"ctx": ctx, "event": event, "det": "passed", "plans": []}

    async def load(*_a: Any) -> Any:
        return _loaded()

    def switch(*_a: Any) -> bool:
        raise AssertionError("the apply job must not read the switch")

    def deterministic(*_a: Any) -> Any:
        if state["det"] == "passed":
            return fc.passed("deterministic")
        return fc.failed("deterministic", ["attributes.fabric: changed."])

    async def nothing(*_a: Any) -> None:
        return None

    def plan(**kw: Any) -> Any:
        state["plans"].append(kw)
        return types.SimpleNamespace(**kw)

    change = types.SimpleNamespace(field_path="content.title")
    monkeypatch.setattr(job, "v2_feature_on", switch)
    monkeypatch.setattr(job, "_load", load)
    monkeypatch.setattr(job, "tenant_uow", lambda _t: _EventUow(state["event"]))
    monkeypatch.setattr(job, "FixChange", types.SimpleNamespace(model_validate=lambda _c: change))
    monkeypatch.setattr(job, "HealthReport", types.SimpleNamespace(model_validate=lambda _r: {}))
    monkeypatch.setattr(job, "apply_changes", lambda *_a: object())
    monkeypatch.setattr(job, "changed_paths", lambda *_a: ("content.title",))
    monkeypatch.setattr(job, "_rules", lambda *_a, **_k: types.SimpleNamespace(blocking=[]))
    monkeypatch.setattr(job, "deterministic", deterministic)
    found = object()
    state["found"] = found

    async def market(_ctx: Any, _loaded: Any, _merged: Any, version_id: Any, _rules: Any) -> Any:
        state.setdefault("market_versions", []).append(version_id)
        return found

    monkeypatch.setattr(job, "market_findings", market)
    monkeypatch.setattr(job, "make_persist", lambda _plan: nothing)
    monkeypatch.setattr(job, "PersistPlan", plan)
    monkeypatch.setattr(job, "Pins", lambda **kw: types.SimpleNamespace(**kw))
    monkeypatch.setattr(job, "listing_facts_digest", lambda *_a: b"")
    return state


async def test_the_apply_job_does_not_read_the_switch(apply: dict[str, Any]) -> None:
    outcome: Any = await job.run_health_fix(apply["ctx"])
    assert outcome.persist is not None and outcome.result["status"] == "needs_review"


async def test_the_apply_job_scores_the_marketplace_check_as_the_scan_does(
    apply: dict[str, Any],
) -> None:
    """Review finding 2: the apply job's findings come from `market_findings` on the version it
    drafts (the scan's rules and marketplace check), not from the rules report alone."""
    outcome: Any = await job.run_health_fix(apply["ctx"])
    payload = HealthFixPayload.model_validate(apply["ctx"].payload)
    assert apply["market_versions"] == [payload.version_id]
    assert outcome.persist is not None


async def test_a_recheck_that_no_longer_passes_drafts_blocked_not_failed(
    apply: dict[str, Any],
) -> None:
    """The listing left its old status at hand-over: failing here would move it to `failed`."""
    apply["det"] = "failed"
    outcome: Any = await job.run_health_fix(apply["ctx"])
    [plan] = apply["plans"]
    assert plan["move"] is BLOCKED and outcome.result["status"] == "blocked"


@pytest.mark.parametrize(
    "change", [{"passed": False}, {"version_id": uuid.uuid4()}, {"fix_id": uuid.uuid4()}]
)
async def test_an_event_that_is_not_this_fixs_pass_still_fails_closed(
    apply: dict[str, Any], change: dict[str, Any]
) -> None:
    apply["event"] = types.SimpleNamespace(**{**vars(apply["event"]), **change})
    with pytest.raises(JobFailed) as caught:
        await job.run_health_fix(apply["ctx"])
    assert caught.value.report.errors[0].message == job.CHANGED


# ---- the persist of a passing fix, on a fake unit of work ----


class _Fake:
    def __init__(self) -> None:
        self.calls: list[tuple[Any, ...]] = []
        outer = self

        async def version_get(_listing: Any, _id: Any) -> Any:
            return types.SimpleNamespace(content_json={"content": {"title": "x"}})

        async def set_after(*args: Any) -> bool:
            outer.calls.append(("set_after", args[1]))
            return True

        async def add_event(_fix: Any, _listing: Any, kind: str, **kw: Any) -> Any:
            outer.calls.append(("event", kind, kw))
            return types.SimpleNamespace(id=kw["id"])

        async def move(_id: Any, *, from_states: Any, to: str, at: Any) -> bool:
            outer.calls.append(("move", tuple(from_states), to))
            return True

        self.listing_versions = types.SimpleNamespace(get=version_get)
        self.optimization_versions = types.SimpleNamespace(set_after=set_after, move=move)
        self.fix_events = types.SimpleNamespace(add_event=add_event)


@pytest.mark.parametrize("reason_code", [None, job.APPLIED])
async def test_the_pass_is_written_before_validated_in_one_persist(
    apply: dict[str, Any], monkeypatch: pytest.MonkeyPatch, reason_code: str | None
) -> None:
    async def nothing(*_a: Any, **_k: Any) -> None:
        return None

    monkeypatch.setattr(job, "store_report", nothing)
    monkeypatch.setattr(job, "content_digest", lambda _c: b"d" * 32)
    ctx = apply["ctx"]
    payload = HealthFixPayload.model_validate(ctx.payload)
    version_id = uuid.uuid4()
    score = job._Score(
        types.SimpleNamespace(scan_id=uuid.uuid4()),  # type: ignore[arg-type]
        types.SimpleNamespace(),  # type: ignore[arg-type]
        b"d" * 32,
        Decimal("0.02"),
        types.SimpleNamespace(),  # type: ignore[arg-type]
    )
    draft = job._Draft(
        object(),  # type: ignore[arg-type]
        ("content.title",),
        types.SimpleNamespace(blocking=[]),
        version_id,
        score,
        _passing(),
        2,
        (),
        Decimal("0.05"),
        reason_code=reason_code,
    )
    outcome: Any = job._draft(ctx, _loaded(), payload, draft)
    fake = _Fake()
    await outcome.persist(fake)
    assert [c[0] for c in fake.calls] == ["set_after", "event", "move"]
    _kind, kind, event = fake.calls[1]
    assert kind == "validation" and event["version_id"] == version_id
    assert event["passed"] is True and event["validation"]["passed"] is True
    assert event["round"] == 2 and event["cost_usd"] == Decimal("0.05")
    assert event.get("reason_code") == reason_code
    assert fake.calls[2] == ("move", ("proposed",), "validated")


# ---- a validation event against the 0046 CHECKs ----


def test_a_failed_rounds_event_fits_the_0046_checks(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(rf, "stored_report", lambda _r: {"overall": "fair"})
    validation = fc.validation_of(
        [fc.passed("deterministic"), _not_validated(), fc.failed("rescore", ["t: no"])]
    )
    change: Any = types.SimpleNamespace(model_dump=lambda **_k: {"field_path": "content.title"})
    score: Any = types.SimpleNamespace(report=object())
    rnd = job._Round(validation, uuid.uuid4(), Decimal("0.02"), changes=(change,), score=score)
    event = job._event(_apply_ctx(), rnd, 3, version_id=None, with_report=True)
    # ck_fix_events_passed: a JSON boolean equal to the column; ck_fix_events_validation_round
    assert isinstance(event["validation"], dict) and event["validation"]["passed"] is False
    assert event["passed"] is False and event["round"] == 3 >= 1
    # ck_fix_events_changes / _report: an array and an object; no reason code on a check row
    assert isinstance(event["changes"], list) and isinstance(event["report"], dict)
    assert "reason_code" not in event and event["cost_usd"] >= 0
    assert [c["outcome"] for c in event["validation"]["checks"]] == [
        "passed",
        "not_validated",
        "failed",
        "not_run",
    ]


def test_an_oversized_jsonb_value_is_left_out_not_a_failed_insert() -> None:
    assert job._json_or_none({"x": "y" * (job.MAX_EVENT_JSON + 1)}) is None
    assert job._json_or_none([1]) == [1]


# ---- the marketplace seam (`fix_market.marketplace_validate`) ----


class _Uow:
    def __init__(self, fail: bool = False, stopped: bool = False) -> None:
        self.fail, self.stopped = fail, stopped
        self.asked: list[Any] = []  # the accounts whose stop was read

    async def __aenter__(self) -> Any:
        if self.fail:
            raise RuntimeError("read failed")
        return types.SimpleNamespace(session=object(), resolution=self)

    async def preview_breaker_open(self, account: Any) -> bool:
        self.asked.append(account)
        return self.stopped

    async def __aexit__(self, *_a: Any) -> None:
        return None


LISTING = types.SimpleNamespace(
    id=uuid.uuid4(), marketplace="amazon", marketplace_account_id=uuid.uuid4()
)
VERSION: Any = object()
BASE: Any = object()


def _blocking(field: str, message: str, code: ErrorCode = ErrorCode.VALIDATION_FAILED) -> Any:
    item = ErrorItem(
        field=field,
        error_code=code,
        message=message,
        source=ErrorSource.SCHEMA,
        retryable=False,
    )
    return types.SimpleNamespace(blocking=[item])


def _items(*made: Any) -> Any:
    return types.SimpleNamespace(blocking=[i for m in made for i in m.blocking])


BARCODE = _blocking("facts.identifier", "Add a barcode.", ErrorCode.IDENTIFIER_MISSING)
TOO_LONG = _blocking("content.bullets", "Too long.")
CHECK_FAILED = _blocking("listing", CHECK_FAILED_MESSAGE, ErrorCode.INTERNAL_ERROR)


@pytest.fixture
def market(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    clean = types.SimpleNamespace(blocking=[])
    state: dict[str, Any] = {
        "local": clean,
        "before": clean,
        "dry": False,
        "seen": [],
        "uow": _Uow(),
        "settings": types.SimpleNamespace(
            amazon_validation_preview_enabled=True, amazon_publish_enabled=True
        ),
    }

    async def adapter_check(_uow: Any, _listing_id: Any, *, version: Any = None) -> Any:
        state["seen"].append(version)
        return state["local"] if version is VERSION else state["before"]

    async def item(*_a: Any) -> Any:
        return object()

    monkeypatch.setattr(fix_market, "tenant_uow", lambda _t: state["uow"])
    monkeypatch.setattr(fix_market, "get_settings", lambda: state["settings"], raising=False)
    monkeypatch.setattr(fix_market, "adapter_check", adapter_check)
    monkeypatch.setattr(fix_market, "has_dry_run", lambda: state["dry"])
    monkeypatch.setattr(fix_market, "_item", item)
    return state


async def test_a_failed_read_fails_the_check(
    market: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(fix_market, "tenant_uow", lambda _t: _Uow(fail=True))
    check = await fix_market.marketplace_validate(TENANT, LISTING, VERSION)
    assert (check.outcome, check.reasons) == ("failed", [fix_market.COULD_NOT_RUN])
    assert fix_market.could_not_run(check)


async def test_a_blocking_item_the_fix_adds_fails_the_check(market: dict[str, Any]) -> None:
    market["local"] = TOO_LONG
    check = await fix_market.marketplace_validate(TENANT, LISTING, VERSION, BASE)
    assert (check.outcome, check.reasons) == ("failed", ["content.bullets: Too long."])
    assert not fix_market.could_not_run(check)  # a verdict on the version: a retry may help
    assert market["seen"] == [VERSION, BASE]  # the base is checked as given, not re-read


async def test_a_pre_existing_blocker_is_noted_not_failed(market: dict[str, Any]) -> None:
    """Prod: a listing with no barcode, a fix that only rewrites the bullets. The barcode item
    was on the base already, so the round goes on, labelled, and the dry run is skipped."""
    market["local"] = market["before"] = BARCODE
    market["dry"] = True
    check = await fix_market.marketplace_validate(TENANT, LISTING, VERSION, BASE)
    assert check.outcome == "not_validated"
    assert check.reasons == [f"{fix_market.PRE_EXISTING}: facts.identifier: Add a barcode."]
    assert not fix_market.could_not_run(check)


async def test_a_new_blocker_next_to_a_pre_existing_one_fails(market: dict[str, Any]) -> None:
    market["before"] = BARCODE
    market["local"] = _items(BARCODE, TOO_LONG)
    check = await fix_market.marketplace_validate(TENANT, LISTING, VERSION, BASE)
    assert (check.outcome, check.reasons) == ("failed", ["content.bullets: Too long."])


async def test_the_same_field_with_a_new_message_counts_as_new(market: dict[str, Any]) -> None:
    market["before"] = TOO_LONG
    market["local"] = _blocking("content.bullets", "Bullet 2 is empty.")
    check = await fix_market.marketplace_validate(TENANT, LISTING, VERSION, BASE)
    assert (check.outcome, check.reasons) == ("failed", ["content.bullets: Bullet 2 is empty."])


async def test_a_base_with_no_version_given_reads_the_current_one(
    market: dict[str, Any],
) -> None:
    market["local"] = market["before"] = BARCODE
    check = await fix_market.marketplace_validate(TENANT, LISTING, VERSION)
    assert check.outcome == "not_validated" and market["seen"] == [VERSION, None]


@pytest.mark.parametrize("side", ["local", "before"])
@pytest.mark.parametrize("broken", [None, CHECK_FAILED])
async def test_a_check_that_could_not_run_on_either_side_fails_closed(
    market: dict[str, Any], side: str, broken: Any
) -> None:
    """Never matched away: both sides failing to check would look like a pre-existing item."""
    market["local"] = market["before"] = BARCODE
    market[side] = broken
    check = await fix_market.marketplace_validate(TENANT, LISTING, VERSION, BASE)
    assert check.outcome == "failed" and fix_market.could_not_run(check)


async def test_both_sides_failing_to_check_fails_closed(market: dict[str, Any]) -> None:
    market["local"] = market["before"] = CHECK_FAILED
    check = await fix_market.marketplace_validate(TENANT, LISTING, VERSION, BASE)
    assert (check.outcome, check.reasons) == ("failed", [fix_market.COULD_NOT_RUN])


async def test_a_local_check_that_could_not_run_fails_closed(market: dict[str, Any]) -> None:
    market["local"] = None
    check = await fix_market.marketplace_validate(TENANT, LISTING, VERSION)
    assert check.outcome == "failed" and fix_market.could_not_run(check)


async def test_no_dry_run_is_not_marketplace_validated(market: dict[str, Any]) -> None:
    check = await fix_market.marketplace_validate(TENANT, LISTING, VERSION)
    assert (check.outcome, check.reasons) == ("not_validated", [fix_market.NO_DRY_RUN])


@pytest.mark.parametrize(
    ("has_validate", "cell", "reason"),
    [
        (True, "api_validated", fix_market.NO_ACCOUNT),
        (True, "unsupported", fix_market.NO_DRY_RUN),  # an account would not help
        (True, None, fix_market.NO_DRY_RUN),
        (False, "api_validated", fix_market.NO_DRY_RUN),
    ],
)
async def test_a_listing_on_no_account_says_so_only_where_a_dry_run_exists(
    market: dict[str, Any],
    monkeypatch: pytest.MonkeyPatch,
    has_validate: bool,
    cell: str | None,
    reason: str,
) -> None:
    import app.repositories.capabilities as capabilities
    from mkos_schemas.marketplace_config import CapabilityRow

    async def current(marketplace: str) -> dict[str, CapabilityRow]:
        assert marketplace == "amazon"
        if cell is None:
            return {}
        row = {"capability": "validate_dry_run", "access": "yes", "status": cell, "fields": []}
        return {"validate_dry_run": CapabilityRow.model_validate(row)}

    source = types.SimpleNamespace(current=current)
    monkeypatch.setattr(capabilities, "CapabilityRepository", lambda _s: source)
    market["dry"] = has_validate
    listing = types.SimpleNamespace(
        id=uuid.uuid4(), marketplace="amazon", marketplace_account_id=None
    )
    check = await fix_market.marketplace_validate(TENANT, listing, VERSION)
    assert (check.outcome, check.reasons) == ("not_validated", [reason])


def _adapter(monkeypatch: pytest.MonkeyPatch, result: Any) -> list[Any]:
    import app.repositories.capabilities as capabilities
    import app.services.remote_preview as remote_preview
    import app.workers.adapters as adapters

    opened: list[Any] = []

    async def caps(_repo: Any) -> Any:
        return {}

    async def validate(_item: Any, *, capabilities: Any) -> Any:
        if isinstance(result, Exception):
            raise result
        return result

    async def open_adapter(*_a: Any) -> Any:
        return types.SimpleNamespace(capabilities=caps, validate=validate)

    async def open_breaker(_uow: Any, account: Any) -> None:
        opened.append(account)

    monkeypatch.setattr(adapters, "open_adapter", open_adapter)
    monkeypatch.setattr(capabilities, "CapabilityRepository", lambda _s: None)
    monkeypatch.setattr(remote_preview, "open_breaker", open_breaker)
    return opened


async def test_the_adapters_dry_run_is_the_check(
    market: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    market["dry"] = True
    _adapter(monkeypatch, types.SimpleNamespace(check=fc.passed("marketplace")))
    check = await fix_market.marketplace_validate(TENANT, LISTING, VERSION)
    assert check.outcome == "passed"


async def test_the_dry_run_is_not_asked_while_its_switch_is_off(
    market: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    market["dry"] = True
    market["settings"].amazon_validation_preview_enabled = False
    _adapter(monkeypatch, AssertionError("the marketplace was called"))
    check = await fix_market.marketplace_validate(TENANT, LISTING, VERSION)
    assert (check.outcome, check.reasons) == ("not_validated", [fix_market.DRY_RUN_OFF])


async def test_the_dry_run_is_not_asked_while_publishing_is_paused(
    market: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """The client would refuse the call, and the fix would be lost after its rewrite was paid."""
    market["dry"] = True
    market["settings"].amazon_publish_enabled = False
    _adapter(monkeypatch, AssertionError("the marketplace was called"))
    check = await fix_market.marketplace_validate(TENANT, LISTING, VERSION)
    assert (check.outcome, check.reasons) == ("not_validated", [fix_market.PUBLISH_PAUSED])


async def test_the_dry_run_is_not_asked_while_the_account_is_stopped(
    market: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    market["dry"] = True
    market["uow"] = _Uow(stopped=True)
    _adapter(monkeypatch, AssertionError("the marketplace was called"))
    check = await fix_market.marketplace_validate(TENANT, LISTING, VERSION)
    assert (check.outcome, check.reasons) == ("not_validated", [fix_market.DRY_RUN_STOPPED])
    assert market["uow"].asked == [LISTING.marketplace_account_id]


async def test_another_marketplace_does_not_read_the_amazon_switch(
    market: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    market["dry"] = True
    market["settings"].amazon_validation_preview_enabled = False
    _adapter(monkeypatch, types.SimpleNamespace(check=fc.passed("marketplace")))
    listing = types.SimpleNamespace(
        id=uuid.uuid4(), marketplace="flipkart", marketplace_account_id=uuid.uuid4()
    )
    check = await fix_market.marketplace_validate(TENANT, listing, VERSION)
    assert check.outcome == "passed"


async def test_an_adapter_error_fails_closed(
    market: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    market["dry"] = True
    _adapter(monkeypatch, RuntimeError("down"))
    check = await fix_market.marketplace_validate(TENANT, LISTING, VERSION)
    assert check.outcome == "failed" and fix_market.could_not_run(check)


async def test_an_applied_dry_run_opens_the_breaker_and_fails(
    market: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    market["dry"] = True
    result = types.SimpleNamespace(check=fc.passed("marketplace"), applied=True)
    opened = _adapter(monkeypatch, result)
    check = await fix_market.marketplace_validate(TENANT, LISTING, VERSION)
    assert check.outcome == "failed" and opened == [LISTING.marketplace_account_id]


async def test_a_dry_run_that_could_not_run_ends_the_rounds(
    market: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    market["dry"] = True
    result = types.SimpleNamespace(
        check=FixCheck(check="marketplace", outcome="failed", reasons=["Throttled."]),
        could_not_run=True,
    )
    _adapter(monkeypatch, result)
    check = await fix_market.marketplace_validate(TENANT, LISTING, VERSION)
    assert check.reasons == [fix_market.COULD_NOT_RUN, "Throttled."]
    assert fix_market.could_not_run(check)
