"""The engine's benchmark export (GHEALTH-EXPORT-CLI): chosen Kuinn listings as the requests a scan
sends, one `EvaluateRequest` JSON object per line, for the engine repo's `make_g_health.py`.

Each request is built again from the listing's newest scan, as `base_scan.base_truth` does, with
that scan's time as `as_of`. Read-only: no model or marketplace call, nothing written to the
database. What leaves the brand is less than what the engine gets:

- the tenant id is `TENANT_PLACEHOLDER` (the engine tool's own) and the request id is a number;
- `price` is left out, and so is every attribute or fact whose key is about a price or a person
  (`DROPPED_KEYS`: the name and address of a maker, marketer, packer or importer, a contact, a tax or licence number);
- the text of evidence about a price field is replaced by `PRICE_NOTE`, and the one that names the SKU
  of a missing size by `SIZE_NOTE`.

Free text (the copy, the facts, the brand voice, the evidence) is not edited: a request whose text
holds a money amount, an email, a phone, an order number, a tax number (GSTIN, PAN) or a PIN code in
one of the common forms of `_REFUSED` is refused, and so is one that names the tenant id anywhere. One refusal refuses the whole export,
so a file is never written with some listings quietly missing. The forms are not every form ("yours
for 499", a person's name in the copy), so a person reads the file before it leaves the machine.
The ids of the listing and its version stay: the engine tool refuses a duplicate by them."""

from __future__ import annotations

import json
import re
import unicodedata
import uuid
from collections.abc import Iterator, Sequence
from typing import TYPE_CHECKING, Any, Final

from mkos_schemas.health import EvaluateRequest
from pydantic import ValidationError

from app.services.listing_health.builder import SKIPPED_PATHS
from app.services.listing_health.findings import SIZE_GONE
from app.services.listing_health.inputs import (
    UnreadableDraftError,
    evaluate_request,
    stored_scan_inputs,
)
from app.services.rules_loader import RuleLoadError

if TYPE_CHECKING:
    from app.repositories.uow import TenantUnitOfWork

__all__ = [
    "MAX_ROWS",
    "PRICE_NOTE",
    "SIZE_NOTE",
    "TENANT_PLACEHOLDER",
    "ExportRefusedError",
    "clean",
    "export",
]

MAX_ROWS: Final = 40  # what the engine's G-health set holds
TENANT_PLACEHOLDER: Final = uuid.UUID("44444444-4444-4444-8444-444444444444")
PRICE_NOTE: Final = "A price problem (left out of the export)."
SIZE_NOTE: Final = "The marketplace no longer has one size (its SKU is left out of the export)."
DROPPED_KEYS: Final = re.compile(
    r"price|mrp|cost|manufacturer|marketer|packer|importer"
    r"|(?:manufactured|marketed|packed|imported)_by"
    r"|(?:consumer|customer)_?care|helpline|address|contact|e_?mail|phone|mobile"
    r"|gst|fssai|aadhaar|licen[cs]e|owner|seller_name|(?:^|_)(?:pan|upi)(?:_|$)"
)
_CURRENCY: Final = r"rs|inr|usd|rupees?"
# what may stand between "MRP" or "price" and its amount: "MRP (incl. of all taxes): 1999"
_GAP_WORDS: Final = r"is|was|now|at|of|only|just|from|incl\.|incl|inclusive|all|tax|taxes"
_PRICE_GAP: Final = rf"(?:[\s:=()-]|\b(?:{_GAP_WORDS})(?![a-z]))*"
_REFUSED: Final[tuple[tuple[str, re.Pattern[str]], ...]] = tuple(
    (what, re.compile(pattern, re.IGNORECASE))
    for what, pattern in (
        ("a money amount", rf"(?:[₹$€£]|\b(?:{_CURRENCY}))[\s.:=-]*\d"),
        ("a money amount", rf"\d\s*(?:/-|[₹$€£]|(?:{_CURRENCY}|mrp|price)\b)"),
        # two digits or more and not a percentage: "best price 100% cotton" stays
        (
            "a money amount",
            r"\b(?:m\.?r\.?p\.?|price[sd]?|costs?)(?![a-z])"
            rf"{_PRICE_GAP}\d[\d,]*\d(?![\d,]*\s*%)",
        ),
        ("an email", r"[\w.+-]+@[\w-]+\.\w"),
        ("an order number", r"(?<!\d)\d{3}-\d{7}-\d{7}(?!\d)"),
        # a GSTIN holds its owner's PAN: 27 ABCDE1234F 1Z5
        (
            "a tax number",
            r"(?<![a-z0-9])(?:\d\d)?[a-z]{5}\d{4}[a-z](?:[a-z\d]z[a-z\d])?(?![a-z0-9])",
        ),
        ("an address", r"\bpin(?:\s*-?\s*code)?(?![a-z])[\s:.-]*[1-9]\d{2}\s?\d{3}(?!\d)"),
        # a mobile number: 5-5, 3-3-4, 4-3-3 or 2-4-4
        (
            "a phone number",
            r"(?<!\d)(?:(?:\+|00)?91[\s.-]?|0[\s-]?)?[6-9]"
            r"(?:\d{4}[\s.-]?\d{5}|\d\d[\s.-]\d{3}[\s.-]\d{4}|\d{3}[\s.-]\d{3}[\s.-]\d{3}"
            r"|\d[\s.-]\d{4}[\s.-]\d{4})(?!\d)",
        ),
        # a landline: the area code after 0 or +91, ten digits in all
        (
            "a phone number",
            r"(?<!\d)(?:\+91[\s-]?\(?|\(?0)(?:\d\d\)?[\s-]?\d{4}[\s-]?\d{4}"
            r"|\d{3}\)?[\s-]?\d{3}[\s-]?\d{4}|\d{4}\)?[\s-]?\d{3}[\s-]?\d{3})(?!\d)",
        ),
        # a 1800 or 1860 number
        (
            "a phone number",
            r"(?<!\d)1[\s-]?8[06]0(?:[\s-]?(?:\d{3}[\s-]?\d{3,4}|\d\d[\s-]?\d{4})"
            r"|[\s-]\d{4}[\s-]?\d{3,4})(?!\d)",
        ),
    )
)


class ExportRefusedError(Exception):
    """Nothing is written; the message names the listing id and the reason, never its text."""


def _kept(values: dict[str, Any] | None) -> dict[str, Any] | None:
    """`values` without the dropped keys, at any depth."""

    def walk(value: Any) -> Any:
        if isinstance(value, dict):
            return {k: walk(v) for k, v in value.items() if not DROPPED_KEYS.search(k.lower())}
        return [walk(v) for v in value] if isinstance(value, list) else value

    return None if values is None else walk(values)


def _plain_digits(text: str) -> str:
    """`text` with the digits of every script as 0 to 9, so a phone in Hindi digits is seen."""
    return "".join(str(unicodedata.decimal(c, c)) for c in text)


def _texts(value: Any) -> Iterator[str]:
    """Every string in `value`, and every number as its digits (a phone stored as a number)."""
    if isinstance(value, str):
        yield value
    elif isinstance(value, int | float) and not isinstance(value, bool):
        yield f"{value:.0f}"
    elif isinstance(value, dict):
        for item in value.values():
            yield from _texts(item)
    elif isinstance(value, list):
        for item in value:
            yield from _texts(item)


def clean(request: EvaluateRequest, number: int) -> str:
    """`request` as one export line (module docstring); raises `ExportRefusedError`, with the
    reason only."""
    body = request.model_dump(mode="json")
    tenant, price = request.tenant_id, request.listing.price
    body["tenant_id"] = str(TENANT_PLACEHOLDER)
    body["request_id"] = f"health-export-{number:03d}"
    listing = body["listing"]
    listing["price"] = None
    listing["attributes"] = _kept(listing["attributes"])
    listing["facts"] = _kept(listing["facts"])
    evidence = [e for f in body["deterministic_findings"] for e in f["evidence"]]
    for item in evidence:
        if (item["field_path"] or "").endswith(tuple(SKIPPED_PATHS)):
            item["text"] = PRICE_NOTE
        elif item["text"].startswith(SIZE_GONE):
            item["text"] = SIZE_NOTE
    for raw in _texts([listing, [e["text"] for e in evidence]]):
        text = _plain_digits(raw)
        for what, pattern in _REFUSED:
            if pattern.search(text):
                raise ExportRefusedError(f"its text holds {what}")
    if price is not None:
        whole, _, paise = f"{price:.2f}".partition(".")
        cents = rf"(?:\.{paise})?" if paise == "00" else rf"\.{paise}"
        amount = re.compile(rf"(?<![\d.]){whole}{cents}(?!\.?\d)")
        if any(amount.search(re.sub(r"(?<=\d),(?=\d)", "", e["text"])) for e in evidence):
            raise ExportRefusedError("its text holds a money amount")
    EvaluateRequest.model_validate(body)  # the engine reads it with the same contract
    line = json.dumps(body, ensure_ascii=False, separators=(",", ":"))
    if str(tenant) in line.lower() or tenant.hex in line.lower():
        raise ExportRefusedError("it names the brand's id")
    return line


async def export(uow: TenantUnitOfWork, listing_ids: Sequence[uuid.UUID]) -> list[str]:
    """One line per listing, in the given order; raises `ExportRefusedError` on the first listing
    that cannot be exported, a repeated id, none, or more than `MAX_ROWS`."""
    if not 1 <= len(listing_ids) <= MAX_ROWS:
        raise ExportRefusedError(f"{len(listing_ids)} listings; an export holds 1 to {MAX_ROWS}")
    if len(set(listing_ids)) != len(listing_ids):
        raise ExportRefusedError("a listing is named twice")
    newest = await uow.health_scans.latest_for_listings(listing_ids)
    lines: list[str] = []
    for number, listing_id in enumerate(listing_ids, start=1):
        try:
            lines.append(await _line(uow, listing_id, newest.get(listing_id), number))
        except ExportRefusedError as refused:
            raise ExportRefusedError(f"listing {listing_id}: {refused}") from None
    return lines


async def _line(uow: TenantUnitOfWork, listing_id: uuid.UUID, latest: Any, number: int) -> str:
    scan = None if latest is None else await uow.health_scans.get(latest.scan_id)
    if scan is None:
        raise ExportRefusedError("it has no scan in this brand")
    try:
        inputs = await stored_scan_inputs(uow, scan)
        if inputs is None or inputs.defs is None:
            raise ExportRefusedError("what its scan read is gone")
        request = evaluate_request(
            inputs,
            request_id="health-export",
            tenant_id=uow.health_scans.tenant_id,
            as_of=scan.created_at,
        )
    except (UnreadableDraftError, ValidationError, RuleLoadError):
        raise ExportRefusedError("it cannot be read as a scan request") from None
    return clean(request, number)
