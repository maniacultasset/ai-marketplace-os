"""What was sent to Amazon, and how it reads back (v2 week 2 T60).

Pure: no HTTP, socket or database.

`sent_record(item, operation, per_sku)` is kept in the submission's private `payload.json`
(`submission_store.snapshot_bytes(sent=...)`): per seller SKU the product type and the exact
attributes the request carries, read from the same mapping and the same PATCH rule as the adapter
(`mapping.build`, `mapping.patch_choice`). A photo is recorded by its slot name only: its link is
Kuinn's own and Amazon answers with another one. `paths` names the Kuinn fields behind each
attribute, so a field Amazon refused can be taken out again. The record holds no link, attempt number or key,
so an unchanged send records the same bytes.

`compare(sent, ...)` puts one SKU of that record beside a stored read of it. Only what was sent is
judged, and only a clear difference counts:
- text: letter case, spaces, HTML, quote and dash shapes do not matter; the bullets keep their
  order; of the search terms every word must be there; elsewhere the order and Amazon's extra
  values do not matter;
- numbers by value, with units converted; sizes and colours by the reviewed spellings (`aliases`);
- a size, colour or fabric that Amazon keeps under another of its names is not lost;
- a photo has Amazon's own address: its slot is filled (`not_known`) or empty (missing), and it is
  not missing when Amazon shows a photo or as many as were sent;
- a value in a form this module cannot read is `not_known`, never `different`.
It is total: any stored JSON gives an answer. `_TABLE_ONLY` fields are shown and never told as an
alert: another alert tells them (price, product type), or Amazon is known to reshape them.
"""

from __future__ import annotations

import html
import json
import re
import unicodedata
from collections.abc import Collection, Mapping, Sequence
from decimal import Decimal, InvalidOperation
from types import MappingProxyType
from typing import Any, Final

from mkos_schemas.codes import ErrorCode
from mkos_schemas.enums import RetryClass, Severity
from mkos_schemas.errors import ErrorItem

from app.adapters.amazon import constants as c
from app.adapters.amazon.aliases import (
    COLOUR_ATTRIBUTES,
    COLOUR_FAMILY_ALIASES,
    SIZE_ALIASES,
    SIZE_ATTRIBUTES,
)
from app.adapters.amazon.fields import ATTRIBUTE, TEXT, field_of, texts_of
from app.adapters.amazon.mapping import (
    DEFAULT_MARKETPLACE_ID,
    IMAGE_NAMES,
    build,
    error,
    fact_path,
    is_mapped,
    issue_index,
    item_index,
    patch_choice,
)
from app.adapters.amazon.sizing import CHART_ATTRIBUTES
from app.adapters.amazon.snapshot import FACT_GROUPS, NOT_CONTENT, offer_price, shown_values
from app.adapters.base import AdapterListing, fields_by_sku
from app.adapters.snapshots import SNAPSHOT_COLUMN_MAX_TEXT, SentField, SentResult

RECORD_VERSION: Final = 1


def sent_record(
    item: AdapterListing,
    *,
    operation: str,
    fields: Mapping[str, Sequence[str]] | None,
    whole: Collection[str] = (),
) -> dict[str, Any] | None:
    """`{version, items: {sku: {product_type, attributes, images, paths}}}` of one send, or None when the
    category has no Amazon mapping (nothing is sent). `fields` are the paths of a PATCH, by SKU; a
    `create` puts every attribute, and so does one of the `whole` SKUs beside a PATCH of the others:
    its record says `whole`. `item` must carry its photo links: without them no photo attribute is
    built, so its slot would be missing here."""
    if not is_mapped(item.template):
        return None
    create = operation == "create"
    mapped, errors = build(item, schema=False, require_identifier=False)
    per_sku = None if create else fields_by_sku(item, fields or {})
    index = issue_index(item)
    items: dict[str, Any] = {}
    for one in mapped:
        sku = one.unit.seller_sku
        attributes: Mapping[str, Any] = one.payload["attributes"]
        own = item_index(index, one)
        if per_sku is None or sku in whole:
            names = sorted(attributes)
        elif sku in per_sku:
            names = patch_choice(item, one, index, errors, per_sku[sku]).names
        else:
            continue
        if not names:
            continue
        items[sku] = {
            "product_type": one.payload["productType"],
            "attributes": {n: attributes[n] for n in names if n not in IMAGE_NAMES},
            "images": [n for n in names if n in IMAGE_NAMES],
            "paths": {n: sorted(own[n]) for n in names if own.get(n)},
            **({"whole": True} if sku in whole else {}),
        }
    return {"version": RECORD_VERSION, "items": items}


# ---- the barcode after the first send ----

NOT_SENT_MESSAGE: Final = (
    "The barcode or barcode exemption of {sku} was changed after Amazon accepted the listing, so "
    "that change was not sent. Change it in Seller Central."
)


def _identity(attributes: Any) -> frozenset[str]:
    """The barcodes (without leading zeros: an EAN is a GTIN) and the exemption `attributes` hold."""
    held = attributes if isinstance(attributes, Mapping) else {}
    codes = {
        str(entry["value"]).strip().lstrip("0")
        for entry in _entries(held.get(c.EXTERNAL_ID_ATTRIBUTE))
        if isinstance(entry, Mapping) and entry.get("value")
    }
    exempt = any(
        isinstance(entry, Mapping) and _YES_NO.get(_word(str(entry.get("value"))))
        for entry in _entries(held.get(c.EXEMPTION_ATTRIBUTE))
    )
    return frozenset(codes | ({c.EXEMPTION_ATTRIBUTE} if exempt else set()))


def unsent_identifiers(
    item: AdapterListing, taken: Mapping[str, Any], shown: Mapping[str, Any]
) -> dict[str, ErrorItem]:
    """The items whose barcode or exemption is no longer the one Amazon accepted, by SKU: an
    update never carries it. `taken` is the `sent_record` of each accepted item's create, `shown`
    the attributes of a later read: one that has the new barcode settles it. A barcode taken away
    in Kuinn has nothing to put in its place, so it is not told."""
    mapped, _errors = build(item, schema=False, require_identifier=False)
    out: dict[str, ErrorItem] = {}
    for one in mapped:
        sku = one.unit.seller_sku
        first = taken.get(sku)
        was = _identity(first.get("attributes") if isinstance(first, Mapping) else None)
        now = _identity(one.payload["attributes"])
        if not was or not now or now == was or now <= _identity(shown.get(sku)):
            continue
        problem = error(
            fact_path(one.unit, "identifier"),
            ErrorCode.SUBMISSION_NOT_APPLIED,
            NOT_SENT_MESSAGE.format(sku=sku),
            severity=Severity.WARNING,
        )
        out[sku] = problem.model_copy(
            update={"retryable": False, "retry_class": RetryClass.USER_ACTION}
        )
    return out


# ---- the comparison ----

TITLE: Final = c.CONTENT_FIELDS["content.title"]
BULLETS: Final = c.CONTENT_FIELDS["content.bullets"]
DESCRIPTION: Final = c.CONTENT_FIELDS["content.description"]
COUNTRY: Final = "country_of_origin"
PRODUCT_TYPE: Final = "product_type"
_FIRST: Final = (TITLE, BULLETS, DESCRIPTION, c.KEYWORD_ATTRIBUTE)
_TABLE_ONLY: Final = frozenset(
    {
        c.BRAND_ATTRIBUTE,
        c.MODEL_NUMBER,
        c.PART_NUMBER,
        *c.AUDIENCE_ATTRIBUTES,
        c.PACKAGE_DIMENSIONS,
        c.PACKAGE_WEIGHT,
        c.BROWSE_NODE_ATTRIBUTE,
        c.EXTERNAL_ID_ATTRIBUTE,
        c.EXEMPTION_ATTRIBUTE,
        c.MANUFACTURER_CONTACT,
        "manufacturer",
        "item_dimensions",
        "item_weight",
        *CHART_ATTRIBUTES.values(),
    }
)
# how the offer and the family are wired up: never a value the seller reads
_NOT_SHOWN: Final = frozenset(
    {*NOT_CONTENT, *c.VARIATION_ATTRIBUTES, c.CONDITION_ATTRIBUTE, "merchant_shipping_group"}
)
_CONTENT_OF: Final[Mapping[str, str]] = MappingProxyType(
    {
        TITLE: "title",
        BULLETS: "bullets",
        DESCRIPTION: "description",
        c.KEYWORD_ATTRIBUTE: "backend_terms",
    }
)
# keys of an entry that say where or in what form a value holds, not what it is
_FORM: Final = frozenset({"marketplace_id", "language_tag", "audience", "type"})
_TAG: Final = re.compile(r"</?[a-zA-Z][^<>]*>")
_JOINERS: Final = re.compile(r"[-_/]+")
_WORDS: Final = re.compile(r"[\s,;|]+")
_SHAPES: Final = str.maketrans(
    {
        **dict.fromkeys("\u2018\u2019\u201b\u2032", "'"),
        **dict.fromkeys("\u201c\u201d\u201e\u2033", '"'),
        **dict.fromkeys("\u2010\u2011\u2012\u2013\u2014\u2015\u2212", "-"),
    }
)
_DEPTH: Final = 8
_UNITS: Final[Mapping[str, tuple[str, Decimal]]] = MappingProxyType(
    {
        **dict.fromkeys(("millimeters", "millimeter", "mm"), ("length", Decimal("0.1"))),
        **dict.fromkeys(
            ("centimeters", "centimeter", "centimetres", "cm", "cms"), ("length", Decimal(1))
        ),
        **dict.fromkeys(("meters", "meter", "metres", "m"), ("length", Decimal(100))),
        **dict.fromkeys(("inches", "inch", "in"), ("length", Decimal("2.54"))),
        **dict.fromkeys(("feet", "foot", "ft"), ("length", Decimal("30.48"))),
        **dict.fromkeys(("milligrams", "milligram", "mg"), ("weight", Decimal("0.001"))),
        **dict.fromkeys(("grams", "gram", "g", "gm", "gms"), ("weight", Decimal(1))),
        **dict.fromkeys(("kilograms", "kilogram", "kg", "kgs"), ("weight", Decimal(1000))),
        **dict.fromkeys(("ounces", "ounce", "oz"), ("weight", Decimal("28.3495"))),
        **dict.fromkeys(("pounds", "pound", "lb", "lbs"), ("weight", Decimal("453.592"))),
    }
)
_ROUNDING: Final = Decimal("0.01")
"""A converted measure may be rounded: 1% off is the same measure."""


def _text(value: str) -> str:
    plain = _TAG.sub(" ", html.unescape(value))
    plain = unicodedata.normalize("NFKC", plain).translate(_SHAPES)
    kept = "".join(ch for ch in plain if unicodedata.category(ch) != "Cf")
    return " ".join(kept.split()).casefold()


def _word(value: str) -> str:
    return " ".join(_JOINERS.sub(" ", _text(value)).split()).rstrip(".")


def _number(value: Any) -> Decimal | None:
    if isinstance(value, bool) or not isinstance(value, str | int | float):
        return None
    try:
        number = Decimal(str(value).strip())
    except InvalidOperation:
        return None
    return number if number.is_finite() else None


def _aliases(table: Mapping[str, tuple[str, ...]], *, single: bool) -> frozenset[tuple[str, str]]:
    return frozenset(
        pair
        for one, others in table.items()
        if not single or len(others) == 1
        for other in others
        for pair in ((_word(one), _word(other)), (_word(other), _word(one)))
    )


# of the colours only a name with one other spelling: "wine" is not every red
_SPELLINGS: Final[Mapping[str, frozenset[tuple[str, str]]]] = MappingProxyType(
    {
        **dict.fromkeys(SIZE_ATTRIBUTES, _aliases(SIZE_ALIASES, single=False)),
        **dict.fromkeys(COLOUR_ATTRIBUTES, _aliases(COLOUR_FAMILY_ALIASES, single=True)),
        COUNTRY: frozenset({("in", "india"), ("india", "in")}),
    }
)

_YES_NO: Final[Mapping[str, bool]] = MappingProxyType(
    {"true": True, "yes": True, "1": True, "false": False, "no": False, "0": False}
)
Answer = bool | None
"""True the same, False different, None not known."""


def _all(answers: Sequence[Answer]) -> Answer:
    if not answers or None in answers:
        return False if False in answers else None
    return all(answers)


def _any(answers: Sequence[Answer]) -> Answer:
    if True in answers:
        return True
    return None if not answers or None in answers else False


def _same_value(name: str, sent: Any, read: Any) -> Answer:
    if not isinstance(sent, str | int | float) or not isinstance(read, str | int | float):
        return None
    if isinstance(sent, bool) or isinstance(read, bool):
        sides = [_YES_NO.get(_word(str(value))) for value in (sent, read)]
        return None if None in sides else sides[0] == sides[1]
    one, other = _number(sent), _number(read)
    if one is not None and other is not None:
        return one == other
    left, right = _word(str(sent)), _word(str(read))
    if not left or not right:
        return None
    if left == right or (left, right) in _SPELLINGS.get(name, frozenset()):
        return True
    if name == COUNTRY and (len(left) == 2) != (len(right) == 2):
        return None  # a code beside a name of another country's list
    return False


def _same_measure(sent: Mapping[str, Any], read: Mapping[str, Any]) -> Answer:
    one, other = _number(sent.get("value")), _number(read.get("value"))
    units = [_word(str(side.get("unit") or "")) for side in (sent, read)]
    if one is None or other is None:
        return None
    if units[0] == units[1]:
        return one == other
    known = [_UNITS.get(u) for u in units]
    if known[0] is None or known[1] is None or known[0][0] != known[1][0]:
        return None
    left, right = one * known[0][1], other * known[1][1]
    return abs(left - right) <= abs(left) * _ROUNDING


def _covered(name: str, sent: Any, read: Any, depth: int = 1) -> Answer:
    """Whether `read` holds what `sent` says; keys Amazon added do not matter."""
    if depth > _DEPTH:
        return None
    if isinstance(sent, list):
        if not isinstance(read, list):
            return None
        return _all([_any([_covered(name, s, r, depth + 1) for r in read]) for s in sent])
    if isinstance(sent, Mapping):
        if not isinstance(read, Mapping):
            return None
        if "unit" in sent and "value" in sent:
            return _same_measure(sent, read)
        keys = [k for k in sent if k not in _FORM]
        return _all(
            [_covered(name, sent[k], read[k], depth + 1) if k in read else None for k in keys]
        )
    return _same_value(name, sent, read)


def _language(entry: Any) -> str | None:
    tag = entry.get("language_tag") if isinstance(entry, Mapping) else None
    return tag.replace("-", "_").split("_")[0].lower() if isinstance(tag, str) else None


def _entries(value: Any, languages: frozenset[str] = frozenset()) -> list[Any]:
    """The entries of this marketplace, in one of `languages` when any of them is."""
    held = [
        entry
        for entry in (value if isinstance(value, list) else [value])
        if not isinstance(entry, Mapping)
        or entry.get("marketplace_id") in (None, DEFAULT_MARKETPLACE_ID)
    ]
    if not languages:
        return held
    ours = [e for e in held if _language(e) in languages]
    return ours or [e for e in held if _language(e) is None]


def _strings(entries: Sequence[Any]) -> list[str]:
    values = [e.get("value") if isinstance(e, Mapping) else e for e in entries]
    return [text for v in values if isinstance(v, str) and (text := _text(v))]


def _judge(name: str, sent: Any, read: Any) -> Answer:
    ours = _entries(sent)
    languages = frozenset(tag for e in ours if (tag := _language(e)) is not None)
    theirs = _entries(read, languages)
    if not ours or not theirs:
        return None
    if name not in _FIRST:
        return _all([_any([_covered(name, s, r) for r in theirs]) for s in ours])
    left, right = _strings(ours), _strings(theirs)
    if not left or not right:
        return None
    if name == BULLETS:
        return left == right
    if name == c.KEYWORD_ATTRIBUTE:
        words = [
            frozenset(w for text in side for w in _WORDS.split(text) if w) for side in (left, right)
        ]
        return words[0] <= words[1]
    return left[0] in right


def judge_value(name: str, sent: Any, read: Any) -> bool:
    """Whether Amazon shows this very value: of a text all of it and no more, elsewhere as
    `compare` judges it."""
    if name not in _FIRST:
        return _judge(name, sent, read) is True
    ours = _entries(sent)
    languages = frozenset(tag for e in ours if (tag := _language(e)) is not None)
    left, right = _strings(ours), _strings(_entries(read, languages))
    return bool(left) and left == right


def texts_shown(sent: Any, read: Any) -> bool:
    """Whether Amazon shows these texts letter by letter, so to send them again changes nothing."""

    def exact(value: Any) -> list[tuple[Any, Any]]:
        return [(e.get("value"), _language(e)) for e in _entries(value) if isinstance(e, Mapping)]

    return bool(read) and exact(sent) == exact(read)


def _held(attributes: Mapping[str, Any], content: Mapping[str, Any], name: str) -> Any:
    """What the read says of `name`: the attribute, else the content value taken from it."""
    value = attributes.get(name)
    if value:
        return value
    return content.get(_CONTENT_OF[name]) if name in _CONTENT_OF else None


def _cut(attributes: Mapping[str, Any]) -> bool:
    """A read near the column's limit may have lost its largest attributes to fit."""
    size = len(json.dumps(attributes, ensure_ascii=False, default=str).encode("utf-8", "replace"))
    return size > SNAPSHOT_COLUMN_MAX_TEXT // 2


def _group(name: str) -> tuple[str | None, frozenset[str]]:
    for fact in ("size", "color", "fabric"):
        if name in FACT_GROUPS[fact]:
            return fact, FACT_GROUPS[fact] - {name}
    return None, frozenset()


def _field(
    path: str,
    result: SentResult,
    sent: Sequence[str],
    amazon: Sequence[str],
    *,
    alertable: bool,
    paths: Any = (),
) -> SentField:
    known, label, kind = field_of(path)
    named = [p for p in paths if isinstance(p, str)] if isinstance(paths, list) else []
    covers = frozenset({path, known, *named})
    return SentField(
        path, known, label, kind, result, tuple(sent), tuple(amazon), alertable, covers
    )


def _attribute(
    name: str, sent: Any, attributes: Mapping[str, Any], content: Mapping[str, Any], paths: Any
) -> SentField:
    path = f"{ATTRIBUTE}{name}"
    alertable = name not in _TABLE_ONLY
    ours = texts_of(path, sent)
    read = _held(attributes, content, name)
    theirs = texts_of(path, read) if read else []
    result: SentResult
    if read:
        answer = _judge(name, sent, read) if theirs else None
        result = "not_known" if answer is None else ("same" if answer else "different")
        return _field(path, result, ours, theirs, alertable=alertable, paths=paths)
    fact, others = _group(name)
    twins = {n: attributes[n] for n in sorted(others) if attributes.get(n)}
    if any(_judge(name, sent, value) for value in twins.values()):
        result = "same"
    elif not attributes or _cut(attributes) or (twins and fact != "fabric"):
        result = "not_known"
    else:
        result = "missing_on_amazon"
    if result != "missing_on_amazon":
        theirs = [text for n, v in twins.items() for text in texts_of(f"{ATTRIBUTE}{n}", v)]
    return _field(path, result, ours, theirs, alertable=alertable and not twins, paths=paths)


def _photos(
    slots: Sequence[str], attributes: Mapping[str, Any], offers: Any, paths: Mapping[str, Any]
) -> list[SentField]:
    def filled(name: str) -> bool:
        return bool(texts_of(f"{ATTRIBUTE}{name}", attributes.get(name)))

    extra = [n for n in slots if n != c.MAIN_IMAGE]
    enough = sum(filled(n) for n in c.OTHER_IMAGES) >= len(extra)
    none = not any(filled(n) for n in IMAGE_NAMES)
    shown = "image" in shown_values(offers)
    known = bool(attributes) and not _cut(attributes)
    out = []
    for name in slots:
        there = filled(name) or (enough if name != c.MAIN_IMAGE else shown) or (none and shown)
        out.append(
            _field(
                f"{ATTRIBUTE}{name}",
                "not_known" if there or not known else "missing_on_amazon",
                (),
                texts_of(f"{ATTRIBUTE}{name}", attributes.get(name)),
                alertable=True,
                paths=paths.get(name, ()),
            )
        )
    return out


def price_of(offer: Any, key: str) -> Decimal | None:
    """`our_price` or `maximum_retail_price` of the offer every buyer sees."""
    for entry in _entries(offer):
        if not isinstance(entry, Mapping) or entry.get("audience") not in (None, "ALL"):
            continue
        rows = entry.get(key)
        first = rows[0] if isinstance(rows, list) and rows else None
        steps = first.get("schedule") if isinstance(first, Mapping) else None
        step = steps[0] if isinstance(steps, list) and steps else None
        value = _number(step.get("value_with_tax")) if isinstance(step, Mapping) else None
        if value is not None:
            return value
    return None


def money_text(value: Decimal) -> str:
    return f"{value:.2f}".removesuffix(".00")


def _money(value: Decimal | None) -> list[str]:
    return [] if value is None else [money_text(value)]


def _prices(sent: Any, read: Any, offers: Any, held: Mapping[str, Any]) -> list[SentField]:
    """`held`: the halves an update left as Amazon has them, with what Kuinn sent before; with no
    value that is not known, and the row says so."""
    out = []
    for path, key, field, label in (
        ("price", c.OUR_PRICE, "facts.selling_price", "Price"),
        ("mrp", c.MRP_FIELD, "facts.mrp", "MRP"),
    ):
        ours, theirs = price_of(sent, key), price_of(read, key)
        kept = held.get(path)
        if kept is not None:
            ours = _number(_mapping(kept).get("value"))
        if theirs is None and path == "price":
            theirs = offer_price(offers)
        if ours is None and kept is None:
            continue
        result: SentResult = "not_known"
        if theirs is not None and ours is not None:
            result = "same" if ours == theirs else "different"
        out.append(
            SentField(
                path, field, label, TEXT, result, tuple(_money(ours)), tuple(_money(theirs)),
                False, frozenset({path, field, f"{ATTRIBUTE}{c.OFFER_ATTRIBUTE}"}),
            )
        )  # fmt: skip
    return out


def _mapping(value: Any) -> Mapping[str, Any]:
    if not isinstance(value, Mapping):
        return {}
    return {k: v for k, v in value.items() if isinstance(k, str)}


def compare(
    sent: Any, *, content: Any, attributes: Any, offers: Any, full: bool
) -> list[SentField]:
    """One SKU of a `sent_record` beside a stored read (module docstring): the text first, then
    the other fields by their word, the photos, the price, and what only Amazon holds (`full`)."""
    record = _mapping(sent)
    ours, paths = _mapping(record.get("attributes")), _mapping(record.get("paths"))
    slots = record.get("images")
    photos = [n for n in sorted(IMAGE_NAMES) if n in slots] if isinstance(slots, list) else []
    read, shown = _mapping(attributes), _mapping(content)
    judged = [
        _attribute(name, ours[name], read, shown, paths.get(name, ()))
        for name in ours
        if name not in _NOT_SHOWN
    ]
    rank = {f"{ATTRIBUTE}{name}": place for place, name in enumerate(_FIRST)}
    out = sorted(judged, key=lambda f: (rank.get(f.path, len(rank)), f.label, f.path))
    out += _photos(photos, read, offers, paths)
    held, unknown = _mapping(record.get("held")), record.get("unknown")
    if c.OFFER_ATTRIBUTE in ours or held:
        out += _prices(ours.get(c.OFFER_ATTRIBUTE), read.get(c.OFFER_ATTRIBUTE), offers, held)
    lost = [n for n in unknown if isinstance(n, str)] if isinstance(unknown, list) else []
    for name in lost:  # Kuinn has no record of it, so it did not send it
        path = f"{ATTRIBUTE}{name}"
        there = texts_of(path, read[name]) if read.get(name) else []
        out.append(_field(path, "not_known", (), there, alertable=False, paths=paths.get(name, ())))
    kind = record.get(PRODUCT_TYPE)
    if full and isinstance(kind, str):
        theirs = shown.get(PRODUCT_TYPE)
        result: SentResult = "not_known"
        if isinstance(theirs, str) and theirs:
            result = "same" if _word(theirs) == _word(kind) else "different"
        out.append(
            _field(
                PRODUCT_TYPE,
                result,
                texts_of(PRODUCT_TYPE, kind),
                texts_of(PRODUCT_TYPE, theirs),
                alertable=False,
            )
        )
    if full:
        out += _added({**ours, **dict.fromkeys(lost)}, photos, read)
    return out


def _added(
    ours: Mapping[str, Any], photos: Sequence[str], read: Mapping[str, Any]
) -> list[SentField]:
    """What Amazon holds that was not sent: never a fault. Another name of a value that was sent
    is not new."""
    known = {*ours, *photos, *_NOT_SHOWN}
    for name in ours:
        known |= _group(name)[1]
    extra = []
    for name in read.keys() - known:
        path = f"{ATTRIBUTE}{name}"
        if texts := texts_of(path, read[name]):
            extra.append(_field(path, "only_on_amazon", (), texts, alertable=False))
    return sorted(extra, key=lambda f: (f.label, f.path))
