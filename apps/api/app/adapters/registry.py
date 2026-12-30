"""The network-free previewers, by marketplace (S20 C1; G11; S22 C9).

Services may import this module and nothing else of an adapter: it reaches only the pure
mappings, never a client, a token or a socket (`.importlinter` `pure-mapping-no-io` and
`marketplace-io-only-in-adapters-and-workers`).

- `previewer(marketplace)`: the pure `preview` of that marketplace's adapter. A staged
  marketplace (in the contract, no adapter) raises `MarketplaceNotEnabled`, the one 501
  "<Name> is not supported in Kuinn yet" (MKT-03); the other helpers answer it with their
  neutral default (no parent rule, no price, `standalone`), never a refusal.
- `family_has_parent(marketplace)`: whether a family sends a parent row (Amazon) or its children
  only (Flipkart: DATABASE.md:471, :754-755, :848; T45). The shared input builder
  (`app.services.adapter_input.build_adapter_listing`) reads it, so preview, publish and the
  item ledger see the same items.
- `readiness_warnings(marketplace)`: the marketplace's pure warnings for what it asks for but
  does not require (item 15: Amazon's package), or None. Only the check before approval adds
  them; the preview and the payload are unchanged.
- `keyword_space(marketplace)`: the marketplace's pure count of the backend keyword bytes a
  listing uses and the most it takes, by the rule its preview refuses on (Amazon), or None.
- `snapshot_price(marketplace, offers)` (v2-1 T15): the price of a stored snapshot's offers as
  the marketplace's normaliser picks it, so the snapshot service names no offer field.
- `snapshot_index(marketplace, template)` (v2-1 T30): raw marketplace attribute -> the Kuinn
  paths it feeds, for the listing-health builder (Amazon: `reverse_index`; others: none).
- `snapshot_value_index(marketplace, index)`: that index without the attributes whose value is
  made from a fact and is not the fact itself (Amazon: the age range and the target gender).
- `snapshot_sent(marketplace, template, key, value)`: what a listing sends for a seller's value
  (Amazon: "V-Neck" for "V Neck"; others: nothing known), as a snapshot would hold it.
- `snapshot_schema_items(marketplace, attributes, schema, index)` (v2-3 T8): the product type
  schema errors of a stored snapshot's raw attributes (Amazon: `schema_check.check_item`;
  others: none), so listing health imports no Amazon module.
- `sent_record(marketplace, item, operation, fields, whole)` (v2 week 2 T60): what one send puts on
  the marketplace, per SKU, to be kept with the submission (Amazon; others: None, nothing recorded).
- `sent_compare(marketplace, sent, content, attributes, offers, full)` (T60): one SKU of that
  record beside a stored read, field by field (Amazon; others: empty).
"""

from __future__ import annotations

from collections.abc import Callable, Collection, Iterable, Mapping, Sequence
from decimal import Decimal
from typing import Any, Literal

from mkos_schemas.enums import Marketplace
from mkos_schemas.errors import ErrorItem
from mkos_schemas.jobs import CategoryTemplate

from app.adapters.amazon import mapping as amazon_mapping
from app.adapters.base import AdapterListing, AdapterPreview, ProductTypeSchema
from app.adapters.flipkart import mapping as flipkart_mapping
from app.adapters.snapshots import SentField
from app.core.flags import MarketplaceNotEnabled

Previewer = Callable[[AdapterListing], AdapterPreview]
Warner = Callable[[AdapterListing], list[ErrorItem]]
KeywordSpace = Callable[[AdapterListing], tuple[int, int] | None]


def previewer(marketplace: Marketplace | str) -> Previewer:
    """The pure `preview` for `marketplace`; `MarketplaceNotEnabled` for a staged one."""
    market = Marketplace(marketplace)
    if market is Marketplace.AMAZON:
        return amazon_mapping.preview
    if market is Marketplace.FLIPKART:
        return flipkart_mapping.preview
    raise MarketplaceNotEnabled(market)


def readiness_warnings(marketplace: Marketplace | str) -> Warner | None:
    """The pure readiness warnings for `marketplace`, or None when it has none."""
    if Marketplace(marketplace) is Marketplace.AMAZON:
        return amazon_mapping.package_warnings
    return None


def keyword_space(marketplace: Marketplace | str) -> KeywordSpace | None:
    """The backend keyword bytes (used, most allowed) reader, or None when it has no limit."""
    if Marketplace(marketplace) is Marketplace.AMAZON:
        return amazon_mapping.keyword_space
    return None


def family_has_parent(marketplace: Marketplace | str) -> bool:
    return Marketplace(marketplace) is not Marketplace.FLIPKART


def adds_sizes(marketplace: Marketplace | str) -> bool:
    """Whether a send can make a size of a family that the marketplace never took beside the
    changes of the others: where a family goes out one item at a time (`one_by_one`)."""
    return Marketplace(marketplace) is Marketplace.AMAZON


def update_rule(marketplace: Marketplace | str) -> Any:
    """The marketplace's pure rule of what an update carries (`judge_update`, `held_again`:
    `adapters.updates`), or None where an update carries every field."""
    if Marketplace(marketplace) is Marketplace.AMAZON:
        from app.adapters.amazon import held

        return held
    return None


def live_url(marketplace: Marketplace | str, external_id: str | None) -> str | None:
    """The public product page of a live item, built by its adapter (DATABASE.md:757); None when
    the adapter cannot build one. Flipkart: a product page needs a slug and the FSN, which the
    listings API does not return (believed, DW1), so no URL is guessed."""
    if Marketplace(marketplace) is Marketplace.AMAZON:
        return amazon_mapping.live_url(external_id)
    return None


def repairer(marketplace: Marketplace | str) -> Any:
    """SI11 (CP-D20): the marketplace's pure repair-rule module (`propose`, `RepairContext`,
    `digest`, `source_value`), or None when it has none. Services reach repairs only here."""
    name = Marketplace(marketplace)
    if name is Marketplace.AMAZON:
        from app.adapters.amazon import repairs

        return repairs
    return None


def snapshot_price(marketplace: Marketplace | str, offers: Any) -> Decimal | None:
    """v2-1 T15: the price a snapshot's stored `offers` carry (Amazon: the B2C INR offer), or
    None; a marketplace with no snapshot read has none."""
    if Marketplace(marketplace) is Marketplace.AMAZON:
        from app.adapters.amazon.snapshot import offer_price

        return offer_price(offers)
    return None


def snapshot_stock(marketplace: Marketplace | str, offers: Any) -> int | None:
    """V2 week 2 T43: the units in stock a snapshot's stored `offers` carry, or None (not known)."""
    if Marketplace(marketplace) is Marketplace.AMAZON:
        from app.adapters.amazon.snapshot import offer_stock

        return offer_stock(offers)
    return None


def snapshot_enforced(marketplace: Marketplace | str, issues: Any) -> dict[str, str]:
    """V2 week 2 T42: what the marketplace does to a listing, from a snapshot's stored `issues`:
    `{kind: reason}` in neutral words (`services.monitoring.events`), empty for nothing."""
    if Marketplace(marketplace) is Marketplace.AMAZON:
        from app.adapters.amazon.snapshot import enforced_actions

        return enforced_actions(issues)
    return {}


def snapshot_fact_counts(marketplace: Marketplace | str, names: Iterable[str]) -> dict[str, int]:
    """V2 week 2 T51: how much of each fact a listing must not lose the attributes `names` carry,
    by a neutral fact name (`main_image`, `other_images`, `barcode`, `fabric`, `size`, `color`);
    empty for a marketplace with no snapshot read."""
    if Marketplace(marketplace) is Marketplace.AMAZON:
        from app.adapters.amazon.snapshot import fact_counts

        return fact_counts(names)
    return {}


def snapshot_shown(marketplace: Marketplace | str, offers: Any) -> dict[str, str]:
    """V2 week 2 T53: the `title` and `image` the marketplace itself showed, from a snapshot's
    stored `offers`; a missing one is not known."""
    if Marketplace(marketplace) is Marketplace.AMAZON:
        from app.adapters.amazon.snapshot import shown_values

        return shown_values(offers)
    return {}


def snapshot_shown_keys(marketplace: Marketplace | str, offers: Any) -> dict[str, str]:
    """T53: the same, as two reads are compared on them (no value leaves here)."""
    if Marketplace(marketplace) is Marketplace.AMAZON:
        from app.adapters.amazon.snapshot import shown_keys

        return shown_keys(offers)
    return {}


def snapshot_own_paths(marketplace: Marketplace | str) -> Mapping[str, str]:
    """T53: where the digests hold the seller's own value of each of them."""
    if Marketplace(marketplace) is Marketplace.AMAZON:
        from app.adapters.amazon.fields import OWN_PATHS

        return OWN_PATHS
    return {}


def snapshot_compared(
    marketplace: Marketplace | str, content: Any, attributes: Any
) -> dict[str, Any]:
    """V2 week 2 T50: what two stored reads are compared on, by the path the digests use; empty
    for a marketplace with no snapshot read."""
    if Marketplace(marketplace) is Marketplace.AMAZON:
        from app.adapters.amazon.fields import compared_values

        return compared_values(content, attributes)
    return {}


def snapshot_field(marketplace: Marketplace | str, path: str) -> tuple[str, str, str]:
    """T50: `(Kuinn path, seller's word, text | list | image)` of such a path."""
    if Marketplace(marketplace) is Marketplace.AMAZON:
        from app.adapters.amazon.fields import field_of

        return field_of(path)
    return path, "Product detail", "text"


def snapshot_twins(marketplace: Marketplace | str) -> Mapping[str, str]:
    """T50: the paths that repeat a content path (Amazon: the attribute the title came from)."""
    if Marketplace(marketplace) is Marketplace.AMAZON:
        from app.adapters.amazon.fields import TWIN_OF

        return TWIN_OF
    return {}


def snapshot_texts(marketplace: Marketplace | str, path: str, value: Any) -> list[str]:
    """T50: a stored value of such a path as text, never as JSON; empty when it has none."""
    if Marketplace(marketplace) is Marketplace.AMAZON:
        from app.adapters.amazon.fields import texts_of

        return texts_of(path, value)
    return []


def snapshot_fact(
    marketplace: Marketplace | str, fact: str, attributes: Any
) -> tuple[str, str, list[str]]:
    """T50: `(seller's word, text | image, values)` of a fact of `snapshot_fact_counts`."""
    if Marketplace(marketplace) is Marketplace.AMAZON:
        from app.adapters.amazon.fields import fact_field, fact_texts

        return *fact_field(fact), fact_texts(fact, attributes)
    return "Product detail", "text", []


def snapshot_currency(marketplace: Marketplace | str) -> str | None:
    """v2-1 T28: the currency of `snapshot_price` (Amazon India: INR); None with no price."""
    if Marketplace(marketplace) is Marketplace.AMAZON:
        from app.adapters.amazon.constants import CURRENCY

        return CURRENCY
    return None


def variation_role(
    marketplace: Marketplace | str, attributes: Mapping[str, Any]
) -> Literal["standalone", "parent", "child"]:
    """v2-5 W2-B: a read listing's place in a variation family (`parent`, `child` or
    `standalone`), so the adopt service names no marketplace attribute. A marketplace with no
    family attributes in its reads answers `standalone`."""
    if Marketplace(marketplace) is Marketplace.AMAZON:
        return amazon_mapping.variation_role(attributes)
    return "standalone"


def snapshot_index(
    marketplace: Marketplace | str, template: CategoryTemplate | None
) -> Mapping[str, tuple[str, ...]]:
    """v2-1 T30 (B2): raw marketplace attribute -> the Kuinn paths it feeds under `template`, so
    a snapshot is mapped at build time (its digest never depends on a template). The packer, the
    HSN code and the second manufacturer name are not read back: a contact must not enter a scan's
    request, and a new key in it would make every stored scan of a live listing a new paid one."""
    if Marketplace(marketplace) is Marketplace.AMAZON:
        from app.adapters.amazon.constants import COMPLIANCE_ATTRIBUTES

        index = amazon_mapping.reverse_index(template)
        return {name: paths for name, paths in index.items() if name not in COMPLIANCE_ATTRIBUTES}
    return {}


def snapshot_value_index(
    marketplace: Marketplace | str, index: Mapping[str, tuple[str, ...]]
) -> Mapping[str, tuple[str, ...]]:
    """`snapshot_index` without the attributes whose value is not the fact's own value: Kuinn sends
    Amazon an age range and a target gender made from the gender fact, and a read of them is not
    the gender. An error on them still names the fact, so the whole index stays for that."""
    if Marketplace(marketplace) is Marketplace.AMAZON:
        from app.adapters.amazon.constants import AUDIENCE_NOT_THE_FACT

        return {name: paths for name, paths in index.items() if name not in AUDIENCE_NOT_THE_FACT}
    return index


def snapshot_sent(
    marketplace: Marketplace | str, template: CategoryTemplate | None, key: str, value: Any
) -> list[dict[str, Any]]:
    """The raw entries a listing of `marketplace` sends for the seller's `value` of `key`, so a read
    of them is known for the seller's own (module docstring)."""
    if template is not None and Marketplace(marketplace) is Marketplace.AMAZON:
        return amazon_mapping.sent_entries(template, key, value)
    return []


def snapshot_schema_items(
    marketplace: Marketplace | str,
    attributes: Mapping[str, Any],
    schema: ProductTypeSchema,
    index: Mapping[str, tuple[str, ...]],
) -> list[ErrorItem]:
    """v2-3 T8: the schema errors of a snapshot's raw `attributes` against its stored product
    type definition (Amazon: `schema_check.check_item`); a marketplace with no schema check
    has none."""
    if Marketplace(marketplace) is Marketplace.AMAZON:
        from app.adapters.amazon.schema_check import check_item

        return check_item(attributes, schema, index)
    return []


def sent_record(
    marketplace: Marketplace | str,
    item: AdapterListing,
    *,
    operation: str,
    fields: Mapping[str, Sequence[str]] | None,
    whole: Collection[str] = (),
) -> dict[str, Any] | None:
    """What one send of `item` puts on the marketplace, per seller SKU; None where it is not
    recorded. `whole`: the SKUs that go out as new items beside the changed `fields`."""
    if Marketplace(marketplace) is Marketplace.AMAZON:
        from app.adapters.amazon.sent import sent_record as record

        return record(item, operation=operation, fields=fields, whole=whole)
    return None


def unsent_identifiers(
    marketplace: Marketplace | str,
    item: AdapterListing,
    taken: Mapping[str, Any],
    shown: Mapping[str, Any],
) -> dict[str, ErrorItem]:
    """By SKU, a barcode or exemption changed since the marketplace accepted the item, where an
    update never carries one (Amazon)."""
    if Marketplace(marketplace) is Marketplace.AMAZON:
        from app.adapters.amazon.sent import unsent_identifiers as unsent

        return unsent(item, taken, shown)
    return {}


def sent_compare(
    marketplace: Marketplace | str,
    sent: Any,
    *,
    content: Any,
    attributes: Any,
    offers: Any,
    full: bool,
) -> list[SentField]:
    """T60: one SKU of a `sent_record` beside a stored read of it, in the order a seller reads a
    listing. `full` is False when Kuinn sent only a part (then what else Amazon holds is not
    listed)."""
    if Marketplace(marketplace) is Marketplace.AMAZON:
        from app.adapters.amazon.sent import compare

        return compare(sent, content=content, attributes=attributes, offers=offers, full=full)
    return []
