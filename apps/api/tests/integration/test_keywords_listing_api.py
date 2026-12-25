"""v2-6 (Week 2; AC11) [DB]: the keyword routes over HTTP, with their case matrices: the latest
set and the apply (a V1 seller edit of the search terms).

The demo KURTA-001 x amazon listing (validated, v1 current) carries keyword sets seeded straight
into `listing_keyword_sets` (the scan store's own writes are `test_keyword_set_store.py`). Every
route answers 501 unless `KEYWORDS_ENABLED` and `LISTING_HEALTH_ENABLED` are both on for the
caller's tenant."""

from __future__ import annotations

import json
import uuid
from collections.abc import Iterator
from datetime import UTC, datetime
from decimal import Decimal
from typing import Any

import httpx
import pytest
from psycopg.types.json import Jsonb

from . import factories as f
from .conftest import LOCAL_HOSTS
from .generation_support import GenWorld, gen_world, pin_current_template, set_status
from .ops_support import job_run
from .products_support import bad_bearer

pytestmark = pytest.mark.allow_hosts(LOCAL_HOSTS)
__all__ = ["gen_world"]

OPERATOR = "operator@acme.test"
DEMAND = {"volume": None, "trend": None, "provider": None, "fetched_at": None}


def term(text: str, relevance: str, source: str = "keyword_writer") -> dict[str, Any]:
    return {"term": text, "source": source, **DEMAND, "relevance": relevance,
            "placements": [], "covered": False}  # fmt: skip


CLUSTERS: list[dict[str, Any]] = [
    {
        "kind": "primary",
        "terms": [
            term("linen shirt", "high", "facts"),
            term("summer shirt", "medium"),
            term("cheap shirt", "low"),
        ],
    },
    {"kind": "wrong_intent", "terms": [term("linen fabric roll", "wrong", "category_seed")]},
]


@pytest.fixture
def keywords_on(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    from app.core.config import get_settings

    monkeypatch.setenv("KEYWORDS_ENABLED", "on")
    monkeypatch.setenv("LISTING_HEALTH_ENABLED", "on")
    get_settings.cache_clear()
    yield
    get_settings.cache_clear()


def seeded(world: GenWorld, status: str = "validated") -> tuple[uuid.UUID, uuid.UUID]:
    listing_id = world.listing_of(world.product("acme", "KURTA-001"))
    assert listing_id is not None
    set_status(world, listing_id, status)
    version = world.listing(listing_id)["current_version_id"]
    assert version is not None
    pin_current_template(world, version)
    return listing_id, version


def keyword_set(
    world: GenWorld, listing_id: uuid.UUID, version: uuid.UUID, **columns: Any
) -> uuid.UUID:
    columns.setdefault("clusters", Jsonb(CLUSTERS))
    return f.listing_keyword_set(world.conn, world.tenant("acme"), listing_id, version, **columns)


def url(listing_id: uuid.UUID | str, tail: str = "") -> str:
    return f"/api/v1/keywords/listings/{listing_id}{tail}"


def read_headers(world: GenWorld, email: str = OPERATOR) -> dict[str, str]:
    out = world.headers(email)
    out.pop("Idempotency-Key")
    return out


# ---- keywords_listing_get ----


@pytest.mark.endpoint("keywords_listing_get", case="success")
@pytest.mark.parametrize("email", ["owner@acme.test", OPERATOR, "reviewer@acme.test"])
async def test_get_success(
    api: httpx.AsyncClient, gen_world: GenWorld, keywords_on: None, email: str
) -> None:
    listing_id, version = seeded(gen_world)
    set_id = keyword_set(gen_world, listing_id, version)
    response = await api.get(url(listing_id), headers=read_headers(gen_world, email))
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["listing_id"] == str(listing_id)
    found = body["keyword_set"]
    assert found["id"] == str(set_id) and found["stale"] is False
    assert [c["kind"] for c in found["clusters"]] == ["primary", "wrong_intent"]
    first = found["clusters"][0]["terms"][0]
    assert first["source"] == "facts"  # every keyword names its source
    assert all(first[k] is None for k in DEMAND)  # and carries no invented demand
    assert found["coverage"] == [{"kind": "primary", "covered_in": ["title"]}]


async def test_get_none_then_the_newest(
    api: httpx.AsyncClient, gen_world: GenWorld, keywords_on: None
) -> None:
    listing_id, version = seeded(gen_world)
    response = await api.get(url(listing_id), headers=read_headers(gen_world))
    assert response.status_code == 200 and response.json()["keyword_set"] is None
    assert response.json()["scanned_without_keywords"] is False  # no scan has looked yet
    assert response.json()["search_terms_space"] is None  # no stored definition, so no limit
    keyword_set(gen_world, listing_id, version, created_at="2026-12-07T09:00:00Z")
    newest = keyword_set(gen_world, listing_id, version, created_at="2026-12-07T10:00:00Z")
    response = await api.get(url(listing_id), headers=read_headers(gen_world))
    assert response.json()["keyword_set"]["id"] == str(newest)


async def test_get_tells_a_scan_that_found_none_from_no_scan(
    api: httpx.AsyncClient, gen_world: GenWorld, keywords_on: None
) -> None:
    listing_id, version = seeded(gen_world)
    tenant = gen_world.tenant("acme")

    def scan(result: dict[str, Any]) -> None:
        scan_id = uuid.uuid4()
        when = datetime.now(UTC)
        job = job_run(
            gen_world.conn,
            tenant,
            kind="health_scan",
            queue="scan",
            entity_type="health_scan",
            entity_id=scan_id,
            listing_id=listing_id,
            status="succeeded",
            started_at=when,
            finished_at=when,
            result_json={"status": "succeeded", "scan_id": str(scan_id), **result},
        )
        f.health_scan(
            gen_world.conn,
            tenant,
            id=scan_id,
            listing_id=listing_id,
            listing_version_id=version,
            job_run_id=job,
            status="succeeded",
            report=Jsonb({"band": "healthy"}),
            engine_version="stub-1",
            checks_version=3,
            band="healthy",
            coverage=Decimal("0.9"),
            confidence="high",
        )

    async def said() -> bool:
        got = await api.get(url(listing_id), headers=read_headers(gen_world))
        assert got.status_code == 200 and got.json()["keyword_set"] is None
        return bool(got.json()["scanned_without_keywords"])

    scan({})  # a scan from before keywords were on: scanning again is the right advice
    assert await said() is False
    scan({"keywords": {"answer": "none", "listing_version_id": str(version)}})
    assert await said() is True


async def test_get_is_stale_once_the_current_version_moves(
    api: httpx.AsyncClient, gen_world: GenWorld, keywords_on: None
) -> None:
    listing_id, version = seeded(gen_world)
    keyword_set(gen_world, listing_id, version)
    tenant = gen_world.tenant("acme")
    # one past the listing's own versions: the factory's counter can collide when this file runs
    # alone
    row = gen_world.conn.execute(
        "SELECT max(version) FROM listing_versions WHERE listing_id = %s", (listing_id,)
    ).fetchone()
    assert row is not None
    top = row[0]
    newer = f.version(
        gen_world.conn,
        tenant,
        listing_id,
        version=top + 1,
        generated_by_user_id=gen_world.user(OPERATOR),
    )
    gen_world.conn.execute(
        "UPDATE listings SET current_version_id = %s WHERE id = %s", (newer, listing_id)
    )
    response = await api.get(url(listing_id), headers=read_headers(gen_world))
    assert response.json()["keyword_set"]["stale"] is True


@pytest.mark.endpoint("keywords_listing_get", case="validation")
async def test_get_validation(
    api: httpx.AsyncClient, gen_world: GenWorld, keywords_on: None
) -> None:
    assert (await api.get(url("not-a-uuid"), headers=read_headers(gen_world))).status_code == 422


@pytest.mark.endpoint("keywords_listing_get", case="missing_auth")
async def test_get_missing_auth(api: httpx.AsyncClient, gen_world: GenWorld) -> None:
    assert (await api.get(url(uuid.uuid4()))).status_code == 401


@pytest.mark.endpoint("keywords_listing_get", case="invalid_token", variant="expired")
@pytest.mark.endpoint("keywords_listing_get", case="invalid_token", variant="bad_signature")
@pytest.mark.endpoint("keywords_listing_get", case="invalid_token", variant="wrong_typ")
@pytest.mark.parametrize("variant", ["expired", "bad_signature", "wrong_typ"])
async def test_get_invalid_token(api: httpx.AsyncClient, gen_world: GenWorld, variant: str) -> None:
    response = await api.get(url(uuid.uuid4()), headers=bad_bearer(gen_world, variant))
    assert response.status_code == 401


@pytest.mark.endpoint("keywords_listing_get", case="not_found")
async def test_get_not_found(
    api: httpx.AsyncClient, gen_world: GenWorld, keywords_on: None
) -> None:
    response = await api.get(url(uuid.uuid4()), headers=read_headers(gen_world))
    assert response.status_code == 404
    assert response.json()["error"]["type"] == "NOT_FOUND"


@pytest.mark.endpoint("keywords_listing_get", case="wrong_tenant")
async def test_get_wrong_tenant(
    api: httpx.AsyncClient, gen_world: GenWorld, keywords_on: None
) -> None:
    listing_id, version = seeded(gen_world)
    keyword_set(gen_world, listing_id, version)
    other = read_headers(gen_world, "operator@bharat.test")
    foreign = await api.get(url(listing_id), headers=other)
    missing = await api.get(url(uuid.uuid4()), headers=other)
    assert foreign.status_code == missing.status_code == 404
    assert foreign.json()["error"]["message"] == missing.json()["error"]["message"]


# ---- keywords_listing_apply ----


def body(set_id: uuid.UUID | str, version: uuid.UUID | str, *terms: str) -> dict[str, Any]:
    return {
        "keyword_set_id": str(set_id),
        "based_on_version_id": str(version),
        "terms": list(terms) or ["summer shirt"],
    }


async def apply(
    api: httpx.AsyncClient,
    world: GenWorld,
    listing_id: uuid.UUID | str,
    payload: dict[str, Any],
    *,
    email: str = OPERATOR,
    key: str | None = None,
    headers: dict[str, str] | None = None,
) -> httpx.Response:
    return await api.post(
        url(listing_id, "/apply"), headers=headers or world.headers(email, key), json=payload
    )


def versions(world: GenWorld, listing_id: uuid.UUID) -> int:
    return world.count("listing_versions", "listing_id = %s", [listing_id])


def search_terms(world: GenWorld, version_id: Any) -> list[str]:
    content = world.scalar("SELECT content_json FROM listing_versions WHERE id = %s", [version_id])
    return list(((content or {}).get("keywords") or {}).get("search_terms") or [])


@pytest.mark.endpoint("keywords_listing_apply", case="success")
async def test_apply_success(
    api: httpx.AsyncClient, gen_world: GenWorld, keywords_on: None
) -> None:
    listing_id, version = seeded(gen_world)
    set_id = keyword_set(gen_world, listing_id, version)
    payload = body(set_id, version, "SUMMER SHIRT", "cheap shirt", "linen fabric roll", "kurta")
    response = await apply(api, gen_world, listing_id, payload)
    assert response.status_code == 200, response.text
    out = response.json()
    assert out["added"] == ["summer shirt"]  # the set's spelling, not the request's
    assert {s["term"]: s["reason"] for s in out["skipped"]} == {
        "cheap shirt": "low_relevance",
        "linen fabric roll": "low_relevance",
        "kurta": "not_in_set",
    }
    new = uuid.UUID(out["version_id"])
    assert new != version and gen_world.listing(listing_id)["current_version_id"] == new
    assert "summer shirt" in search_terms(gen_world, new)
    origin, parent, editor = gen_world.conn.execute(
        "SELECT origin, parent_version_id, edited_by_user_id FROM listing_versions WHERE id = %s",
        [new],
    ).fetchone() or (None, None, None)
    assert (origin, parent, editor) == ("edit", version, gen_world.user(OPERATOR))
    # the edited path is locked: no later regenerate rewrites the seller's chosen terms
    assert "keywords.search_terms" in gen_world.listing(listing_id)["locked_paths"]
    # the set the apply used now reads stale (the listing moved to the edited version)
    got = await api.get(url(listing_id), headers=read_headers(gen_world))
    assert got.json()["keyword_set"]["stale"] is True


async def test_apply_nothing_added_writes_no_version(
    api: httpx.AsyncClient, gen_world: GenWorld, keywords_on: None
) -> None:
    listing_id, version = seeded(gen_world)
    set_id = keyword_set(gen_world, listing_id, version)
    response = await apply(api, gen_world, listing_id, body(set_id, version, "cheap shirt"))
    assert response.status_code == 200, response.text
    assert response.json()["added"] == []
    assert response.json()["version_id"] == str(version)
    assert versions(gen_world, listing_id) == 1


@pytest.mark.endpoint("keywords_listing_apply", case="validation")
@pytest.mark.parametrize(
    "case", ["no_terms", "21_terms", "duplicate", "blank", "long", "unknown_key", "bad_uuid"]
)
async def test_apply_validation(
    api: httpx.AsyncClient, gen_world: GenWorld, keywords_on: None, case: str
) -> None:
    listing_id, version = seeded(gen_world)
    set_id = keyword_set(gen_world, listing_id, version)
    payload = body(set_id, version)
    if case == "no_terms":
        payload["terms"] = []
    elif case == "21_terms":
        payload["terms"] = [f"term {n}" for n in range(21)]
    elif case == "duplicate":
        payload["terms"] = ["Linen", "linen"]
    elif case == "blank":
        payload["terms"] = [" "]
    elif case == "long":
        payload["terms"] = ["x" * 101]
    elif case == "unknown_key":
        payload["extra"] = True
    else:
        payload["keyword_set_id"] = "nope"
    response = await apply(api, gen_world, listing_id, payload)
    assert response.status_code == 422, response.text
    assert versions(gen_world, listing_id) == 1


async def test_apply_refused_when_the_search_terms_fail_a_blocking_check(
    api: httpx.AsyncClient,
    gen_world: GenWorld,
    keywords_on: None,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # design 9 Q6 default: a blocking marketplace item on the edited search terms refuses the
    # apply before the insert: no version, no lock, the status kept, the key not stored
    from app.services import listing_edit
    from mkos_schemas.codes import ErrorCode
    from mkos_schemas.enums import ErrorSource
    from mkos_schemas.errors import ErrorItem, ErrorReport

    async def blocking(*_: Any, **__: Any) -> ErrorReport:
        item = ErrorItem(
            field="keywords.search_terms[0]",
            error_code=ErrorCode.VALIDATION_FAILED,
            message="A search term breaks a marketplace rule.",
            source=ErrorSource.SCHEMA,
            retryable=False,
        )
        return ErrorReport(status="failed", errors=[item])

    monkeypatch.setattr(listing_edit, "adapter_check", blocking)
    listing_id, version = seeded(gen_world)
    set_id = keyword_set(gen_world, listing_id, version)
    before = gen_world.listing(listing_id)
    headers = gen_world.headers(OPERATOR)
    response = await apply(api, gen_world, listing_id, body(set_id, version), headers=headers)
    assert response.status_code == 422, response.text
    assert response.json()["error"]["type"] == "VALIDATION_FAILED"
    codes = [i["error_code"] for i in response.json()["error"]["error_report"]["errors"]]
    assert codes == ["VALIDATION_FAILED"]  # another rule: never the full-field code
    assert versions(gen_world, listing_id) == 1
    after = gen_world.listing(listing_id)
    assert after["status"] == before["status"] == "validated"
    assert after["locked_paths"] == before["locked_paths"]
    assert gen_world.count("idempotency_keys", "key = %s", [headers["Idempotency-Key"]]) == 0


@pytest.mark.parametrize(("spare", "status"), [(0, 200), (-1, 422)], ids=["fits", "one_byte_over"])
async def test_apply_at_the_marketplace_byte_limit(
    api: httpx.AsyncClient, gen_world: GenWorld, keywords_on: None, spare: int, status: int
) -> None:
    """The real check, nothing patched: Amazon's definition allows 250 bytes for the search and
    hidden terms together. A term that fills them is added; one byte more refuses the whole apply
    at the search terms (the field the web names) and writes nothing."""
    from app.adapters.amazon import schema_check
    from tests.support.fake_marketplace import ptd_fixture

    from .ptd_support import store

    limit = 250
    schema = json.loads(ptd_fixture("KURTA.schema.json"))
    value = schema["properties"]["generic_keyword"]["items"]["properties"]["value"]
    assert value["maxUtf8ByteLength"] == limit
    schema_check.clear_cache()
    store(gen_world.conn, schema)
    listing_id, version = seeded(gen_world)
    hidden = "kurta for women"
    # what is sent: "<search> summer shirt <hidden>", the search terms two of about 110 letters
    room = limit - len(f" summer shirt {hidden}") - spare
    search = ["a" * 110, "b" * (room - 111)]
    with gen_world.conn.transaction():
        gen_world.conn.execute("SET LOCAL session_replication_role = replica")
        gen_world.conn.execute(
            # the demo's version is bare content: wrapped, as a generation stores it
            "UPDATE listing_versions SET content_json = jsonb_build_object('content', content_json, "
            "'keywords', %s::jsonb) WHERE id = %s",
            [Jsonb({"search_terms": search, "hidden_terms": [hidden]}), version],
        )
    set_id = keyword_set(gen_world, listing_id, version)
    read = (await api.get(url(listing_id), headers=read_headers(gen_world))).json()
    # the read says before the click what the check says after it: the term and its space fit or not
    space = read["search_terms_space"]
    assert space["limit_bytes"] == limit
    assert space["used_bytes"] == len(" ".join([*search, hidden]))
    fits = space["limit_bytes"] - space["used_bytes"] - len(" summer shirt")
    assert fits == spare
    response = await apply(api, gen_world, listing_id, body(set_id, version, "summer shirt"))
    assert response.status_code == status, response.text
    if status == 200:
        read = (await api.get(url(listing_id), headers=read_headers(gen_world))).json()
        assert read["search_terms_space"] == {"used_bytes": limit, "limit_bytes": limit}
        assert response.json()["added"] == ["summer shirt"]
        assert search_terms(gen_world, response.json()["version_id"]) == [*search, "summer shirt"]
        return
    error = response.json()["error"]
    assert error["type"] == "VALIDATION_FAILED"
    assert error["details"][0]["loc"] == ["body", "keywords", "search_terms"]
    # told from any other refusal: the report names the check, and says what to do
    report = error["error_report"]
    assert report["error_code"] == "VALIDATION_FAILED"
    assert [(i["field"], i["error_code"]) for i in report["errors"]] == [
        ("keywords.search_terms", "BYTE_BUDGET_EXCEEDED")
    ]
    assert report["errors"][0]["message"] == error["details"][0]["msg"]
    assert report["errors"][0]["message"].startswith("There is no room for these search terms.")
    assert versions(gen_world, listing_id) == 1
    assert gen_world.listing(listing_id)["current_version_id"] == version


async def test_apply_a_set_of_another_listing_is_422(
    api: httpx.AsyncClient, gen_world: GenWorld, keywords_on: None
) -> None:
    listing_id, version = seeded(gen_world)
    tenant = gen_world.tenant("acme")
    other = f.listing(gen_world.conn, tenant)
    other_version = f.version(
        gen_world.conn, tenant, other, generated_by_user_id=gen_world.user(OPERATOR)
    )
    foreign = keyword_set(gen_world, other, other_version)
    response = await apply(api, gen_world, listing_id, body(foreign, version))
    assert response.status_code == 422, response.text
    assert versions(gen_world, listing_id) == 1


@pytest.mark.endpoint("keywords_listing_apply", case="missing_auth")
async def test_apply_missing_auth(api: httpx.AsyncClient, gen_world: GenWorld) -> None:
    response = await api.post(
        url(uuid.uuid4(), "/apply"),
        headers={"Idempotency-Key": str(uuid.uuid4())},
        json=body(uuid.uuid4(), uuid.uuid4()),
    )
    assert response.status_code == 401


@pytest.mark.endpoint("keywords_listing_apply", case="invalid_token", variant="expired")
@pytest.mark.endpoint("keywords_listing_apply", case="invalid_token", variant="bad_signature")
@pytest.mark.endpoint("keywords_listing_apply", case="invalid_token", variant="wrong_typ")
@pytest.mark.parametrize("variant", ["expired", "bad_signature", "wrong_typ"])
async def test_apply_invalid_token(
    api: httpx.AsyncClient, gen_world: GenWorld, variant: str
) -> None:
    headers = {**bad_bearer(gen_world, variant), "Idempotency-Key": str(uuid.uuid4())}
    response = await apply(
        api, gen_world, uuid.uuid4(), body(uuid.uuid4(), uuid.uuid4()), headers=headers
    )
    assert response.status_code == 401


@pytest.mark.endpoint("keywords_listing_apply", case="wrong_role")
@pytest.mark.parametrize("email", ["reviewer@acme.test", "admin@acme.test"])
async def test_apply_wrong_role(
    api: httpx.AsyncClient, gen_world: GenWorld, keywords_on: None, email: str
) -> None:
    listing_id, version = seeded(gen_world)
    set_id = keyword_set(gen_world, listing_id, version)
    response = await apply(api, gen_world, listing_id, body(set_id, version), email=email)
    assert response.status_code == 403
    assert versions(gen_world, listing_id) == 1


@pytest.mark.endpoint("keywords_listing_apply", case="not_found")
async def test_apply_not_found(
    api: httpx.AsyncClient, gen_world: GenWorld, keywords_on: None
) -> None:
    response = await apply(api, gen_world, uuid.uuid4(), body(uuid.uuid4(), uuid.uuid4()))
    assert response.status_code == 404


@pytest.mark.endpoint("keywords_listing_apply", case="wrong_tenant")
async def test_apply_wrong_tenant(
    api: httpx.AsyncClient, gen_world: GenWorld, keywords_on: None
) -> None:
    listing_id, version = seeded(gen_world)
    set_id = keyword_set(gen_world, listing_id, version)
    response = await apply(
        api, gen_world, listing_id, body(set_id, version), email="operator@bharat.test"
    )
    assert response.status_code == 404
    assert versions(gen_world, listing_id) == 1


@pytest.mark.endpoint("keywords_listing_apply", case="conflict")
async def test_apply_conflicts(
    api: httpx.AsyncClient, gen_world: GenWorld, keywords_on: None
) -> None:
    listing_id, version = seeded(gen_world)
    older = keyword_set(gen_world, listing_id, version, created_at="2026-12-07T09:00:00Z")
    latest = keyword_set(gen_world, listing_id, version, created_at="2026-12-07T10:00:00Z")
    # an older set
    response = await apply(api, gen_world, listing_id, body(older, version))
    assert response.status_code == 409
    assert response.json()["error"]["type"] == "STALE_VERSION"
    # a replay returns the stored body; the same key with another body is refused
    key = str(uuid.uuid4())
    first = await apply(api, gen_world, listing_id, body(latest, version), key=key)
    assert first.status_code == 200, first.text
    again = await apply(api, gen_world, listing_id, body(latest, version), key=key)
    assert again.status_code == 200 and again.json() == first.json()
    assert versions(gen_world, listing_id) == 2
    reused = await apply(api, gen_world, listing_id, body(latest, version, "linen shirt"), key=key)
    assert reused.status_code == 409
    assert reused.json()["error"]["type"] == "IDEMPOTENCY_KEY_REUSED"
    # `based_on_version_id` is no longer current
    stale = await apply(api, gen_world, listing_id, body(latest, version, "linen shirt"))
    assert stale.status_code == 409
    assert stale.json()["error"]["type"] == "STALE_VERSION"


@pytest.mark.parametrize(
    ("status", "code"),
    [("generating", "LISTING_BUSY"), ("created", "INVALID_STATUS_TRANSITION")],
)
async def test_apply_status_409_even_when_nothing_would_be_added(
    api: httpx.AsyncClient, gen_world: GenWorld, keywords_on: None, status: str, code: str
) -> None:
    listing_id, version = seeded(gen_world)
    set_id = keyword_set(gen_world, listing_id, version)
    set_status(gen_world, listing_id, status)
    for terms in (("summer shirt",), ("cheap shirt",)):
        response = await apply(api, gen_world, listing_id, body(set_id, version, *terms))
        assert response.status_code == 409, response.text
        assert response.json()["error"]["type"] == code


@pytest.mark.parametrize(
    ("column", "code"), [("paused_at", "LISTING_PAUSED"), ("archived_at", "LISTING_ARCHIVED")]
)
async def test_apply_paused_or_archived_409(
    api: httpx.AsyncClient, gen_world: GenWorld, keywords_on: None, column: str, code: str
) -> None:
    listing_id, version = seeded(gen_world)
    set_id = keyword_set(gen_world, listing_id, version)
    with gen_world.conn.transaction():
        gen_world.conn.execute("SET LOCAL session_replication_role = replica")
        gen_world.conn.execute(
            f"UPDATE listings SET {column} = now() WHERE id = %s",  # noqa: S608
            [listing_id],
        )
    response = await apply(api, gen_world, listing_id, body(set_id, version))
    assert response.status_code == 409
    assert response.json()["error"]["type"] == code


# ---- the switches ----


@pytest.mark.parametrize(
    ("keywords", "health"), [("off", "on"), ("on", "off"), ("off", "off"), ("pilot", "on")]
)
async def test_every_route_501_unless_both_switches_are_on(
    api: httpx.AsyncClient,
    gen_world: GenWorld,
    monkeypatch: pytest.MonkeyPatch,
    keywords: str,
    health: str,
) -> None:
    from app.core.config import get_settings

    listing_id, version = seeded(gen_world)
    set_id = keyword_set(gen_world, listing_id, version)
    monkeypatch.setenv("KEYWORDS_ENABLED", keywords)
    monkeypatch.setenv("LISTING_HEALTH_ENABLED", health)
    monkeypatch.setenv("V2_PILOT_TENANT_IDS", str(gen_world.tenant("bharat")))
    get_settings.cache_clear()
    try:
        got = await api.get(url(listing_id), headers=read_headers(gen_world))
        applied = await apply(api, gen_world, listing_id, body(set_id, version))
    finally:
        get_settings.cache_clear()
    assert got.status_code == applied.status_code == 501
    assert versions(gen_world, listing_id) == 1
