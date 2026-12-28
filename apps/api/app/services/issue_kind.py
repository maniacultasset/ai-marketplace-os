"""What kind of problem an issue is, in one word (V2 week 2, T45 part A). Pure: worked out from the
stored columns when it is read, never stored.

First match wins:

| Kind | When |
|---|---|
| `image` | an image code, or a field under `images` |
| `price` | the field is the selling price or the MRP (a missing price too) |
| `barcode` | an identifier code on the barcode itself, where the seller changes it |
| `category` | the marketplace files the product under another category |
| `approval` | the account, brand, category or item needs an approval, or a rule is not met |
| `missing` | a value is missing |
| `wrong_value` | a value or a text is not accepted |
| `other` | everything else |

A conflict with a record in Amazon's catalogue (`plan.CATALOG_RECORD_CODES`, the DUPLICATE group)
is `other`, whatever field it names: it is no wrong barcode, price or image. So is a row of the
monitor or of the health scan: it has its own text, so an API answer gives it no kind at all
(`row_kind`, part B).
"""

from __future__ import annotations

from typing import Final, Protocol

from mkos_schemas.codes import ErrorCode
from mkos_schemas.enums import ErrorClass

from app.services.auto_fix.policy import fact_key
from app.services.resolution.plan import (
    CATALOG_RECORD_CODES,
    CATALOG_RECORD_PAIR,
    IDENTIFIER_EDIT_CODES,
    INERT_SOURCES,
    PRICE_FACTS,
)

IMAGE: Final = "image"
PRICE: Final = "price"
BARCODE: Final = "barcode"
CATEGORY: Final = "category"
APPROVAL: Final = "approval"
MISSING: Final = "missing"
WRONG_VALUE: Final = "wrong_value"
OTHER: Final = "other"
KINDS: Final = (IMAGE, PRICE, BARCODE, CATEGORY, APPROVAL, MISSING, WRONG_VALUE, OTHER)

_BY_CLASS: Final = {
    ErrorClass.CATEGORY_MISMATCH.value: CATEGORY,
    ErrorClass.ACCOUNT_PERMISSION.value: APPROVAL,
    ErrorClass.COMPLIANCE_ERROR.value: APPROVAL,
    ErrorClass.MISSING_DATA.value: MISSING,
    ErrorClass.INVALID_VALUE.value: WRONG_VALUE,
    ErrorClass.CONTENT_ERROR.value: WRONG_VALUE,
}


def issue_kind(
    source: str,
    error_code: str,
    error_class: str,
    field_path: str,
    *,
    marketplace_code: str | None = None,
) -> str:
    """The kind of one issue (module docstring); any text in gives one of `KINDS`."""
    if source in INERT_SOURCES:
        return OTHER
    if marketplace_code in CATALOG_RECORD_CODES or (error_code, error_class) == CATALOG_RECORD_PAIR:
        return OTHER
    if error_code == ErrorCode.IMAGE_NON_COMPLIANT.value or field_path.startswith("images"):
        return IMAGE
    fact = fact_key(field_path)
    if fact in PRICE_FACTS:
        return PRICE
    if fact == "identifier" and error_code in IDENTIFIER_EDIT_CODES:
        return BARCODE
    if error_code == ErrorCode.CATEGORY_MISMATCH.value:
        return CATEGORY
    return _BY_CLASS.get(error_class, OTHER)


class IssueRow(Protocol):
    """A stored issue as the kind rule reads it (`ListingIssue` fits)."""

    @property
    def source(self) -> str: ...

    @property
    def error_code(self) -> str: ...

    @property
    def error_class(self) -> str: ...

    @property
    def field_path(self) -> str: ...

    @property
    def marketplace_code(self) -> str | None: ...


def row_kind(row: IssueRow) -> str | None:
    """The `kind` of a stored issue in an API answer; None for a row of the monitor or of the
    health scan, whose own text says what it is."""
    if row.source in INERT_SOURCES:
        return None
    return issue_kind(
        row.source,
        row.error_code,
        row.error_class,
        row.field_path,
        marketplace_code=row.marketplace_code,
    )
