"""Submission snapshots and raw marketplace bodies (S21 T8; PLAN D5; CP12; DATABASE.md:856, :866).

- `snapshot_bytes(adapter_listing, *, operation, field_paths, image_tags)`: the canonical JSON of
  what one submission sends (sorted keys, no whitespace), whose sha256 is the row's
  `payload_sha256` and feeds the marketplace idempotency key. Images appear only as
  `image:<id>@<content_hash>`, never a URL; the snapshot holds no token, no account secret and no
  idempotency key. SI2: it also carries each unit's seller facts (`facts`: price, MRP, currency,
  country, the manufacturer's name and address, the composition; decimals as strings), so a
  price-only change moves the sha256. The snapshot is a private object under the tenant prefix,
  and holds the manufacturer's address exactly as the marketplace payload does (DPDP note).
  SI8: `facts` also carry the brand, gender and style number, and `colour_images` maps each
  colour key to its image ids, so a brand, audience or child image change moves the sha256.
  The HSN code and the packer's name and address are there only when the seller gave them.
  V2 week 2 T60: `sent` is what the request carries per SKU (`registry.sent_record`; a photo by
  its slot name, never a link), left out when it could not be recorded.
  `not_there` names the SKUs a read just before the send did not find on the marketplace, left out
  when there are none: with no answer to the send, an item found later is Kuinn's only then.
  `steps` and `whole` are there only for a family sent one item at a time (`adapters.family`):
  the send keeps a mark and the answer of each item, and `whole` names the items that go whole.
  `left_out` and `dropped` are there only for an update that was judged against what the
  marketplace last took (`amazon.held`): what it left out, with the value that was taken and when,
  and what the version no longer has. `sent` stays exactly the request.
- `write_snapshot` / `write_raw`: one object each under the tenant prefix of the submissions
  bucket, `<tenant_id>/submissions/<submission_id>/{payload.json,raw.jsonl}`. The raw file is one
  JSON line per marketplace answer `{seller_sku, operation, body}` in call order; its sha256 is
  `raw_response_sha256`.
- `read_sent`, `read_not_there`, `read_family`, `read_judged`: these parts of a stored snapshot;
  `read_body`: all of it.
- `BufferedSink`: the adapter's `RawResponseSink`, buffering in memory until the call returns.
"""

from __future__ import annotations

import hashlib
import json
import uuid
from collections.abc import Collection, Mapping, Sequence
from dataclasses import dataclass
from typing import Any, Final, TypeGuard

from app.adapters.base import AdapterListing, SellerFacts, composition_text
from app.adapters.storage import (
    ObjectStorage,
    StorageNotFound,
    StorageObjectTooLarge,
    submissions_bucket,
)

SNAPSHOT_TYPE: Final = "application/json"
RAW_TYPE: Final = "application/x-ndjson"
RAW_BODY_MAX: Final = 256 * 1024
SNAPSHOT_READ_MAX: Final = 16 * 1024 * 1024
STEPS: Final = 1
"""The form of a family's plan in the snapshot."""


def snapshot_key(tenant_id: uuid.UUID, submission_id: uuid.UUID) -> str:
    return f"{tenant_id}/submissions/{submission_id}/payload.json"


def raw_key(tenant_id: uuid.UUID, submission_id: uuid.UUID) -> str:
    return f"{tenant_id}/submissions/{submission_id}/raw.jsonl"


def _money(value: Any) -> str | None:
    return None if value is None else str(value)


def _composition(facts: SellerFacts) -> str | None:
    try:
        return composition_text(facts.fiber_composition_text, facts.fiber_composition_parts)
    except ValueError:
        return None  # the adapter refuses it (VALUE_NOT_ALLOWED); nothing is sent


def _facts(item: AdapterListing) -> dict[str, Any]:
    return {
        str(product_id): {
            "mrp": _money(f.mrp),
            "selling_price": _money(f.selling_price),
            "currency": f.currency,
            "country_of_origin": f.country_of_origin,
            "manufacturer_name": f.manufacturer_name,
            "manufacturer_address": f.manufacturer_address,
            "fiber_composition": _composition(f),
            "brand_name": f.brand_name,
            "gender": f.gender,
            "style_number": f.style_number,
            # left out when not given, so every other listing keeps its sha256
            **{
                key: value
                for key, value in (
                    ("hsn_code", f.hsn_code),
                    ("packer_name", f.packer_name),
                    ("packer_address", f.packer_address),
                )
                if value is not None
            },
        }
        for product_id, f in sorted(item.unit_facts.items(), key=lambda kv: str(kv[0]))
    }


def snapshot_bytes(
    item: AdapterListing,
    *,
    operation: str,
    field_paths: Mapping[str, Sequence[str]] | None,
    image_tags: Mapping[uuid.UUID, str],
    sent: Mapping[str, Any] | None = None,
    not_there: Collection[str] = (),
    whole: Collection[str] | None = None,
    left_out: Mapping[str, Any] | None = None,
    dropped: Mapping[str, Any] | None = None,
) -> bytes:
    listing = item.listing.model_dump(mode="json")
    body: dict[str, Any] = {
        "listing_id": str(item.listing_id),
        "seller_sku": item.seller_sku,
        "operation": operation,
        "field_paths": (
            None
            if field_paths is None
            else {sku: sorted(paths) for sku, paths in sorted(field_paths.items())}
        ),
        "items": [
            {
                "product_id": str(u.product_id),
                "seller_sku": u.seller_sku,
                "item_role": u.item_role,
                "variant_attributes": dict(u.variant_attributes),
            }
            for u in item.units()
        ],
        "variation_theme": item.variation_theme,
        "product_type": None if item.template is None else item.template.product_type,
        "listing": listing,
        "images": [image_tags[i] for i in sorted(image_tags, key=str)],
        "facts": _facts(item),
        "colour_images": {
            key: [str(i) for i in ids] for key, ids in sorted(item.colour_image_ids.items())
        },
    }
    if item.repairs:  # SI11: the adapter-side repairs change what is sent (left out when none)
        body["repairs"] = sorted(
            (
                {
                    "id": str(r.id),
                    "attribute": r.attribute,
                    "field_path": r.field_path,
                    "seller_sku": r.seller_sku,
                    "to_digest": r.to_digest.hex(),
                }
                for r in item.repairs
            ),
            key=lambda r: r["id"],
        )
    if sent is not None:
        body["sent"] = sent
    if not_there:
        body["not_there"] = sorted(not_there)
    if whole is not None:  # left out for every other send, so its sha256 and its key stay
        body["steps"], body["whole"] = STEPS, sorted(whole)
    if left_out is not None:  # an update that was judged: there even when it left nothing out
        body["left_out"] = left_out
        if dropped:
            body["dropped"] = dropped
    return json.dumps(body, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode()


async def write_snapshot(
    storage: ObjectStorage, tenant_id: uuid.UUID, submission_id: uuid.UUID, data: bytes
) -> tuple[str, bytes]:
    key = snapshot_key(tenant_id, submission_id)
    await storage.put(submissions_bucket(), key, data, SNAPSHOT_TYPE)
    return key, hashlib.sha256(data).digest()


async def read_body(storage: ObjectStorage, key: str) -> dict[str, Any]:
    """The snapshot at `key`; empty when it is gone or cannot be read. A store that is down raises."""
    try:
        body = json.loads(await storage.get(submissions_bucket(), key, max_bytes=SNAPSHOT_READ_MAX))
    except (StorageNotFound, StorageObjectTooLarge, ValueError):
        return {}
    return body if isinstance(body, dict) else {}


@dataclass(frozen=True, slots=True)
class FamilyFile:
    """The plan of a family's send, as its file keeps it."""

    whole: frozenset[str]
    paths: Mapping[str, tuple[str, ...]] | None
    """The asked paths by SKU; None: every item of the listing, every path."""
    not_there: frozenset[str]

    @property
    def ours(self) -> frozenset[str]:
        """The items this send could have made: whole, and not on the marketplace before it."""
        return self.whole & self.not_there


def _strings(value: Any) -> TypeGuard[list[str]]:
    return isinstance(value, list) and all(isinstance(v, str) for v in value)


def _strings_of(value: Any) -> frozenset[str]:
    return frozenset(s for s in (value if isinstance(value, list) else ()) if isinstance(s, str))


async def read_family(storage: ObjectStorage, key: str) -> FamilyFile | None:
    """The plan of the family's send at `key`; None when it holds none (any other send, a purged
    or unreadable file). A store that is down raises."""
    body = await read_body(storage, key)
    whole, paths, noted = body.get("whole"), body.get("field_paths"), body.get("not_there", [])
    if body.get("steps") != STEPS or not _strings(whole) or not _strings(noted):
        return None
    if paths is not None and not (
        isinstance(paths, dict) and paths and all(_strings(p) and p for p in paths.values())
    ):
        return None
    return FamilyFile(
        whole=frozenset(whole),
        paths=None if paths is None else {sku: tuple(p) for sku, p in paths.items()},
        not_there=frozenset(noted),
    )


async def read_not_there(storage: ObjectStorage, key: str) -> frozenset[str]:
    """The SKUs the send at `key` noted as not on the marketplace just before it; none when it
    holds no such note (an older send, a purged or unreadable file). A store that is down raises."""
    return _strings_of((await read_body(storage, key)).get("not_there"))


async def read_sent(storage: ObjectStorage, key: str) -> dict[str, Any] | None:
    """T60: `{seller_sku: what was sent}` of the snapshot at `key`; None when it holds no such
    record (an older send, a purged or unreadable file). A store that is down raises. What an
    update left out or gave up is told beside it (`left_out`, `dropped`), also for an item it sent
    nothing of."""
    body = await read_body(storage, key)
    sent = body.get("sent")
    items = sent.get("items") if isinstance(sent, dict) else None
    if not isinstance(items, dict):
        return None
    out = dict(items)
    for part, kind in (("left_out", dict), ("dropped", list)):
        noted = body.get(part)
        for sku, one in (noted if isinstance(noted, dict) else {}).items():
            mine = out.get(sku, {"product_type": body.get("product_type")})
            if isinstance(one, kind) and isinstance(mine, dict):
                out[sku] = {**mine, part: one}
    return out


@dataclass(frozen=True, slots=True)
class JudgedFile:
    """What an update that was judged carries, as its file keeps it."""

    left_out: Mapping[str, Any]
    sent: Mapping[str, Any]
    paths: Mapping[str, tuple[str, ...]]
    gone: frozenset[str]
    """The changed items a read just before the send did not find."""


async def read_judged(storage: ObjectStorage, key: str) -> JudgedFile | None:
    """The plan of the judged update at `key`; None for any other send and for a file that is gone
    or cannot be read. A store that is down raises."""
    body = await read_body(storage, key)
    left, sent, paths = body.get("left_out"), body.get("sent"), body.get("field_paths")
    items = sent.get("items") if isinstance(sent, dict) else None
    if not isinstance(left, dict) or not isinstance(items, dict):
        return None
    if not isinstance(paths, dict) or not paths:
        return None
    if not all(_strings(p) and p for p in paths.values()):
        return None
    noted, whole = (_strings_of(body.get(part)) for part in ("not_there", "whole"))
    return JudgedFile(
        left, items, {sku: tuple(p) for sku, p in paths.items()}, (noted & paths.keys()) - whole
    )


@dataclass
class BufferedSink:
    """The adapter's raw-body sink: kept in memory until the job writes them once."""

    entries: list[tuple[str, str, bytes]]

    def __init__(self) -> None:
        self.entries = []

    def put(self, seller_sku: str, operation: str, body: bytes) -> None:
        self.entries.append((seller_sku, operation, body[:RAW_BODY_MAX]))

    def __repr__(self) -> str:
        return f"BufferedSink({len(self.entries)} bodies)"


def raw_bytes(sink: BufferedSink) -> bytes:
    lines = [
        json.dumps(
            {"seller_sku": sku, "operation": op, "body": body.decode("utf-8", "replace")},
            sort_keys=True,
            separators=(",", ":"),
            ensure_ascii=False,
        )
        for sku, op, body in sink.entries
    ]
    return ("\n".join(lines) + "\n").encode() if lines else b""


async def write_raw(
    storage: ObjectStorage, tenant_id: uuid.UUID, submission_id: uuid.UUID, sink: BufferedSink
) -> tuple[str, bytes] | None:
    """The raw bodies as one object; None when the call produced no marketplace body."""
    data = raw_bytes(sink)
    if not data:
        return None
    key = raw_key(tenant_id, submission_id)
    await storage.put(submissions_bucket(), key, data, RAW_TYPE)
    return key, hashlib.sha256(data).digest()
