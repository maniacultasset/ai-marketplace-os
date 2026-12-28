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
is `other`, whatever field it names: it is no wrong barcode, price or image.

A row of the monitor (`monitoring.inbox`) has a kind of its own (`row_kind`), from its code. The
text decides only where one code says two things:

| Kind | When |
|---|---|
| `gone` | a not-buyable row with the text of a listing or item no longer found |
| `not_for_sale` | any other not-buyable row, and a "hidden" row whose text now tells of a stop |
| `hidden` | hidden from search |
| `changed` | the content, the product number or a lost fact |
| `score` | the health score fell |
| `other` | everything else: a refused value, and every finding of the health scan |
"""

from __future__ import annotations

from typing import Final, Protocol

from mkos_schemas.codes import ErrorCode
from mkos_schemas.enums import ErrorClass

from app.services.auto_fix.policy import fact_key
from app.services.monitoring.inbox import STOP_TEXTS, is_gone_text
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
HIDDEN: Final = "hidden"
NOT_FOR_SALE: Final = "not_for_sale"
GONE: Final = "gone"
CHANGED: Final = "changed"
SCORE: Final = "score"
FOUND_KINDS: Final = (HIDDEN, NOT_FOR_SALE, GONE, CHANGED, SCORE)
"""The kinds only a row of the monitor has."""
KINDS: Final = (
    *(IMAGE, PRICE, BARCODE, CATEGORY, APPROVAL, MISSING, WRONG_VALUE),
    *FOUND_KINDS,
    OTHER,
)

_BY_CODE: Final = {
    ErrorCode.LISTING_SUPPRESSED.value: HIDDEN,
    ErrorCode.LISTING_NOT_BUYABLE.value: NOT_FOR_SALE,
    ErrorCode.CONTENT_DRIFT.value: CHANGED,
    ErrorCode.HEALTH_SCORE_DROP.value: SCORE,
}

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
    """The kind of one issue by the first table (module docstring); any text in gives one."""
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

    @property
    def message(self) -> str: ...


def _found_kind(error_code: str, message: str) -> str:
    """The kind of a row of the monitor or of the health scan (module docstring)."""
    kind = _BY_CODE.get(error_code, OTHER)
    if kind == NOT_FOR_SALE and is_gone_text(message):
        return GONE
    if kind == HIDDEN and message.startswith(STOP_TEXTS):
        return NOT_FOR_SALE
    return kind


def row_kind(row: IssueRow) -> str:
    """The `kind` of a stored issue in an API answer (module docstring), one of `KINDS`."""
    if row.source in INERT_SOURCES:
        return _found_kind(row.error_code, row.message)
    return issue_kind(
        row.source,
        row.error_code,
        row.error_class,
        row.field_path,
        marketplace_code=row.marketplace_code,
    )
