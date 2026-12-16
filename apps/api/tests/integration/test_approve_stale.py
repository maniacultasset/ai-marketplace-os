"""S19 T10 (DW2; AC 3; D3; DATABASE.md:823 G9): an approve names the current version, and that
version needs a passed `rules_engine` run with the currently resolved rules version, template
and facts digest."""

from __future__ import annotations

import dataclasses
import uuid
from typing import Any

import httpx
import pytest

from .conftest import LOCAL_HOSTS
from .generation_support import GenWorld, gen_world
from .publish_support import PubWorld, pub
from .review_support import (
    REVIEWER,
    decisions,
    edited,
    generated,
    item,
    only_item,
    post_approve,
)
from .test_health_adopt_sync import adopt_on

pytestmark = pytest.mark.allow_hosts(LOCAL_HOSTS)
__all__ = ["adopt_on", "gen_world", "pub"]
STALE = (409, "STALE_VERSION")


def _code(result: dict[str, Any]) -> tuple[int, str | None]:
    error = result["error"]
    return result["http_status"], None if error is None else error["error_code"]


async def test_approve_stale_version(api: httpx.AsyncClient, gen_world: GenWorld) -> None:
    """An older, a random and another tenant's version id answer the same item body."""
    first = await generated(gen_world)
    current = await edited(api, gen_world, first)
    bharat = await generated(gen_world, "operator@bharat.test")
    bodies = []
    for version in (first.version_id, uuid.uuid4(), bharat.version_id):
        body = {**item(current), "listing_version_id": str(version)}
        result = only_item(await post_approve(api, gen_world, REVIEWER, [body]))
        assert _code(result) == STALE
        bodies.append(result["error"]["errors"])
    assert bodies[0] == bodies[1] == bodies[2]
    assert decisions(gen_world, current.listing_id) == 0


def _bump_rules(world: GenWorld) -> None:
    """A rule revised after the run: the resolved rules version moves (admin login)."""
    world.conn.execute(
        "UPDATE rules SET revision = nextval('rules_revision_seq') WHERE id = (SELECT id FROM "
        "rules WHERE marketplace = 'amazon' AND tenant_id IS NULL ORDER BY id LIMIT 1)"
    )


def _shift(monkeypatch: pytest.MonkeyPatch, **change: Any) -> None:
    """The currently resolved pins differ from the stored run's in one field."""
    import app.services.review as review

    original = review.current_pins  # type: ignore[attr-defined]

    async def shifted(uow: Any, listing: Any) -> Any:
        return dataclasses.replace(await original(uow, listing), **change)

    monkeypatch.setattr(review, "current_pins", shifted)


async def test_approve_stale_run_rules_revision(
    api: httpx.AsyncClient, gen_world: GenWorld
) -> None:
    """A rule revised after the run raises the resolved rules version."""
    made = await generated(gen_world)
    _bump_rules(gen_world)
    result = only_item(await post_approve(api, gen_world, REVIEWER, [item(made)]))
    assert _code(result) == STALE
    assert gen_world.listing(made.listing_id)["status"] == "validated"


@pytest.mark.parametrize(
    "change",
    [{"template_version": 99}, {"template_id": uuid.uuid4()}, {"facts_digest": b"\x02" * 32}],
    ids=["promoted_template_version", "promoted_template", "facts_digest"],
)
async def test_approve_stale_run_pins(
    api: httpx.AsyncClient,
    gen_world: GenWorld,
    monkeypatch: pytest.MonkeyPatch,
    change: dict[str, Any],
) -> None:
    made = await generated(gen_world)
    _shift(monkeypatch, **change)
    assert _code(only_item(await post_approve(api, gen_world, REVIEWER, [item(made)]))) == STALE


async def test_approve_stale_run_no_passed_run(api: httpx.AsyncClient, gen_world: GenWorld) -> None:
    """A newer failed run with the same pins decides (the newest equal-pins run)."""
    made = await generated(gen_world)
    gen_world.conn.execute(
        "INSERT INTO validation_runs (tenant_id, listing_id, listing_version_id, marketplace, "
        "source, passed, error_report_json, attempt, rules_version, category_template_id, "
        "template_version, facts_digest, blocking_count, warning_count, created_at) "
        "SELECT tenant_id, listing_id, listing_version_id, marketplace, source, false, "
        "error_report_json, attempt, rules_version, category_template_id, template_version, "
        "facts_digest, 1, 0, created_at + interval '1 second' FROM validation_runs "
        "WHERE listing_version_id = %s AND source = 'rules_engine' "
        "ORDER BY created_at DESC LIMIT 1",
        [made.version_id],
    )
    assert _code(only_item(await post_approve(api, gen_world, REVIEWER, [item(made)]))) == STALE


async def test_approve_after_validate_refresh_ok(
    api: httpx.AsyncClient, gen_world: GenWorld
) -> None:
    """After a rule change, S18's `validate` writes a run with the fresh pins; approve passes."""
    from .products_support import bearer_for

    made = await generated(gen_world)
    _bump_rules(gen_world)
    assert _code(only_item(await post_approve(api, gen_world, REVIEWER, [item(made)]))) == STALE
    response = await api.post(
        "/api/v1/listings/validate",
        headers=bearer_for(gen_world, "operator@acme.test"),
        json={"listing_id": str(made.listing_id)},
    )
    assert response.status_code == 200 and response.json()["passed"] is True
    assert _code(only_item(await post_approve(api, gen_world, REVIEWER, [item(made)]))) == (
        200,
        None,
    )


# ---- v2-5 W2-A review gaps T1 and T3: the equal-pins run on a Kuinn and an adopted listing ----


def _failed_run(conn: Any, version_id: uuid.UUID, field: str) -> None:
    """A newer failed `rules_engine` run with the same pins whose one ERROR is on `field`."""
    from mkos_schemas.codes import ErrorCode
    from mkos_schemas.enums import ErrorSource, Severity
    from mkos_schemas.errors import ErrorItem, ErrorReport
    from psycopg.types.json import Jsonb

    report = ErrorReport(
        status="failed",
        errors=[
            ErrorItem(
                field=field,
                error_code=ErrorCode.MISSING_ATTRIBUTE,
                severity=Severity.ERROR,
                message="blocked",
                source=ErrorSource.RULES_ENGINE,
                retryable=False,
            )
        ],
    )
    conn.execute(
        "INSERT INTO validation_runs (tenant_id, listing_id, listing_version_id, marketplace, "
        "source, passed, error_report_json, attempt, rules_version, category_template_id, "
        "template_version, facts_digest, blocking_count, warning_count, created_at) "
        "SELECT tenant_id, listing_id, listing_version_id, marketplace, source, false, %s, "
        "attempt, rules_version, category_template_id, template_version, facts_digest, 1, 0, "
        "created_at + interval '1 second' FROM validation_runs "
        "WHERE listing_version_id = %s AND source = 'rules_engine' "
        "ORDER BY created_at DESC LIMIT 1",
        [Jsonb(report.model_dump(mode="json")), version_id],
    )


async def test_t1_a_kuinn_listing_with_only_an_mrp_error_is_stale_and_never_published(
    api: httpx.AsyncClient, gen_world: GenWorld
) -> None:
    """The adopted relaxation never reaches a Kuinn listing: a newest equal-pins run failed on
    `facts.mrp` alone still refuses the approve, and the listing cannot be published."""
    from .products_support import bearer_for

    made = await generated(gen_world)
    with gen_world.conn.transaction():
        gen_world.conn.execute("SET LOCAL session_replication_role = replica")
        gen_world.conn.execute(
            "UPDATE listings SET status = 'needs_review', status_reason = NULL WHERE id = %s",
            [made.listing_id],
        )
    _failed_run(gen_world.conn, made.version_id, "facts.mrp")
    assert _code(only_item(await post_approve(api, gen_world, REVIEWER, [item(made)]))) == STALE
    assert decisions(gen_world, made.listing_id) == 0
    response = await api.post(
        "/api/v1/listings/publish",
        headers={**bearer_for(gen_world, REVIEWER), "Idempotency-Key": str(uuid.uuid4())},
        json={"items": [{"listing_id": str(made.listing_id)}]},
    )
    if response.status_code < 300:
        (published,) = response.json()["items"]
        assert published.get("error") is not None, published
    jobs = gen_world.conn.execute(
        "SELECT count(*) FROM job_runs WHERE listing_id = %s AND kind = 'listing_publish'",
        [made.listing_id],
    ).fetchone()
    assert jobs is not None and jobs[0] == 0
    listing = gen_world.listing(made.listing_id)
    assert listing["status"] == "needs_review" and listing["approved_version_id"] is None


async def test_t3_an_adopted_run_with_an_in_diff_error_is_stale_from_the_digest(
    api: httpx.AsyncClient, pub: PubWorld, adopt_on: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The listing is reviewable (`needs_review`, so the status gate passes); the equal-pins run
    fails on `content.title`, the path its PATCH sends, so the digest gate answers 409 STALE."""
    from .test_adopted_edit_publish import _adopted_live, _approve, _edit_title

    listing_id, version_id, _sku = await _adopted_live(api, pub, monkeypatch)
    edited_body = await _edit_title(api, pub, listing_id, version_id, "Navy Cotton Kurta, Fit")
    version = uuid.UUID(edited_body["current_version_id"])
    assert pub.listing(listing_id)["status"] == "needs_review"
    _failed_run(pub.conn, version, "content.title")
    refused = await _approve(api, pub, listing_id, version)
    assert (refused["http_status"], refused["error"]["error_code"]) == STALE, refused
    assert pub.listing(listing_id)["status"] == "needs_review"
