"""W3C-19 (Q18, approved): one mapping for `PTD_REQUIRED_PRODUCT_TYPES`, the registry's send
states and `SupportLevel`, as two separate axes (`category_support.allowed_actions`).

The table below is every (send, stored definition, level) case and the set it allows. With the
level guard off (today, and in prod until W3C-21's owner records) the level changes nothing:
SHIRT, KURTA and LAMP publish with or without a stored definition, PANTS, SHORTS and SKIRT are
draft only until their own definition is stored. The level never gates check or the send."""

from __future__ import annotations

import itertools
from typing import get_args

import pytest
from app.adapters.amazon import constants as amazon
from app.core import category_registry as cr
from app.core.category_support import (
    ACTIONS,
    allowed_actions,
    awaits_definition,
    needs_definition,
)
from mkos_schemas.marketplace_config import SupportLevel

LEVELS: tuple[str, ...] = get_args(SupportLevel)
ALL = frozenset(ACTIONS)
DRAFT = frozenset({"draft"})
DRAFT_CHECK = frozenset({"draft", "check"})

# (send, stored definition) -> allowed, with the level guard off, for every level
TODAY = {
    ("unguarded", False): ALL,
    ("unguarded", True): ALL,
    ("guarded", False): DRAFT,
    ("guarded", True): DRAFT,  # W3C-20: refused even with a stored definition (not a dry run)
    ("cleared", False): DRAFT,
    ("cleared", True): ALL,
}


def test_the_table_covers_every_send_state() -> None:
    assert {send for send, _ in TODAY} == set(cr.SEND_STATES)


@pytest.mark.parametrize(
    ("send", "definition", "level"), list(itertools.product(cr.SEND_STATES, (False, True), LEVELS))
)
def test_level_guard_off_is_todays_behaviour(send: str, definition: bool, level: str) -> None:
    assert allowed_actions(send, definition, level) == TODAY[send, definition]  # type: ignore[arg-type]
    assert allowed_actions(send, definition, level, enforce_level=False) == TODAY[send, definition]  # type: ignore[arg-type]


@pytest.mark.parametrize(
    ("send", "definition", "level"), list(itertools.product(cr.SEND_STATES, (False, True), LEVELS))
)
def test_level_guard_on_takes_publish_only_below_live_tested(
    send: str, definition: bool, level: str
) -> None:
    got = allowed_actions(send, definition, level, enforce_level=True)  # type: ignore[arg-type]
    today = TODAY[send, definition]
    assert got == (today if level == "live_tested" else today - {"publish"})
    assert ("check" in got) == ("check" in today)  # the level never gates check or the send


def test_an_unguarded_type_with_no_definition_at_api_validated_is_still_sent() -> None:
    """The live V1 case: Amazon T-shirts and kurta sets are `api_validated` with no stored PTD."""
    assert allowed_actions("unguarded", False, "api_validated") == ALL
    assert allowed_actions("unguarded", False, "api_validated", enforce_level=True) == DRAFT_CHECK


def test_ptd_required_is_the_same_mapping() -> None:
    reg = cr.registry()
    for name, t in reg.product_types.amazon.items():
        assert (name in amazon.PTD_REQUIRED_PRODUCT_TYPES) is needs_definition(t.send), name
        assert ("publish" in allowed_actions(t.send, False, "api_validated")) is (
            name not in amazon.PTD_REQUIRED_PRODUCT_TYPES
        ), name
    assert amazon.ptd_required(reg) == amazon.PTD_REQUIRED_PRODUCT_TYPES


def test_todays_amazon_types_keep_their_outcome() -> None:
    """Q18: SHIRT and KURTA publish; PANTS, SHORTS and SKIRT are refused without a definition."""
    reg = cr.registry()

    def send(t: str) -> cr.Send:
        return cr.send_state(reg, "amazon", t)

    for t in ("SHIRT", "KURTA"):
        assert allowed_actions(send(t), False, "api_validated") == ALL, t
    for t in ("PANTS", "SHORTS", "SKIRT"):
        assert allowed_actions(send(t), False, "unsupported") == DRAFT, t
        assert allowed_actions(send(t), True, "unsupported") == ALL, t
    for level in LEVELS:  # the general family's placeholder names no real type: never sent
        for stored in (False, True):
            assert allowed_actions(send("NOT_CONFIRMED"), stored, level) == DRAFT  # type: ignore[arg-type]
    assert {"PANTS", "SHORTS", "SKIRT", "NOT_CONFIRMED"} == amazon.PTD_REQUIRED_PRODUCT_TYPES


@pytest.mark.parametrize("send", cr.SEND_STATES)
def test_needs_definition(send: str) -> None:
    assert needs_definition(send) is (send != "unguarded")  # type: ignore[arg-type]


# W3C-20: (send, own stored definition, dry run) -> the definition guard refuses
AWAITS = {
    ("unguarded", False, False): False,
    ("unguarded", False, True): False,
    ("unguarded", True, False): False,
    ("unguarded", True, True): False,
    ("cleared", False, False): True,
    ("cleared", False, True): True,
    ("cleared", True, False): False,
    ("cleared", True, True): False,
    ("guarded", False, False): True,
    ("guarded", False, True): True,
    ("guarded", True, False): True,  # never listed, even with its definition stored
    ("guarded", True, True): False,  # the dry run alone goes, with the definition
}


@pytest.mark.parametrize(("send", "definition", "dry_run"), list(AWAITS))
def test_the_three_state_guard(send: str, definition: bool, dry_run: bool) -> None:
    got = awaits_definition(send, definition, dry_run=dry_run)  # type: ignore[arg-type]
    assert got is AWAITS[send, definition, dry_run]


def test_the_three_state_table_covers_every_case() -> None:
    assert set(AWAITS) == set(itertools.product(cr.SEND_STATES, (False, True), (False, True)))


def test_allowed_actions_reads_the_guard_without_a_dry_run() -> None:
    for send, definition in itertools.product(cr.SEND_STATES, (False, True)):
        sendable = not AWAITS[send, definition, False]
        assert ("publish" in allowed_actions(send, definition, "live_tested")) is sendable  # type: ignore[arg-type]


def test_no_real_amazon_type_is_guarded() -> None:
    """The bottomwear types stay `cleared` (owner: no bottomwear publish guard), so W3C-20
    changes no real type's outcome. The one `guarded` type is the general family's placeholder."""
    types = cr.registry().product_types.amazon
    assert [n for n, t in types.items() if t.send == "guarded"] == ["NOT_CONFIRMED"]
    assert {n: t.send for n, t in cr.registry().product_types.amazon.items()} == amazon.SEND_STATES
