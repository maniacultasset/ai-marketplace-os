"""v2-3 T29 (AC11; B1, B3, D16): a `health` Inbox row is advisory. With an open health ERROR on
the listing's current version: the listing's `needs_you_count` and `display_state`, Home's
listing tiles and the approve gate are exactly as without it; it opens no question, queues no job
(no auto-fix, resolution or diagnosis run); and the Inbox list (`GET /issues`) and Home's Inbox
count show it."""

from __future__ import annotations

from typing import Any

import httpx
import pytest
from app.services.listing_health.mirror import CHECK_ACTION

from .conftest import LOCAL_HOSTS
from .generation_support import GenWorld, gen_world
from .review_support import OWNER, REVIEWER, generated, item, only_item, open_issue, post_approve

__all__ = ["gen_world"]
pytestmark = pytest.mark.allow_hosts(LOCAL_HOSTS)


def _headers(world: GenWorld, email: str) -> dict[str, str]:
    out = world.headers(email)
    out.pop("Idempotency-Key", None)
    return out


async def _views(api: httpx.AsyncClient, world: GenWorld, listing_id: Any) -> tuple[Any, Any]:
    detail = await api.get(f"/api/v1/listings/{listing_id}", headers=_headers(world, OWNER))
    home = await api.get("/api/v1/home/summary", headers=_headers(world, OWNER))
    assert detail.status_code == 200 and home.status_code == 200, (detail.text, home.text)
    body = detail.json()
    return (body["needs_you_count"], body["display_state"]), home.json()


def _jobs_and_tasks(world: GenWorld) -> tuple[int, int]:
    return (
        int(world.scalar("SELECT count(*) FROM job_runs")),
        int(world.scalar("SELECT count(*) FROM human_tasks")),
    )


@pytest.mark.parametrize(
    ("field_path", "error_code", "retry_class", "error_class", "check_id"),
    [
        ("content.title", "UNSUPPORTED_CLAIM", "ai_correct", "content_error", "T06"),
        # C02: the one mirrored check the seller acts on (`user_action`)
        ("listing", "MARKETPLACE_UNKNOWN_ERROR", "user_action", "unknown", "C02"),
    ],
)
async def test_open_health_error_changes_nothing_a_v1_seller_sees(
    api: httpx.AsyncClient,
    gen_world: GenWorld,
    field_path: str,
    error_code: str,
    retry_class: str,
    error_class: str,
    check_id: str,
) -> None:
    made = await generated(gen_world)
    before_listing, before_home = await _views(api, gen_world, made.listing_id)
    counts = _jobs_and_tasks(gen_world)
    issue = await open_issue(
        gen_world,
        made,
        source="health",
        field_path=field_path,
        error_code=error_code,
        severity="error",
        retry_class=retry_class,
        error_class=error_class,
        message=CHECK_ACTION[check_id],
        dedupe_key=f"health|{field_path}|{error_code}|check:{check_id}",
    )
    after_listing, after_home = await _views(api, gen_world, made.listing_id)
    assert after_listing == before_listing
    # B1: Home's listing tiles and words are unchanged; its Inbox count shows the row, as the
    # Inbox list does (V2:379 "go to the Inbox")
    assert after_home["inbox"]["issues"] == before_home["inbox"]["issues"] + 1
    assert after_home["inbox"]["questions"] == before_home["inbox"]["questions"]
    drop = {"as_of", "inbox"}
    assert {k: v for k, v in after_home.items() if k not in drop} == {
        k: v for k, v in before_home.items() if k not in drop
    }
    assert _jobs_and_tasks(gen_world) == counts  # no question, no auto-fix, resolution or diagnosis
    inbox = await api.get(
        "/api/v1/issues", params={"listing_id": str(made.listing_id)},
        headers=_headers(gen_world, OWNER),
    )  # fmt: skip
    assert inbox.status_code == 200, inbox.text
    shown = {row["id"]: row for row in inbox.json()["data"]}
    assert str(issue) in shown and shown[str(issue)]["source"] == "health"
    approved = only_item(await post_approve(api, gen_world, REVIEWER, [item(made)]))
    assert approved["http_status"] == 200, approved
    assert gen_world.scalar("SELECT status FROM listing_issues WHERE id = %s", [issue]) == "open"
