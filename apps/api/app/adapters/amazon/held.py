"""What an update of a listing on sale carries: only what changed in Kuinn since Amazon last took it.

Pure: no HTTP, socket or database. Three values of each attribute meet here: the one of the
approved version, the one Amazon last took from Kuinn (from the private files of the sends,
`submission_store`, never from the product and never from what Amazon shows) and the one Amazon
shows now.

`judge_update` gives, for each item that goes as a change:
1. the version's value is not the one Amazon last took, or Amazon never took one: it goes;
2. it is the same: it stays out, whatever Amazon shows. The seller changed it there, or Amazon did;
   "Send again" and "Keep" are the way to decide on such a difference;
3. but Amazon shows another value that is Kuinn's own, of a send with no answer or one that is not
   sure (below): it goes;
4. not known what Amazon last took (`{"unknown": true}`): a price goes only when Amazon has none, or
   has one Kuinn sent; a text when this version changed it; a fact stays out; a photo goes;
5. nothing left at all: one text that Amazon shows exactly as the version has it, which changes
   nothing and lets the send end as any other. No such text: no fields. After a send that a later
   read refused, every item with nothing left gets one: Amazon has to look at each again.

**What Amazon last took** of one attribute is searched from the newest send back. A send counts when
Amazon took it, without what Amazon refused of it. What a later read refused was taken at first and
can still be there, so it is not sure: that value and the older one both count, and the version's
value goes only when it is none of them, when Amazon shows another one of them, or when Amazon has
none. A photo that is not sure goes, as Amazon's copy cannot be compared. `left_out` in its file
hands on an older value; `dropped`, or a full send of the item that does not name the attribute,
ends the search: there is none any more. A price is never taken for gone that way, and nothing is of
an item the file does not name. A file from before the record is read by the facts and the text it
holds.

**Price and MRP** are judged alone but share one attribute, so when one of them changed the other goes
as Amazon has it. A pair that does not fit, and a price Amazon keeps where it cannot be read, stop
the update (`UpdateStoppedError`).

`held_again` gives the same answer for a send that is taken up again, from its own file.
"""

from __future__ import annotations

import json
from collections.abc import Callable, Collection, Iterable, Mapping, Sequence
from dataclasses import dataclass, field, replace
from decimal import Decimal
from typing import Any, Final
from uuid import UUID

from mkos_schemas.codes import ErrorCode
from mkos_schemas.listing import CanonicalListing

from app.adapters.amazon import constants as c
from app.adapters.amazon.mapping import (
    IMAGE_NAMES,
    MappedItem,
    build,
    error,
    fact_path,
    issue_index,
    item_index,
    patch_choice,
)
from app.adapters.amazon.sent import (
    BULLETS,
    DESCRIPTION,
    TITLE,
    judge_value,
    money_text,
    price_of,
    texts_shown,
)
from app.adapters.base import PRICE_PATHS, AdapterListing, Held, SellerFacts, whole_item
from app.adapters.snapshots import SnapshotRead
from app.adapters.updates import PastSend, UpdateChoice, UpdateStoppedError

# a value changed on the product makes the approval old, and a version is approved once only: so the
# way in Kuinn needs a new version, which only a change of the text makes
PRICE_ABOVE_MESSAGE: Final = (
    "The new price is above the MRP on Amazon ({amount}). Change the MRP in Seller Central, then "
    "publish again. Or lower the price in Kuinn, change at least one word of the text, save it, "
    "get it approved and publish. Nothing was sent, and your listing on Amazon did not change."
)
MRP_BELOW_MESSAGE: Final = (
    "The new MRP is below the price on Amazon ({amount}). Lower the price in Seller Central, then "
    "publish again. Or raise the MRP in Kuinn, change at least one word of the text, save it, get "
    "it approved and publish. Nothing was sent, and your listing on Amazon did not change."
)
PRICE_UNREAD_MESSAGE: Final = (
    "Kuinn could not read the price of this listing on Amazon, so nothing was sent. Change the "
    "price in Seller Central."
)

FULL: Final = frozenset({"create", "update"})
PRICE: Final = "price"
MRP: Final = "mrp"
# the name of one half in a file, its field path, its key in the offer, its key in `facts`
HALVES: Final = (
    (PRICE, "facts.selling_price", c.OUR_PRICE, "selling_price"),
    (MRP, "facts.mrp", c.MRP_FIELD, "mrp"),
)
HALF_PATH: Final[Mapping[str, str]] = {half: path for half, path, _key, _fact in HALVES}
STILL_TEXTS: Final = (TITLE, DESCRIPTION, BULLETS, c.KEYWORD_ATTRIBUTE)
"""The texts one of which goes when nothing is left, in the order they are tried."""
_NEVER: Final = frozenset(
    {
        *c.VARIATION_ATTRIBUTES,
        c.OFFER_ATTRIBUTE,
        c.CONDITION_ATTRIBUTE,
        c.EXTERNAL_ID_ATTRIBUTE,
        c.EXEMPTION_ATTRIBUTE,
        c.BROWSE_NODE_ATTRIBUTE,
    }
)
"""What no update carries, so it is never noted as given up."""
# the facts a file from before the record holds: field path -> its key there
_FACT_KEYS: Final[Mapping[str, str]] = {
    "facts.country_of_origin": "country_of_origin",
    "facts.manufacturer": "manufacturer_name",
    "facts.fiber_composition": "fiber_composition",
    "facts.brand_name": "brand_name",
    "facts.gender": "gender",
    "facts.style_number": "style_number",
}


@dataclass(frozen=True)
class _Taken:
    """What Amazon last took of one attribute."""

    known: bool
    values: tuple[Any, ...] = ()
    """Empty: none. More than one: it is one of these, and which is not sure."""
    since: tuple[str | None, ...] = ()
    """When each of `values` was sent."""
    sure: bool = True
    handed_on: bool = False
    """The send left it out: an older one was taken with it, whatever became of this one."""


_UNKNOWN: Final = _Taken(known=False)
_NONE: Final = _Taken(known=True)


@dataclass
class _File:
    """One earlier send as the search reads it."""

    send: PastSend
    item: AdapterListing
    _old: dict[str, MappedItem] | None = field(default=None)

    def _part(self, key: str, sku: str) -> Mapping[str, Any]:
        return _mapping(_mapping(self.send.body.get(key)).get(sku))

    def sent(self, sku: str) -> Mapping[str, Any]:
        return _mapping(_mapping(_mapping(self.send.body.get("sent")).get("items")).get(sku))

    @property
    def recorded(self) -> bool:
        return isinstance(self.send.body.get("sent"), Mapping) or "left_out" in self.send.body

    def left(self, sku: str) -> Mapping[str, Any]:
        return self._part("left_out", sku)

    def whole(self, sku: str) -> bool:
        """The send was about everything of this item."""
        if self.send.operation in FULL:
            return True
        return self.sent(sku).get("whole") is True

    def old(self, sku: str) -> MappedItem | None:
        """The item of a file from before the record, built from what the file holds."""
        if self._old is None:
            self._old = _built(self.item, self.send.body)
        return self._old.get(sku)

    def names(self, sku: str) -> dict[str, Sequence[str]]:
        """The attributes this file says something of, with their field paths."""
        if not self.recorded:
            one = self.old(sku) if self.send.operation in FULL else None
            if one is None:
                return {}
            own = item_index(issue_index(self.item), one)
            return {n: own.get(n, ()) for n in one.payload["attributes"]}
        sent = self.sent(sku)
        paths = _mapping(sent.get("paths"))
        out: dict[str, Sequence[str]] = {n: _texts(p) for n, p in paths.items()}
        for name, one in self.left(sku).items():
            out[name] = _texts(_mapping(one).get("paths"))
        return out

    def photo(self, sku: str, slot: str) -> str | None:
        """The tag of the photo this send put in `slot`; None when its file does not say it."""
        if self.recorded:
            feeds = _texts(_mapping(self.sent(sku).get("paths")).get(slot))
            path = feeds[0] if feeds else ""
        else:
            one = self.old(sku)
            path = "" if one is None else one.image_names.get(slot, "")
        images = _mapping(self.send.body.get("listing")).get("images")
        place = path.removeprefix("images[").removesuffix("]")
        if not isinstance(images, list) or not place.isdigit() or int(place) >= len(images):
            return None
        image_id = str(_mapping(images[int(place)]).get("image_id"))
        tags = [t for t in _texts(self.send.body.get("images")) if _photo_id(t) == image_id]
        return tags[0] if tags else None

    def value(self, sku: str, name: str) -> _Taken | None:
        """What this file says of one attribute; None: nothing, so an older send answers."""
        at = (None if self.send.at is None else self.send.at.isoformat(),)
        if not self.send.body:
            return _UNKNOWN
        if name in _texts(self._part_list("dropped", sku)):
            return _NONE
        if name in self.left(sku):
            kept = _mapping(self.left(sku)[name])
            if "value" not in kept:
                return _UNKNOWN
            rest = kept.get("maybe")
            values = [kept["value"], *(rest if isinstance(rest, list) else ())]
            return _Taken(
                True,
                tuple(_plain(name, value) for value in values),
                (kept.get("since"),) * len(values),
                sure=rest is None,
                handed_on=True,
            )
        if not self.recorded:
            return self._from_facts(sku, name, at)
        if not isinstance(self.send.body.get("sent"), Mapping):
            return _UNKNOWN  # it could not be recorded
        sent = self.sent(sku)
        if name in HALF_PATH:
            offer = _mapping(sent.get("attributes")).get(c.OFFER_ATTRIBUTE)
            amount = price_of(offer, _key(name))
            return None if amount is None else _Taken(True, (amount,), at)
        if name in IMAGE_NAMES:
            if name in _texts(sent.get("images")):
                tag = self.photo(sku, name)
                return _UNKNOWN if tag is None else _Taken(True, (tag,), at)
        elif name in _mapping(sent.get("attributes")):
            return _Taken(True, (sent["attributes"][name],), at)
        named = bool(sent) or bool(self.left(sku))
        return _NONE if named and self.whole(sku) else None

    def _part_list(self, key: str, sku: str) -> Any:
        return _mapping(self.send.body.get(key)).get(sku)

    def _from_facts(self, sku: str, name: str, at: tuple[str | None]) -> _Taken | None:
        if self.send.operation not in FULL:
            return None
        one = self.old(sku)
        if one is None:
            return _UNKNOWN
        attributes = one.payload["attributes"]
        if name in HALF_PATH:
            amount = price_of(attributes.get(c.OFFER_ATTRIBUTE), _key(name))
            return None if amount is None else _Taken(True, (amount,), at)
        if name in IMAGE_NAMES:
            tag = self.photo(sku, name)
            return _NONE if tag is None else _Taken(True, (tag,), at)
        paths = item_index(issue_index(self.item), one).get(name, ())
        facts = [p for p in paths if p.startswith("facts.")]
        if name in attributes and (not facts or self._held_facts(one, facts)):
            return _Taken(True, (attributes[name],), at)
        if not facts:
            return _NONE
        return _NONE if self._held_facts(one, facts, empty=True) else _UNKNOWN

    def _held_facts(self, one: MappedItem, paths: Sequence[str], *, empty: bool = False) -> bool:
        """Whether the file says these facts, or (`empty`) says that they were not given."""
        facts = _mapping(_mapping(self.send.body.get("facts")).get(str(one.unit.product_id)))
        keys = [_FACT_KEYS.get(p, p.removeprefix("facts.")) for p in paths]
        if empty:
            return all(k in facts and facts[k] is None for k in keys)
        return all(k in facts for k in keys)


def _mapping(value: Any) -> Mapping[str, Any]:
    return value if isinstance(value, Mapping) else {}


def _texts(value: Any) -> list[str]:
    return [v for v in value if isinstance(v, str)] if isinstance(value, list | tuple) else []


def _photo_id(tag: str) -> str:
    return tag.removeprefix("image:").partition("@")[0]


def _key(half: str) -> str:
    return next(key for name, _path, key, _fact in HALVES if name == half)


def _plain(name: str, value: Any) -> Any:
    return Decimal(str(value)) if name in HALF_PATH else value


def _same(one: Any, other: Any) -> bool:
    """The same built value; a file holds it as JSON, where 499 and 499.0 are one number."""
    return bool(
        json.loads(json.dumps(one, default=str)) == json.loads(json.dumps(other, default=str))
    )


def _built(item: AdapterListing, body: Mapping[str, Any]) -> dict[str, MappedItem]:
    """The items of a file from before the record with today's mapping; empty when it holds too
    little."""
    facts = body.get("facts")
    try:
        colours = _mapping(body.get("colour_images"))
        old = replace(
            item,
            listing=CanonicalListing.model_validate(body["listing"]),
            unit_facts={
                UUID(product): _seller_facts(_mapping(one))
                for product, one in _mapping(facts).items()
            },
            colour_image_ids={
                key: tuple(UUID(i) for i in _texts(ids)) for key, ids in colours.items()
            },
            image_refs={
                UUID(_photo_id(tag)): f"https://photo.invalid/{_photo_id(tag)}"
                for tag in _texts(body.get("images"))
            },
            repairs=(),
            held={},
        )
        mapped, _errors = build(old, schema=False, require_identifier=False)
    except (KeyError, TypeError, ValueError):
        return {}
    there = {_mapping(one).get("seller_sku") for one in body.get("items") or ()}
    return {m.unit.seller_sku: m for m in mapped if m.unit.seller_sku in there}


def _seller_facts(held: Mapping[str, Any]) -> SellerFacts:
    def amount(key: str) -> Decimal | None:
        return None if held.get(key) is None else Decimal(str(held[key]))

    return SellerFacts(
        mrp=amount("mrp"),
        selling_price=amount("selling_price"),
        currency=held.get("currency"),
        country_of_origin=held.get("country_of_origin"),
        manufacturer_name=held.get("manufacturer_name"),
        manufacturer_address=held.get("manufacturer_address"),
        fiber_composition_text=held.get("fiber_composition"),
        brand_name=held.get("brand_name"),
        gender=held.get("gender"),
        style_number=held.get("style_number"),
        hsn_code=held.get("hsn_code"),
        packer_name=held.get("packer_name"),
        packer_address=held.get("packer_address"),
    )


def _last_taken(
    files: Sequence[_File], sku: str, name: str, feeds: Sequence[str]
) -> tuple[_Taken, list[Any]]:
    """(what Amazon last took of `name`, the values of the later sends that got no answer)."""
    paths = PRICE_PATHS if name in HALF_PATH else feeds
    maybe: list[Any] = []
    open_values: list[Any] = []
    since: list[str | None] = []
    refused_once = False
    for file in files:
        if file.send.state == "other":
            continue
        got = file.value(sku, name)
        if file.send.state == "unanswered" or sku in file.send.silent:
            if got is not None and got.known:
                open_values += got.values
            continue
        if got is None:
            continue
        if not got.known:
            return _UNKNOWN, open_values
        if got.values and not got.handed_on:
            own = {*paths, *(() if name in HALF_PATH else file.names(sku).get(name, ()))}
            refused = file.send.refused
            named = None if refused is None else refused.get(sku)
            if named is not None and (own & named or whole_item(sku, named)):
                refused_once = True
                continue
            since += got.since
            maybe += got.values
            if (refused is not None and named is None) or own & file.send.unsure:
                continue
        elif got.values:
            since += got.since
            maybe += got.values
        if not maybe:
            return _NONE, open_values
        sure = got.sure and len(maybe) == 1
        return _Taken(True, tuple(maybe), tuple(since), sure), open_values
    if maybe:
        return _Taken(True, tuple(maybe), tuple(since), sure=False), open_values
    return (_NONE if refused_once else _UNKNOWN), open_values


@dataclass(frozen=True)
class _Shown:
    """One item as the read just before the update has it."""

    attributes: Mapping[str, Any]
    whole: bool
    """The read holds every attribute, so one that is missing is not there."""
    price: Decimal | None
    mrp: Decimal | None
    listed: Decimal | None
    """The price of the `offers` list, which can be another one than the seller's."""

    @classmethod
    def of(cls, read: SnapshotRead) -> _Shown:
        offer = read.attributes.get(c.OFFER_ATTRIBUTE)
        return cls(
            attributes=read.attributes,
            whole=bool(read.attributes) and "attributes" not in read.truncated,
            price=price_of(offer, c.OUR_PRICE),
            mrp=price_of(offer, c.MRP_FIELD),
            listed=read.price,
        )

    def half(self, name: str) -> Decimal | None:
        return self.price if name == PRICE else self.mrp

    @property
    def no_price(self) -> bool:
        return self.whole and self.price is None and self.listed is None


def _named_amounts(files: Sequence[_File], sku: str, half: str) -> set[Decimal]:
    """Every amount a send of Kuinn named, whatever became of it."""
    out: set[Decimal] = set()
    for file in files:
        got = file.value(sku, half) if file.send.body else None
        if got is not None:
            out.update(got.values)
    return out


@dataclass(frozen=True)
class _Verdict:
    goes: bool
    taken: _Taken
    """What Amazon last took. For what stays out it starts with the version's own value."""


def _against(
    taken: _Taken,
    open_values: Sequence[Any],
    same: Callable[[Any], bool],
    shows: Callable[[Any], bool],
    *,
    there: bool,
    none: bool,
) -> _Verdict:
    """Rules 1 to 3 for a value Amazon is known to have taken, or never to have. `same`: a value is
    the version's; `shows`: Amazon shows it; `there`: Amazon shows one at all; `none`: it surely
    has none."""
    ours = next((n for n, value in enumerate(taken.values) if same(value)), None)
    if ours is None:
        return _Verdict(True, taken)
    others = [value for value in (*open_values, *taken.values) if not same(value)]
    if any(shows(value) for value in others) or (none and not taken.sure):
        return _Verdict(True, taken)
    # another value there is none of Kuinn's; with no value to read, each of them can be there
    rest = [] if there else others
    values = (taken.values[ours], *rest)
    since = (taken.since[ours],) * len(values)
    return _Verdict(False, _Taken(True, values, since, sure=there or (taken.sure and not rest)))


def _judged_half(
    files: Sequence[_File], sku: str, half: str, ours: Decimal, shown: _Shown
) -> _Verdict:
    taken, open_values = _last_taken(files, sku, half, PRICE_PATHS)
    theirs = shown.half(half)
    if not taken.known:
        named = theirs is not None and theirs in _named_amounts(files, sku, half)
        return _Verdict(shown.no_price or named, taken)
    return _against(
        taken,
        open_values,
        lambda value: bool(value == ours),
        lambda value: bool(value == theirs),
        there=theirs is not None,
        none=shown.no_price,
    )


def _judged(
    files: Sequence[_File],
    sku: str,
    name: str,
    ours: Any,
    feeds: Sequence[str],
    shown: _Shown,
    changed_text: Collection[str],
) -> _Verdict:
    taken, open_values = _last_taken(files, sku, name, feeds)
    photo = name in IMAGE_NAMES
    if not taken.known:
        return _Verdict(photo or bool(set(feeds).intersection(changed_text)), taken)
    if photo:  # Amazon's copy has another address, so it cannot be compared
        return _Verdict(not taken.sure or ours not in taken.values, taken)
    theirs = shown.attributes.get(name)
    return _against(
        taken,
        open_values,
        lambda value: _same(value, ours),
        lambda value: bool(theirs) and judge_value(name, value, theirs),
        there=bool(theirs),
        none=shown.whole and not theirs,
    )


def _pair(
    one: MappedItem, verdicts: Mapping[str, _Verdict], ours: Mapping[str, Decimal], shown: _Shown
) -> tuple[bool, dict[str, Decimal]]:
    """(the offer goes, the amounts that go as Amazon has them)."""
    going = [half for half, verdict in verdicts.items() if verdict.goes]
    if len(going) != 1:
        return bool(going), {}
    (new,) = going
    other = MRP if new == PRICE else PRICE
    if shown.price is None and (shown.listed is not None or not shown.whole):
        problem = error(
            fact_path(one.unit, "selling_price"), ErrorCode.VALIDATION_FAILED, PRICE_UNREAD_MESSAGE
        )
        raise UpdateStoppedError(problem)
    theirs = shown.half(other)
    if theirs is None:
        return True, {}
    if new == PRICE and ours[PRICE] > theirs:
        message, fact = PRICE_ABOVE_MESSAGE, "selling_price"
    elif new == MRP and theirs > ours[MRP]:
        message, fact = MRP_BELOW_MESSAGE, "mrp"
    else:
        return True, {other: theirs}
    raise UpdateStoppedError(
        error(
            fact_path(one.unit, fact),
            ErrorCode.PRICE_ABOVE_MRP,
            message.format(amount=money_text(theirs)),
            value=str(ours[new]),
        )
    )


def _entry(taken: _Taken, name: str, paths: Sequence[str]) -> dict[str, Any]:
    if not taken.known:
        return {"unknown": True, "paths": sorted(paths)}
    value, *rest = (str(v) if name in HALF_PATH else v for v in taken.values)
    maybe = {} if taken.sure else {"maybe": rest}
    return {"value": value, "since": taken.since[0], "paths": sorted(paths), **maybe}


def _held(
    names: Iterable[str],
    carried: Collection[str],
    feeds: Mapping[str, Sequence[str]],
    beside: Mapping[str, Decimal],
) -> Held:
    """`names`: what stays out. A path stays out when every attribute it feeds does."""
    out = set(names)
    left: set[str] = {HALF_PATH[half] for half in beside}
    for path in {p for name in out for p in feeds.get(name, ())}:
        if all(name in out for name in carried if path in feeds.get(name, ())):
            left.add(path)
    return Held(
        names=frozenset(out),
        paths=frozenset(left),
        beside={HALF_PATH[half]: amount for half, amount in beside.items()},
    )


@dataclass(frozen=True)
class _Item:
    """One item of the approved version, with what a change of the asked paths would carry."""

    one: MappedItem
    values: Mapping[str, Any]
    """Attribute -> its built value; a photo as its tag."""
    feeds: Mapping[str, Sequence[str]]
    carried: tuple[str, ...]


def _items(
    item: AdapterListing, asked: Mapping[str, Sequence[str]], tags: Mapping[UUID, str]
) -> dict[str, _Item]:
    mapped, errors = build(item, schema=False, require_identifier=False)
    index = issue_index(item)
    out: dict[str, _Item] = {}
    for one in mapped:
        sku = one.unit.seller_sku
        if sku not in asked:
            continue
        feeds: dict[str, Sequence[str]] = {
            r.attribute: (r.field_path,) for r in item.repairs if r.field_path is not None
        }
        feeds.update(item_index(index, one))
        values = dict(one.payload["attributes"])
        for slot, path in one.image_names.items():
            place = int(path.removeprefix("images[").removesuffix("]"))
            values[slot] = tags.get(item.listing.images[place].image_id)
        carried = patch_choice(item, one, index, errors, asked[sku]).names
        out[sku] = _Item(one, values, feeds, tuple(carried))
    return out


def judge_update(
    item: AdapterListing,
    asked: Mapping[str, Sequence[str]],
    *,
    sends: Sequence[PastSend],
    shown: Mapping[str, SnapshotRead],
    tags: Mapping[UUID, str],
    changed_text: Collection[str],
    alone: bool = True,
    each: bool = False,
) -> UpdateChoice:
    """The rule of the module docstring for the items of `asked`. `item` carries its photo links;
    `sends` are the listing's earlier ones, newest first; `shown` has the read of each asked item;
    `tags` names the photos as the files do; `changed_text` are the paths whose text differs from
    the published version. `alone`: nothing else goes with this send, so with nothing left one
    unchanged text does; `each`: one of every item with nothing left. Raises
    `UpdateStoppedError`."""
    files = [_File(send, item) for send in sends]
    ours = _items(item, asked, tags)
    fields: dict[str, tuple[str, ...]] = {}
    held: dict[str, Held] = {}
    left_out: dict[str, dict[str, Any]] = {}
    dropped: dict[str, list[str]] = {}
    for sku, one in ours.items():
        read = _Shown.of(shown[sku])
        out: list[str] = []
        kept: dict[str, Any] = {}
        beside: dict[str, Decimal] = {}
        for name in one.carried:
            if name == c.OFFER_ATTRIBUTE:
                offer = one.values[name]
                amounts = {
                    half: amount
                    for half, _path, key, _fact in HALVES
                    if (amount := price_of(offer, key)) is not None
                }
                halves = {h: _judged_half(files, sku, h, a, read) for h, a in amounts.items()}
                goes, beside = _pair(one.one, halves, amounts, read)
                for half, verdict in halves.items():
                    if not goes or half in beside:
                        kept[half] = _entry(verdict.taken, half, [HALF_PATH[half]])
                if not goes:
                    out.append(name)
                continue
            feeds = one.feeds.get(name, ())
            verdict = _judged(files, sku, name, one.values[name], feeds, read, changed_text)
            if not verdict.goes:
                out.append(name)
                kept[name] = _entry(verdict.taken, name, feeds)
        held[sku] = _held(out, one.carried, one.feeds, beside)
        if kept:
            left_out[sku] = kept
        if gone := _given_up(files, sku, one):
            dropped[sku] = gone
        if going := [name for name in one.carried if name not in held[sku].names]:
            fields[sku] = _answers_for(one, asked[sku], going, held[sku])
    for sku, one in ours.items():
        if (each and sku not in fields) or (alone and not fields):
            _add_still(sku, one, shown[sku], fields, held, left_out)
    return UpdateChoice(fields, held, left_out, dropped)


def _answers_for(
    one: _Item, asked: Sequence[str], going: Iterable[str], held: Held
) -> tuple[str, ...]:
    """The asked paths without the held ones. Where the asked path is held and another one shares
    its attribute (a new price beside the old MRP), that one."""
    paths = tuple(p for p in asked if p not in held.paths)
    if paths:
        return paths
    feeds = {p for name in going for p in one.feeds.get(name, ()) if p in one.one.paths}
    return tuple(sorted(feeds - held.paths))


def _given_up(files: Sequence[_File], sku: str, one: _Item) -> list[str]:
    """What Amazon still has from Kuinn as far as Kuinn knows, and the version no longer has."""
    names: dict[str, set[str]] = {}
    for file in files:
        if file.send.state == "taken":
            for name, paths in file.names(sku).items():
                names.setdefault(name, set()).update(paths)
    return sorted(
        name
        for name, paths in names.items()
        if name not in one.values
        and name not in _NEVER
        and name not in HALF_PATH
        and paths
        and _last_taken(files, sku, name, sorted(paths))[0].values
    )


def _add_still(
    sku: str,
    one: _Item,
    shown: SnapshotRead,
    fields: dict[str, tuple[str, ...]],
    held: dict[str, Held],
    left_out: dict[str, dict[str, Any]],
) -> None:
    """Rule 5: the first text of this item that Amazon shows exactly as the version has it."""
    for name in STILL_TEXTS:
        mine = one.values.get(name)
        if not mine or not texts_shown(mine, shown.attributes.get(name)):
            continue
        names = [n for n in one.carried if n != name]
        held[sku] = _held(names, {*one.carried, name}, one.feeds, {})
        left_out[sku] = {k: v for k, v in left_out.get(sku, {}).items() if k != name}
        fields[sku] = tuple(p for p in one.feeds[name] if p in one.one.paths)
        return


def held_again(
    item: AdapterListing,
    asked: Mapping[str, Sequence[str]],
    *,
    left_out: Mapping[str, Any],
    sent: Mapping[str, Any],
) -> UpdateChoice:
    """The choice of a send that is taken up again, from its own file: what it left out stays out,
    and the half of a price that went as Amazon had it goes as the same amount again."""
    fields: dict[str, tuple[str, ...]] = {}
    held: dict[str, Held] = {}
    kept: dict[str, Mapping[str, Any]] = {}
    for sku, one in _items(item, asked, {}).items():
        left = _mapping(left_out.get(sku))
        halves = [half for half in HALF_PATH if half in left]
        out = [name for name in one.carried if name in left]
        beside: dict[str, Decimal] = {}
        if len(halves) == len(HALF_PATH):
            out.append(c.OFFER_ATTRIBUTE)
        elif halves:
            offer = _mapping(_mapping(sent.get(sku)).get("attributes")).get(c.OFFER_ATTRIBUTE)
            amount = price_of(offer, _key(halves[0]))
            if amount is not None:
                beside[halves[0]] = amount
        held[sku] = _held(out, one.carried, one.feeds, beside)
        if left:
            kept[sku] = left
        going = [name for name in one.carried if name not in held[sku].names]
        if sku in sent and going:
            fields[sku] = _answers_for(one, asked[sku], going, held[sku])
    return UpdateChoice(fields, held, kept, {})
