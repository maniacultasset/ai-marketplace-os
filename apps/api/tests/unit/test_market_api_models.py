"""W4-P1 PROFIT-04: the provisional profit and fee-table API models.

Money is a strict integer in paise, rates strict integer bps (Q1): `1.5`, `"1"` and `true` are
refused, and no model's JSON Schema has a `number` field. `ProfitIn` takes a listing or a
marketplace with a category, exactly one form. `ProfitOut` with no fees carries `fees_not_set`
and no amount (Q47: never 0). Synthetic values only: no real fee or rate is used.
"""

from __future__ import annotations

import uuid
from typing import Any

import pytest
from app.api.v1.schemas import profit as m
from app.services.market_data.money import to_paise
from pydantic import BaseModel, ValidationError

LISTING = str(uuid.UUID("0b1c2d3e-0000-4000-8000-00000000abcd"))
COSTS: dict[str, Any] = {
    "price_paise": 49_950,
    "cost_paise": 20_000,
    "gst_bps": 500,
    "shipping_paise": 0,
    "packaging_paise": 0,
    "return_bps": 0,
    "ad_bps": 0,
}
SLABS: dict[str, Any] = {
    "referral": [{"up_to_paise": 30_000, "bps": 100}, {"up_to_paise": None, "bps": 200}],
    "closing": [{"paise": 1}],
    "fixed_paise": 0,
    "gst_on_fees_bps": 0,
}
MODELS: tuple[type[BaseModel], ...] = (
    m.ProfitIn,
    m.ProfitOut,
    m.FeeRules,
    m.FeeTableIn,
    m.FeeTableOut,
    m.FeeTableListOut,
    m.FeeBreakdownOut,
)


def _profit_in(**over: Any) -> m.ProfitIn:
    return m.ProfitIn.model_validate({"listing_id": LISTING, **COSTS, **over})


# ---- the bounds come from money.py, not from a fee value ----


def test_the_paise_cap_is_the_money_cap() -> None:
    assert to_paise("999999999999.99") == m.MAX_PAISE
    with pytest.raises(ValueError):
        to_paise("1000000000000")
    assert m.BPS_WHOLE == 10_000


# ---- ProfitIn ----


def test_listing_form_and_category_form_are_both_accepted() -> None:
    assert _profit_in().listing_id == uuid.UUID(LISTING)
    no_listing = m.ProfitIn.model_validate({"marketplace": "amazon", "category": "kurta", **COSTS})
    assert no_listing.listing_id is None


@pytest.mark.parametrize(
    "form",
    [
        {},  # neither
        {"listing_id": LISTING, "marketplace": "amazon", "category": "kurta"},  # both
        {"listing_id": LISTING, "marketplace": "amazon"},
        {"listing_id": LISTING, "category": "kurta"},
        {"marketplace": "amazon"},  # half a pair
        {"category": "kurta"},
    ],
)
def test_exactly_one_form(form: dict[str, Any]) -> None:
    # Guard-must-fail: drop the `_one_form` validator and the "both" row is accepted.
    with pytest.raises(ValidationError):
        m.ProfitIn.model_validate({**form, **COSTS})


@pytest.mark.parametrize("marketplace", ["amazon", "flipkart", "myntra", "meesho", "nykaa"])
def test_all_five_marketplaces(marketplace: str) -> None:
    # Q48: every Marketplace member, read from the enum
    body = {"marketplace": marketplace, "category": "kurta", **COSTS}
    assert m.ProfitIn.model_validate(body).marketplace == marketplace


@pytest.mark.parametrize("value", [0, -1, m.MAX_PAISE + 1, 1.5, 499.0, "49950", True, None, "4e4"])
def test_price_refusals(value: object) -> None:
    with pytest.raises(ValidationError):
        _profit_in(price_paise=value)


@pytest.mark.parametrize("field", ["cost_paise", "shipping_paise", "packaging_paise", "mrp_paise"])
@pytest.mark.parametrize("value", [-1, m.MAX_PAISE + 1, 1.5, "1", True])
def test_paise_refusals(field: str, value: object) -> None:
    with pytest.raises(ValidationError):
        _profit_in(**{field: value})


@pytest.mark.parametrize("field", ["gst_bps", "return_bps", "ad_bps", "target_margin_bps"])
@pytest.mark.parametrize("value", [-1, 10_001, 0.5, "5", False])
def test_bps_refusals(field: str, value: object) -> None:
    with pytest.raises(ValidationError):
        _profit_in(**{field: value})


def test_bps_edges() -> None:
    assert _profit_in(ad_bps=10_000, gst_bps=0).ad_bps == 10_000
    assert _profit_in(target_margin_bps=9_999).target_margin_bps == 9_999
    with pytest.raises(ValidationError):
        _profit_in(target_margin_bps=10_000)  # a 100 % margin is no price


def test_money_cap_is_accepted_exactly() -> None:
    assert _profit_in(price_paise=m.MAX_PAISE).price_paise == m.MAX_PAISE


@pytest.mark.parametrize("field", ["cost_paise", "gst_bps", "shipping_paise", "return_bps"])
def test_seller_inputs_have_no_default(field: str) -> None:
    # an input left out is refused, never read as 0
    body = {"listing_id": LISTING, **COSTS}
    del body[field]
    with pytest.raises(ValidationError):
        m.ProfitIn.model_validate(body)


def test_unknown_field_is_refused() -> None:
    with pytest.raises(ValidationError):
        _profit_in(fee_paise=1)


# ---- ProfitOut ----


def test_none_reads_fees_not_set_and_no_amount() -> None:
    out = m.ProfitOut.model_validate({"fee_source": "none", "warnings": ["fees_not_set"]})
    dumped = out.model_dump()
    for name in ("fees", "payout_paise", "profit_paise", "margin_bps", "break_even_paise"):
        assert dumped[name] is None
    assert out.fee_table_version is None


@pytest.mark.parametrize(
    "body",
    [
        {"fee_source": "none"},  # no warning
        {"fee_source": "none", "warnings": ["fees_not_set"], "profit_paise": 0},
        {"fee_source": "none", "warnings": ["fees_not_set"], "payout_paise": 0},
        {"fee_source": "none", "warnings": ["fees_not_set"], "margin_bps": 0},
        {"fee_source": "none", "warnings": ["fees_not_set"], "fees": {"total_paise": 0}},
        {"fee_source": "none", "warnings": ["fees_not_set"], "fee_table_version": 1},
        {"fee_source": "fee_table", "warnings": ["fees_not_set"], "fee_table_version": 1},
        {"fee_source": "fee_table"},  # no version
        {"fee_source": "unknown", "warnings": ["fees_not_set"]},
        {"fee_source": "none", "warnings": ["fees_not_set", "made_up"]},
    ],
)
def test_out_refuses_a_guessed_amount(body: dict[str, Any]) -> None:
    # Guard-must-fail: drop `_honest_unknown` and the `profit_paise: 0` row passes.
    with pytest.raises(ValidationError):
        m.ProfitOut.model_validate(body)


def test_fee_table_answer_may_be_a_loss() -> None:
    out = m.ProfitOut.model_validate(
        {
            "fee_source": "fee_table",
            "fee_table_version": 1,
            "fees": {"total_paise": 7},
            "payout_paise": 3,
            "profit_paise": -2,
            "margin_bps": -1,
        }
    )
    assert out.profit_paise == -2


# ---- FeeRules and the fee tables ----


def test_rules_accept_ascending_slabs_with_one_open_last() -> None:
    rules = m.FeeRules.model_validate(SLABS)
    assert rules.referral[-1].up_to_paise is None


@pytest.mark.parametrize(
    "referral",
    [
        [],  # none
        [{"up_to_paise": 30_000, "bps": 100}],  # no open slab
        [{"bps": 100}, {"bps": 200}],  # two open slabs
        [{"bps": 100}, {"up_to_paise": 30_000, "bps": 200}],  # open slab not last
        [{"up_to_paise": 30_000, "bps": 1}, {"up_to_paise": 30_000, "bps": 2}, {"bps": 3}],
        [{"up_to_paise": 40_000, "bps": 1}, {"up_to_paise": 30_000, "bps": 2}, {"bps": 3}],
        [{"up_to_paise": i + 1, "bps": 1} for i in range(10)] + [{"bps": 1}],  # 11 slabs
        [{"bps": 10_001}],
        [{"bps": 1.5}],
        [{"up_to_paise": 0, "bps": 1}, {"bps": 1}],
        [{"bps": 1, "extra": 1}],
    ],
)
def test_rules_refusals(referral: list[dict[str, Any]]) -> None:
    with pytest.raises(ValidationError):
        m.FeeRules.model_validate({**SLABS, "referral": referral})


@pytest.mark.parametrize(
    "over",
    [
        {"closing": [{"up_to_paise": 5, "paise": 1}]},
        {"closing": [{"paise": -1}]},
        {"fixed_paise": "1"},
        {"gst_on_fees_bps": 10_001},
    ],
)
def test_rules_other_refusals(over: dict[str, Any]) -> None:
    with pytest.raises(ValidationError):
        m.FeeRules.model_validate({**SLABS, **over})


def test_fee_table_in_needs_rules() -> None:
    with pytest.raises(ValidationError):
        m.FeeTableIn.model_validate({})
    with pytest.raises(ValidationError):
        m.FeeTableIn.model_validate({"rules": SLABS, "version": 1})
    assert m.FeeTableIn.model_validate({"rules": SLABS}).rules.fixed_paise == 0


def _table(**over: Any) -> dict[str, Any]:
    return {
        "id": LISTING,
        "marketplace": "amazon",
        "category": "kurta",
        "source": "not_set",
        "version": 0,
        "etag": LISTING,
        **over,
    }


def test_unset_table_reads_not_set() -> None:
    out = m.FeeTableOut.model_validate(_table())
    assert (out.source, out.version, out.rules) == ("not_set", 0, None)
    assert m.FeeTableOut.model_validate(_table(source="seller", version=1, rules=SLABS)).rules


@pytest.mark.parametrize(
    "over",
    [
        {"version": 1},  # not_set with a version
        {"rules": SLABS},  # not_set with rules
        {"source": "seller"},  # seller with version 0
        {"source": "seller", "version": 1},  # seller with no rules
        {"version": -1},
        {"marketplace": "ebay"},
    ],
)
def test_table_refusals(over: dict[str, Any]) -> None:
    with pytest.raises(ValidationError):
        m.FeeTableOut.model_validate(_table(**over))


# ---- the JSON Schema has no number field ----


def _types(node: object) -> list[str]:
    out: list[str] = []
    if isinstance(node, dict):
        kind = node.get("type")
        if isinstance(kind, str):
            out.append(kind)
        elif isinstance(kind, list):
            out.extend(k for k in kind if isinstance(k, str))
        for value in node.values():
            out.extend(_types(value))
    elif isinstance(node, list):
        for value in node:
            out.extend(_types(value))
    return out


@pytest.mark.parametrize("model", MODELS, ids=[x.__name__ for x in MODELS])
@pytest.mark.parametrize("mode", ["validation", "serialization"])
def test_no_number_in_the_json_schema(model: type[BaseModel], mode: str) -> None:
    types = _types(model.model_json_schema(mode=mode))  # type: ignore[arg-type]
    assert "number" not in types
    assert "integer" in types or model is m.FeeTableListOut


def test_the_number_guard_sees_a_float() -> None:
    class Bad(BaseModel):
        price: float

    assert "number" in _types(Bad.model_json_schema())
