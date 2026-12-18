"""v2-7 P4 (W3C-37, 3.0.0): `CategoryRequestIn` and `CategoryRequestOut`. The words are NFC
first, then trimmed, then 1 to 120 characters with no control (Cc), format (Cf), line separator
(Zl) or paragraph separator (Zp) character, newline and tab included; the Indic zero-width
joiners U+200C and U+200D (both Cf) stay. Unknown keys are refused; the
product is optional. The out model carries no tenant, member or key."""

from __future__ import annotations

import unicodedata
from datetime import UTC, datetime
from uuid import uuid4

import pytest
from app.api.v1.schemas.catalog import (
    CATEGORY_REQUEST_WORDS_MAX,
    CategoryRequestIn,
    CategoryRequestOut,
)
from hypothesis import given
from hypothesis import strategies as st
from pydantic import ValidationError

NBSP = chr(0xA0)
IDEOGRAPHIC_SPACE = chr(0x3000)
ZWJ = chr(0x200D)


def _words(raw: str) -> str:
    return CategoryRequestIn(words=raw).words


@pytest.mark.parametrize(
    ("raw", "saved"),
    [
        ("Pet beds", "Pet beds"),
        ("  Pet beds " + NBSP, "Pet beds"),  # trimmed, a no-break space included
        ("Pet  beds", "Pet  beds"),  # inner spaces stay as typed (the key collapses them)
        ("x", "x"),
        ("x" * 120, "x" * 120),
        (" " + "x" * 120 + " ", "x" * 120),  # 120 after the trim
        ("पालतू बिस्तर", "पालतू बिस्तर"),
        ("क्" + ZWJ + "ष", "क्" + ZWJ + "ष"),  # the Indic joiner stays
        ("Straße", "Straße"),
        ("ﬃ", "ﬃ"),  # NFC keeps a compatibility ligature (only the key casefolds it)
    ],
)
def test_words_saved(raw: str, saved: str) -> None:
    assert _words(raw) == saved


def test_words_are_nfc() -> None:
    decomposed = unicodedata.normalize("NFD", "Café बिस्तर")
    assert decomposed != "Café बिस्तर"
    assert _words(decomposed) == unicodedata.normalize("NFC", "Café बिस्तर")


def test_nfc_counts_towards_the_limit() -> None:
    # 120 decomposed e-acute pairs are 240 code points raw and 120 after NFC
    assert len(_words("é" * 120)) == 120


@pytest.mark.parametrize(
    "raw",
    [
        "",
        "   ",
        NBSP + IDEOGRAPHIC_SPACE,
        "x" * 121,
        "pet\nbeds",
        "pet\tbeds",
        "pet\rbeds",
        "pet\x00beds",
        "pet\x1b[0mbeds",
        "pet\x7fbeds",
        "pet\u0085beds",  # C1 next line
        "pet\u009bbeds",  # C1 CSI
        "pet" + chr(0x202E) + "beds",  # bidi override
        "pet" + chr(0x2066) + "beds",  # bidi isolate
        "pet" + chr(0x200B) + "beds",  # zero-width space
        chr(0xFEFF) + "pet beds",  # BOM
        "pet" + chr(0xAD) + "beds",
        "pet" + chr(0x2028) + "beds",  # line separator (Zl)
        "pet" + chr(0x2029) + "beds",  # paragraph separator (Zp)  # soft hyphen (Cf)
    ],
)
def test_words_refused(raw: str) -> None:
    with pytest.raises(ValidationError) as refused:
        CategoryRequestIn(words=raw)
    assert refused.value.errors()[0]["loc"] == ("words",)


def test_a_raw_body_far_past_the_limit_is_refused_before_normalising() -> None:
    with pytest.raises(ValidationError):
        CategoryRequestIn(words="x" * (4 * CATEGORY_REQUEST_WORDS_MAX + 1))


def test_unknown_keys_are_refused_and_the_product_is_optional() -> None:
    product = uuid4()
    assert CategoryRequestIn(words="x", product_id=product).product_id == product
    assert CategoryRequestIn(words="x").product_id is None
    for extra in ({"tenant_id": str(uuid4())}, {"words_key": "x"}, {"created_by": str(uuid4())}):
        with pytest.raises(ValidationError):
            CategoryRequestIn.model_validate({"words": "x", **extra})
    with pytest.raises(ValidationError):
        CategoryRequestIn.model_validate({"product_id": str(product)})


def test_out_carries_no_tenant_member_or_key() -> None:
    assert set(CategoryRequestOut.model_fields) == {
        "id",
        "words",
        "product_id",
        "created_at",
        "updated_at",
    }
    now = datetime(2026, 12, 14, tzinfo=UTC)
    out = CategoryRequestOut(id=uuid4(), words="Pet beds", created_at=now, updated_at=now)
    assert out.product_id is None


@given(st.text(max_size=200))
def test_every_saved_value_meets_the_database_check(raw: str) -> None:
    """Whatever passes the model also passes `ck_category_requests_words` (1..120 characters,
    no control character), so a request never reaches a 500."""
    try:
        words = _words(raw)
    except ValidationError:
        return
    assert 1 <= len(words) <= CATEGORY_REQUEST_WORDS_MAX
    assert words == words.strip()
    assert unicodedata.normalize("NFC", words) == words
    assert not any(unicodedata.category(ch) in {"Cc", "Zl", "Zp"} for ch in words)
