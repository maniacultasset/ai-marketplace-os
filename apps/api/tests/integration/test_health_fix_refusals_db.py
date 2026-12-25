"""P0-6 (tech-lead doc v1.1 2.13; M5-02): a fix that fails one of the later safety checks is
dropped and never reaches approval, over the database, as app_rw, on the pipeline stub.

One test per check after the deterministic one, each driven through the real round code:

- **marketplace**: the adapter's validation dry run (`validate()`) answers a failed verdict. The
  real `fix_market.marketplace_validate` runs: the local adapter check against the database,
  then the real adapter input of the unsaved fix version (`_item`: preview source, family,
  stored schemas, `adapter_listing_for`), then the dry run. Only the adapter is faked (it
  records the `AdapterListing` it was sent, checked after the job), and the listing is given an
  account id and the check's switch is on, so the dry run is asked at all;
- **rescore**: the proposal changes the title but not the way the target issue asks (the stub
  evaluator keeps the T03 "missing fit" issue on any title that does not end with the stub fix
  suffix), so the re-score finds the issue neither resolved nor improved;
- **regression**: the proposal resolves the target issue (suffix kept) and adds the stub's
  `[weak-title]` marker, so the re-score shows a new High issue the fix did not target.

Each test's title change is the same every round (the plain stub's differs on a retry), so round 2 repeats round 1 and the fix is
dropped at once with round 1's reasons (`test_health_fix_api.py` covers the three-round path).
Each test then proves the same end: the check job fails `GENERATION_FAILED` "Kuinn couldn't fix
this safely: <why>", no apply job is queued, the fix is `rejected` with no after version or
after scan, no version is drafted, the deferred listing keeps its status, reason, approval and
current version, the fix's state moves are `proposed -> rejected` only, and the fix history
(both reads, over HTTP) shows round 1's four checks with the failing check's reasons in the
seller's words.
"""

from __future__ import annotations

import uuid
from collections.abc import Awaitable, Callable
from typing import Any

import httpx
import pytest

from .conftest import LOCAL_HOSTS
from .generation_support import GenWorld, gen_world
from .health_support import fix_events, run_fix, switch
from .test_health_fix_api import (
    FIX_KEY,
    _fix,
    _fix_row,
    _history,
    _job_of,
    _listing_history,
    _one,
    _read,
    _scanned,
    demo_defs,
)

__all__ = ["demo_defs", "gen_world"]
pytestmark = [pytest.mark.allow_hosts(LOCAL_HOSTS), pytest.mark.stub_only]

DRY_RUN_REASON = "item_type_keyword: the marketplace rejected the value (dry run)."
KEPT = ("status", "status_reason", "approved_version_id", "current_version_id")


@pytest.fixture(autouse=True)
def _on(monkeypatch: pytest.MonkeyPatch) -> None:
    switch(monkeypatch)  # Listing Health on for the worker and the API, as in prod


def _retitle(monkeypatch: pytest.MonkeyPatch, title: Callable[[str], str]) -> None:
    """The stub's fix with the title change replaced by `title(before)`."""
    from app.workers import fix_seam
    from mkos_pipeline.fix import propose_fix

    async def propose(request: Any, credentials: Any) -> Any:
        result = await propose_fix(request, credentials)
        changes = [
            (
                c.model_copy(update={"after": title(str(c.before))})
                if c.field_path == "content.title"
                else c
            )
            for c in result.changes
        ]
        return result.model_copy(update={"changes": changes})

    monkeypatch.setattr(fix_seam, "call_propose_fix", propose)


class _OnAccount:
    """The loaded listing as if it sold on a connected account (so the dry run is asked)."""

    def __init__(self, listing: Any, account: uuid.UUID) -> None:
        self._listing = listing
        self.marketplace_account_id = account

    def __getattr__(self, name: str) -> Any:
        return getattr(self._listing, name)


def _failing_dry_run(monkeypatch: pytest.MonkeyPatch) -> list[Any]:
    """The adapter's `validate()` answers a failed marketplace verdict; returns its calls."""
    import app.workers.adapters as adapters
    from app.adapters.base import MarketplaceValidation
    from app.core.config import get_settings
    from app.services.listing_health import fix_checks as fc
    from app.workers import fix_market

    # asked only while the switch is on, as before approval (`fix_market._stopped`)
    settings = get_settings().model_copy(update={"amazon_validation_preview_enabled": True})
    monkeypatch.setattr(fix_market, "get_settings", lambda: settings)
    calls: list[Any] = []
    real: Callable[..., Awaitable[Any]] = fix_market.marketplace_validate

    async def caps(_repo: Any) -> Any:
        return {}

    async def validate(item: Any, *, capabilities: Any) -> MarketplaceValidation:
        calls.append(item)
        return MarketplaceValidation(check=fc.failed("marketplace", [DRY_RUN_REASON]), dry_run=True)

    async def open_adapter(*_a: Any) -> Any:
        return type(
            "Adapter", (), {"capabilities": staticmethod(caps), "validate": staticmethod(validate)}
        )()

    async def on_account(tenant_id: uuid.UUID, listing: Any, version: Any, base: Any) -> Any:
        account = getattr(listing, "marketplace_account_id", None) or uuid.uuid4()
        return await real(tenant_id, _OnAccount(listing, account), version, base)

    monkeypatch.setattr(adapters, "open_adapter", open_adapter)
    monkeypatch.setattr(fix_market, "marketplace_validate", on_account)
    return calls


async def _refused(
    api: httpx.AsyncClient,
    world: GenWorld,
    *,
    outcomes: list[str],
    failing: str,
    reason: Callable[[str], bool],
    told: str,
) -> None:
    """Request a fix of the T03 issue, run its check job and prove the fix was dropped with
    round 1's `outcomes` (the four checks, in order) and a `failing` check whose stored reasons
    hold one `reason` accepts; the job's message and the history say it as `told`."""
    from app.services.listing_health.fix_checks import UNSAFE
    from app.workers.health_fix_job import REPEATED

    made, scan_id = await _scanned(world)
    before = world.listing(made.listing_id)
    versions = world.count("listing_versions", "listing_id = %s", [made.listing_id])
    response = await _fix(api, world, scan_id, {"issue_keys": [FIX_KEY]})
    assert response.status_code == 202, response.text
    fix_id = response.json()["fix"]["id"]
    job = _job_of(world, made.listing_id)

    assert await run_fix(world, job) is None  # no hand-over: no apply job
    status, code, message = _one(
        world,
        "SELECT status, error_code, error_report_json->'errors'->0->>'message'"
        " FROM job_runs WHERE id = %s",
        [job],
    )
    assert (status, code) == ("failed", "GENERATION_FAILED")
    assert message == f"{UNSAFE}: {told}"

    # never reaches approval: nothing drafted, nothing a person could approve
    assert _fix_row(world, fix_id) == {
        "state": "rejected",
        "after": None,
        "after_scan": None,
        "before": made.version_id,
    }
    assert world.count("listing_versions", "listing_id = %s", [made.listing_id]) == versions
    after = world.listing(made.listing_id)
    for column in KEPT:
        assert after[column] == before[column], column
    events = fix_events(world, fix_id)
    assert [e["to_state"] for e in events if e["kind"] == "state"] == ["proposed", "rejected"]
    stored = [e["validation"]["checks"] for e in events if e["kind"] == "validation"]
    assert not any(e["passed"] for e in events if e["kind"] == "validation")
    # the stored reasons keep the codes the engine reads
    kept = next(c["reasons"] for c in stored[0] if c["check"] == failing)
    assert any(reason(r) for r in kept), kept
    assert stored[1][0]["reasons"] == [REPEATED]

    [stopped] = [e for e in events if e["kind"] == "feedback"]
    assert (stopped["reason_code"], stopped["note"]) == ("job_failed", message)

    # the history reads it back over HTTP
    got = await api.get(_history(fix_id), headers=_read(world))
    assert got.status_code == 200, got.text
    history = got.json()["events"]
    rounds = [e for e in history if e["kind"] == "validation"]
    assert [e["round"] for e in rounds] == [1, 2]
    assert all(e["passed"] is False and e["version_id"] is None for e in rounds)
    first = {c["check"]: c for c in rounds[0]["checks"]}
    assert [c["check"] for c in rounds[0]["checks"]] == [
        "deterministic",
        "marketplace",
        "rescore",
        "regression",
    ]
    assert [c["outcome"] for c in rounds[0]["checks"]] == outcomes
    assert told in first[failing]["reasons"], first[failing]
    assert rounds[1]["checks"][0]["reasons"] == [
        "Kuinn wrote the same change as an earlier try that did not pass."
    ]
    listing = await api.get(_listing_history(made.listing_id), headers=_read(world))
    assert listing.status_code == 200, listing.text
    assert [e["id"] for e in listing.json()["events"]] == [e["id"] for e in history]


async def test_a_failed_marketplace_dry_run_drops_the_fix(
    api: httpx.AsyncClient, gen_world: GenWorld, demo_defs: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    from mkos_pipeline.fix import SUFFIX

    calls = _failing_dry_run(monkeypatch)
    _retitle(monkeypatch, lambda before: f"{before}{SUFFIX}")
    await _refused(
        api,
        gen_world,
        outcomes=["passed", "failed", "not_run", "not_run"],
        failing="marketplace",
        reason=lambda r: r == DRY_RUN_REASON,
        told="The new text did not pass the marketplace check.",
    )
    from app.adapters.base import AdapterListing

    assert len(calls) == 1  # round 1 asked the marketplace; round 2 repeated and ran no check
    sent = calls[0]  # the real adapter input, built from the unsaved fix version
    assert isinstance(sent, AdapterListing), type(sent)
    assert sent.idempotency_key == f"fix-check:{sent.listing_id}"
    assert sent.listing.content.title.endswith(SUFFIX)  # the proposed title, not the stored one


async def test_a_rescore_that_does_not_improve_the_issue_drops_the_fix(
    api: httpx.AsyncClient, gen_world: GenWorld, demo_defs: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    _retitle(monkeypatch, lambda before: f"{before} - stub")
    await _refused(
        api,
        gen_world,
        outcomes=["passed", "not_validated", "failed", "not_run"],
        failing="rescore",
        reason=lambda r: r == f"{FIX_KEY}: the fix did not resolve or improve the issue.",
        told="The fix did not solve this: Include the straight fit in the title.",
    )


async def test_a_regression_drops_the_fix(
    api: httpx.AsyncClient, gen_world: GenWorld, demo_defs: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    from mkos_pipeline.fix import SUFFIX

    _retitle(monkeypatch, lambda before: f"{before} [weak-title]{SUFFIX}")
    await _refused(
        api,
        gen_world,
        outcomes=["passed", "not_validated", "passed", "failed"],
        failing="regression",
        reason=lambda r: r.endswith(":weak_title: a new high issue."),
        told="A new problem showed up after the fix: Say what the product is and who it is for in"
        " the title.",
    )
