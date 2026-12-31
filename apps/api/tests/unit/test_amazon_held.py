"""What an update of a listing on sale carries (`app.adapters.amazon.held`): one row per case of the
rule. The files are the ones `snapshot_bytes` writes, read back as JSON, and the answer is read from
the record of the request, so the rule, the request and the record are proved as one."""

from __future__ import annotations

import json
import uuid
from collections.abc import Mapping, Sequence
from dataclasses import replace
from datetime import UTC, datetime
from decimal import Decimal
from typing import Any

import pytest
from app.adapters.amazon import held
from app.adapters.amazon.held import judge_update
from app.adapters.amazon.mapping import IMAGE_NAMES, build
from app.adapters.amazon.sent import sent_record
from app.adapters.base import AdapterListing, Held, SellerFacts, fact_paths, submitted_fields
from app.adapters.snapshots import SnapshotRead
from app.adapters.updates import PastSend, UpdateChoice, UpdateStoppedError
from app.services.publish_rules import adopted_patch_paths
from app.services.submission_store import snapshot_bytes
from mkos_schemas.codes import ErrorCode
from mkos_schemas.enums import ImageSlot
from mkos_schemas.listing import ImageRef
from tests.adapters.amazon_support import (
    SELLER_FACTS,
    amazon_adapter,
    amazon_family,
    amazon_item,
    listing,
    with_facts,
)
from tests.support.fake_marketplace import build_fake

OFFER = "purchasable_offer"
TITLE, TEXT, BULLETS = "item_name", "product_description", "bullet_point"
KEYWORDS = "generic_keyword"
COTTON, STYLE = "material", "model_number"
AT = datetime(2026, 12, 1, tzinfo=UTC)
PHOTOS = [uuid.UUID(int=n) for n in range(10)]
SKU = "HELD-1"


def _photos(*ids: int) -> list[ImageRef]:
    return [
        ImageRef(
            image_id=PHOTOS[n],
            slot=ImageSlot.MAIN if place == 0 else ImageSlot.SECONDARY,
            position=place,
        )
        for place, n in enumerate(ids)
    ]


BASE = listing().model_copy(update={"images": _photos(1, 2, 3)})


def _kuinn(
    *,
    price: str = "499",
    mrp: str = "999",
    photos: Sequence[int] = (1, 2, 3),
    words: Sequence[str] = ("a", "b"),
    facts: Mapping[str, Any] | None = None,
    attributes: Mapping[str, Any] | None = None,
    **content: Any,
) -> AdapterListing:
    """The product as one version of Kuinn has it."""
    body = BASE.model_copy(
        update={
            "images": _photos(*photos),
            "content": BASE.content.model_copy(update=content),
            "keywords": BASE.keywords.model_copy(
                update={"search_terms": list(words), "hidden_terms": []}
            ),
            "attributes": {
                k: v for k, v in {**BASE.attributes, **(attributes or {})}.items() if v is not None
            },
        }
    )
    money = {"selling_price": Decimal(price), "mrp": Decimal(mrp)}
    own: SellerFacts = replace(SELLER_FACTS, **{**money, **(facts or {})})
    return with_facts(amazon_item(body, sku=SKU), own)


def _tags(item: AdapterListing) -> dict[uuid.UUID, str]:
    return {i.image_id: f"image:{i.image_id}@hash" for i in item.listing.images}


def _every(item: AdapterListing) -> dict[str, tuple[str, ...]]:
    paths = submitted_fields(item.listing)
    return {u.seller_sku: tuple(sorted({*paths, *fact_paths(u)})) for u in item.units()}


def _file(
    item: AdapterListing, operation: str = "create", choice: UpdateChoice | None = None, **over: Any
) -> dict[str, Any]:
    """The private file of a send of `item`, as it is read back."""
    if choice is not None:
        operation, item = "update", replace(item, held=choice.held)
        over = {"left_out": choice.left_out, "dropped": choice.dropped, **over}
    fields = over.pop("fields", None if choice is None else choice.fields)
    record = over.pop("sent", ...)
    if record is ...:
        record = sent_record(item, operation=operation, fields=fields or _every(item))
    data = snapshot_bytes(
        item, operation=operation, field_paths=None, image_tags=_tags(item), sent=record, **over
    )
    return json.loads(data)  # type: ignore[no-any-return]


def _took(item: AdapterListing, **over: Any) -> PastSend:
    past = {k: over.pop(k) for k in ("state", "refused", "unsure", "silent", "at") if k in over}
    operation = over.get("operation", "create")
    if "choice" in over:
        operation = "update"
    return PastSend(operation, _file(item, **over), past.pop("at", AT), **past)


def _amazon(
    item: AdapterListing,
    *,
    price: str | None = "499",
    mrp: str | None = "999",
    listed: str | None = None,
    truncated: tuple[str, ...] = (),
    **shown: Any,
) -> dict[str, SnapshotRead]:
    """What Amazon shows: the items as Kuinn sent them, but for the named attributes (None: gone).
    `listed`: the price of the `offers` list, else the one of the attribute."""
    mapped, _errors = build(item, schema=False, require_identifier=False)
    out = {}
    for one in mapped:
        attributes = json.loads(json.dumps(one.payload["attributes"]))
        if OFFER in attributes:
            offer = attributes[OFFER][0]
            for key, amount in (("our_price", price), ("maximum_retail_price", mrp)):
                offer.pop(key)
                if amount is not None:
                    offer[key] = [{"schedule": [{"value_with_tax": float(amount)}]}]
            if price is None and mrp is None:
                attributes.pop(OFFER)
        for name, text in shown.items():
            attributes.pop(name, None)
            if text is not None:
                attributes[name] = [{"value": text, "marketplace_id": "A21TJRUUN4KGV"}]
        amount = listed or price
        out[one.unit.seller_sku] = SnapshotRead(
            seller_sku=one.unit.seller_sku,
            asin="B0TEST",
            product_type="KURTA",
            statuses=("BUYABLE",),
            suppressed=False,
            suppressed_signal=None,
            attributes=attributes,
            issues=[],
            offers=[],
            price=None if amount is None else Decimal(amount),
            content={},
            digest_basis={},
            truncated=truncated,
        )
    return out


def _judge(
    item: AdapterListing,
    sends: Sequence[PastSend],
    shown: Mapping[str, SnapshotRead],
    *,
    asked: Mapping[str, Sequence[str]] | None = None,
    published: AdapterListing | None = None,
    alone: bool = True,
    each: bool = False,
) -> UpdateChoice:
    before = None if published is None else published.listing
    return judge_update(
        item,
        asked or _every(item),
        sends=sends,
        shown=shown,
        tags=_tags(item),
        changed_text=() if before is None else adopted_patch_paths(before, item.listing),
        alone=alone,
        each=each,
    )


def _request(item: AdapterListing, choice: UpdateChoice, sku: str = SKU) -> dict[str, Any]:
    """The attributes the request of `choice` carries for `sku`; a photo slot has no value."""
    if not choice.fields:
        return {}
    record = sent_record(replace(item, held=choice.held), operation="update", fields=choice.fields)
    assert record is not None
    one = record["items"].get(sku)
    return {} if one is None else {**one["attributes"], **dict.fromkeys(one["images"])}


def _pair(request: Mapping[str, Any]) -> tuple[float, float] | None:
    if OFFER not in request:
        return None
    (offer,) = request[OFFER]
    price, mrp = (
        offer[k][0]["schedule"][0]["value_with_tax"] for k in ("our_price", "maximum_retail_price")
    )
    return price, mrp


OLD, NEW = _kuinn(), _kuinn(title="A new title")
LOWER = _kuinn(price="449", title="A new title")


# ---- price and MRP ----


@pytest.mark.parametrize(
    ("ours", "sends", "shown", "pair"),
    [
        pytest.param(NEW, [_took(OLD)], {"price": "399"}, None, id="changed outside"),
        pytest.param(LOWER, [_took(OLD)], {}, (449, 999), id="changed in Kuinn"),
        pytest.param(LOWER, [_took(OLD)], {"price": "399"}, (449, 999), id="in both places"),
        pytest.param(
            _kuinn(price="399"),
            [_took(OLD)],
            {"price": "399"},
            (399, 999),
            id="set to what is there",
        ),
        pytest.param(LOWER, [_took(OLD)], {"mrp": "899"}, (449, 899), id="the MRP changed outside"),
        pytest.param(
            _kuinn(price="449", mrp="899"), [_took(OLD)], {"price": "399"}, (449, 899), id="both"
        ),
        pytest.param(
            LOWER,
            [_took(OLD, refused={SKU: frozenset({"facts.selling_price"})})],
            {"price": None, "mrp": None},
            (449, 999),
            id="refused in the first send",
        ),
        pytest.param(
            LOWER,
            [
                _took(
                    _kuinn(price="450"),
                    operation="update",
                    refused={SKU: frozenset({"facts.selling_price"})},
                ),
                _took(OLD),
            ],
            {},
            (449, 999),
            id="refused in a later send",
        ),
        pytest.param(
            NEW,
            [_took(LOWER, operation="update", state="unanswered"), _took(OLD)],
            {"price": "449"},
            (499, 999),
            id="a send with no answer arrived",
        ),
        pytest.param(
            NEW,
            [_took(LOWER, operation="update", state="unanswered"), _took(OLD)],
            {"price": "399"},
            None,
            id="a send with no answer and a price from outside",
        ),
        pytest.param(
            NEW,
            [_took(OLD, refused={SKU: frozenset({"content.title"})})],
            {"price": "399"},
            None,
            id="another field was refused",
        ),
        pytest.param(NEW, [PastSend("create", {}, AT)], {"price": "398"}, None, id="no record"),
        pytest.param(
            NEW,
            [PastSend("create", {}, AT)],
            {"price": None, "mrp": None},
            (499, 999),
            id="no record and no price there",
        ),
        pytest.param(
            NEW,
            [PastSend("create", {}, AT)],
            {"price": None, "mrp": None, "truncated": ("attributes",)},
            None,
            id="no record and a read with a part missing",
        ),
        pytest.param(
            NEW,
            [PastSend("create", {}, AT)],
            {"price": None, "mrp": None, "listed": "398"},
            None,
            id="no record and a price in the offers list",
        ),
        pytest.param(
            NEW,
            [
                _took(LOWER, operation="update", state="other"),
                PastSend("create", {}, AT),
            ],
            {"price": "449", "mrp": "999"},
            (499, 999),
            id="no record and a price Kuinn named",
        ),
        pytest.param(NEW, [_took(OLD, sent=None)], {"price": "399"}, None, id="before the record"),
        pytest.param(LOWER, [_took(OLD, sent=None)], {}, (449, 999), id="before it, changed"),
    ],
)
def test_the_price(
    ours: AdapterListing,
    sends: list[PastSend],
    shown: dict[str, Any],
    pair: tuple[float, float] | None,
) -> None:
    choice = _judge(ours, sends, _amazon(OLD, **shown), published=OLD)
    assert _pair(_request(ours, choice)) == pair
    left = {p for p in ("facts.selling_price", "facts.mrp") if p not in choice.fields[SKU]}
    if pair is None:
        assert left == {"facts.selling_price", "facts.mrp"}


def test_an_update_after_an_update_without_a_price_still_leaves_it() -> None:
    first = _judge(NEW, [_took(OLD)], _amazon(OLD, price="399"))
    sends = [_took(NEW, choice=first, at=datetime(2026, 12, 9, tzinfo=UTC)), _took(OLD)]
    third = _kuinn(title="A third title")
    choice = _judge(third, sends, _amazon(NEW, price="399"))
    assert set(_request(third, choice)) == {TITLE}
    price = choice.left_out[SKU]["price"]
    assert price == {"value": "499.0", "since": AT.isoformat(), "paths": ["facts.selling_price"]}


def test_the_half_that_did_not_change_keeps_its_old_value_in_the_file() -> None:
    first = _judge(LOWER, [_took(OLD)], _amazon(OLD, mrp="899"))
    assert first.left_out[SKU]["mrp"]["value"] == "999.0" and "price" not in first.left_out[SKU]
    assert "facts.mrp" not in first.fields[SKU] and "facts.selling_price" in first.fields[SKU]
    sends = [_took(LOWER, choice=first), _took(OLD)]
    choice = _judge(_kuinn(price="449", title="Third"), sends, _amazon(LOWER, price="449"))
    assert set(_request(LOWER, choice)) == {TITLE}


@pytest.mark.parametrize(
    ("ours", "shown", "code", "path", "words"),
    [
        (
            _kuinn(price="449"),
            {"mrp": "440"},
            ErrorCode.PRICE_ABOVE_MRP,
            "facts.selling_price",
            "The new price is above the MRP on Amazon (440). Change the MRP in Seller Central, then "
            "publish again. Or lower the price in Kuinn, change at least one word of the text, save "
            "it, get it approved and publish. Nothing was sent, and your listing on Amazon did not "
            "change.",
        ),
        (
            _kuinn(mrp="499"),
            {"price": "500.50"},
            ErrorCode.PRICE_ABOVE_MRP,
            "facts.mrp",
            "The new MRP is below the price on Amazon (500.50). Lower the price in Seller Central, "
            "then publish again. Or raise the MRP in Kuinn, change at least one word of the text, "
            "save it, get it approved and publish. Nothing was sent, and your listing on Amazon did "
            "not change.",
        ),
    ],
)
def test_the_pair_that_goes_is_checked(
    ours: AdapterListing, shown: dict[str, Any], code: ErrorCode, path: str, words: str
) -> None:
    with pytest.raises(UpdateStoppedError) as exc:
        _judge(ours, [_took(OLD)], _amazon(OLD, **shown))
    assert (exc.value.item.error_code, exc.value.item.field) == (code, path)
    assert exc.value.item.message == words


@pytest.mark.parametrize(
    "shown",
    [
        {"price": None, "mrp": None, "listed": "499"},
        {"price": None, "mrp": None, "truncated": ("attributes",)},
    ],
)
def test_a_price_only_in_the_offers_list_stops(shown: dict[str, Any]) -> None:
    with pytest.raises(UpdateStoppedError) as exc:
        _judge(LOWER, [_took(OLD)], _amazon(OLD, **shown))
    item = exc.value.item
    assert (item.error_code, item.field) == (ErrorCode.VALIDATION_FAILED, "facts.selling_price")
    assert item.message == held.PRICE_UNREAD_MESSAGE
    # and an update of the text alone needs no price
    assert set(_request(NEW, _judge(NEW, [_took(OLD)], _amazon(OLD, **shown)))) == {TITLE}


def test_with_no_price_there_at_all_a_new_price_goes_with_our_mrp() -> None:
    choice = _judge(LOWER, [_took(OLD)], _amazon(OLD, price=None, mrp=None))
    assert _pair(_request(LOWER, choice)) == (449, 999)
    assert not {"price", "mrp"} & set(choice.left_out[SKU])


# ---- text, facts and photos ----

FREE = "https://photos.example.test/other.jpg"


@pytest.mark.parametrize(
    ("before", "ours", "shown", "names"),
    [
        pytest.param(
            OLD, _kuinn(description="New words."), {TITLE: "Theirs"}, {TEXT}, id="title outside"
        ),
        pytest.param(OLD, NEW, {KEYWORDS: "a b c"}, {TITLE}, id="keyword added outside"),
        pytest.param(
            _kuinn(words=("a", "b", "c")),
            OLD,
            {KEYWORDS: "a b c"},
            {KEYWORDS},
            id="keyword removed",
        ),
        pytest.param(OLD, NEW, {COTTON: None}, {TITLE}, id="fact removed outside"),
        pytest.param(
            OLD,
            _kuinn(title="A new title", photos=(1, 9, 3)),
            {},
            {TITLE, "other_product_image_locator_1"},
            id="photo replaced",
        ),
        pytest.param(
            OLD, _kuinn(photos=(1, 3)), {}, {"other_product_image_locator_1"}, id="photo removed"
        ),
        pytest.param(
            OLD,
            _kuinn(photos=(1, 3, 2)),
            {},
            {"other_product_image_locator_1", "other_product_image_locator_2"},
            id="photos swapped",
        ),
        pytest.param(OLD, OLD, {}, {TITLE}, id="nothing changed: one text as it is"),
        pytest.param(
            OLD, OLD, {TITLE: "Theirs"}, {TEXT}, id="nothing changed, title outside: the next text"
        ),
        pytest.param(
            OLD,
            OLD,
            {TITLE: "Theirs", TEXT: "Theirs", BULLETS: None, KEYWORDS: None},
            set(),
            id="nothing changed and no text is as it was",
        ),
    ],
)
def test_the_rest_of_the_listing(
    before: AdapterListing, ours: AdapterListing, shown: dict[str, Any], names: set[str]
) -> None:
    choice = _judge(ours, [_took(before)], _amazon(before, **shown), published=before)
    assert set(_request(ours, choice)) == names
    assert bool(choice.fields) is bool(names)


def test_a_photo_that_was_removed_is_noted_by_its_slot() -> None:
    two = _kuinn(photos=(1, 3))
    first = _judge(two, [_took(OLD)], _amazon(OLD))
    assert first.dropped == {SKU: ["other_product_image_locator_2"]}
    # the seller emptied that slot at Amazon; a photo that comes back to it goes
    sends = [_took(two, choice=first), _took(OLD)]
    choice = _judge(_kuinn(photos=(1, 3, 3)), sends, _amazon(two))
    assert set(_request(_kuinn(photos=(1, 3, 3)), choice)) == {"other_product_image_locator_2"}


@pytest.mark.parametrize("noted", [True, False], ids=["noted", "a file from before the notes"])
def test_a_removed_fact_added_again_is_sent(noted: bool) -> None:
    bare = _kuinn(title="A new title", attributes={"fabric_type": None}, facts={"hsn_code": None})
    first = _judge(bare, [_took(OLD)], _amazon(OLD))
    assert first.dropped == {SKU: [COTTON]}
    after = (
        _took(bare, choice=first)
        if noted
        else _took(bare, operation="update")  # it says all it had, and no fabric
    )
    again = _kuinn(title="A new title")
    for shown in (None, "wool"):
        choice = _judge(again, [after, _took(OLD)], _amazon(bare, material=shown))
        assert set(_request(again, choice)) == {COTTON}
        assert choice.dropped == {}


def test_a_price_is_never_taken_for_removed() -> None:
    """A full send with no offer can mean that it was blocked or left alone."""
    file = _file(NEW, operation="update")
    del file["sent"]["items"][SKU]["attributes"][OFFER], file["sent"]["items"][SKU]["paths"][OFFER]
    sends = [PastSend("update", file, AT), _took(OLD)]
    third = _kuinn(title="Third")
    assert set(_request(third, _judge(third, sends, _amazon(OLD, price="399")))) == {TITLE}


def test_a_file_without_sent_gives_facts_and_text() -> None:
    old = _took(_kuinn(facts={"package_weight_g": 300}), sent=None)
    ours = _kuinn(
        title="A new title",
        facts={
            "manufacturer_name": "Another Mill",
            "country_of_origin": "BD",
            "package_weight_g": 350,
        },
    )
    choice = _judge(ours, [old], _amazon(OLD, price="399"), published=OLD)
    request = set(_request(ours, choice))
    assert {TITLE, "manufacturer", "country_of_origin"} <= request
    assert not request & {OFFER, TEXT, COTTON, STYLE, *IMAGE_NAMES}
    # the file does not hold the package: it stays as it is, and the file of this send says so
    assert "item_package_weight" not in request
    assert choice.left_out[SKU]["item_package_weight"] == {
        "unknown": True,
        "paths": ["facts.package_weight"],
    }


def test_with_no_record_only_changed_text_and_the_photos_go() -> None:
    ours = _kuinn(title="A new title", facts={"country_of_origin": "BD"})
    choice = _judge(ours, [PastSend("create", {}, AT)], _amazon(OLD), published=OLD)
    request = _request(ours, choice)
    assert {n for n in request if n not in IMAGE_NAMES} == {TITLE}
    assert IMAGE_NAMES & set(request)
    left = choice.left_out[SKU]
    assert left["country_of_origin"]["unknown"] and left["price"]["unknown"]


PRICE_REFUSED = frozenset({"facts.selling_price"})


@pytest.mark.parametrize(
    ("ours", "sends", "shown", "goes", "stays"),
    [
        pytest.param(
            NEW,
            [_took(OLD, refused={SKU: PRICE_REFUSED})],
            {"price": "399"},
            {OFFER},
            {COTTON},
            id="a refused price was never taken",
        ),
        pytest.param(
            NEW,
            [_took(OLD, refused={SKU: frozenset({"attributes.fabric_type"})})],
            {COTTON: "wool"},
            {COTTON},
            {OFFER},
            id="a refused fact was never taken",
        ),
        pytest.param(
            NEW,
            [_took(OLD, unsure=frozenset({"attributes.fabric_type"}))],
            {COTTON: None},
            {COTTON},
            {OFFER},
            id="a refusal of one item or another, and it is not there",
        ),
        pytest.param(
            NEW,
            [_took(OLD, unsure=frozenset({"attributes.fabric_type"}))],
            {COTTON: "wool"},
            set(),
            {COTTON, OFFER},
            id="a refusal of one item or another, and another value is there",
        ),
        pytest.param(
            NEW,
            [_took(OLD, unsure=PRICE_REFUSED)],
            {"price": None, "mrp": None},
            {OFFER},
            {COTTON},
            id="a refusal of one price or another, and there is none",
        ),
        pytest.param(
            NEW,
            [
                _took(_kuinn(description="Other."), operation="update", state="unanswered"),
                _took(OLD),
            ],
            {TEXT: "Other."},
            {TEXT},
            {OFFER},
            id="a text of a send with no answer arrived",
        ),
        pytest.param(
            NEW,
            [_took(OLD, operation="update", state="unanswered"), _took(OLD)],
            {},
            set(),
            {TEXT, OFFER},
            id="a send with no answer had the same text",
        ),
        pytest.param(
            NEW,
            [
                _took(LOWER, operation="update", refused={}, silent=frozenset({SKU})),
                _took(OLD),
            ],
            {"price": "449"},
            {OFFER},
            {COTTON},
            id="a partly taken send with no word on this item",
        ),
    ],
)
def test_what_amazon_did_not_surely_take(
    ours: AdapterListing,
    sends: list[PastSend],
    shown: dict[str, Any],
    goes: set[str],
    stays: set[str],
) -> None:
    request = set(_request(ours, _judge(ours, sends, _amazon(OLD, **shown), published=OLD)))
    assert goes | {TITLE} <= request
    assert not stays & request


# ---- a value a later read refused: it was taken at first, so it can still be there ----

DOUBT = frozenset({"facts.selling_price", "content.title"})
REFUSED = _took(LOWER, operation="update", unsure=DOUBT, at=datetime(2026, 12, 5, tzinfo=UTC))


@pytest.mark.parametrize(
    ("ours", "shown", "goes"),
    [
        pytest.param(OLD, {"price": "449", TITLE: "A new title"}, {OFFER, TITLE}, id="put back"),
        pytest.param(OLD, {"price": "399", TITLE: "Theirs"}, set(), id="put back, set there"),
        pytest.param(OLD, {"price": None, "mrp": None, TITLE: None}, {OFFER, TITLE}, id="none"),
        pytest.param(LOWER, {"price": "449", TITLE: "A new title"}, set(), id="as it was refused"),
        pytest.param(LOWER, {"price": "399", TITLE: "Theirs"}, set(), id="set there"),
        pytest.param(LOWER, {}, {OFFER, TITLE}, id="the older one is back there"),
        pytest.param(
            _kuinn(price="429", title="Third"),
            {"price": "399", TITLE: "Theirs"},
            {OFFER, TITLE},
            id="changed again",
        ),
    ],
)
def test_a_value_a_later_read_refused(
    ours: AdapterListing, shown: dict[str, Any], goes: set[str]
) -> None:
    ours = _more(ours)
    choice = _judge(ours, [REFUSED, _took(OLD)], _amazon(OLD, **shown), published=LOWER)
    request = _request(ours, choice)
    assert set(request) == {TEXT, *goes}
    kept = choice.left_out[SKU]
    if OFFER not in goes:  # the value of this version, and the day it went out
        price, at = ("449.0", REFUSED.at) if _is_lower(ours) else ("499.0", AT)
        assert at is not None
        assert kept["price"] == {
            "value": price,
            "since": at.isoformat(),
            "paths": ["facts.selling_price"],
        }


def _is_lower(item: AdapterListing) -> bool:
    return {f.selling_price for f in item.unit_facts.values()} == {Decimal("449")}


def _more(item: AdapterListing) -> AdapterListing:
    """The same version with another description, so that something goes."""
    content = item.listing.content.model_copy(update={"description": "Other words."})
    return replace(item, listing=item.listing.model_copy(update={"content": content}))


def test_a_refused_value_that_cannot_be_read_there_is_not_forgotten() -> None:
    """The price is in the offers list only: the file names both, and the next update decides."""
    third = _more(OLD)
    first = _judge(
        third,
        [REFUSED, _took(OLD)],
        _amazon(OLD, price=None, mrp=None, listed="449"),
        published=LOWER,
    )
    assert OFFER not in _request(third, first)
    price = first.left_out[SKU]["price"]
    assert (price["value"], price["maybe"]) == ("499.0", ["449.0"])
    sends = [_took(third, choice=first), REFUSED, _took(OLD)]
    for there, pair in (("449", (499, 999)), ("399", None)):
        choice = _judge(OLD, sends, _amazon(OLD, price=there), published=third)
        assert _pair(_request(OLD, choice)) == pair


@pytest.mark.parametrize("photos", [(1, 2, 3), (1, 9, 3)], ids=["put back", "as it was refused"])
def test_a_photo_a_later_read_refused_goes_once(photos: tuple[int, ...]) -> None:
    """Amazon's copy cannot be compared, so which one it has is not known."""
    slot = "other_product_image_locator_1"
    refused = _took(_kuinn(photos=(1, 9, 3)), operation="update", unsure=frozenset({"images[1]"}))
    ours = _kuinn(photos=photos)
    first = _judge(ours, [refused, _took(OLD)], _amazon(OLD), published=ours)
    assert set(_request(ours, first)) == {slot}
    after = _kuinn(photos=photos, title="A new title")
    sends = [_took(ours, choice=first), refused, _took(OLD)]
    assert set(_request(after, _judge(after, sends, _amazon(OLD), published=ours))) == {TITLE}


def test_what_was_left_out_is_known_even_when_that_send_was_refused() -> None:
    first = _judge(NEW, [_took(OLD)], _amazon(OLD, price="399"))
    refused = _took(NEW, choice=first, refused={SKU: frozenset({"listing"})})
    third = _kuinn(title="Third")
    choice = _judge(third, [refused], _amazon(OLD, price="399"), published=NEW)
    assert OFFER not in _request(third, choice) and COTTON not in _request(third, choice)
    assert choice.left_out[SKU]["price"]["value"] == "499.0"


def test_a_send_whose_record_could_not_be_written_is_not_known() -> None:
    first = _judge(NEW, [_took(OLD)], _amazon(OLD))
    file = _file(NEW, choice=first, sent=None)
    del file["left_out"][SKU][COTTON]
    third = _kuinn(title="Third")
    sends = [PastSend("update", file, AT), _took(OLD)]
    choice = _judge(third, sends, _amazon(OLD, material="wool"), published=NEW)
    assert COTTON not in _request(third, choice)
    assert choice.left_out[SKU][COTTON]["unknown"]


# ---- the files, the request and what each item answers for ----


def test_a_judged_file_says_so_even_when_nothing_was_left_out() -> None:
    first = _file(OLD)
    assert not {"left_out", "dropped"} & set(first)
    choice = UpdateChoice({SKU: ("content.title",)}, {}, {}, {})
    assert _file(OLD, choice=choice)["left_out"] == {}


def test_nothing_that_was_left_out_is_answered_for() -> None:
    choice = _judge(NEW, [_took(OLD)], _amazon(OLD))
    left = {p for one in choice.left_out[SKU].values() for p in one["paths"]}
    assert not left & set(choice.fields[SKU])
    assert "content.title" in choice.fields[SKU]
    assert choice.held[SKU].paths == left


def test_a_retry_of_the_price_alone_leaves_the_mrp() -> None:
    choice = _judge(LOWER, [_took(OLD)], _amazon(OLD, mrp="899"), asked={SKU: ("facts.mrp",)})
    assert choice.fields == {SKU: ("facts.selling_price",)}
    assert _pair(_request(LOWER, choice)) == (449, 899)


@pytest.mark.parametrize("ours", [NEW, LOWER, OLD], ids=["text", "price", "nothing"])
def test_a_send_that_is_taken_up_again_is_the_same(ours: AdapterListing) -> None:
    choice = _judge(ours, [_took(OLD)], _amazon(OLD, mrp="899"))
    file = _file(ours, choice=choice)
    again = held.held_again(
        ours, _every(ours), left_out=file["left_out"], sent=file["sent"]["items"]
    )
    assert _request(ours, again) == _request(ours, choice)
    assert again.held[SKU].beside == choice.held[SKU].beside


# ---- a family ----


FAMILY = amazon_family(BASE, theme="size", children=[{"size": "S"}, {"size": "M"}, {"size": "L"}])


def _family(prices: Sequence[str], title: str = "A family") -> AdapterListing:
    body = BASE.model_copy(update={"content": BASE.content.model_copy(update={"title": title})})
    parent, *sizes = FAMILY.units()
    facts = {parent.product_id: SELLER_FACTS} | {
        one.product_id: replace(SELLER_FACTS, selling_price=Decimal(price))
        for one, price in zip(sizes, prices, strict=True)
    }
    return replace(FAMILY, listing=body, unit_facts=facts)


def test_each_size_is_judged_alone() -> None:
    old, new = _family(["499", "499", "499"]), _family(["499", "499", "449"])
    _parent, small, medium, large = (u.seller_sku for u in new.units())
    shown = _amazon(old)
    shown[medium] = _amazon(old, price="399")[medium]
    choice = _judge(new, [_took(old)], shown)
    assert set(choice.fields) == {large}
    assert _pair(_request(new, choice, large)) == (449, 999)
    assert choice.left_out[medium]["price"]["value"] == "499.0"
    assert small in choice.left_out


def test_a_size_the_file_does_not_name_keeps_its_price() -> None:
    old, new = _family(["499"] * 3), _family(["499"] * 3, title="A new title")
    lost = new.units()[2].seller_sku
    file = _file(old)
    del file["sent"]["items"][lost]
    choice = _judge(new, [PastSend("create", file, AT)], _amazon(old, price="399"), published=old)
    request = _request(new, choice, lost)
    assert TITLE in request and not {OFFER, COTTON} & set(request)
    assert choice.left_out[lost]["price"]["unknown"]


def test_a_refusal_that_names_no_size_puts_no_price_back() -> None:
    """A later read refused the price of one size, and does not say which."""
    old = _family(["499"] * 3)
    new = _family(["499", "499", "449"], title="A new title")
    _parent, small, medium, large = (u.seller_sku for u in new.units())
    shown = _amazon(old)
    shown[medium] = _amazon(old, price="399")[medium]
    shown[large] = _amazon(old, price=None, mrp=None)[large]
    past = _took(old, unsure=frozenset({"facts.selling_price"}))
    choice = _judge(new, [past], shown)
    assert OFFER not in _request(new, choice, small) and OFFER not in _request(new, choice, medium)
    assert _pair(_request(new, choice, large)) == (449, 999)


def test_beside_a_size_that_goes_whole_no_text_goes_for_nothing() -> None:
    old = _family(["499"] * 3)
    assert not _judge(old, [_took(old)], _amazon(old), alone=False).fields
    parent = old.units()[0].seller_sku
    assert _judge(old, [_took(old)], _amazon(old)).fields == {parent: ("content.title",)}


def test_after_a_later_refusal_every_size_gets_a_text_and_no_price() -> None:
    old = _family(["499"] * 3)
    new = _family(["499", "499", "449"])
    parent, small, medium, large = (u.seller_sku for u in old.units())
    choice = _judge(new, [_took(old)], _amazon(old), each=True)
    assert set(choice.fields) == {parent, small, medium, large}
    for sku in (parent, small, medium):
        assert set(_request(new, choice, sku)) == {TITLE}
    assert set(_request(new, choice, large)) == {OFFER}  # it has a change of its own


async def test_a_retry_of_the_whole_item_carries_and_tells_nothing_of_what_is_held() -> None:
    app = build_fake()
    adapter = amazon_adapter(app)
    sent = amazon_item()
    await adapter.create_listing(sent)
    app.state.fake.calls.clear()
    price = frozenset({"facts.selling_price", "facts.mrp"})
    own = {sent.seller_sku: Held(names=frozenset({OFFER}), paths=price)}
    result = await adapter.update_listing(
        replace(sent, held=own), fields={sent.seller_sku: ["listing", *price]}
    )
    (call,) = app.state.fake.calls
    assert f"/attributes/{TITLE}" in str(call["body"]) and OFFER not in str(call["body"])
    told = {f.field: f.status for f in result.fields}
    assert told["content.title"] == "succeeded" and not price & set(told)
