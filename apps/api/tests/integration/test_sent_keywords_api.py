"""Both keyword lists are sent as one value of at most 250 bytes: a fresh draft, a regenerate with
a locked list and a section rewrite are saved within it, and a draft whose stored check passed
before the check read both lists is refused at the approve and blocked on its next read, once
per fault. A version approved before then is refused at the publish, until its keywords are edited
and approved again. The rule itself: `tests/unit/test_sent_keywords.py`."""

from __future__ import annotations

import json
import uuid
from typing import Any

import httpx
import pytest

from .conftest import LOCAL_HOSTS
from .generation_support import GenWorld, gen_world
from .products_support import bearer_for
from .ptd_support import store
from .publish_support import PubWorld, approved, post_publish, pub, publish_and_run
from .review_support import (
    OPERATOR,
    OWNER,
    REVIEWER,
    Made,
    generated,
    item,
    only_item,
    post_approve,
    run_job,
)
from .test_section_regenerate import _content, _lock, _regenerate

pytestmark = pytest.mark.allow_hosts(LOCAL_HOSTS)
__all__ = ["gen_world", "pub"]
SEARCH = [f"kurta{i:02d}xx" for i in range(14)]  # 139 bytes joined
HIDDEN = [f"cotton{i:02d}x" for i in range(13)]  # 129 bytes joined; both together 269


def _model_writes(monkeypatch: pytest.MonkeyPatch, search: list[str], hidden: list[str]) -> None:
    from mkos_pipeline import graph

    build = graph.build_listing

    def written(*args: Any, **kwargs: Any) -> Any:
        built = build(*args, **kwargs)
        keywords = built.keywords.model_copy(
            update={"search_terms": search, "hidden_terms": hidden}
        )
        return built.model_copy(update={"keywords": keywords})

    monkeypatch.setattr(graph, "build_listing", written)


def _overfill(world: GenWorld, made: Made) -> None:
    """The version as one written before the check read both lists: its stored run passed."""
    with world.conn.transaction():
        world.conn.execute("SET LOCAL session_replication_role = replica")
        world.conn.execute(
            "UPDATE listing_versions SET content_json = jsonb_set(content_json, '{keywords}', "
            "%s::jsonb) WHERE id = %s",
            [json.dumps({"search_terms": SEARCH, "hidden_terms": HIDDEN}), made.version_id],
        )


def _keywords(world: GenWorld, listing_id: uuid.UUID) -> dict[str, Any]:
    version = world.listing(listing_id)["current_version_id"]
    return _content(world, version)["keywords"]  # type: ignore[no-any-return]


async def test_a_fresh_draft_is_saved_within_the_limit(
    gen_world: GenWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    _model_writes(monkeypatch, SEARCH, HIDDEN)
    made = await generated(gen_world)
    assert gen_world.listing(made.listing_id)["status"] == "validated"
    assert _keywords(gen_world, made.listing_id) == {
        "search_terms": SEARCH,
        "hidden_terms": HIDDEN[:-2],
    }


@pytest.mark.parametrize("sections", [(), ("keywords",)], ids=["whole", "section"])
async def test_a_regenerate_fits_beside_a_locked_list(
    gen_world: GenWorld, monkeypatch: pytest.MonkeyPatch, sections: tuple[Any, ...]
) -> None:
    _model_writes(monkeypatch, SEARCH, ["cotton set"])
    made = await generated(gen_world)
    _lock(gen_world, made.listing_id, ["keywords.search_terms"])
    _model_writes(monkeypatch, ["other term"], HIDDEN)
    accepted = await _regenerate(gen_world, made.listing_id, sections)
    await run_job(accepted.job_id)
    assert gen_world.listing(made.listing_id)["status"] in ("validated", "needs_review")
    assert _keywords(gen_world, made.listing_id) == {
        "search_terms": SEARCH,
        "hidden_terms": HIDDEN[:-2],
    }


async def test_an_older_pass_is_refused_at_the_approve(
    api: httpx.AsyncClient, gen_world: GenWorld
) -> None:
    made = await generated(gen_world)
    _overfill(gen_world, made)
    got = only_item(await post_approve(api, gen_world, REVIEWER, [item(made)]))
    assert got["http_status"] == 422
    assert [(e["field"], e["error_code"]) for e in got["error"]["errors"]] == [
        ("keywords.hidden_terms", "BYTE_BUDGET_EXCEEDED")
    ]
    assert "269 bytes" in got["error"]["errors"][0]["message"]
    assert gen_world.listing(made.listing_id)["approved_version_id"] is None


@pytest.mark.parametrize("defined", [False, True], ids=["no_definition", "definition"])
async def test_an_older_pass_is_blocked_on_read_with_one_problem(
    api: httpx.AsyncClient, gen_world: GenWorld, defined: bool
) -> None:
    from app.adapters.amazon import schema_check
    from tests.support.fake_marketplace import ptd_fixture

    schema_check.clear_cache()
    made = await generated(gen_world)
    if defined:
        store(gen_world.conn, json.loads(ptd_fixture("KURTA.schema.json")))
    _overfill(gen_world, made)
    url = f"/api/v1/listings/{made.listing_id}"
    runs = []
    for _ in range(2):  # the second read finds nothing new
        read = await api.get(url, headers=gen_world.headers(OPERATOR))
        assert read.status_code == 200, read.text
        assert read.json()["status"] == "blocked"
        runs.append(gen_world.count("validation_runs", "listing_id = %s", [made.listing_id]))
    assert runs[0] == runs[1]
    found = gen_world.conn.execute(
        "SELECT source, field_path FROM listing_issues WHERE listing_id = %s AND status = 'open' "
        "AND error_code = 'BYTE_BUDGET_EXCEEDED'",
        [made.listing_id],
    ).fetchall()
    assert found == [("rules_engine", "keywords.hidden_terms")]
    schema_check.clear_cache()


async def test_an_approved_listing_is_left_alone_on_read(
    api: httpx.AsyncClient, gen_world: GenWorld
) -> None:
    made = await generated(gen_world)
    got = only_item(await post_approve(api, gen_world, REVIEWER, [item(made)]))
    assert got["http_status"] == 200
    _overfill(gen_world, made)
    read = await api.get(f"/api/v1/listings/{made.listing_id}", headers=gen_world.headers(OWNER))
    assert read.json()["status"] == "approved"


async def test_an_older_approval_is_refused_at_the_publish_until_it_is_edited(
    api: httpx.AsyncClient, pub: PubWorld
) -> None:
    old, fine = await approved(pub), await approved(pub)
    _overfill(pub.world, old)
    response = await post_publish(
        api, pub, OPERATOR, [{"listing_id": str(one.listing_id)} for one in (old, fine)]
    )
    assert response.status_code == 202, response.text
    refused, sent = response.json()["items"]
    assert (sent["http_status"], sent["listing_status"]) == (202, "publishing")
    assert (refused["http_status"], refused["listing_status"]) == (422, "approved")
    assert [(e["field"], e["error_code"]) for e in refused["error"]["errors"]] == [
        ("keywords.hidden_terms", "BYTE_BUDGET_EXCEEDED")
    ]
    assert "269 bytes" in refused["error"]["errors"][0]["message"]
    row = pub.listing(old.listing_id)
    assert (row["status"], row["approved_version_id"]) == ("approved", old.version_id)
    assert pub.submissions(old.listing_id) == []
    # the way on: shorten the keywords, approve again, publish
    edit = await api.patch(
        f"/api/v1/listings/{old.listing_id}/content",
        headers={**bearer_for(pub.world, OWNER), "If-Match": f'"{old.version_id}"'},
        json={
            "content": {
                "title": "Cotton Kurta Set",
                "bullets": ["Soft cotton fabric"],
                "description": "A cotton kurta set with a straight fit.",
            },
            "keywords": {"search_terms": SEARCH, "hidden_terms": HIDDEN[:-2]},
        },
    )
    assert edit.status_code == 200, edit.text
    new = Made(old.listing_id, uuid.UUID(edit.json()["current_version_id"]), old.job_id)
    got = only_item(await post_approve(api, pub.world, REVIEWER, [item(new)]))
    assert got["http_status"] == 200, got
    await publish_and_run(api, pub, new)
    assert len(pub.submissions(old.listing_id)) == 1
