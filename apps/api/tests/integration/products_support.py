"""Shared helpers for the S12 product suites (CODE-PLAN S12 T3-T12)."""

from __future__ import annotations

import json
import re
from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from typing import Any

import psycopg

Conn = psycopg.Connection[tuple[Any, ...]]

SIZE_MEASURES = ("chest", "waist", "hip", "length", "shoulder", "sleeve", "inseam")
_PHONE = re.compile(r"\+?[0-9][0-9 -]{7,}")
# Fact envelopes carry ISO `updated_at` stamps, whose digits and dashes look like a phone number.
_ISO_STAMP = re.compile(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d+)?(?:Z|[+-]\d{2}:\d{2})?")


def wire_chart(chart: Mapping[str, Any]) -> dict[str, Any]:
    """`chart` as `ProductOut.size_chart` returns it: every `SizeChartRow` measure is present,
    `null` when not given (the typed wire model, CODE-PLAN SI1 T5)."""
    rows = [{"size": r["size"], **{m: r.get(m) for m in SIZE_MEASURES}} for r in chart["rows"]]
    return {**chart, "rows": rows}


def has_phone(text: str) -> bool:
    """A phone-like digit run in `text`, ignoring ISO timestamps."""
    return _PHONE.search(_ISO_STAMP.sub("", text)) is not None


def seed_dictionary(conn: Conn) -> None:
    """The S12 dictionary rows (`seed_ops.ATTRIBUTE_DEFINITION_ROWS`) on the admin connection,
    left alone when already stored, as the seed itself does."""
    from app.db.seed_ops import ATTRIBUTE_DEFINITION_ROWS

    for row in ATTRIBUTE_DEFINITION_ROWS:
        columns = list(row)
        conn.execute(
            f"INSERT INTO attribute_definitions ({', '.join(columns)}) "  # noqa: S608
            f"VALUES ({', '.join(['%s'] * len(columns))}) ON CONFLICT (key) DO NOTHING",
            [row[c] for c in columns],
        )
    conn.execute(
        "UPDATE attribute_definitions SET enabled = true WHERE key IN ('color', 'fabric_type')"
    )


@contextmanager
def statements() -> Iterator[list[str]]:
    """Every SQL statement the app's engine sends while the block runs."""
    from app.db.session import get_engine
    from sqlalchemy import event

    seen: list[str] = []

    def record(_c: Any, _cur: Any, statement: str, *_rest: Any) -> None:
        seen.append(statement)

    engine = get_engine().sync_engine
    event.listen(engine, "before_cursor_execute", record)
    try:
        yield seen
    finally:
        event.remove(engine, "before_cursor_execute", record)


def as_json(value: Any) -> str:
    return json.dumps(value)


_PROVENANCE = json.dumps(
    {
        "title": {"source": "seller", "captured_via": "form", "updated_at": "2026-10-06T00:00:00Z"},
        "category": {
            "source": "seller",
            "captured_via": "form",
            "updated_at": "2026-10-06T00:00:00Z",
        },
    }
)


def insert_products(
    conn: Conn, tenant_id: Any, count: int, *, prefix: str = "S12-ROW", category: str = "kurtas"
) -> list[Any]:
    """`count` products in one statement (so they share one `created_at`, the keyset tiebreak
    case), on the admin connection. Returns their ids."""
    rows = conn.execute(
        "INSERT INTO products (tenant_id, sku, title, category, provenance) "
        "SELECT %s, %s || '-' || n, 'Row ' || n, %s, %s::jsonb FROM generate_series(1, %s) AS n "
        "RETURNING id",
        [tenant_id, prefix, category, _PROVENANCE, count],
    ).fetchall()
    return [r[0] for r in rows]


def soft_delete(conn: Conn, product_id: Any) -> None:
    conn.execute("UPDATE products SET deleted_at = now() WHERE id = %s", [product_id])


# ---- S12 T8: bearers for the route suites (minted, never logged in: the login limit stays out) ----

PRODUCTS = "/api/v1/products"
PRODUCT_FIELDS = frozenset(
    {
        "id",
        "sku",
        "title",
        "status",
        "category",
        "attributes",
        "images",
        "parent_product_id",
        "created_at",
        "updated_at",
        # Chrome pass 2 (0039): "Archive product"
        "archived_at",
        # SI1 D1c
        "style_number",
        "mrp",
        "selling_price",
        "currency",
        "fiber_composition",
        "size_chart",
        "size_chart_url",
        "manufacturer",
        "image_details",
        "colourways",
        # SI3: photo-sourced facts the seller can confirm
        "photo_facts",
        # SI8: the brand, the audience and a variant's axes
        "brand_name",
        "brand_name_inherited",
        "gender",
        "product_type",  # the seller's own words for what the product is
        "variant_attributes",
        # SI9: the newest photo read (detail only; null on lists)
        "photo_read",
        "photo_reading",  # V1.1: a photo read on upload is queued or running
        "photo_links",  # G2: the spreadsheet photo links (detail only)
        "photo_links_pending",  # G2
        # SI5: the barcode and the GTIN exemption
        "product_identifier",
        "identifier_exemption",
        # SI12: the seller fields, field sources, suggestions and the size-chart read
        "hsn_code",
        "package",
        "country_of_origin",
        # client item 15: the product itself, and the packed box's soft warnings
        "item",
        "package_warnings",
        "field_sources",
        "suggestions",
        "size_chart_suggestion",
        # SI12 follow-up (#115): whether the size-chart read is switched on (detail only)
        "size_chart_read_enabled",
        # SI14: whether the category classifier is switched on (detail only)
        "category_suggest_enabled",
        # the main photo's signed view (lists and single reads)
        "thumbnail_url",
        "thumbnail_expires_at",
        # V1.1: a style's axes and size keys (the size run from the size chart)
        "variation_theme",
        "size_run",
        # feedback 7 and 8: the photo view checklist and the size chart check (empty while off)
        "photo_views",
        "size_chart_check",
    }
)
OTHER_SECRET = "s12_not_the_ci_secret_at_least_32_characters"


def slug_of(email: str) -> str:
    return email.split("@", 1)[1].split(".", 1)[0]


def bearer_for(
    world: Any, email: str, *, tenant: str | None = None, role: str | None = None
) -> dict[str, str]:
    """A signed access token for a world user; `tenant` swaps the `tid`, `role` the role claim."""
    from .auth_support import bearer, tokens_for

    return bearer(tokens_for(world, email, tenant or slug_of(email), role))


def bad_bearer(world: Any, variant: str, email: str = "operator@acme.test") -> dict[str, str]:
    """`expired`, `bad_signature` (signed with another secret) or `wrong_typ` (a refresh token)."""
    import time

    import jwt
    from app.core.security import issue_claims

    from .auth_support import bearer, tokens_for

    if variant == "wrong_typ":
        return bearer(tokens_for(world, email, slug_of(email), typ="refresh"))
    claims = issue_claims(
        sub=world.user(email),
        tid=world.tenant(slug_of(email)),
        role=email.split("@", 1)[0],  # type: ignore[arg-type]
        email=email,
        typ="access",
    ).model_dump(mode="json")
    if variant == "expired":
        now = int(time.time())
        claims.update(iat=now - 3600, exp=now - 1)
        from tests.conftest import CI_JWT_SECRET

        return bearer(jwt.encode(claims, CI_JWT_SECRET, algorithm="HS256"))
    if variant == "bad_signature":
        return bearer(jwt.encode(claims, OTHER_SECRET, algorithm="HS256"))
    raise ValueError(variant)


def counts(conn: Conn) -> tuple[int, int]:
    """(products, product.created audit rows) on the admin connection."""
    row = conn.execute(
        "SELECT (SELECT count(*) FROM products), "
        "(SELECT count(*) FROM audit_log WHERE action = 'product.created')"
    ).fetchone()
    assert row is not None
    return int(row[0]), int(row[1])


def without_correlation(body: dict[str, Any]) -> dict[str, Any]:
    """An error body with its request-specific ids blanked, for byte-equality checks."""
    error = dict(body["error"])
    error["correlation_id"] = "-"
    report = dict(error["error_report"])
    report["request_id"] = "-"
    error["error_report"] = report
    return {"error": error}


def site_body(sku: str = "S12-KURTA-1", **overrides: Any) -> dict[str, Any]:
    """The spec's create body (L11317-11322), with a category (`products.category` is NOT NULL)."""
    body: dict[str, Any] = {
        "sku": sku,
        "title": "Organic Cotton Kurta",
        "category": "kurtas",
        "attributes": {"color": "navy blue", "material": "organic cotton"},
    }
    body.update(overrides)
    return body


def as_listed(single: dict[str, Any]) -> dict[str, Any]:
    """SI8 (CP-D8), SI12: a single read as a list page shows it. A single read carries the effective
    brand (the brand default with `brand_name_inherited`); a list shows the row's own value."""
    own = None if single.get("brand_name_inherited") else single.get("brand_name")
    # SI12: the field sources, the suggestions and the size-chart read are detail-only
    return {
        **single,
        "brand_name": own,
        "brand_name_inherited": False,
        "field_sources": {},
        "suggestions": {"hsn_code": None, "category": None},
        "size_chart_suggestion": None,
    }
