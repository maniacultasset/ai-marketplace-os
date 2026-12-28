"""v2-1 T14 (AC6; B2, B7, D4): the Amazon listing normaliser. One getListingsItem body (or one
searchListingsItems item) becomes the neutral `SnapshotRead`: the suppressed flag and signal,
this marketplace's offers and price, scrubbed and capped issues, the template-free `content`, and
the digest basis. It never raises, and every jsonb column fits under the 896 KiB text cap."""

from __future__ import annotations

import json
import uuid
from dataclasses import replace
from datetime import UTC, datetime
from decimal import Decimal
from typing import Any

import pytest
from app.adapters.amazon.snapshot import (
    MAX_ISSUE_MESSAGE,
    MAX_ISSUES,
    enforced_actions,
    normalise_item,
    offer_price,
    offer_stock,
    shown_keys,
    shown_values,
)
from app.adapters.snapshots import SNAPSHOT_COLUMN_MAX_TEXT, SnapshotRead, field_digests
from app.repositories.listing_health import LatestSnapshot
from app.services.listing_snapshots import changes, content_digest, should_insert
from hypothesis import HealthCheck, given, settings
from hypothesis import strategies as st

IN = "A21TJRUUN4KGV"
AE = "A2VIGQ35RCS4UG"


def _summary(
    *statuses: str, marketplace: str = IN, asin: str | None = "B0TEST0001"
) -> dict[str, Any]:
    out: dict[str, Any] = {
        "marketplaceId": marketplace,
        "productType": "KURTA",
        "status": list(statuses),
    }
    if asin is not None:
        out["asin"] = asin
    return out


def _enforced(action: str, exemption: str | None = None, code: str = "18027") -> dict[str, Any]:
    enforcements: dict[str, Any] = {"actions": [{"action": action}]}
    if exemption is not None:
        enforcements["exemption"] = {"status": exemption}
    return {
        "code": code,
        "severity": "ERROR",
        "message": "Suppressed.",
        "enforcements": enforcements,
    }


def _item(
    *statuses: str,
    issues: list[Any] | None = None,
    attributes: dict[str, Any] | None = None,
    offers: list[Any] | None = None,
    summaries: list[Any] | None = None,
) -> dict[str, Any]:
    return {
        "sku": "SKU-1",
        "summaries": summaries if summaries is not None else [_summary(*statuses)],
        "attributes": attributes if attributes is not None else {},
        "issues": issues or [],
        "offers": offers or [],
    }


def _norm(item: Any, secrets: tuple[str, ...] = ()) -> SnapshotRead:
    out = normalise_item(item, marketplace_id=IN, secrets=secrets)
    assert out is not None
    return out


def _size(value: Any) -> int:
    return len(json.dumps(value, separators=(",", ":"), ensure_ascii=False).encode("utf-8"))


# ---- 1: the suppressed truth table (D4) ----


@pytest.mark.parametrize(
    ("statuses", "issues", "signal"),
    [
        (("BUYABLE", "DISCOVERABLE"), [], None),
        (("BUYABLE",), [], "buyable_not_discoverable"),
        (("DISCOVERABLE",), [], None),
        ((), [], None),  # out of stock: an ASIN, neither status -> not suppressed (SPF 2.1)
        (("BUYABLE", "DISCOVERABLE"), [_enforced("SEARCH_SUPPRESSED")], "search_suppressed"),
        (
            ("BUYABLE", "DISCOVERABLE"),
            [_enforced("SEARCH_SUPPRESSED", "NOT_EXEMPT")],
            "search_suppressed",
        ),
        (("BUYABLE", "DISCOVERABLE"), [_enforced("SEARCH_SUPPRESSED", "EXEMPT")], None),
        (
            ("BUYABLE", "DISCOVERABLE"),
            [_enforced("SEARCH_SUPPRESSED", "EXEMPT_UNTIL_EXPIRY_DATE")],
            None,
        ),
        ((), [_enforced("LISTING_SUPPRESSED")], "listing_suppressed"),
        ((), [_enforced("LISTING_SUPPRESSED", "EXEMPT")], None),
        # both: the search signal wins
        (
            (),
            [_enforced("LISTING_SUPPRESSED"), _enforced("SEARCH_SUPPRESSED")],
            "search_suppressed",
        ),
        # an exempt search enforcement leaves the listing one
        (
            (),
            [_enforced("SEARCH_SUPPRESSED", "EXEMPT"), _enforced("LISTING_SUPPRESSED")],
            "listing_suppressed",
        ),
        # an exempt enforcement falls through to the status rule
        (("BUYABLE",), [_enforced("SEARCH_SUPPRESSED", "EXEMPT")], "buyable_not_discoverable"),
        # an enforcement beats the status rule
        (("BUYABLE",), [_enforced("LISTING_SUPPRESSED")], "listing_suppressed"),
    ],
)
def test_suppressed_truth_table(
    statuses: tuple[str, ...], issues: list[Any], signal: str | None
) -> None:
    out = _norm(_item(*statuses, issues=issues))
    assert out.suppressed is (signal is not None)
    assert out.suppressed_signal == signal


def test_statuses_keep_only_buyable_and_discoverable() -> None:
    out = _norm(_item("DISCOVERABLE", "BUYABLE", "SOMETHING_NEW"))
    assert out.statuses == ("BUYABLE", "DISCOVERABLE")


def test_enforcement_on_one_of_many_actions() -> None:
    issue = _enforced("SEARCH_SUPPRESSED")
    issue["enforcements"]["actions"].insert(0, {"action": "ATTRIBUTE_SUPPRESSED"})
    out = _norm(_item("BUYABLE", "DISCOVERABLE", issues=[issue]))
    assert out.suppressed_signal == "search_suppressed"
    assert out.issues[0]["enforcement_actions"] == ["ATTRIBUTE_SUPPRESSED", "SEARCH_SUPPRESSED"]
    assert out.issues[0]["exemption"] is None


# ---- 2: a search item and a GET body normalise equal ----


def test_search_item_and_get_body_normalise_equal() -> None:
    body = _item("BUYABLE", "DISCOVERABLE", attributes={"item_name": [{"value": "Kurta"}]})
    search_item = {k: body[k] for k in ("sku", "summaries", "attributes", "issues", "offers")}
    search_item["extra"] = {"ignored": True}
    assert _norm(body) == _norm(search_item)


# ---- 3: another marketplace's summary and offers are ignored ----


def test_other_marketplace_summary_is_ignored() -> None:
    out = _norm(_item(summaries=[_summary("BUYABLE", marketplace=AE)]))
    assert out.statuses == ()
    assert out.asin is None
    assert out.product_type is None
    assert out.suppressed is False


def test_first_matching_summary_is_used() -> None:
    summaries = [_summary("BUYABLE", marketplace=AE, asin="B0AE"), _summary("DISCOVERABLE")]
    out = _norm(_item(summaries=summaries))
    assert out.asin == "B0TEST0001" and out.statuses == ("DISCOVERABLE",)
    assert out.product_type == "KURTA"


def test_offers_keep_this_marketplace_and_pick_the_b2c_inr_price() -> None:
    offers = [
        {"marketplaceId": AE, "offerType": "B2C", "price": {"currencyCode": "AED", "amount": "9"}},
        {
            "marketplaceId": IN,
            "offerType": "B2B",
            "price": {"currencyCode": "INR", "amount": "450"},
        },
        {
            "marketplaceId": IN,
            "offerType": "B2C",
            "price": {"currencyCode": "INR", "amount": "499.00"},
        },
    ]
    out = _norm(_item("BUYABLE", "DISCOVERABLE", offers=offers))
    assert [o["offerType"] for o in out.offers] == ["B2B", "B2C"]
    assert out.offers[1]["price"] == {"currencyCode": "INR", "amount": "499.00"}
    assert out.price == Decimal("499.00")


@pytest.mark.parametrize("amount", ["NaN", "Infinity", "-1", "abc", None, True, 1e400])
def test_a_bad_amount_is_dropped_and_gives_no_price(amount: Any) -> None:
    offers = [
        {
            "marketplaceId": IN,
            "offerType": "B2C",
            "price": {"currencyCode": "INR", "amount": amount},
        }
    ]
    out = _norm(_item(offers=offers))
    assert out.price is None
    if amount in ("NaN", "Infinity", "abc", None, True, 1e400):
        assert "amount" not in out.offers[0]["price"]


def test_numeric_amount_becomes_a_decimal_string() -> None:
    offers = [
        {"marketplaceId": IN, "offerType": "B2C", "price": {"currencyCode": "INR", "amount": 649.5}}
    ]
    out = _norm(_item(offers=offers))
    assert out.offers[0]["price"]["amount"] == "649.5"
    assert out.price == Decimal("649.5")


# ---- 4: issue text holding a session token comes out scrubbed ----


def test_issue_message_is_scrubbed_of_the_session_token() -> None:
    token = "Atza|IwEBIEXAMPLESESSIONTOKEN0123456789"
    issue = {"code": "90220", "severity": "ERROR", "message": f"token {token} rejected"}
    out = _norm(_item(issues=[issue]), secrets=(token,))
    assert token not in json.dumps(out.issues)
    assert out.issues[0]["code"] == "90220"


# ---- 5: caps on issues ----


def test_issue_count_and_message_caps() -> None:
    issues = [{"code": str(i), "severity": "WARNING", "message": "m"} for i in range(150)]
    issues[0]["message"] = "x" * 5_000
    out = _norm(_item(issues=issues))
    assert len(out.issues) == MAX_ISSUES == 100
    assert len(out.issues[0]["message"]) == MAX_ISSUE_MESSAGE == 1_000


def test_issue_shape() -> None:
    issue = {
        "code": "90220",
        "severity": "ERROR",
        "message": "Bad.",
        "categories": ["INVALID_ATTRIBUTE"],
        "attributeNames": ["color"],
        "unexpected": "dropped",
    }
    (out,) = _norm(_item(issues=[issue, "not a dict"])).issues
    assert out == {
        "code": "90220",
        "severity": "ERROR",
        "categories": ["INVALID_ATTRIBUTE"],
        "attributeNames": ["color"],
        "enforcement_actions": [],
        "exemption": None,
        "message": "Bad.",
    }


# ---- 6: an oversize attributes column is cut ----


def test_oversize_attributes_are_cut() -> None:
    attributes = {
        "item_name": [{"value": "Kurta", "marketplace_id": IN}],
        "big_a": [{"value": "a" * 800_000}],
        "big_b": [{"value": "b" * 700_000}],
    }
    out = _norm(_item(attributes=attributes))
    assert out.truncated == ("attributes",)
    assert _size(out.attributes) <= SNAPSHOT_COLUMN_MAX_TEXT
    assert "big_a" not in out.attributes  # the largest goes first
    assert "item_name" in out.attributes and "big_b" in out.attributes


def test_oversize_offers_drop_trailing_entries() -> None:
    offers = [
        {
            "marketplaceId": IN,
            "offerType": "B2C",
            "price": {"currencyCode": "INR", "amount": "1"},
            "pad": "x" * 400_000,
        }
        for _ in range(4)
    ]
    out = _norm(_item(offers=offers))
    assert out.truncated == ()
    assert all("pad" not in o for o in out.offers)  # only the known keys are kept


def test_oversize_content_drops_its_largest_field() -> None:
    attributes = {
        "item_name": [{"value": "Kurta"}],
        "product_description": [{"value": "d" * 1_000_000}],
    }
    out = _norm(_item(attributes=attributes))
    assert out.content["description"] is None
    assert out.content["title"] == "Kurta"
    assert "content" in out.truncated
    assert _size(out.content) <= SNAPSHOT_COLUMN_MAX_TEXT


# ---- 7: text cleaning ----


def test_nul_is_removed_and_unicode_survives() -> None:
    attributes = {
        "item_name": [{"value": "  कुर्ता\u0000 Kurta 🌸  ", "marketplace_id": IN}],
        "bullet_point": [{"value": "   "}, {"value": "Soft\u0000 cotton"}],
        "brand": [{"value": "\t"}],
    }
    out = _norm(_item(attributes=attributes))
    assert out.content["title"] == "कुर्ता Kurta 🌸"
    assert out.content["bullets"] == ["Soft cotton"]
    assert out.content["brand"] is None
    assert "\u0000" not in json.dumps(out.attributes, ensure_ascii=False)
    assert "\\u0000" not in json.dumps(out.attributes)


def test_content_reads_the_marketplace_value_or_an_unmarked_one() -> None:
    attributes = {
        "item_name": [
            {"value": "UAE title", "marketplace_id": AE},
            {"value": "India title", "marketplace_id": IN},
        ],
        "product_description": [{"value": "No marketplace"}],
        "generic_keyword": [{"value": "kurta cotton"}],
    }
    out = _norm(_item(attributes=attributes))
    assert out.content == {
        "title": "India title",
        "bullets": [],
        "description": "No marketplace",
        "backend_terms": "kurta cotton",
        "brand": None,
        "product_type": "KURTA",
    }


def test_content_is_nfc() -> None:
    nfd = "Café"
    out = _norm(_item(attributes={"item_name": [{"value": nfd}]}))
    assert out.content["title"] == "Café"


def test_lone_surrogates_are_replaced() -> None:
    out = _norm(_item(attributes={"item_name": [{"value": "a\ud800b"}]}))
    assert out.content["title"] is not None
    out.content["title"].encode("utf-8")


def test_digest_basis_drops_offer_and_stock_attributes() -> None:
    attributes = {
        "item_name": [{"value": "Kurta"}],
        "purchasable_offer": [{"currency": "INR"}],
        "fulfillment_availability": [{"quantity": 3}],
        "color": [{"value": "Red"}],
    }
    out = _norm(_item(attributes=attributes))
    assert set(out.attributes) == {
        "item_name",
        "purchasable_offer",
        "fulfillment_availability",
        "color",
    }
    assert set(out.digest_basis) == {"content", "attributes"}
    assert set(out.digest_basis["attributes"]) == {"item_name", "color"}
    assert out.digest_basis["content"] == out.content


def test_bad_product_type_is_dropped() -> None:
    summary = _summary("BUYABLE")
    summary["productType"] = "kurta; drop table"
    assert _norm(_item(summaries=[summary])).product_type is None


def test_no_sku_is_none() -> None:
    assert normalise_item({"summaries": []}, marketplace_id=IN, secrets=()) is None
    assert normalise_item({"sku": ""}, marketplace_id=IN, secrets=()) is None
    assert normalise_item("not a dict", marketplace_id=IN, secrets=()) is None
    assert normalise_item(None, marketplace_id=IN, secrets=()) is None


# ---- 8: (property) total over arbitrary JSON ----

_json = st.recursive(
    st.none()
    | st.booleans()
    | st.integers()
    | st.floats(allow_nan=True, allow_infinity=True)
    | st.text(),
    lambda children: (
        st.lists(children, max_size=5) | st.dictionaries(st.text(max_size=12), children, max_size=5)
    ),
    max_leaves=40,
)
_known = st.sampled_from(
    [
        "sku",
        "summaries",
        "attributes",
        "issues",
        "offers",
        "status",
        "marketplaceId",
        "price",
        "enforcements",
        "actions",
        "action",
        "exemption",
        "amount",
        "item_name",
        "bullet_point",
    ]
)
_shaped = st.recursive(
    _json,
    lambda children: (
        st.lists(children, max_size=4)
        | st.dictionaries(_known | st.text(max_size=6), children, max_size=6)
    ),
    max_leaves=60,
)


@settings(max_examples=300, deadline=None, suppress_health_check=[HealthCheck.too_slow])
@given(body=_shaped, sku=st.one_of(st.none(), st.text(max_size=20), st.integers()))
def test_property_never_raises_and_columns_fit(body: Any, sku: Any) -> None:
    if isinstance(body, dict):
        body = {**body, "sku": sku}
    out = normalise_item(body, marketplace_id=IN, secrets=("tok",))
    if out is None:
        return
    for column in (out.attributes, out.issues, out.offers, out.content):
        text = json.dumps(column, separators=(",", ":"), ensure_ascii=False, allow_nan=False)
        assert len(text.encode("utf-8")) <= SNAPSHOT_COLUMN_MAX_TEXT
        assert "\u0000" not in text


# ---- 9: `secrets` is a required keyword ----


def test_secrets_is_required() -> None:
    with pytest.raises(TypeError):
        normalise_item(_item(), marketplace_id=IN)  # type: ignore[call-arg]


def test_many_small_attributes_are_cut_fast_and_exactly() -> None:
    """The running total matches the real compact size: a 1.2 MiB blob of 12,000 small keys is
    cut to fit in one pass."""
    attributes = {f"attr_{i:05d}": [{"value": "v" * 90}] for i in range(12_000)}
    out = _norm(_item(attributes=attributes))
    assert out.truncated == ("attributes",)
    size = _size(out.attributes)
    assert SNAPSHOT_COLUMN_MAX_TEXT - 200 < size <= SNAPSHOT_COLUMN_MAX_TEXT


def test_many_issues_with_huge_codes_are_cut_exactly() -> None:
    issues = [{"code": "c" * 20_000, "severity": "ERROR", "message": "m"} for _ in range(90)]
    out = _norm(_item(issues=issues))
    assert out.truncated == ("issues",)
    assert SNAPSHOT_COLUMN_MAX_TEXT - 25_000 < _size(out.issues) <= SNAPSHOT_COLUMN_MAX_TEXT


# ---- V2 week 2, T43: the stock rides beside the offers ----

B2C_499 = {
    "marketplaceId": IN,
    "offerType": "B2C",
    "price": {"currencyCode": "INR", "amount": "499.00"},
}


def _stocked(*quantities: Any, **kw: Any) -> dict[str, Any]:
    """One item whose channels answer these quantities (None: a channel with no quantity)."""
    rows = [
        {"fulfillmentChannelCode": f"CH{n}", **({} if q is None else {"quantity": q})}
        for n, q in enumerate(quantities)
    ]
    return {**_item("DISCOVERABLE", offers=[B2C_499], **kw), "fulfillmentAvailability": rows}


@pytest.mark.parametrize(
    ("quantities", "stock"),
    [
        ((0,), 0),
        ((5,), 5),
        ((0, 0), 0),
        ((0, 3), 3),
        ((0, None), None),  # one channel unknown: never "out of stock"
        ((), None),
        ((-1,), None),
        ((True,), None),
        (("5",), None),
        ((2.5,), None),
    ],
)
def test_stock_is_kept_beside_the_offers(quantities: tuple[Any, ...], stock: int | None) -> None:
    read = _norm(_stocked(*quantities))
    assert offer_stock(read.offers) == stock
    assert read.price == Decimal("499.00") == offer_price(read.offers)


@pytest.mark.parametrize("stored", [None, "x", {}, [], [None], [B2C_499]])
def test_no_stored_stock_is_unknown(stored: Any) -> None:
    assert offer_stock(stored) is None


def test_stock_never_looks_like_a_change() -> None:
    """The first read after the release adds the stock to every row: the digests, the price and
    the write rule must not move, or it would read as a content change and start paid scans."""
    plain = _norm({k: v for k, v in _stocked(5).items() if k != "fulfillmentAvailability"})
    now = datetime(2026, 12, 28, tzinfo=UTC)
    latest = LatestSnapshot(
        id=uuid.uuid4(),
        seller_sku="SKU-1",
        content_digest=content_digest(plain),
        statuses=plain.statuses,
        suppressed=plain.suppressed,
        issue_codes=frozenset(),
        price=plain.price,
        fetched_at=now,
        content=plain.content,
        attributes=plain.attributes,
    )
    for quantity in (0, 5, None):
        read = _norm(_stocked(quantity))
        assert read.digest_basis == plain.digest_basis
        assert content_digest(read) == content_digest(plain)
        assert field_digests(read) == field_digests(plain)
        assert should_insert(read, latest, now) is False
        assert changes(read, latest) == changes(plain, latest)


def test_stock_survives_offers_that_are_too_long() -> None:
    many = [{**B2C_499, "offerType": "B2B" + "x" * 5_000} for _ in range(200)]
    read = _norm({**_stocked(0), "offers": many})
    assert "offers" in read.truncated and offer_stock(read.offers) == 0


# ---- V2 week 2, T53: Amazon's own title and main image ----

LINK = "https://m.media-amazon.com/images/I/71abcDEF+L.jpg"


def _shown(title: Any = "Amazon title", image: Any = LINK) -> dict[str, Any]:
    item = _stocked(5)
    summary = {**item["summaries"][0], "itemName": title, "mainImage": {"link": image}}
    return {**item, "summaries": [summary], "attributes": {"color": [{"value": "Red"}]}}


def test_amazons_title_and_image_are_kept() -> None:
    read = _norm(_shown(" Amazon title "))
    assert shown_values(read.offers) == {"title": "Amazon title", "image": LINK}
    assert offer_stock(read.offers) == 5 and offer_price(read.offers) == Decimal("499.00")
    many = [{**B2C_499, "offerType": "B2B" + "x" * 5_000} for _ in range(200)]
    cut = _norm({**_shown(), "offers": many})
    assert "offers" in cut.truncated and offer_stock(cut.offers) == 5
    assert shown_values(cut.offers) == {"title": "Amazon title", "image": LINK}
    assert len(shown_values(_norm(_shown("t" * 900)).offers)["title"]) == 500


@pytest.mark.parametrize(
    ("title", "image"),
    [(None, None), ("  ", ""), (7, ["x"]), ({}, "javascript:x"), ([], "https://x/" + "y" * 9_000)],
)
def test_what_amazon_does_not_show_is_unknown(title: Any, image: Any) -> None:
    read = _norm(_shown(title, image))
    assert shown_values(read.offers) == {} == shown_keys(read.offers)


def test_a_read_without_details_keeps_no_title_of_amazon() -> None:
    """A partial read cannot tell whether the seller's own title moved too."""
    assert shown_values(_norm({**_shown(), "attributes": {}}).offers) == {}


@pytest.mark.parametrize("stored", [None, "x", {}, [], [None], [B2C_499], [{"offerType": "SHOWN"}]])
def test_an_older_row_shows_nothing(stored: Any) -> None:
    assert shown_values(stored) == {} == shown_keys(stored)


def test_amazons_title_never_looks_like_a_change() -> None:
    """The first read after the release adds them to every row: nothing the scans and the drift
    rules read may move, and the write rule must not either."""
    plain = _norm(_shown(None, None))
    now = datetime(2026, 12, 28, tzinfo=UTC)
    latest = LatestSnapshot(
        id=uuid.uuid4(),
        seller_sku="SKU-1",
        content_digest=content_digest(plain),
        statuses=plain.statuses,
        suppressed=plain.suppressed,
        issue_codes=frozenset(),
        price=plain.price,
        fetched_at=now,
        content=plain.content,
        attributes=plain.attributes,
        shown=shown_keys(plain.offers),
    )
    read = _norm(_shown())
    assert read.digest_basis == plain.digest_basis and read.price == plain.price
    assert field_digests(read) == field_digests(plain)
    known = replace(latest, shown=shown_keys(read.offers))
    for new, old in ((read, latest), (plain, known), (read, known)):
        assert should_insert(new, old, now, shown=shown_keys(new.offers)) is False
        assert changes(new, old) == {}
    for other in (_shown("Other title"), _shown(image=LINK.replace("71", "72"))):
        new = _norm(other)
        assert should_insert(new, known, now, shown=shown_keys(new.offers)) is True


@pytest.mark.parametrize(
    ("link", "same"),
    [
        (LINK + "?X-Amz-Signature=abc&Expires=1", True),
        (LINK.replace("L.jpg", "L._SL1500_.jpg"), True),
        (LINK.replace("L.jpg", "L._AC_SR100,100_.jpg"), True),
        (LINK.replace("+", "%2B"), True),
        (LINK.replace("m.media", "images-eu.ssl-images"), True),
        (LINK.replace("71abc", "81xyz"), False),
    ],
)
def test_a_signature_or_a_size_is_not_another_image(link: str, same: bool) -> None:
    keys = [shown_keys(_norm(_shown(image=one)).offers)["image"] for one in (LINK, link)]
    assert (keys[0] == keys[1]) is same


def test_a_title_is_the_same_whatever_its_spaces_and_equals_the_sellers_own() -> None:
    read = _norm({**_shown("Red  kurta "), "attributes": {"item_name": [{"value": "Red kurta"}]}})
    digests = field_digests(read)
    assert digests is not None and shown_keys(read.offers)["title"] == digests["title"]


# ---- V2 week 2, T42: the actions a saved row carries ----


@pytest.mark.parametrize(
    ("action", "kind"),
    [
        ("SEARCH_SUPPRESSED", "search_hidden"),
        ("LISTING_SUPPRESSED", "buying_stopped"),
        ("CATALOG_ITEM_REMOVED", "catalog_removed"),
        ("ATTRIBUTE_SUPPRESSED", "value_rejected"),
    ],
)
def test_a_saved_action_is_read_back_with_its_reason(action: str, kind: str) -> None:
    got = normalise_item(
        _item("BUYABLE", "DISCOVERABLE", issues=[_enforced(action)]), marketplace_id=IN, secrets=()
    )
    assert got is not None
    assert enforced_actions(got.issues) == {kind: "Suppressed."}


@pytest.mark.parametrize("exemption", ["EXEMPT", "EXEMPT_UNTIL_EXPIRY_DATE"])
def test_an_exempt_action_gives_no_alert(exemption: str) -> None:
    got = normalise_item(
        _item("BUYABLE", "DISCOVERABLE", issues=[_enforced("LISTING_SUPPRESSED", exemption)]),
        marketplace_id=IN,
        secrets=(),
    )
    assert got is not None and enforced_actions(got.issues) == {}


def test_saved_actions_never_raise_and_keep_the_first_reason() -> None:
    def issue(message: Any, *actions: Any, **kw: Any) -> dict[str, Any]:
        return {"enforcement_actions": list(actions), "message": message, **kw}

    listed = [
        issue("", "LISTING_SUPPRESSED"),
        issue("First", "LISTING_SUPPRESSED", "SEARCH_SUPPRESSED"),
        issue("Second", "LISTING_SUPPRESSED", "UNKNOWN", 7),
    ]
    assert enforced_actions(listed) == {"search_hidden": "First", "buying_stopped": "First"}
    junk: list[Any] = [
        None,
        "x",
        7,
        {},
        [None, 7, "x", {"enforcement_actions": "LISTING_SUPPRESSED"}],
    ]
    for bad in junk:
        assert enforced_actions(bad) == {}
    assert enforced_actions([issue(None, "CATALOG_ITEM_REMOVED")]) == {"catalog_removed": ""}


def test_the_actions_are_the_ones_the_alerts_know() -> None:
    from app.adapters.amazon.snapshot import ENFORCED_KINDS
    from app.services.monitoring import events

    assert set(ENFORCED_KINDS.values()) == {
        events.SEARCH_HIDDEN,
        events.BUYING_STOPPED,
        events.CATALOG_REMOVED,
        events.VALUE_REJECTED,
    }
