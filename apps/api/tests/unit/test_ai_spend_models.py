"""W3 SPEND-03: the `AiSpendOut` wire models (decision 18(a)).

- Every model's key set is pinned, nested ones too, so a new field is a deliberate change here.
- No platform figure can appear: no key anywhere in the tree names the platform, the global cap,
  the AI credit or another tenant (`WireModel` drops unknown keys, so only a pin catches one).
- Money is a 6-place decimal string (`UsdText`), never a number.
- The vocabularies are closed: `next_generation`, agent, feature and marketplace keys.
- `brand` is drafting only, `scans` has its own cap, `total` = brand + scans with no cap of its own.
"""

from __future__ import annotations

from datetime import date
from typing import Any, get_args

import pytest
from app.api.v1.schemas.analytics import (
    AiSpendAgent,
    AiSpendCap,
    AiSpendDay,
    AiSpendFeature,
    AiSpendGroup,
    AiSpendMarketplace,
    AiSpendOut,
    AiSpendSku,
    AiSpendSkuOther,
    AiSpendSkus,
    AiSpendTotal,
    NextGeneration,
)
from app.core.spend_view import MAX_SPEND_DAYS, SPEND_SKU_LIMIT
from mkos_schemas.agent import AgentName, RunFeature
from mkos_schemas.base import WireModel
from mkos_schemas.enums import Marketplace
from pydantic import BaseModel, ValidationError

KEYS: dict[type[BaseModel], set[str]] = {
    AiSpendOut: {
        "from",
        "to",
        "day",
        "resets_at",
        "brand",
        "scans",
        "total",
        "scan_enabled",
        "next_generation",
        "days",
        "by_agent",
        "by_feature",
        "by_marketplace",
        "by_sku",
    },
    AiSpendCap: {"spent_usd", "reserved_usd", "used_usd", "cap_usd", "remaining_usd", "reached"},
    AiSpendTotal: {"used_usd"},
    AiSpendDay: {"day", "drafting_spent_usd", "scan_spent_usd"},
    AiSpendAgent: {"agent_name", "drafting_spent_usd", "scan_spent_usd", "calls"},
    AiSpendGroup: {"spent_usd", "calls"},
    AiSpendFeature: {"feature", "spent_usd", "calls"},
    AiSpendMarketplace: {"marketplace", "spent_usd", "calls"},
    AiSpendSku: {"sku", "spent_usd", "calls"},
    AiSpendSkuOther: {"skus", "spent_usd", "calls"},
    AiSpendSkus: {"rows", "other"},
}
# a key with any of these parts would carry a platform or another tenant's figure
PLATFORM_PARTS = (
    "platform",
    "global",
    "credit",
    "tenant",
    "service",
    "all_brands",
    "floor",
    "limit",
)

CAP = {
    "spent_usd": "0.400000",
    "reserved_usd": "0.100000",
    "used_usd": "0.500000",
    "cap_usd": "3.000000",
    "remaining_usd": "2.500000",
    "reached": False,
}
SCANS = {**CAP, "spent_usd": None, "reserved_usd": None, "used_usd": "0.020000"}
BODY: dict[str, Any] = {
    "from": "2026-12-08",
    "to": "2026-12-14",
    "day": "2026-12-14",
    "resets_at": "2026-12-15T00:00:00Z",
    "brand": CAP,
    "scans": SCANS,
    "total": {"used_usd": "0.520000"},
    "scan_enabled": True,
    "next_generation": "allowed",
    "days": [{"day": "2026-12-14", "drafting_spent_usd": "0.400000", "scan_spent_usd": "0.020000"}],
    "by_agent": [
        {
            "agent_name": "health",
            "drafting_spent_usd": "0.010000",
            "scan_spent_usd": "0.020000",
            "calls": 3,
        }
    ],
    "by_feature": [{"feature": None, "spent_usd": "0.420000", "calls": 4}],
    "by_marketplace": [{"marketplace": "amazon", "spent_usd": "0.420000", "calls": 4}],
    "by_sku": {
        "rows": [{"sku": "KTEST-1", "spent_usd": "0.400000", "calls": 3}],
        "other": {"skus": 2, "spent_usd": "0.020000", "calls": 1},
    },
}


def _models(root: type[BaseModel]) -> set[type[BaseModel]]:
    """`root` and every model nested in its fields (lists and optionals unwrapped)."""
    seen: set[type[BaseModel]] = set()
    todo = [root]
    while todo:
        model = todo.pop()
        if model in seen:
            continue
        seen.add(model)
        for info in model.model_fields.values():
            stack: list[Any] = [info.annotation]
            while stack:
                tp = stack.pop()
                if isinstance(tp, type) and issubclass(tp, BaseModel):
                    todo.append(tp)
                stack.extend(get_args(tp))
    return seen


def _keys(model: type[BaseModel]) -> set[str]:
    return {info.alias or name for name, info in model.model_fields.items()}


def test_every_reachable_model_is_pinned() -> None:
    reachable = _models(AiSpendOut)
    assert reachable == set(KEYS) - {AiSpendGroup}
    assert all(issubclass(m, WireModel) for m in reachable)


@pytest.mark.parametrize("model", list(KEYS), ids=lambda m: m.__name__)
def test_key_set(model: type[BaseModel]) -> None:
    assert _keys(model) == KEYS[model]


def test_no_platform_key_anywhere() -> None:
    for model in _models(AiSpendOut):
        for key in _keys(model):
            assert not any(part in key for part in PLATFORM_PARTS), (model.__name__, key)


@pytest.mark.parametrize("key", ["limit_usd", "credit_remaining_usd", "platform_cap_usd"])
def test_the_guard_catches_the_platform_keys_by_name(key: str) -> None:
    # `limit_usd` is the AI credit model's platform key (CODE-PLAN v2-8 T1 test 2 bans "limit")
    assert any(part in key for part in PLATFORM_PARTS), key


def test_a_full_body_round_trips() -> None:
    out = AiSpendOut.model_validate(BODY)
    dumped = out.model_dump(mode="json", by_alias=True)
    assert set(dumped) == KEYS[AiSpendOut]
    assert dumped["by_sku"]["other"] == {"skus": 2, "spent_usd": "0.020000", "calls": 1}


def test_an_unknown_platform_key_never_reaches_the_wire() -> None:
    out = AiSpendOut.model_validate({**BODY, "platform_spent_usd": "9.000000"})
    assert "platform_spent_usd" not in out.model_dump(mode="json", by_alias=True)


# ---- money is a 6-place string ----


def _usd_fields(model: type[BaseModel]) -> list[str]:
    return [k for k in _keys(model) if k.endswith("_usd")]


@pytest.mark.parametrize("model", [m for m in KEYS if _usd_fields(m)], ids=lambda m: m.__name__)
def test_money_is_a_string_in_the_schema(model: type[BaseModel]) -> None:
    props = model.model_json_schema(by_alias=True)["properties"]
    for key in _usd_fields(model):
        prop = props[key]
        variants = prop.get("anyOf", [prop])
        kinds = {v.get("type") for v in variants}
        assert kinds <= {"string", "null"} and "string" in kinds, (key, prop)
        assert all(v.get("pattern") == r"^\d{1,6}\.\d{6}$" for v in variants if "pattern" in v)


@pytest.mark.parametrize("bad", [0.5, 1, "0.5", "0.5000000", "-0.500000", "1e-6"])
def test_money_refuses_numbers_and_other_scales(bad: Any) -> None:
    with pytest.raises(ValidationError):
        AiSpendTotal.model_validate({"used_usd": bad})
    AiSpendTotal.model_validate({"used_usd": "0.000800"})


# ---- closed vocabularies ----


def test_next_generation_vocabulary() -> None:
    assert set(get_args(NextGeneration)) == {"allowed", "brand_cap", "platform_cap", "paused"}
    with pytest.raises(ValidationError):
        AiSpendOut.model_validate({**BODY, "next_generation": "maybe"})


@pytest.mark.parametrize(
    ("model", "key", "known", "unknown"),
    [
        (AiSpendFeature, "feature", get_args(RunFeature), "ads"),
        (AiSpendMarketplace, "marketplace", tuple(m.value for m in Marketplace), "ebay"),
    ],
)
def test_tag_keys_are_closed_and_null_is_kept(
    model: type[BaseModel], key: str, known: tuple[str, ...], unknown: str
) -> None:
    row = {"spent_usd": "0.010000", "calls": 1}
    for value in (*known, None):
        assert getattr(model.model_validate({**row, key: value}), key) == value
    with pytest.raises(ValidationError):
        model.model_validate({**row, key: unknown})
    with pytest.raises(ValidationError):
        model.model_validate(row)  # the key is required, null included


def test_agent_names_are_closed() -> None:
    row = {"drafting_spent_usd": "0.000000", "scan_spent_usd": "0.000000", "calls": 0}
    for name in get_args(AgentName):
        AiSpendAgent.model_validate({**row, "agent_name": name})
    with pytest.raises(ValidationError):
        AiSpendAgent.model_validate({**row, "agent_name": "judge"})


def test_sku_key_null_or_bounded_text() -> None:
    row = {"spent_usd": "0.010000", "calls": 1}
    AiSpendSku.model_validate({**row, "sku": None})
    AiSpendSku.model_validate({**row, "sku": "other"})  # a real SKU may be called "other"
    for bad in ("", "x" * 201):
        with pytest.raises(ValidationError):
            AiSpendSku.model_validate({**row, "sku": bad})


def test_the_fold_is_its_own_field_never_a_key() -> None:
    other = AiSpendSkus.model_validate(BODY["by_sku"]).other
    assert other is not None and not hasattr(other, "sku")
    with pytest.raises(ValidationError):
        AiSpendSkuOther.model_validate({"skus": 0, "spent_usd": "0.000000", "calls": 0})


# ---- lengths and range ----


def test_list_bounds() -> None:
    sku = {"sku": "S", "spent_usd": "0.000000", "calls": 0}
    AiSpendSkus.model_validate({"rows": [sku] * (SPEND_SKU_LIMIT + 1)})  # the limit + untagged
    with pytest.raises(ValidationError):
        AiSpendSkus.model_validate({"rows": [sku] * (SPEND_SKU_LIMIT + 2)})
    day = BODY["days"][0]
    AiSpendOut.model_validate({**BODY, "days": [day] * MAX_SPEND_DAYS})
    with pytest.raises(ValidationError):
        AiSpendOut.model_validate({**BODY, "days": [day] * (MAX_SPEND_DAYS + 1)})
    feature = BODY["by_feature"][0]
    with pytest.raises(ValidationError):
        AiSpendOut.model_validate(
            {**BODY, "by_feature": [feature] * (len(get_args(RunFeature)) + 2)}
        )


def test_from_after_to_refused() -> None:
    with pytest.raises(ValidationError):
        AiSpendOut.model_validate({**BODY, "from": "2026-12-15"})
    assert AiSpendOut.model_validate(BODY).from_ == date(2026, 12, 8)


def test_counts_are_not_negative() -> None:
    with pytest.raises(ValidationError):
        AiSpendFeature.model_validate({"feature": None, "spent_usd": "0.000000", "calls": -1})


# ---- decision 18(a) in the contract text ----


def test_descriptions_state_the_split() -> None:
    fields = AiSpendOut.model_fields
    brand = fields["brand"].description or ""
    scans = fields["scans"].description or ""
    total = fields["total"].description or ""
    assert "drafting" in brand and "scan" in brand
    assert "own" in scans and "part of" not in scans
    assert "brand" in total and "scans" in total and "no cap" in total
