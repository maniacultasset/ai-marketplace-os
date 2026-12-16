"""v2-5 W2-B T12 (AC4, AC5; CD10, B14): `adopt_snapshot` on a fake unit of work.

Each refusal is raised before the first write, in the documented order; the writes run in order
(product, facts, listing, version, item, status sync job, audit); a SKU already a Kuinn listing on
the same account answers 200 with its ids and writes nothing; a listing on another (revoked)
seller account is never returned for the SKU."""

from __future__ import annotations

import json
import uuid
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from app.adapters.amazon.snapshot import normalise_item
from app.core.errors import ConflictError, InputError, NotFoundError
from app.repositories.attribute_definitions import AttributeDef
from app.services import health_adopt as adopt
from mkos_schemas.codes import ErrorCode
from tests.adapters.amazon_support import template

FIXTURE = Path(__file__).resolve().parents[1] / "fixtures" / "snapshots" / "kurta_live.json"
ACCOUNT = uuid.UUID("00000000-0000-4000-8000-00000000a001")
OTHER_ACCOUNT = uuid.UUID("00000000-0000-4000-8000-00000000a002")
SNAPSHOT = uuid.UUID("00000000-0000-4000-8000-00000000a003")
FETCHED = datetime(2026, 12, 7, 4, 30, tzinfo=UTC)
CATEGORY = "ethnic_wear_kurta_sets"
PRINCIPAL: Any = SimpleNamespace(tenant_id=uuid.uuid4(), user_id=uuid.uuid4())
WRITES = frozenset(
    {
        "products.create",
        "facts.set_attribute",
        "listings.insert_adopted",
        "listing_versions.insert",
        "listing_items.add_adopted_standalone",
        "job_runs.enqueue",
        "audit.write",
    }
)


def _snapshot(**over: Any) -> Any:
    read = normalise_item(
        json.loads(FIXTURE.read_text()), marketplace_id="A21TJRUUN4KGV", secrets=()
    )
    assert read is not None
    values: dict[str, Any] = {
        "id": SNAPSHOT,
        "marketplace_account_id": ACCOUNT,
        "marketplace": "amazon",
        "seller_sku": "KURTA-NAVY-M",
        "asin": "B0TESTASIN",
        "listing_id": None,
        "product_type": read.product_type,
        "content": read.content,
        "attributes": read.attributes,
        "offers": read.offers,
        "content_digest": b"\x01" * 32,
        "fetched_at": FETCHED,
    }
    values.update(over)
    return SimpleNamespace(**values)


class _Part:
    """One fake repository: each call is logged as `<repo>.<method>` and answered by `answers`."""

    def __init__(self, uow: _Uow, name: str) -> None:
        self._uow, self._name = uow, name

    def __getattr__(self, method: str) -> Any:
        async def call(*args: Any, **kwargs: Any) -> Any:
            label = f"{self._name}.{method}"
            self._uow.calls.append(label)
            answer = self._uow.answers.get(label)
            return answer(*args, **kwargs) if callable(answer) else answer

        return call


class _Uow:
    def __init__(self, **answers: Any) -> None:
        self.calls: list[str] = []
        snapshot = answers.pop("snapshot", _snapshot())
        self.answers: dict[str, Any] = {
            "listing_snapshots.get": snapshot,
            "marketplace_accounts.active_by_id": SimpleNamespace(status="active"),
            "listing_items.listing_ids_by_sku": {},
            "listing_snapshots.latest_for_skus": {},
            "templates.categories_for_product_type": [CATEGORY],
            "templates.current": SimpleNamespace(id=uuid.uuid4(), template=template().template),
            "products.holder_of_sku": None,
            "products.create": lambda **k: SimpleNamespace(id=k["id"]),
            "attribute_definitions.resolve": [
                AttributeDef("color", "attributes", ("standalone",), ())
            ],
            "facts.accepts": True,
            "facts.set_attribute": True,
            **{k.replace("__", "."): v for k, v in answers.items()},
        }
        for name in (
            "listing_snapshots",
            "marketplace_accounts",
            "job_runs",
            "listing_items",
            "listings",
            "templates",
            "products",
            "attribute_definitions",
            "facts",
            "listing_versions",
            "audit",
        ):
            setattr(self, name, _Part(self, name))

    @property
    def writes(self) -> list[str]:
        return [c for c in self.calls if c in WRITES]


async def _adopt(uow: _Uow) -> tuple[int, dict[str, Any]]:
    return await adopt.adopt_snapshot(uow, PRINCIPAL, SNAPSHOT)  # type: ignore[arg-type]


async def test_a_new_adopt_writes_in_order_and_answers_201() -> None:
    uow = _Uow()
    status, body = await _adopt(uow)
    assert status == 201 and body["created"] is True
    assert uow.writes == [
        "products.create",
        "facts.set_attribute",
        "listings.insert_adopted",
        "listing_versions.insert",
        "listing_items.add_adopted_standalone",
        "job_runs.enqueue",
        "audit.write",
    ]
    # the lock comes before the replay read and every write
    assert uow.calls.index("job_runs.lock_entity") < uow.calls.index(
        "listing_items.listing_ids_by_sku"
    )


async def test_the_written_shape() -> None:
    seen: dict[str, Any] = {}

    def keep(name: str) -> Any:
        def record(*args: Any, **kwargs: Any) -> Any:
            seen[name] = args[0] if args else kwargs
            return SimpleNamespace(id=kwargs["id"]) if name == "product" else None

        return record

    uow = _Uow(
        products__create=keep("product"),
        listings__insert_adopted=keep("listing"),
        listing_versions__insert=keep("version"),
        listing_items__add_adopted_standalone=keep("item"),
        job_runs__enqueue=keep("job"),
        audit__write=keep("audit"),
    )
    _status, body = await _adopt(uow)
    listing, version = seen["listing"], seen["version"]
    assert str(listing.listing_id) == body["listing_id"] == str(version.listing_id)
    assert str(listing.version_id) == body["listing_version_id"] == str(version.id)
    assert (listing.account_id, listing.marketplace_sku, listing.external_id) == (
        ACCOUNT,
        "KURTA-NAVY-M",
        "B0TESTASIN",
    )
    assert listing.published_at == FETCHED and listing.category == CATEGORY
    assert version.origin == "import" and version.version == 1
    assert version.parent_version_id is None and version.changed_paths is None
    assert version.generated_by_user_id == PRINCIPAL.user_id
    assert version.content_json["images"] == [] and version.content_json["status"] == "published"
    assert seen["item"]["seller_sku"] == "KURTA-NAVY-M"
    job = seen["job"]
    assert job.kind.value == "listing_status_sync" and job.payload["reason"] == "refresh"
    assert seen["audit"]["action"] == "listing.adopted"
    assert seen["product"]["sku"] == "KURTA-NAVY-M" and seen["product"]["category"] == CATEGORY


async def test_a_sku_already_in_kuinn_on_the_account_is_200_and_writes_nothing() -> None:
    listing_id, product_id, version_id = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
    kuinn = SimpleNamespace(
        id=listing_id,
        product_id=product_id,
        marketplace_account_id=ACCOUNT,
        current_version_id=version_id,
        published_version_id=version_id,
    )
    uow = _Uow(
        listing_items__listing_ids_by_sku={"KURTA-NAVY-M": listing_id},
        listings__get=kuinn,
    )
    status, body = await _adopt(uow)
    assert status == 200
    assert body == {
        "product_id": str(product_id),
        "listing_id": str(listing_id),
        "listing_version_id": str(version_id),
        "created": False,
    }
    assert uow.writes == []


async def test_a_listing_on_another_seller_account_is_never_returned() -> None:
    """B14 (guard-must-fail: drop the account check and the S1 listing is answered 200). The
    SKU's product then holds the SKU, so the adopt is a `SKU_CONFLICT` with nothing written."""
    stale = SimpleNamespace(
        id=uuid.uuid4(),
        product_id=uuid.uuid4(),
        marketplace_account_id=OTHER_ACCOUNT,
        current_version_id=uuid.uuid4(),
        published_version_id=None,
    )
    uow = _Uow(
        listing_items__listing_ids_by_sku={"KURTA-NAVY-M": stale.id},
        listings__get=stale,
        products__holder_of_sku=SimpleNamespace(id=stale.product_id),
    )
    with pytest.raises(ConflictError) as exc:
        await _adopt(uow)
    assert exc.value.code is ErrorCode.SKU_CONFLICT
    assert uow.writes == []


def _newest(digest: bytes) -> dict[str, Any]:
    return {"KURTA-NAVY-M": SimpleNamespace(id=uuid.uuid4(), content_digest=digest)}


async def test_a_newer_row_with_the_same_content_is_fine() -> None:
    uow = _Uow(listing_snapshots__latest_for_skus=_newest(b"\x01" * 32))
    status, _ = await _adopt(uow)
    assert status == 201


REFUSALS: list[tuple[str, dict[str, Any], type[Exception], ErrorCode | None]] = [
    ("not_found", {"snapshot": None}, NotFoundError, None),
    (
        "revoked_account",
        {"marketplace_accounts__active_by_id": SimpleNamespace(status="revoked")},
        InputError,
        ErrorCode.VALIDATION_FAILED,
    ),
    (
        "unknown_account",
        {"marketplace_accounts__active_by_id": None},
        InputError,
        ErrorCode.VALIDATION_FAILED,
    ),
    (
        "stale",
        {"listing_snapshots__latest_for_skus": _newest(b"\x02" * 32)},
        ConflictError,
        ErrorCode.STALE_VERSION,
    ),
    (
        "variation_parent",
        {"snapshot": _snapshot(attributes={"parentage_level": [{"value": "parent"}]})},
        InputError,
        ErrorCode.VALIDATION_FAILED,
    ),
    (
        "variation_child",
        {"snapshot": _snapshot(attributes={"child_parent_sku_relationship": [{}]})},
        InputError,
        ErrorCode.VALIDATION_FAILED,
    ),
    (
        "two_categories",
        {"templates__categories_for_product_type": ["jeans", "trousers"]},
        InputError,
        ErrorCode.CATEGORY_NOT_MAPPED,
    ),
    (
        "no_product_type",
        {"snapshot": _snapshot(product_type=None)},
        InputError,
        ErrorCode.CATEGORY_NOT_MAPPED,
    ),
    ("no_template", {"templates__current": None}, InputError, ErrorCode.CATEGORY_NOT_MAPPED),
    (
        "bad_sku",
        {"snapshot": _snapshot(seller_sku="SKU WITH SPACE")},
        InputError,
        ErrorCode.VALIDATION_FAILED,
    ),
    (
        "sku_on_another_product",
        {"products__holder_of_sku": SimpleNamespace(id=uuid.uuid4())},
        ConflictError,
        ErrorCode.SKU_CONFLICT,
    ),
    (
        "no_title",
        {"snapshot": _snapshot(content={"bullets": ["b"], "description": "d"})},
        InputError,
        ErrorCode.VALIDATION_FAILED,
    ),
]


@pytest.mark.parametrize(
    ("answers", "error", "code"),
    [r[1:] for r in REFUSALS],
    ids=[r[0] for r in REFUSALS],
)
async def test_each_refusal_writes_nothing(
    answers: dict[str, Any], error: type[Exception], code: ErrorCode | None
) -> None:
    uow = _Uow(**answers)
    with pytest.raises(error) as exc:
        await _adopt(uow)
    if code is not None:
        assert exc.value.code is code  # type: ignore[attr-defined]
    assert uow.writes == []


async def test_a_switched_off_category_is_not_mapped(monkeypatch: pytest.MonkeyPatch) -> None:
    from app.core.config import get_settings

    monkeypatch.setenv("CATEGORY_LAMPS_ENABLED", "false")
    get_settings.cache_clear()
    try:
        uow = _Uow(templates__categories_for_product_type=["home_decor_lamps"])
        with pytest.raises(InputError) as exc:
            await _adopt(uow)
    finally:
        get_settings.cache_clear()
    assert exc.value.code is ErrorCode.CATEGORY_NOT_MAPPED and uow.writes == []


async def test_refusal_order_account_before_lock_and_stale_before_variation() -> None:
    uow = _Uow(marketplace_accounts__active_by_id=None)
    with pytest.raises(InputError):
        await _adopt(uow)
    assert "job_runs.lock_entity" not in uow.calls
    uow = _Uow(
        listing_snapshots__latest_for_skus=_newest(b"\x02" * 32),
        snapshot=_snapshot(attributes={"parentage_level": [{"value": "parent"}]}),
    )
    with pytest.raises(ConflictError):
        await _adopt(uow)


async def test_a_fact_the_dictionary_refuses_is_not_written() -> None:
    uow = _Uow(facts__accepts=False)
    status, _ = await _adopt(uow)
    assert status == 201 and "facts.set_attribute" not in uow.calls


async def test_a_failing_write_propagates() -> None:
    """A write that fails raises out of the service, so the caller's transaction rolls back
    everything written before it (the idempotency wrapper keeps no key)."""

    def boom(*_a: Any, **_k: Any) -> Any:
        raise ConflictError(ErrorCode.SKU_CONFLICT, "products_tenant_sku_idx")

    uow = _Uow(listing_versions__insert=boom)
    with pytest.raises(ConflictError):
        await _adopt(uow)
    assert "listing_items.add_adopted_standalone" not in uow.calls
