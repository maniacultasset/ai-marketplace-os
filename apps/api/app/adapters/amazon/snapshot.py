"""The Amazon listing normaliser (v2-1 T14; AC6; B2, B7, D4; SPF 2.1-2.2).

`normalise_item` turns one getListingsItem body, or one searchListingsItems `items[]` element
(the same shape), into the neutral `SnapshotRead`. It is total: any input gives a
`SnapshotRead`, or None when there is no SKU, and it never raises.

- Summary: the first one for this marketplace; `statuses` keeps BUYABLE and DISCOVERABLE only.
- Suppressed (D4, in this order): an issue enforcing `SEARCH_SUPPRESSED`, then one enforcing
  `LISTING_SUPPRESSED`, then BUYABLE without DISCOVERABLE. An `EXEMPT` or
  `EXEMPT_UNTIL_EXPIRY_DATE` exemption cancels an enforcement; one whose date is past is
  `NOT_EXEMPT`. Not buyable alone (out of stock)
  is not suppression.
- Issues: at most 100, each `{code, severity, categories, attributeNames, enforcement_actions,
  exemption, message}`, the message scrubbed of this session's tokens and cut to 1,000 chars.
- What Amazon itself shows (V2 week 2, T53): the summary's `itemName` and `mainImage.link`, one more
  entry of `offers` (`shown_values`), like the stock. Both can be missing: then they are unknown.
  Not kept from a read without attributes, which cannot tell what the seller's own values are.
- Offers: this marketplace's only, each `{marketplaceId, offerType, price{currencyCode,
  amount}}`, the amount a decimal string (dropped when not a finite number); `price` is the B2C
  INR amount.
- `content` (B2) from `item_name`, `bullet_point`, `product_description`, `generic_keyword` and
  `brand`: the value for this marketplace (or one naming none), NFC, trimmed, blank -> None.
- Every string loses NUL (jsonb refuses it) and lone surrogates; non-finite numbers become null,
  and so does a container nested deeper than `MAX_DEPTH` (no RecursionError on deep bodies).
- Each jsonb column fits `SNAPSHOT_COLUMN_MAX_TEXT`: `attributes` and `content` drop their
  largest keys, `issues` and `offers` their trailing entries, and the column is named in
  `truncated`.
"""

from __future__ import annotations

import json
import math
import re
import unicodedata
from collections.abc import Iterable, Mapping, Sequence
from datetime import UTC, datetime
from decimal import Decimal, InvalidOperation
from types import MappingProxyType
from typing import Any, Final
from urllib.parse import unquote, urlsplit

from app.adapters.amazon import constants as c
from app.adapters.amazon.aliases import COLOUR_ATTRIBUTES, SIZE_ATTRIBUTES
from app.adapters.error_map import scrub
from app.adapters.snapshots import (
    SNAPSHOT_COLUMN_MAX_TEXT,
    SnapshotRead,
    SuppressedSignal,
    value_digest,
)

__all__ = [
    "MAX_DEPTH",
    "MAX_ISSUES",
    "MAX_ISSUE_MESSAGE",
    "enforced_actions",
    "fact_counts",
    "normalise_item",
    "offer_price",
    "offer_stock",
    "shown_keys",
    "shown_values",
]

MAX_ISSUES: Final = 100
MAX_ISSUE_MESSAGE: Final = 1_000
MAX_ASIN: Final = 64
# nested containers `_clean` keeps; a deeper value becomes null (R1-1: never a RecursionError)
MAX_DEPTH: Final = 64
# the same rule as the adapter's `PRODUCT_TYPE_READ` (SI13)
PRODUCT_TYPE_READ: Final = re.compile(r"[A-Z0-9_]{1,64}", re.ASCII)
SEARCH_SUPPRESSED: Final = "SEARCH_SUPPRESSED"
LISTING_SUPPRESSED: Final = "LISTING_SUPPRESSED"
ENFORCED_KINDS: Final[Mapping[str, str]] = MappingProxyType(
    {
        SEARCH_SUPPRESSED: "search_hidden",
        LISTING_SUPPRESSED: "buying_stopped",
        "CATALOG_ITEM_REMOVED": "catalog_removed",
        "ATTRIBUTE_SUPPRESSED": "value_rejected",
    }
)
"""T42: Amazon's four enforcement actions, in the words the monitoring rules know."""
FACT_GROUPS: Final[Mapping[str, frozenset[str]]] = MappingProxyType(
    {
        "main_image": frozenset({c.MAIN_IMAGE}),
        "other_images": frozenset(c.OTHER_IMAGES),
        "barcode": frozenset({c.EXTERNAL_ID_ATTRIBUTE, c.EXEMPTION_ATTRIBUTE}),
        "fabric": frozenset({"fabric_type", "material"}),
        "size": SIZE_ATTRIBUTES,
        "color": COLOUR_ATTRIBUTES,
    }
)
"""V2 week 2 T51: the facts a listing must not lose, each with every attribute that can carry it."""
COUNTED_FACTS: Final = frozenset({"other_images"})
EXEMPT_UNTIL: Final = "EXEMPT_UNTIL_EXPIRY_DATE"
EXEMPTIONS: Final = frozenset({"EXEMPT", EXEMPT_UNTIL})
OFFER_TYPE_B2C: Final = "B2C"
# T43: the stock is stored as one entry of `offers` (no column of its own). It is in no digest and
# no write rule, so a stock change alone is never a content change.
OFFER_TYPE_STOCK: Final = "STOCK"
MAX_QUANTITY: Final = 1_000_000_000
# T53: the same for what Amazon shows, so its first read is no change either
OFFER_TYPE_SHOWN: Final = "SHOWN"
MAX_SHOWN_TITLE: Final = 500
MAX_SHOWN_LINK: Final = 2_048
WEB_LINK: Final = re.compile(r"https?://", re.IGNORECASE)
# the size and crop block of an Amazon image address: `71abc._AC_SL1500_.jpg` is `71abc.jpg`
IMAGE_SIZE: Final = re.compile(r"\._[^/]*_(?=\.[A-Za-z0-9]+$)")
# B2: the offer and stock attributes stay in `attributes` but out of the digest
NOT_CONTENT: Final = frozenset({c.OFFER_ATTRIBUTE, "fulfillment_availability"})
STATUSES: Final = (c.BUYABLE, c.DISCOVERABLE)


def normalise_item(
    item: Any, *, marketplace_id: str, secrets: Sequence[str]
) -> SnapshotRead | None:
    """One Amazon item as a `SnapshotRead` (module docstring); None when it names no SKU.
    `secrets` (the client's `used_secrets()`) has no default, so no caller can forget it."""
    if not isinstance(item, Mapping):
        return None
    sku = item.get("sku")
    if not isinstance(sku, str) or not _text(sku).strip():
        return None
    summary = _summary(item.get("summaries"), marketplace_id)
    statuses = _statuses(summary.get("status"))
    raw_issues = [i for i in _list(item.get("issues")) if isinstance(i, Mapping)]
    issues = [_issue(i, secrets) for i in raw_issues[:MAX_ISSUES]]
    signal = _signal(raw_issues, statuses)
    offers = [
        _offer(o)
        for o in _list(item.get("offers"))
        if isinstance(o, Mapping) and o.get("marketplaceId") == marketplace_id
    ]
    stock = _stock(item.get("fulfillmentAvailability"))
    if stock is not None:  # first, so the size cap (which drops the last entries) keeps it
        offers.insert(0, {"offerType": OFFER_TYPE_STOCK, "quantity": stock})
    attributes = _clean(item.get("attributes"))
    if not isinstance(attributes, dict):
        attributes = {}
    shown = _shown(summary) if attributes else {}
    if shown:
        offers.insert(0, {"offerType": OFFER_TYPE_SHOWN, **shown})
    product_type = _product_type(summary.get("productType"))
    content = _content(attributes, marketplace_id, product_type)
    truncated: list[str] = []
    attributes = _fit_mapping(attributes, "attributes", truncated)
    issues = _fit_list(issues, "issues", truncated)
    offers = _fit_list(offers, "offers", truncated)
    content = _fit_content(content, truncated)
    asin = summary.get("asin")
    return SnapshotRead(
        seller_sku=_text(sku),
        asin=_text(asin)[:MAX_ASIN] or None if isinstance(asin, str) else None,
        product_type=product_type,
        statuses=statuses,
        suppressed=signal is not None,
        suppressed_signal=signal,
        attributes=attributes,
        issues=issues,
        offers=offers,
        price=_price(offers),
        content=content,
        digest_basis={
            "content": content,
            "attributes": {k: v for k, v in attributes.items() if k not in NOT_CONTENT},
        },
        truncated=tuple(truncated),
    )


def offer_price(offers: Any) -> Decimal | None:
    """The B2C INR price of stored offers (a `listing_snapshots.offers` value), as
    `normalise_item` picks it; None for anything else. Never raises."""
    return _price([_offer(o) for o in _list(offers) if isinstance(o, Mapping)])


def offer_stock(offers: Any) -> int | None:
    """The stock `normalise_item` stored beside the offers: 0 when every channel is empty. None
    when Amazon gave no number for a channel, or the row is older than T43. Never raises."""
    for offer in _list(offers):
        if isinstance(offer, Mapping) and offer.get("offerType") == OFFER_TYPE_STOCK:
            return _quantity(offer.get("quantity"))
    return None


def shown_values(offers: Any) -> dict[str, str]:
    """T53: `{title, image}` as Amazon showed them on a stored read; a missing one is not known.
    Never raises."""
    for offer in _list(offers):
        if isinstance(offer, Mapping) and offer.get("offerType") == OFFER_TYPE_SHOWN:
            return {k: v for k in ("title", "image") if isinstance(v := offer.get(k), str) and v}
    return {}


def shown_keys(offers: Any) -> dict[str, str]:
    """T53: `shown_values` as two reads are compared on them. The title without its extra spaces,
    so it is the digest of the seller's own title when Amazon shows that one. The image by its
    path alone: another host, signature or size part is the same image."""
    shown = shown_values(offers)
    keys: dict[str, str] = {}
    if "title" in shown:
        keys["title"] = value_digest(" ".join(shown["title"].split()))
    if "image" in shown:
        keys["image"] = value_digest(_image_path(shown["image"]))
    return keys


def enforced_actions(issues: Any) -> dict[str, str]:
    """T42: what Amazon does to the item, from a row's stored `issues`: each active action in
    neutral words (`ENFORCED_KINDS`, that order) with the first reason text Amazon gave ("" when
    it gave none). An exempt action is not active. Never raises."""
    found: dict[str, str] = {}
    for issue in _list(issues):
        if not isinstance(issue, Mapping) or issue.get("exemption") in EXEMPTIONS:
            continue
        message = issue.get("message")
        for action in _list(issue.get("enforcement_actions")):
            kind = ENFORCED_KINDS.get(action) if isinstance(action, str) else None
            if kind is not None and not found.get(kind):
                found[kind] = message.strip() if isinstance(message, str) else ""
    return {kind: found[kind] for kind in ENFORCED_KINDS.values() if kind in found}


def fact_counts(names: Iterable[str]) -> dict[str, int]:
    """T51: how much of each fact the attributes `names` carry: the number of extra photos, and 1
    or 0 for any other fact (a size under another size attribute is still the size)."""
    held = frozenset(names)
    counts = {fact: len(members & held) for fact, members in FACT_GROUPS.items()}
    return {fact: n if fact in COUNTED_FACTS else min(n, 1) for fact, n in counts.items()}


# ---- reading ----


def _list(value: Any) -> list[Any]:
    return list(value) if isinstance(value, list) else []


def _quantity(value: Any) -> int | None:
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        return None
    return min(value, MAX_QUANTITY)


def _stock(value: Any) -> int | None:
    """The units over all fulfilment channels; None when any channel gives no usable number."""
    rows = _list(value)
    counts = [_quantity(r.get("quantity")) if isinstance(r, Mapping) else None for r in rows]
    known = [n for n in counts if n is not None]
    return min(sum(known), MAX_QUANTITY) if known and len(known) == len(counts) else None


def _shown(summary: Mapping[str, Any]) -> dict[str, str]:
    out: dict[str, str] = {}
    title, image = summary.get("itemName"), summary.get("mainImage")
    if isinstance(title, str) and (text := _text(title).strip()):
        out["title"] = text[:MAX_SHOWN_TITLE]
    link = image.get("link") if isinstance(image, Mapping) else None
    address = _text(link).strip() if isinstance(link, str) else ""
    if len(address) <= MAX_SHOWN_LINK and WEB_LINK.match(address):
        out["image"] = address
    return out


def _image_path(link: str) -> str:
    try:
        path = urlsplit(link).path
    except ValueError:
        path = link.split("?", 1)[0]
    return IMAGE_SIZE.sub("", unquote(path))


def _summary(value: Any, marketplace_id: str) -> Mapping[str, Any]:
    for summary in _list(value):
        if isinstance(summary, Mapping) and summary.get("marketplaceId") == marketplace_id:
            return summary
    return {}


def _statuses(value: Any) -> tuple[str, ...]:
    seen = {s for s in _list(value) if isinstance(s, str)}
    return tuple(s for s in STATUSES if s in seen)


def _product_type(value: Any) -> str | None:
    return value if isinstance(value, str) and PRODUCT_TYPE_READ.fullmatch(value) else None


def _enforcement(issue: Mapping[str, Any]) -> tuple[list[str], str | None]:
    """The issue's enforcement actions and exemption status (none: `[]`, None)."""
    enforcements = issue.get("enforcements")
    if not isinstance(enforcements, Mapping):
        return [], None
    actions = [
        _text(a["action"])
        for a in _list(enforcements.get("actions"))
        if isinstance(a, Mapping) and isinstance(a.get("action"), str)
    ]
    exemption = enforcements.get("exemption")
    if not isinstance(exemption, Mapping) or not isinstance(exemption.get("status"), str):
        return actions, None
    status = _text(exemption["status"])
    if status == EXEMPT_UNTIL and _over(exemption.get("expiryDate")):
        return actions, "NOT_EXEMPT"
    return actions, status


def _over(value: Any) -> bool:
    """Is this expiry date past? From then on Amazon enforces the actions. A missing date, or one
    that cannot be read, is not: then the status alone counts."""
    if not isinstance(value, str):
        return False
    try:
        day = datetime.fromisoformat(value)
    except ValueError:
        return False
    return (day if day.tzinfo else day.replace(tzinfo=UTC)) <= datetime.now(UTC)


def judged_severity(severity: Any, actions: Sequence[str], exemption: str | None) -> Any:
    """How Kuinn judges an issue: an ERROR Amazon exempts the listing from is advice, a WARNING
    ("exempted from the listed enforcement actions", getListingsItem reference, `IssueExemption`).
    With no action listed there is nothing it is exempt from: it stays an ERROR. Any other
    severity is as Amazon gave it."""
    error = isinstance(severity, str) and severity.upper() == "ERROR"
    exempt = exemption in EXEMPTIONS and any(a.strip() for a in actions)
    return "WARNING" if error and exempt else severity


def judged(issue: Any) -> Any:
    """A reply's issue with its `judged_severity`."""
    if not isinstance(issue, Mapping):
        return issue
    return {**issue, "severity": judged_severity(issue.get("severity"), *_enforcement(issue))}


def _signal(issues: Sequence[Mapping[str, Any]], statuses: tuple[str, ...]) -> SuppressedSignal | None:  # fmt: skip
    """D4: the first suppression signal that applies, in priority order."""
    enforced: set[str] = set()
    for issue in issues:
        actions, exemption = _enforcement(issue)
        if exemption not in EXEMPTIONS:
            enforced.update(actions)
    if SEARCH_SUPPRESSED in enforced:
        return "search_suppressed"
    if LISTING_SUPPRESSED in enforced:
        return "listing_suppressed"
    if c.BUYABLE in statuses and c.DISCOVERABLE not in statuses:
        return "buyable_not_discoverable"
    return None


def _names(value: Any) -> list[str]:
    return [_text(n) for n in _list(value) if isinstance(n, str)]


def _opt_text(value: Any) -> str | None:
    return _text(value) if isinstance(value, str) else None


def _issue(issue: Mapping[str, Any], secrets: Sequence[str]) -> dict[str, Any]:
    actions, exemption = _enforcement(issue)
    message = issue.get("message")
    text = scrub(_text(message), secrets) if isinstance(message, str) else ""
    return {
        "code": _opt_text(issue.get("code")),
        "severity": _opt_text(issue.get("severity")),
        "categories": _names(issue.get("categories")),
        "attributeNames": _names(issue.get("attributeNames")),
        "enforcement_actions": actions,
        "exemption": exemption,
        "message": text[:MAX_ISSUE_MESSAGE],
    }


def _amount(value: Any) -> str | None:
    """A price amount as a decimal string; None unless a finite, non-negative number."""
    if isinstance(value, bool) or not isinstance(value, str | int | float):
        return None
    if isinstance(value, float) and not math.isfinite(value):
        return None
    try:
        number = Decimal(str(value).strip())
    except InvalidOperation:
        return None
    if not number.is_finite() or number < 0:
        return None
    return format(number, "f")


def _offer(offer: Mapping[str, Any]) -> dict[str, Any]:
    raw = offer.get("price")
    price: dict[str, Any] = {}
    if isinstance(raw, Mapping):
        price["currencyCode"] = _opt_text(raw.get("currencyCode"))
        amount = _amount(raw.get("amount"))
        if amount is not None:
            price["amount"] = amount
    return {
        "marketplaceId": _opt_text(offer.get("marketplaceId")),
        "offerType": _opt_text(offer.get("offerType")),
        "price": price,
    }


def _price(offers: Sequence[Mapping[str, Any]]) -> Decimal | None:
    for offer in offers:
        price = offer.get("price") or {}
        if (
            offer.get("offerType") == OFFER_TYPE_B2C
            and price.get("currencyCode") == c.CURRENCY
            and "amount" in price
        ):
            return Decimal(price["amount"])
    return None


def _values(attributes: Mapping[str, Any], name: str, marketplace_id: str) -> list[str]:
    """The cleaned text values of one attribute for this marketplace (or naming none)."""
    out: list[str] = []
    for entry in _list(attributes.get(name)):
        if not isinstance(entry, Mapping):
            continue
        market = entry.get("marketplace_id")
        if market is not None and market != marketplace_id:
            continue
        value = entry.get("value")
        if isinstance(value, str):
            text = unicodedata.normalize("NFC", value).strip()
            if text:
                out.append(text)
    return out


def _content(
    attributes: Mapping[str, Any], marketplace_id: str, product_type: str | None
) -> dict[str, Any]:
    def first(name: str) -> str | None:
        found = _values(attributes, name, marketplace_id)
        return found[0] if found else None

    return {
        "title": first(c.CONTENT_FIELDS["content.title"]),
        "bullets": _values(attributes, c.CONTENT_FIELDS["content.bullets"], marketplace_id),
        "description": first(c.CONTENT_FIELDS["content.description"]),
        "backend_terms": first(c.KEYWORD_ATTRIBUTE),
        "brand": first(c.BRAND_ATTRIBUTE),
        "product_type": product_type,
    }


# ---- cleaning and size ----


def _text(value: str) -> str:
    """NUL removed (jsonb refuses it) and lone surrogates replaced (not valid UTF-8)."""
    return value.replace("\x00", "").encode("utf-8", "replace").decode("utf-8")


def _clean(value: Any, depth: int = 1) -> Any:
    """Any JSON-like value as one jsonb accepts: clean text, finite numbers, string keys. A
    container nested deeper than `MAX_DEPTH` becomes null, so no body can recurse past the
    interpreter's limit (here, in `_size` or in the jsonb encoder)."""
    if isinstance(value, str):
        return _text(value)
    if value is None or isinstance(value, bool | int):
        return value
    if isinstance(value, float):
        return value if math.isfinite(value) else None
    if not isinstance(value, Mapping | list | tuple) or depth > MAX_DEPTH:
        return None
    if isinstance(value, Mapping):
        return {_text(str(k)): _clean(v, depth + 1) for k, v in value.items()}
    return [_clean(v, depth + 1) for v in value]


def _size(value: Any) -> int:
    text = json.dumps(value, separators=(",", ":"), ensure_ascii=False)
    return len(text.encode("utf-8"))


def _fit_mapping(value: dict[str, Any], column: str, truncated: list[str]) -> dict[str, Any]:
    """Drop the largest keys until the column fits. The compact text of an object is exactly
    2 bytes of braces, each `"key":value` entry, and a comma between two entries, so the size is
    kept as a running total instead of re-serialising the column per key."""
    if _size(value) <= SNAPSHOT_COLUMN_MAX_TEXT:
        return value
    entries = {k: _size({k: v}) - 2 for k, v in value.items()}
    total = 2 + sum(entries.values()) + max(len(entries) - 1, 0)
    out = dict(value)
    for key in sorted(entries, key=lambda k: (-entries[k], k)):
        del out[key]
        total -= entries[key] + (1 if out else 0)
        if total <= SNAPSHOT_COLUMN_MAX_TEXT:
            break
    truncated.append(column)
    return out


def _fit_list(value: list[Any], column: str, truncated: list[str]) -> list[Any]:
    """Drop trailing entries until the column fits (a running total, as `_fit_mapping`)."""
    if _size(value) <= SNAPSHOT_COLUMN_MAX_TEXT:
        return value
    sizes = [_size(v) for v in value]
    total = 2 + sum(sizes) + max(len(sizes) - 1, 0)
    out = list(value)
    while out and total > SNAPSHOT_COLUMN_MAX_TEXT:
        out.pop()
        total -= sizes[len(out)] + (1 if out else 0)
    truncated.append(column)
    return out


def _fit_content(value: dict[str, Any], truncated: list[str]) -> dict[str, Any]:
    """`content` keeps every key (its shape is fixed): the largest values become None (bullets
    become `[]`) until it fits."""
    if _size(value) <= SNAPSHOT_COLUMN_MAX_TEXT:
        return value
    out = dict(value)
    for key in sorted(out, key=lambda k: (-_size(out[k]), k)):
        out[key] = [] if key == "bullets" else None
        if _size(out) <= SNAPSHOT_COLUMN_MAX_TEXT:
            break
    truncated.append("content")
    return out
