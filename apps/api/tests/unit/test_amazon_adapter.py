"""S20 T11, T12 (AC1, AC2, AC4, AC6, AC9, AC10; D4, D5, D9; C2, C3, C6, C7, C8, C11, C16):
`AmazonAdapter` over the in-process fake SP-API (no network)."""

from __future__ import annotations

import dataclasses
import json
import uuid
from datetime import date
from typing import Any
from urllib.parse import unquote

import httpx
import pytest
from mkos_schemas.codes import ErrorCode
from mkos_schemas.enums import ErrorClass, FixAction, RetryClass, Severity
from tests.adapters.amazon_support import (
    SELLER,
    FakeTokens,
    amazon_adapter,
    amazon_family,
    amazon_item,
    listing,
)
from tests.support.fake_marketplace import build_fake
from tests.support.fault_transport import FaultTransport


def _five(**over: Any) -> Any:
    """A standalone listing that sends three content fields, color and fabric_type (no keywords,
    no images), plus the `style` Amazon requires (18 Nov)."""
    base = listing()
    body = base.model_copy(
        update={
            "attributes": {"color": "navy blue", "fabric_type": "cotton", "style": "Straight"},
            "keywords": base.keywords.model_copy(update={"search_terms": [], "hidden_terms": []}),
            "images": [],
        }
    )
    return amazon_item(body, **over)


def _issue(code: str, attribute: str | None, severity: str = "ERROR", message: str = "Bad.") -> dict[str, Any]:  # fmt: skip
    out: dict[str, Any] = {"code": code, "message": message, "severity": severity}
    if attribute is not None:
        out["attributeNames"] = [attribute]
    return out


def _fields(result: Any) -> dict[str, str]:
    return {f.field: f.status for f in result.fields}


class SkuFault(httpx.AsyncBaseTransport):
    """Answers (or raises) for one SKU, delegates the rest; counts requests in flight."""

    def __init__(self, inner: httpx.AsyncBaseTransport, sku: str, *, status: int | None = None, exc: Exception | None = None) -> None:  # fmt: skip
        self.inner, self.sku, self.status, self.exc = inner, sku, status, exc

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        if unquote(request.url.path).endswith("/" + self.sku):
            if self.exc is not None:
                raise self.exc
            body = {"errors": [{"code": "Throttled", "message": "slow down"}]}
            return httpx.Response(self.status or 429, json=body, request=request)
        return await self.inner.handle_async_request(request)


# ---- T11: create, families, outcomes ----


async def test_amazon_partial_result() -> None:
    app = build_fake()
    sent = _five()
    app.state.fake.spapi_issues[sent.seller_sku] = [
        _issue("90220", "color", message="Color is invalid."),
        _issue("8541", "material", message="Fabric is invalid."),  # SI2: fabric_type -> material
    ]
    result = await amazon_adapter(app).create_listing(sent)
    assert result.status == "partially_published"
    statuses = _fields(result)
    # SI2: the seller facts (price, MRP, country, manufacturer, composition) are sent too;
    # item 15: this item has no package, so the box paths are skipped; no definition is stored, so
    # the HSN code and the packer are too
    unsent = ("facts.package_dimensions", "facts.package_weight", "facts.hsn_code", "facts.packer")
    assert {statuses.pop(p) for p in unsent} == {"skipped"}
    assert sorted(statuses.values()) == ["failed", "failed"] + ["succeeded"] * (len(statuses) - 2)
    failed = {f.field: f.error for f in result.fields if f.status == "failed"}
    assert set(failed) == {"attributes.color", "attributes.fabric_type"}
    color = failed["attributes.color"]
    assert color is not None and color.raw_code == "90220" and color.message == "Color is invalid."
    assert color.source == "amazon_adapter" and color.marketplace == "amazon"
    assert result.error is not None and result.error.error_code is ErrorCode.API_REJECTED_PARTIAL
    assert result.submission_ref and result.raw_response_digest
    (item,) = result.items
    assert item.seller_sku == sent.seller_sku and item.marketplace_state == "processing"


async def test_amazon_invalid_named_failed_rest_skipped() -> None:
    app = build_fake()
    sent = _five()
    app.state.fake.spapi_invalid.add(sent.seller_sku)
    app.state.fake.spapi_issues[sent.seller_sku] = [_issue("90220", "color")]
    result = await amazon_adapter(app).create_listing(sent)
    assert result.status == "failed"
    statuses = _fields(result)
    assert statuses.pop("attributes.color") == "failed"
    assert set(statuses.values()) == {"skipped"}
    assert result.items[0].marketplace_state == "rejected"
    assert app.state.fake.spapi_items == {}


async def test_amazon_warning_issue_succeeded() -> None:
    app = build_fake()
    sent = _five()
    app.state.fake.spapi_issues[sent.seller_sku] = [
        _issue("W1", "color", "WARNING"),
        _issue("I1", "item_name", "INFO"),
    ]
    result = await amazon_adapter(app).create_listing(sent)
    assert result.status == "published"
    color = next(f for f in result.fields if f.field == "attributes.color")
    assert color.status == "succeeded" and color.error is not None
    assert color.error.severity is Severity.WARNING
    title = next(f for f in result.fields if f.field == "content.title")
    assert title.error is None  # INFO is dropped


UNTIL = "EXEMPT_UNTIL_EXPIRY_DATE"
SUPPRESSED = [{"action": "ATTRIBUTE_SUPPRESSED"}]
EXEMPT = {"actions": SUPPRESSED, "exemption": {"status": "EXEMPT"}}


async def _written(how: str, issue: dict[str, Any], *, refused: bool = False) -> Any:
    """The result of a create, or of an update of an item Amazon has, that is answered with
    `issue`."""
    app = build_fake()
    sent, adapter = _five(), amazon_adapter(app)
    if how == "update":
        assert (await adapter.create_listing(sent)).status == "published"
    app.state.fake.spapi_issues[sent.seller_sku] = [issue]
    if refused:
        app.state.fake.spapi_invalid.add(sent.seller_sku)
    if how == "create":
        return await adapter.create_listing(sent)
    return await adapter.update_listing(sent, fields=["content.title", "attributes.color"])


@pytest.mark.parametrize("how", ["create", "update"])
@pytest.mark.parametrize("attribute", ["color", None], ids=["a field", "the item"])
@pytest.mark.parametrize(
    ("enforcements", "is_error"),
    [
        (EXEMPT, False),
        ({"actions": SUPPRESSED, "exemption": {"status": UNTIL}}, False),
        ({"actions": SUPPRESSED, "exemption": {"status": UNTIL, "expiryDate": "2999-01-01T00:00:00Z"}}, False),
        ({"actions": SUPPRESSED, "exemption": {"status": UNTIL, "expiryDate": "2020-01-01T00:00:00Z"}}, True),
        ({"actions": SUPPRESSED, "exemption": {"status": "NOT_EXEMPT"}}, True),
        ({"actions": SUPPRESSED}, True),
        ({"actions": [], "exemption": {"status": "EXEMPT"}}, True),
        (None, True),
    ],
)  # fmt: skip
async def test_amazon_accepted_write_judges_an_exempt_error_as_a_read_does(
    how: str, attribute: str | None, enforcements: Any, is_error: bool
) -> None:
    """The reply of putListingsItem and patchListingsItem has the same `Issue` as a read, with its
    enforcements and exemption. GUESS: an exempt error in an ACCEPTED reply (Amazon's samples show
    one only in a read)."""
    issue = {**_issue("90220", attribute), "enforcements": enforcements}
    result = await _written(how, issue)
    path = "attributes.color" if attribute else "listing"
    found = [f for f in result.fields if f.field == path]
    if is_error:
        assert (result.status, [f.status for f in found]) == ("partially_published", ["failed"])
        return
    assert result.status == "published" and result.error is None
    assert {f.status for f in result.fields} <= {"succeeded", "skipped"}
    if attribute:  # advice on its field, kept in Amazon's words
        ((advice,),) = ([f.error for f in found],)
        assert advice.severity is Severity.WARNING and advice.message == "Bad."


@pytest.mark.parametrize("how", ["create", "update"])
@pytest.mark.parametrize("attribute", ["color", None], ids=["a field", "the item"])
async def test_amazon_invalid_write_stays_refused_with_an_exempt_error(
    how: str, attribute: str | None
) -> None:
    """INVALID: "not accepted for processing". The field and Amazon's words are kept."""
    issue = {**_issue("90220", attribute), "enforcements": EXEMPT}
    result = await _written(how, issue, refused=True)
    assert result.status == "failed" and result.items[0].marketplace_state == "rejected"
    (failed,) = [f for f in result.fields if f.status == "failed"]
    assert failed.field == ("attributes.color" if attribute else "listing")
    assert (failed.error.raw_code, failed.error.message) == ("90220", "Bad.")
    assert failed.error.severity is Severity.ERROR


async def test_amazon_issue_without_attribute_to_listing() -> None:
    app = build_fake()
    sent = _five()
    app.state.fake.spapi_issues[sent.seller_sku] = [_issue("5665", None, message="Brand not approved.")]  # fmt: skip
    result = await amazon_adapter(app).create_listing(sent)
    listing_level = next(f for f in result.fields if f.field == "listing")
    assert listing_level.status == "failed" and listing_level.error is not None
    assert listing_level.error.raw_code == "5665"
    assert result.status == "partially_published"


async def test_amazon_issue_field_hint_from_error_map() -> None:
    from app.adapters.error_map import ErrorMapRow

    row = ErrorMapRow("amazon", "code", "18027", 1, ErrorCode.MISSING_ATTRIBUTE, ErrorClass.MEDIA_ERROR, RetryClass.USER_ACTION, Severity.ERROR, False, None, "images[0]", "Main image missing on {marketplace}.", "Upload a main image.")  # fmt: skip
    app = build_fake()
    sent = _five()
    app.state.fake.spapi_issues[sent.seller_sku] = [_issue("18027", None)]
    result = await amazon_adapter(app, rows=[row]).create_listing(sent)
    hinted = next(f for f in result.fields if f.field == "images[0]")
    assert hinted.status == "failed" and hinted.error is not None
    assert hinted.error.message.startswith("Main image missing on amazon.")


async def test_amazon_mapped_row_message() -> None:
    from app.adapters.error_map import ErrorMapRow

    row = ErrorMapRow("amazon", "code", "8541", 1, ErrorCode.VALUE_NOT_ALLOWED, ErrorClass.INVALID_VALUE, RetryClass.USER_ACTION, Severity.ERROR, True, FixAction.REMAP_VALUE, None, "{field} is not allowed on {marketplace}.", "Pick an allowed value.")  # fmt: skip
    app = build_fake()
    sent = _five()
    app.state.fake.spapi_issues[sent.seller_sku] = [_issue("8541", "color", message="Raw text.")]
    result = await amazon_adapter(app, rows=[row]).create_listing(sent)
    error = next(f.error for f in result.fields if f.field == "attributes.color")
    assert error is not None
    assert (
        error.message == "attributes.color is not allowed on amazon. Marketplace message: Raw text."
    )
    assert (
        error.suggestion == "Pick an allowed value."
        and error.error_code is ErrorCode.VALUE_NOT_ALLOWED
    )
    assert error.fix_action is FixAction.REMAP_VALUE  # reported, never run
    assert app.state.fake.submissions == 1


async def test_amazon_unknown_error() -> None:
    app = build_fake()
    sent = _five()
    app.state.fake.spapi_issues[sent.seller_sku] = [_issue("777", "color", message="Odd thing.")]
    result = await amazon_adapter(app).create_listing(sent)
    error = next(f.error for f in result.fields if f.field == "attributes.color")
    assert error is not None and error.error_code is ErrorCode.MARKETPLACE_UNKNOWN_ERROR
    assert error.raw_code == "777" and error.message == "Odd thing."
    assert error.error_class is ErrorClass.UNKNOWN and error.retry_class is RetryClass.USER_ACTION


async def test_amazon_family_one_call() -> None:
    app = build_fake()
    sent = amazon_family()
    result = await amazon_adapter(app).create_listing(sent)
    assert result.status == "published"
    assert [i.seller_sku for i in result.items] == [u.seller_sku for u in sent.units()]
    assert len(result.items) == 5
    assert [c["method"] for c in app.state.fake.calls] == ["PUT"] * 5
    assert result.submission_ref == "fake-submission-000001"  # the parent's


async def test_amazon_family_parent_invalid_children_skipped() -> None:
    app = build_fake()
    sent = amazon_family()
    app.state.fake.spapi_invalid.add(sent.seller_sku)
    result = await amazon_adapter(app).create_listing(sent)
    assert result.status == "failed"
    assert len(app.state.fake.calls) == 1
    for child in result.items[1:]:
        assert {f.status for f in child.fields} == {"skipped"}


async def test_amazon_family_child_5xx_ambiguous_with_completed() -> None:
    from app.adapters.base import MarketplaceAmbiguous

    app = build_fake()
    sent = amazon_family()
    third = sent.units()[3]
    app.state.fake.spapi_after_write[third.seller_sku] = 500
    with pytest.raises(MarketplaceAmbiguous) as caught:
        await amazon_adapter(app).create_listing(sent)
    assert [i.seller_sku for i in caught.value.completed] == [
        u.seller_sku for u in sent.units()[:3]
    ]
    assert caught.value.report.error_code is ErrorCode.MARKETPLACE_UNCONFIRMED
    assert len(app.state.fake.calls) == 4  # child 4 was never sent


@pytest.mark.parametrize(
    ("fault", "code"),
    [
        ({"status": 429}, ErrorCode.RATE_LIMITED),
        ({"status": 401}, ErrorCode.AUTH_EXPIRED),
        ({"exc": httpx.ConnectError("down")}, ErrorCode.MARKETPLACE_UNAVAILABLE),
    ],
    ids=["429_budget", "auth_expired", "connect_error"],
)
async def test_amazon_family_child_failure_not_definitive(fault: dict[str, Any], code: ErrorCode) -> None:  # fmt: skip
    app = build_fake()
    sent = amazon_family()
    units = sent.units()
    transport = SkuFault(httpx.ASGITransport(app), units[3].seller_sku, **fault)
    result = await amazon_adapter(app, transport=transport).create_listing(sent)
    assert result.status == "partially_published"
    assert result.error is not None and result.error.error_code is code
    assert [i.seller_sku for i in result.items] == [u.seller_sku for u in units]
    applied = result.items[:3]
    assert all(f.status != "failed" for i in applied for f in i.fields)
    child3 = result.items[3]
    assert {f.status for f in child3.fields} == {"failed"}
    assert {f.error.error_code for f in child3.fields if f.error} == {code}
    assert {f.status for f in result.items[4].fields} == {"skipped"}


async def test_amazon_standalone_429_budget_raises_rate_limited() -> None:
    from app.adapters.base import RateLimited

    app = build_fake()
    app.state.fake.spapi_429 = 10
    with pytest.raises(RateLimited) as caught:
        await amazon_adapter(app).create_listing(_five())
    assert caught.value.completed == ()


async def test_amazon_family_one_in_flight() -> None:
    app = build_fake()
    transport = FaultTransport(httpx.ASGITransport(app))
    await amazon_adapter(app, transport=transport).create_listing(amazon_family())
    assert transport.sent == 5 and transport.max_in_flight == 1


async def test_amazon_blocking_mapping_error_no_http() -> None:
    app = build_fake()
    sent = _five(template=None)
    result = await amazon_adapter(app).create_listing(sent)
    assert result.status == "failed" and app.state.fake.calls == []
    assert result.error is not None and result.error.error_code is ErrorCode.PUBLISH_FAILED
    assert [e.error_code for e in result.error.errors] == [ErrorCode.CATEGORY_NOT_MAPPED]
    missing = await amazon_adapter(app).create_listing(amazon_item(listing(fabric_type=None)))
    assert missing.status == "failed" and app.state.fake.calls == []
    assert _fields(missing)["attributes.fabric_type"] == "failed"


@pytest.mark.parametrize("sku", [".", ".."])
async def test_amazon_dot_sku_failed_no_http(sku: str) -> None:
    app = build_fake()
    result = await amazon_adapter(app).create_listing(_five(sku=sku))
    assert result.status == "failed" and app.state.fake.calls == []
    assert result.error is not None
    assert [e.error_code for e in result.error.errors] == [ErrorCode.VALUE_NOT_ALLOWED]


async def test_amazon_get_states() -> None:
    app = build_fake()
    adapter = amazon_adapter(app)
    sent = _five()
    await adapter.create_listing(sent)
    got = await adapter.get_listing(sent.seller_sku, listing_id=sent.listing_id)
    # SI9: the fake's default GET (DISCOVERABLE + ASIN) is on Amazon but not buyable
    assert (got.status, got.marketplace_state, got.listing_id, got.not_buyable) == ("published", "inactive", sent.listing_id, True)  # fmt: skip
    assert got.external_id and got.external_id.startswith("B0")
    app.state.fake.spapi_get[sent.seller_sku] = "no_summary"
    got = await adapter.get_listing(sent.seller_sku)
    assert (got.marketplace_state, got.not_buyable) == ("processing", False)
    del app.state.fake.spapi_get[sent.seller_sku]
    app.state.fake.spapi_summary[sent.seller_sku] = "BUYABLE"
    got = await adapter.get_listing(sent.seller_sku)
    assert got.marketplace_state == "live"


async def test_amazon_get_keeps_the_product_type() -> None:
    """SI13 T6: the read keeps `summaries[0].productType`; a hostile value is dropped."""
    app = build_fake()
    adapter = amazon_adapter(app)
    sent = _five()
    await adapter.create_listing(sent)
    got = await adapter.get_listing(sent.seller_sku)
    sent_type = app.state.fake.spapi_items[("A1FAKESELLER", sent.seller_sku)]["productType"]
    assert got.product_type == sent_type
    app.state.fake.spapi_scenario[sent.seller_sku] = "wrong_product_type"
    assert (await adapter.get_listing(sent.seller_sku)).product_type == "PANTS"
    for hostile in ("pants", "P" * 65, "PAN TS", "<b>"):
        app.state.fake.spapi_items[("A1FAKESELLER", sent.seller_sku)]["productType"] = hostile
        del app.state.fake.spapi_scenario[sent.seller_sku]
        assert (await adapter.get_listing(sent.seller_sku)).product_type is None
        app.state.fake.spapi_scenario[sent.seller_sku] = "enum_fold"


async def test_amazon_get_unknown_raises() -> None:
    from app.adapters.base import ListingNotFound

    with pytest.raises(ListingNotFound):
        await amazon_adapter(build_fake()).get_listing("NOPE")


async def test_amazon_performance_range() -> None:
    adapter = amazon_adapter(build_fake())
    with pytest.raises(ValueError, match="before"):
        await adapter.get_performance(uuid.uuid4(), date(2026, 1, 2), date(2026, 1, 1))
    with pytest.raises(NotImplementedError):
        await adapter.get_performance(uuid.uuid4(), date(2026, 1, 1), date(2026, 1, 2))


async def test_amazon_publish_is_create() -> None:
    app = build_fake()
    result = await amazon_adapter(app).publish_listing(_five())
    assert result.status == "published" and [c["method"] for c in app.state.fake.calls] == ["PUT"]


# ---- T12: update, replay, auth ----


async def test_amazon_update_patches_only_given_fields() -> None:
    app = build_fake()
    adapter = amazon_adapter(app)
    sent = _five()
    await adapter.create_listing(sent)
    before = dict(app.state.fake.spapi_items[(SELLER, sent.seller_sku)]["attributes"])
    body = sent.listing
    changed = body.model_copy(
        update={
            "content": body.content.model_copy(
                update={"title": "A new title", "description": "New"}
            ),
            "attributes": {**body.attributes, "color": "maroon"},
        }
    )
    retry = dataclasses.replace(sent, listing=changed, idempotency_key="retry-1")
    result = await adapter.update_listing(retry, fields=["content.title", "attributes.color"])
    assert _fields(result) == {"attributes.color": "succeeded", "content.title": "succeeded"}
    after = app.state.fake.spapi_items[(SELLER, sent.seller_sku)]["attributes"]
    changed_names = {k for k in after if after[k] != before.get(k)}
    assert changed_names == {"item_name", "color"}
    assert after["product_description"] == before["product_description"]


def _loose(app: Any, sku: str, *, invalid: bool) -> None:
    """Amazon's next answer for the SKU: an error on the item that names no attribute."""
    app.state.fake.spapi_issues[sku] = [
        {"code": "77777", "message": "Not now.", "severity": "ERROR", "attributeNames": []}
    ]
    if invalid:
        app.state.fake.spapi_invalid.add(sku)


@pytest.mark.parametrize("invalid", [True, False], ids=["refused", "taken with an error"])
async def test_amazon_update_of_the_whole_item_sends_every_field_it_carries(invalid: bool) -> None:
    """A refusal that names no field is kept as `listing`: a retry of it is this item again."""
    from app.adapters.amazon.sent import sent_record

    app = build_fake()
    adapter = amazon_adapter(app)
    sent = _five()
    await adapter.create_listing(sent)
    _loose(app, sent.seller_sku, invalid=invalid)
    refused = await adapter.update_listing(sent, fields=["content.title"])
    failed = [f.field for f in refused.items[0].fields if f.status == "failed"]
    assert failed == ["listing"]

    app.state.fake.spapi_invalid.clear()
    again = await adapter.update_listing(sent, fields=failed)
    bodies = [json.loads(c["body"]) for c in app.state.fake.calls if c["method"] == "PATCH"]
    names = [p["path"].removeprefix("/attributes/") for p in bodies[-1]["patches"]]
    assert len(bodies) == 2 and again.status == "published"
    assert {"item_name", "bullet_point", "product_description", "color"} <= set(names)
    assert _fields(again)["listing"] == "succeeded"  # so a later retry does not send it again
    assert set(_fields(again).values()) == {"succeeded"} | (
        {"skipped"} & set(_fields(again).values())
    )
    record = sent_record(sent, operation="patch", fields={sent.seller_sku: failed})
    assert record is not None
    assert sorted(record["items"][sent.seller_sku]["attributes"]) == sorted(names)


@pytest.mark.parametrize(
    ("names", "failed"), [([], {"listing"}), (["item_name"], {"content.title"})]
)
async def test_amazon_whole_item_refused_again_is_never_kept_as_sent(
    names: list[str], failed: set[str]
) -> None:
    app = build_fake()
    adapter = amazon_adapter(app)
    sent = _five()
    await adapter.create_listing(sent)
    _loose(app, sent.seller_sku, invalid=True)
    app.state.fake.spapi_issues[sent.seller_sku][0]["attributeNames"] = names
    result = await adapter.update_listing(sent, fields=["listing"])
    found = _fields(result)
    assert {k for k, v in found.items() if v == "failed"} == failed
    assert found.get("listing") in (None, "failed")
    assert "succeeded" not in found.values()


async def test_amazon_update_unknown_path_rejected() -> None:
    adapter = amazon_adapter(build_fake())
    with pytest.raises(ValueError, match="does not carry"):
        await adapter.update_listing(_five(), fields=["attributes.pattern"])
    with pytest.raises(ValueError, match="legal field paths"):
        await adapter.update_listing(_five(), fields=["content.nope"])


async def test_amazon_update_empty_fields_no_call() -> None:
    app = build_fake()
    with pytest.raises(ValueError, match="non-empty"):
        await amazon_adapter(app).update_listing(_five(), fields={})
    assert app.state.fake.calls == []


async def test_amazon_update_unknown_sku_not_found() -> None:
    from app.adapters.base import ListingNotFound

    with pytest.raises(ListingNotFound):
        await amazon_adapter(build_fake()).update_listing(_five(), fields=["content.title"])


async def test_amazon_update_shared_attribute_sends_full_value() -> None:
    app = build_fake()
    adapter = amazon_adapter(app)
    base = listing()
    words = {"search_terms": ["kurta"], "hidden_terms": ["indigo"]}
    body = base.model_copy(update={"keywords": base.keywords.model_copy(update=words)})
    sent = amazon_item(body)
    await adapter.create_listing(sent)
    changed = body.model_copy(
        update={"keywords": body.keywords.model_copy(update={"search_terms": ["cotton kurta"]})}
    )
    retry = dataclasses.replace(sent, listing=changed, idempotency_key="retry-kw")
    result = await adapter.update_listing(retry, fields=["keywords.search_terms"])
    assert _fields(result) == {"keywords.hidden_terms": "succeeded", "keywords.search_terms": "succeeded"}  # fmt: skip
    stored = app.state.fake.spapi_items[(SELLER, sent.seller_sku)]["attributes"]
    assert stored["generic_keyword"][0]["value"] == "cotton kurta indigo"


async def test_amazon_update_family_child_only() -> None:
    app = build_fake()
    adapter = amazon_adapter(app)
    sent = amazon_family()
    await adapter.create_listing(sent)
    child = sent.units()[2]
    result = await adapter.update_listing(sent, fields={child.seller_sku: ["content.title"]})
    assert [i.seller_sku for i in result.items] == [child.seller_sku]
    assert [c["method"] for c in app.state.fake.calls][-1:] == ["PATCH"]
    assert len(app.state.fake.calls) == 6


async def test_family_unknown_size_does_not_stop_the_others() -> None:
    from tests.unit.test_amazon_send_family import Steps

    app = build_fake()
    adapter = amazon_adapter(app)
    sent = amazon_family()
    await adapter.create_listing(sent)
    skus = [u.seller_sku for u in sent.units()]
    app.state.fake.spapi_items.pop((SELLER, skus[2]))
    app.state.fake.calls.clear()
    result = await adapter.send_family(sent, {sku: ["content.title"] for sku in skus}, Steps())
    assert [unquote(c["path"]).rsplit("/", 1)[-1] for c in app.state.fake.calls] == skus
    failed = [i.seller_sku for i in result.items if i.fields[0].status == "failed"]
    assert failed == [skus[2]] and result.status == "partially_published"


async def test_amazon_replay_same_outcome() -> None:
    app = build_fake()
    adapter = amazon_adapter(app)
    sent = _five(key="same-key")
    app.state.fake.spapi_reject["color"] = ("90220", "Color is invalid.")
    first = await adapter.create_listing(sent)
    again = await adapter.create_listing(sent)
    assert [(f.field, f.status) for f in again.fields] == [
        (f.field, f.status) for f in first.fields
    ]
    assert again.status == first.status == "partially_published"
    assert list(app.state.fake.spapi_items) == [(SELLER, sent.seller_sku)]


async def test_amazon_auth_refresh_once_then_ok() -> None:
    app = build_fake()
    tokens = FakeTokens(app)
    app.state.fake.spapi_auth_mode, app.state.fake.spapi_auth_times = "expired", 1
    result = await amazon_adapter(app, tokens=tokens).create_listing(_five())
    assert result.status == "published" and tokens.refreshes == 1


async def test_amazon_auth_second_401_auth_expired() -> None:
    from app.adapters.base import AuthExpired

    app = build_fake()
    tokens = FakeTokens(app)
    app.state.fake.spapi_auth_mode, app.state.fake.spapi_auth_times = "expired", 5
    with pytest.raises(AuthExpired) as caught:
        await amazon_adapter(app, tokens=tokens).create_listing(_five())
    assert caught.value.report.error_code is ErrorCode.AUTH_EXPIRED and tokens.refreshes == 1


async def test_amazon_auth_refresh_rejected_auth_expired() -> None:
    from app.adapters.base import AuthExpired

    app = build_fake()
    tokens = FakeTokens(app, refuse_refresh=True)
    app.state.fake.spapi_auth_mode, app.state.fake.spapi_auth_times = "expired", 1
    with pytest.raises(AuthExpired):
        await amazon_adapter(app, tokens=tokens).create_listing(_five())
    assert app.state.fake.spapi_items == {}


async def test_amazon_auth_403_after_fresh_permission_denied() -> None:
    from app.adapters.base import PermissionDenied

    app = build_fake()
    tokens = FakeTokens(app)
    app.state.fake.spapi_auth_mode, app.state.fake.spapi_auth_times = "denied", 5
    with pytest.raises(PermissionDenied) as caught:
        await amazon_adapter(app, tokens=tokens).create_listing(_five())
    assert caught.value.report.error_code is ErrorCode.ACCOUNT_PERMISSION_DENIED


async def test_amazon_auth_refresh_called_once() -> None:
    app = build_fake()
    tokens = FakeTokens(app)
    adapter = amazon_adapter(app, tokens=tokens)
    app.state.fake.spapi_auth_mode, app.state.fake.spapi_auth_times = "expired", 1
    await adapter.create_listing(amazon_family())
    assert tokens.refreshes == 1
    assert len(app.state.fake.calls) == 6  # one refused try, then five accepted PUTs


# ---- feedback 17 Nov: a bottomwear type is never sent without its stored definition ----


async def test_amazon_bottomwear_without_definition_no_http_create_or_update() -> None:
    """A product recategorized to jeans after it went live as a T-shirt: neither the create nor
    the PATCH reaches Amazon while PANTS has no stored definition."""
    from tests.adapters.amazon_support import template

    app = build_fake()
    adapter = amazon_adapter(app)
    body = _five().listing.model_copy(update={"category": "jeans"})
    jeans = amazon_item(body, template=template("jeans"))
    created = await adapter.create_listing(jeans)
    assert created.status == "failed" and app.state.fake.calls == []
    assert created.error is not None
    assert ErrorCode.CATEGORY_NOT_MAPPED in [e.error_code for e in created.error.errors]
    updated = await adapter.update_listing(jeans, fields=["content.title"])
    assert updated.status == "failed" and app.state.fake.calls == []


# ---- v2-1 T16 (AC4, AC7; D3; proof 1): the snapshot rides the read only when asked ----

V1_QUERY = "marketplaceIds=A21TJRUUN4KGV&includedData=summaries%2Cattributes%2Cissues"
SNAPSHOT_QUERY = V1_QUERY + "%2Coffers%2CfulfillmentAvailability"


async def _stored(app: Any) -> Any:
    sent = _five()
    await amazon_adapter(app).create_listing(sent)
    app.state.fake.calls.clear()
    return sent


def _gets(app: Any) -> list[str]:
    return [c["query"] for c in app.state.fake.calls if c["method"] == "GET"]


async def test_snapshot_off_is_todays_read_byte_for_byte() -> None:
    """Off (the default and `with_snapshot=False`): the same request as V1 and the same result,
    with no snapshot."""
    app = build_fake()
    sent = await _stored(app)
    adapter = amazon_adapter(app)
    default = await adapter.get_listing(sent.seller_sku, listing_id=sent.listing_id)
    off = await adapter.get_listing(sent.seller_sku, listing_id=sent.listing_id, with_snapshot=False)  # fmt: skip
    assert _gets(app) == [V1_QUERY, V1_QUERY]
    assert default.snapshot is None and off.snapshot is None
    assert default.model_dump() == off.model_dump()
    assert "snapshot" not in default.model_dump() and "snapshot" not in default.model_dump_json()


def test_the_adapter_reads_no_setting() -> None:
    """The adapter knows no tenant, so it never decides the pilot: the worker passes
    `with_snapshot` (test_v2_switch_reads.py scans the same way)."""
    import ast
    from pathlib import Path

    import app.adapters.amazon.adapter as module

    tree = ast.parse(Path(module.__file__).read_text(encoding="utf-8"))
    names = {n.id for n in ast.walk(tree) if isinstance(n, ast.Name)}
    attrs = {n.attr for n in ast.walk(tree) if isinstance(n, ast.Attribute)}
    assert not {"get_settings", "settings", "Settings"} & (names | attrs)
    assert not any("listing_health" in a or a.endswith("_enabled") for a in attrs)


async def test_snapshot_on_reads_offers_and_keeps_the_status_mapping() -> None:
    app = build_fake()
    sent = await _stored(app)
    app.state.fake.spapi_get[sent.seller_sku] = "buyable_only"
    app.state.fake.spapi_offer[sent.seller_sku] = "499.00"
    adapter = amazon_adapter(app)
    off = await adapter.get_listing(sent.seller_sku, listing_id=sent.listing_id)
    on = await adapter.get_listing(sent.seller_sku, listing_id=sent.listing_id, with_snapshot=True)  # fmt: skip
    assert _gets(app) == [V1_QUERY, SNAPSHOT_QUERY]
    assert on.marketplace_state == off.marketplace_state == "live"
    # the V1 result is unchanged; only the digest of the (longer) raw reply differs
    same = {"raw_response_digest"}
    assert on.model_dump(exclude=same) == off.model_dump(exclude=same)
    snap = on.snapshot
    assert snap is not None
    assert snap.seller_sku == sent.seller_sku
    assert snap.offers[0]["price"]["amount"] == "499.00"
    assert snap.suppressed is True and snap.suppressed_signal == "buyable_not_discoverable"
    assert snap.statuses == ("BUYABLE",)


async def test_snapshot_on_search_suppressed() -> None:
    app = build_fake()
    sent = await _stored(app)
    app.state.fake.spapi_summary[sent.seller_sku] = "BUYABLE"
    app.state.fake.spapi_enforcement[sent.seller_sku] = {"action": "SEARCH_SUPPRESSED", "exemption": "NOT_EXEMPT"}  # fmt: skip
    got = await amazon_adapter(app).get_listing(sent.seller_sku, with_snapshot=True)
    assert got.snapshot is not None
    assert got.snapshot.suppressed_signal == "search_suppressed"


class _DropSku(httpx.AsyncBaseTransport):
    """Answers a GET without its `sku`: V1 still reads it, the normaliser cannot."""

    def __init__(self, inner: httpx.AsyncBaseTransport) -> None:
        self.inner = inner

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        import json as _json

        response = await self.inner.handle_async_request(request)
        if request.method != "GET":
            return response
        await response.aread()
        body = _json.loads(response.content)
        body.pop("sku", None)
        return httpx.Response(response.status_code, json=body, request=request)


async def test_unreadable_snapshot_still_gives_the_v1_read() -> None:
    app = build_fake()
    sent = await _stored(app)
    adapter = amazon_adapter(app, transport=_DropSku(httpx.ASGITransport(app)))
    got = await adapter.get_listing(sent.seller_sku, listing_id=sent.listing_id, with_snapshot=True)  # fmt: skip
    assert got.snapshot is None
    assert got.marketplace_state == "inactive" and got.status == "published"


async def test_flipkart_and_fake_ignore_with_snapshot() -> None:
    import inspect

    from app.adapters.fake import FakeAdapter
    from app.adapters.flipkart.adapter import FlipkartAdapter

    fake = FakeAdapter("amazon")
    sent = _five()
    await fake.create_listing(sent)
    got = await fake.get_listing(sent.seller_sku, with_snapshot=True)
    assert getattr(got, "snapshot", None) is None
    param = inspect.signature(FlipkartAdapter.get_listing).parameters["with_snapshot"]
    assert param.default is False and param.kind is inspect.Parameter.KEYWORD_ONLY


# ---- v2-1 T35 (AC4; TL:604, TL:853): adapter-contract cases for the offers GET ----


async def _outcome(app: Any, sku: str, *, with_snapshot: bool) -> Any:
    """The read's result, or the exception type and report code it raised."""
    adapter = amazon_adapter(app)
    try:
        return await adapter.get_listing(sku, with_snapshot=with_snapshot)
    except Exception as exc:  # the outcome under test, compared below
        report = getattr(exc, "report", None)
        return (type(exc).__name__, str(getattr(report, "error_code", None)))


async def test_offers_get_refreshes_an_expired_token_once() -> None:
    app = build_fake()
    sent = await _stored(app)
    tokens = FakeTokens(app)
    app.state.fake.spapi_auth_mode, app.state.fake.spapi_auth_times = "expired", 1
    got = await amazon_adapter(app, tokens=tokens).get_listing(sent.seller_sku, with_snapshot=True)
    assert got.snapshot is not None and got.snapshot.seller_sku == sent.seller_sku
    assert _gets(app) == [SNAPSHOT_QUERY, SNAPSHOT_QUERY]  # the 401, then the retry
    assert tokens.refreshes == 1


async def test_offers_get_throttled_is_handled_as_the_v1_get() -> None:
    app = build_fake()
    sent = await _stored(app)
    app.state.fake.spapi_429 = 1  # within the retry budget: one retry, then the read
    got = await amazon_adapter(app).get_listing(sent.seller_sku, with_snapshot=True)
    assert got.snapshot is not None and _gets(app) == [SNAPSHOT_QUERY] * 2
    outcomes = []
    for flag in (False, True):
        app.state.fake.spapi_429 = 10  # past the budget: the existing retryable error
        outcomes.append(await _outcome(app, sent.seller_sku, with_snapshot=flag))
    assert outcomes[0] == outcomes[1] == ("RateLimited", "RATE_LIMITED")


@pytest.mark.parametrize(
    ("fault", "expected"),
    [
        ("denied", ("PermissionDenied", None)),
        ("gone", ("ListingNotFound", None)),
        ("server", ("MarketplaceUnavailable", "MARKETPLACE_UNAVAILABLE")),
    ],
)
async def test_offers_get_errors_map_as_the_v1_get(fault: str, expected: tuple[str, Any]) -> None:
    """A 403, a 404 and a 5xx give the V1 outcome for the same reply, never a snapshot."""
    app = build_fake()
    sent = await _stored(app)
    outcomes: list[tuple[str, str | None]] = []
    for flag in (False, True):
        if fault == "denied":
            app.state.fake.spapi_auth_mode, app.state.fake.spapi_auth_times = "denied", 5
        elif fault == "gone":
            app.state.fake.spapi_get[sent.seller_sku] = "gone"
        transport = (
            SkuFault(httpx.ASGITransport(app), sent.seller_sku, status=503)
            if fault == "server"
            else None
        )
        adapter = amazon_adapter(app, transport=transport)
        try:
            await adapter.get_listing(sent.seller_sku, with_snapshot=flag)
            outcomes.append(("no error", None))
        except Exception as exc:
            report = getattr(exc, "report", None)
            outcomes.append((type(exc).__name__, str(getattr(report, "error_code", None))))
    assert outcomes[0] == outcomes[1]
    name, code = outcomes[0]
    assert name == expected[0]
    if expected[1] is not None:
        assert code == expected[1]


async def test_offers_get_has_no_pagination_one_call_per_sku() -> None:
    """getListingsItem reads one SKU and has no pages: one call per SKU, never a `pageToken`."""
    app = build_fake()
    sent = await _stored(app)
    await amazon_adapter(app).get_listing(sent.seller_sku, with_snapshot=True)
    assert _gets(app) == [SNAPSHOT_QUERY]
    assert "pageToken" not in _gets(app)[0]
