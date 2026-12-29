"""v2-1 T8 (AC3, AC8; D12, D13): the merchant listings report parser and the seller SKU check.
Pure functions, no I/O."""

from __future__ import annotations

from decimal import Decimal

import pytest
from app.adapters.amazon.client import validate_sku
from app.adapters.amazon.reports import ReportUnreadable, parse_merchant_listings, parse_price
from app.adapters.snapshots import CatalogExport, CatalogRow
from structlog.testing import capture_logs

HEADER = "item-name\titem-description\tlisting-id\tseller-sku\tprice\tquantity\tasin1\tstatus"


def _tsv(*rows: str, header: str = HEADER, bom: bool = True, eol: str = "\r\n") -> bytes:
    text = eol.join([header, *rows]) + eol
    return (b"\xef\xbb\xbf" if bom else b"") + text.encode("utf-8")


def _row(sku: str, price: str = "499.00", name: str = "Kurta", asin: str = "B0AAAAAAA1") -> str:
    return f"{name}\t\tL1\t{sku}\t{price}\t1\t{asin}\tActive"


def test_bom_crlf_and_header_casing() -> None:
    header = HEADER.replace("seller-sku", " Seller-SKU ").replace("asin1", "ASIN1")
    parsed = parse_merchant_listings(_tsv(_row("SKU-1"), header=header))
    assert parsed == CatalogExport(
        rows=[CatalogRow("SKU-1", "B0AAAAAAA1", "Active", "Kurta", Decimal("499.00"))],
        malformed=0,
    )


def test_lf_and_no_bom_also_parse() -> None:
    parsed = parse_merchant_listings(_tsv(_row("SKU-1"), bom=False, eol="\n"))
    assert [r.seller_sku for r in parsed.rows] == ["SKU-1"]


def test_tab_inside_a_quoted_name_splits_and_is_counted() -> None:
    bad = _row("SKU-1", name='"Kurta\twith tab"')
    parsed = parse_merchant_listings(_tsv(bad, _row("SKU-2")))
    assert [r.seller_sku for r in parsed.rows] == ["SKU-2"]
    assert parsed.malformed == 1


def test_double_quote_kept_literally() -> None:
    parsed = parse_merchant_listings(_tsv(_row("SKU-1", name='5" "wide" kurta')))
    assert parsed.rows[0].item_name == '5" "wide" kurta'


def test_short_row_skipped_and_counted_blank_and_duplicate_skus_skipped() -> None:
    parsed = parse_merchant_listings(
        _tsv("Kurta\t\tL1", _row(""), _row("SKU-1", price="1.00"), _row("SKU-1", price="2.00"))
    )
    assert [(r.seller_sku, r.price) for r in parsed.rows] == [("SKU-1", Decimal("1.00"))]
    assert parsed.malformed == 1


@pytest.mark.parametrize("coding", ["none", "utf-8", "cp1252", "other"])
def test_bytes_of_no_accepted_coding_are_unreadable(coding: str) -> None:
    """0x81 is no UTF-8 start and no Windows-1252 character."""
    with pytest.raises(ReportUnreadable):
        parse_merchant_listings(HEADER.encode() + b"\r\n\x81\tbad\r\n", coding)


@pytest.mark.parametrize(
    ("lines", "kept", "unread"),
    [
        # a line break in the description: two pieces, and neither is taken for a listing
        (["Kurta\tfirst line", "last line\tL1\tSKU-1\t499.00\t1\tB0AAAAAAA1\tActive"], [], 2),
        (["Kurta\ta", "b", "", "c\tL1\tSKU-1\t499.00\t1\tB0AAAAAAA1\tActive"], [], 3),
        # a line break in the name: the second piece still has every cell of its listing
        (["Red", _row("SKU-1")], ["SKU-1"], 1),
        # an ASIN cell that is no ASIN: the cells are not where the header says
        (["x\tL1\tSKU-1\t499.00\t1\tB0AAAAAAA1\tActive"], [], 1),
    ],
)
def test_a_line_break_in_a_cell_costs_that_row_only(
    lines: list[str], kept: list[str], unread: int
) -> None:
    with capture_logs() as logs:
        parsed = parse_merchant_listings(_tsv(_row("SKU-0"), *lines, _row("SKU-9")))
    assert [r.seller_sku for r in parsed.rows] == ["SKU-0", *kept, "SKU-9"]
    assert parsed.malformed == unread
    assert logs == [
        {
            "event": "catalog_report.read",
            "log_level": "info",
            "coding": "utf-8",
            "rows": len(parsed.rows),
            "rows_unread": unread,
        }
    ]


def test_a_row_cut_after_a_filled_cell_keeps_its_listing() -> None:
    cut = _row("SKU-1").removesuffix("\tActive")
    parsed = parse_merchant_listings(_tsv(cut, "Kurta\t\tL2\tSKU-2"))
    assert [(r.seller_sku, r.asin, r.price) for r in parsed.rows] == [
        ("SKU-1", "B0AAAAAAA1", Decimal("499.00")),
        ("SKU-2", None, None),
    ]
    assert parsed.malformed == 0


def test_other_locale_header_is_unreadable_naming_the_header_only() -> None:
    german = HEADER.replace("seller-sku", "Händler-SKU")
    with pytest.raises(ReportUnreadable) as caught:
        parse_merchant_listings(_tsv(_row("SECRET-SKU-9"), header=german))
    message = caught.value.report.errors[0].message
    assert "seller-sku" in message and "SECRET-SKU-9" not in message


def test_empty_header_only_and_10001_rows() -> None:
    assert parse_merchant_listings(b"") == CatalogExport(rows=[], malformed=0)
    assert parse_merchant_listings(b"\xef\xbb\xbf") == CatalogExport(rows=[], malformed=0)
    assert parse_merchant_listings(_tsv()) == CatalogExport(rows=[], malformed=0)
    many = parse_merchant_listings(_tsv(*(_row(f"SKU-{n}") for n in range(10_001))))
    assert len(many.rows) == 10_001 and many.malformed == 0


def test_devanagari_name_round_trips() -> None:
    name = "सूती कुर्ता लाल"
    assert parse_merchant_listings(_tsv(_row("SKU-1", name=name))).rows[0].item_name == name


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("499.00", Decimal("499.00")),
        ("499", Decimal("499.00")),
        ("499.5", Decimal("499.50")),
        ("499.0000", Decimal("499.00")),
        ("499.5000", Decimal("499.50")),
        ("499.0050", None),
        (" 12.30 ", Decimal("12.30")),
        ("0", Decimal("0.00")),
        ("", None),
        ("NaN", None),
        ("Infinity", None),
        ("1e9999", None),
        ("-5.00", None),
        ("+5.00", None),
        ("1,299.00", None),
        ("12.345", None),
        ("\uff11\uff12", None),
        (None, None),
    ],
)
def test_price_edges(text: str | None, expected: Decimal | None) -> None:
    assert parse_price(text) == expected


def test_missing_optional_columns_are_none() -> None:
    parsed = parse_merchant_listings(_tsv("SKU-1", header="seller-sku"))
    assert parsed.rows == [CatalogRow("SKU-1", None, None, None, None)]


@pytest.mark.parametrize(
    ("sku", "ok"),
    [
        ("SKU-1", True),
        ("a,b", True),  # valid: read with a single GET (T17)
        ("a/b", True),  # valid: the client encodes it
        ("x" * 40, True),
        (".", False),
        ("..", False),
        ("x" * 41, False),
        ("bad\x00", False),
        ("​", False),
        ("", False),
        ("   ", False),
        ("tab\tsku", False),
        (None, False),
        (12, False),
    ],
)
def test_validate_sku(sku: object, ok: bool) -> None:
    assert validate_sku(sku) is ok
