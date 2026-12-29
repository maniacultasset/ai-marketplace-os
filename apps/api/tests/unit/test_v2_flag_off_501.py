"""P0-6 (tech-lead doc 2.10 rule 6; M1-02): with `LISTING_HEALTH_ENABLED` closed for the caller's
tenant, every V2-gated op answers 501 `NOT_IMPLEMENTED`, and the list of gated ops is derived
from the code, then pinned.

How the list is derived (no hand-kept route table):

- a **gate** is `if not <switch read>: raise NotImplementedYet(...)`, where the switch read is
  `v2_feature_on(...)` or a service helper that returns it (`upload.xlsx_enabled`,
  `monitoring.gate.monitoring_on`);
- a router helper whose body holds a gate (`_gate`, `_switch`) is a gate too;
- a route (`@route(router, OPS[...])`) whose body holds a gate or calls a gate helper is gated.

Three pins keep the list honest:

1. the derived set equals `GATED`, so a new gated route (or a removed gate) changes this file;
2. every op under `/listing-health`, `/batches`, `/monitoring`, `/keywords` or `/profit` is in `GATED` or is a `@stub` (501 whatever
   the flag), so a new V2 route added with no gate fails here;
3. a route that reads the switch without a 501 (the capability flag in the `/tenants/me` body,
   through `_out` -> `capabilities_out`; the `latest_health` field of the listing reads and the
   content edit) is pinned in `READS_NO_501`, never silently skipped.

What the guard does not cover:

- pin 2 looks only at the `/listing-health` and `/batches` prefixes, which hold V2 ops alone.
  `/imports` and `/listings` mix V1 and V2 ops, so a new V2 op there added with no gate passes
  all three pins; the V2 ops there today (`imports_draft`, `imports_sheet_read`,
  `listings_generate_batch`) are pinned by name in `GATED`;
- the derivation reads the router modules only. A gate written as a `Depends()` dependency or
  inside a service is not seen: on a `/listing-health` or `/batches` route pin 2 then fails
  loudly; elsewhere it is missed.

The 501 is then sent for real: every gated op and every V2 `@stub`, under each closed value
(unset, `off`, `false`, `OFF`, `pilot` with no pilot tenants, `pilot` naming another tenant).

`products_bulk` closes only its XLSX path (CSV stays open, no 501), so it is not in `GATED`: its
proof is `test_bulk_switches.py::test_products_bulk_never_sniffs_while_closed` (no sniff, no
convert). The worker side of the switch is proven in `test_health_fix_switch.py` (the fix job
reads it) and `tests/integration/test_health_fix_api.py::test_switch_off_before_the_job_drafts_nothing`.
"""

from __future__ import annotations

import ast
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

import pytest
from app.api.v1.surface import OPS
from app.core.config import get_settings
from fastapi import FastAPI
from fastapi.testclient import TestClient
from mkos_schemas.codes import ErrorCode
from tests.api_requests import V2_STUB_OPS, valid_request
from tests.support.fake_auth import FAKE_TENANT

ROUTERS = Path(__file__).resolve().parents[2] / "app" / "api" / "v1" / "routers"
SWITCH_READS = frozenset({"v2_feature_on", "xlsx_enabled", "monitoring_on"})
V2_PREFIXES = ("/listing-health", "/batches", "/monitoring", "/keywords", "/profit")
OTHER_TENANT = "7b1f2e3d-4c5b-4a6a-9f80-2b3c4d5e6f70"

GATED: frozenset[str] = frozenset(
    {
        # Listing Health scans and fixes (v2-3, v2-5)
        "listing_health_scans_create",
        "listing_health_scans_list",
        "listing_health_scans_get",
        "listing_health_scans_fix",
        "listing_health_fixes_get",
        "listing_health_fixes_list",
        "listing_health_fix_history",
        "listing_health_listing_fix_history",
        "listing_health_listings_refresh_snapshot",  # W1 audit P0-3 (staff)
        "listing_health_fixes_create",  # Week 2 bulk fix (v2-5 W2-C): the single fix's switch
        "listing_health_fixes_rollback",  # DOC 2.13: the single fix's switch
        # Week 2 catalog import (v2-1): CATALOG_IMPORT_ENABLED and the health switch
        "listing_health_catalog_imports_create",
        # Week 2 snapshot list (v2-1): the health switch alone
        "listing_health_snapshots_list",
        # Week 2 Bring into Kuinn (v2-5 W2-B): LISTING_HEALTH_ADOPT_ENABLED and the health switch
        "listing_health_snapshots_adopt",
        # bulk draft and its batch reads (v2-2)
        "imports_draft",
        "imports_sheet_read",
        "listings_generate_batch",
        "batches_get",
        "batches_failed_items",
        "batches_failed_items_csv",
        "batches_retry_failed",
        # Week 2 continuous monitoring (v2-4 PR-3): MONITORING_ENABLED and the health switch
        "monitoring_alerts_list",
        "monitoring_alerts_get",
        "monitoring_alerts_acknowledge",
        "monitoring_listing_timeline",
        "monitoring_listing_sent",
        "monitoring_listing_sent_resend",  # V2 week 2 T66
        "monitoring_listing_sent_keep",
        "monitoring_listings_list",  # V2 week 2 T48
        # Week 2 keywords (v2-6): KEYWORDS_ENABLED and the health switch
        "keywords_listing_get",
        "keywords_listing_apply",
        # W3C-38 category requests (v2-7 P4): CATEGORY_REQUESTS_ENABLED alone
        "catalog_category_requests_create",
        # W3CA-29 competitors (v2-6): COMPETITORS_ENABLED and the health switch
        "competitors_listing_get",
        "competitors_listing_refresh",
        "competitors_product_get",  # V2 week 2 T15
        "competitors_product_refresh",
        # W4-P3 profit (v2-6): PROFIT_ENABLED alone (the update is still a stub)
        "profit_calculate",
        "profit_fee_tables_list",
    }
)
READS_NO_501: frozenset[str] = frozenset(
    {
        "tenants_me",
        "tenants_me_update",
        # the listing reads and the content edit: `latest_health` is null while the health
        # switch is closed, never a 501 (V1 ops)
        "listings_list",
        "listings_get",
        "listings_content_patch",
    }
)

CLOSED_ENVS: dict[str, dict[str, str]] = {
    "unset": {},
    "off": {"LISTING_HEALTH_ENABLED": "off"},
    "false": {"LISTING_HEALTH_ENABLED": "false"},
    "OFF": {"LISTING_HEALTH_ENABLED": "OFF"},
    "pilot_empty": {"LISTING_HEALTH_ENABLED": "pilot"},
    "pilot_other": {"LISTING_HEALTH_ENABLED": "pilot", "V2_PILOT_TENANT_IDS": OTHER_TENANT},
}


# ---- the derivation ----


def _called(node: ast.AST) -> set[str]:
    """Names of every function called under `node` (`f(...)` and `mod.f(...)`)."""
    out: set[str] = set()
    for sub in ast.walk(node):
        if isinstance(sub, ast.Call):
            func = sub.func
            if isinstance(func, ast.Name):
                out.add(func.id)
            elif isinstance(func, ast.Attribute):
                out.add(func.attr)
    return out


def _raises_not_implemented(body: list[ast.stmt]) -> bool:
    return any(
        isinstance(stmt, ast.Raise) and "NotImplementedYet" in _called(stmt) for stmt in body
    )


def _has_gate(fn: ast.AST, reads: frozenset[str]) -> bool:
    """`if not <a switch read>: raise NotImplementedYet(...)` anywhere in `fn`."""
    for node in ast.walk(fn):
        if (
            isinstance(node, ast.If)
            and isinstance(node.test, ast.UnaryOp)
            and isinstance(node.test.op, ast.Not)
            and _called(node.test.operand) & reads
            and _raises_not_implemented(node.body)
        ):
            return True
    return False


def _op_id(fn: ast.AsyncFunctionDef | ast.FunctionDef) -> str | None:
    """The op of a `@route(router, OPS["<op>"])` handler, else None."""
    for deco in fn.decorator_list:
        if (
            isinstance(deco, ast.Call)
            and isinstance(deco.func, ast.Name)
            and deco.func.id == "route"
            and len(deco.args) >= 2
            and isinstance(deco.args[1], ast.Subscript)
            and isinstance(deco.args[1].slice, ast.Constant)
        ):
            return str(deco.args[1].slice.value)
    return None


def derive(source: str) -> tuple[set[str], set[str]]:
    """(gated ops, ops that read the switch with no 501) of one router module."""
    tree = ast.parse(source)
    fns = [n for n in tree.body if isinstance(n, ast.AsyncFunctionDef | ast.FunctionDef)]
    plain = [f for f in fns if _op_id(f) is None]
    helpers = {f.name for f in plain if _has_gate(f, SWITCH_READS)}
    readers: set[str] = set()  # helpers that read the switch, directly or through another
    while True:
        more = {f.name for f in plain if _called(f) & (SWITCH_READS | readers)} - helpers
        if more <= readers:
            break
        readers |= more
    gated: set[str] = set()
    reads: set[str] = set()
    for fn in fns:
        op = _op_id(fn)
        if op is None:
            continue
        calls = _called(fn)
        if _has_gate(fn, SWITCH_READS) or calls & helpers:
            gated.add(op)
        elif calls & (SWITCH_READS | readers):
            reads.add(op)
    return gated, reads


def derived() -> tuple[set[str], set[str]]:
    gated: set[str] = set()
    reads: set[str] = set()
    for path in sorted(ROUTERS.glob("*.py")):
        g, r = derive(path.read_text(encoding="utf-8"))
        gated |= g
        reads |= r
    return gated, reads


def stub_ops() -> set[str]:
    """Ops whose handler is a `@stub` (501 whatever the flag)."""
    out: set[str] = set()
    for path in sorted(ROUTERS.glob("*.py")):
        for fn in ast.parse(path.read_text(encoding="utf-8")).body:
            if not isinstance(fn, ast.AsyncFunctionDef | ast.FunctionDef):
                continue
            op = _op_id(fn)
            marks = {d.id for d in fn.decorator_list if isinstance(d, ast.Name)}
            if op is not None and "stub" in marks:
                out.add(op)
    return out


# ---- the pins ----


def test_the_gated_ops_derived_from_the_routers_are_the_pinned_list() -> None:
    gated, reads = derived()
    assert gated == GATED, (
        f"new gate(s): {sorted(gated - GATED)}; lost gate(s): {sorted(GATED - gated)}. "
        "Pin the change in GATED (and its 501 below) on purpose."
    )
    assert reads == READS_NO_501


def test_every_v2_path_is_gated_or_a_stub() -> None:
    stubs = stub_ops()
    v2 = {op_id for op_id, op in OPS.items() if op.path.startswith(V2_PREFIXES)}
    assert stubs & v2 == set(V2_STUB_OPS)
    assert v2, "the V2 prefixes matched no op"
    assert v2 - GATED - stubs == set()
    assert set(OPS) >= GATED


@pytest.mark.parametrize(
    ("source", "gated", "reads"),
    [
        (
            "@route(router, OPS['a'])\nasync def a(p):\n"
            "    if not v2_feature_on('X', p.t, s):\n        raise NotImplementedYet('a')\n",
            {"a"},
            set(),
        ),
        (
            "def _g(p, o):\n    if not v2_feature_on('X', p.t, s):\n"
            "        raise NotImplementedYet(o)\n"
            "@route(router, OPS['b'])\nasync def b(p):\n    _g(p, 'b')\n",
            {"b"},
            set(),
        ),
        (
            "@route(router, OPS['c'])\nasync def c(p):\n"
            "    if not upload.xlsx_enabled(p.t):\n        raise NotImplementedYet('c')\n",
            {"c"},
            set(),
        ),
        (
            "def _caps(t):\n    return Caps(on=v2_feature_on('X', t, s))\n"
            "@route(router, OPS['d'])\nasync def d(p):\n    return _caps(p.t)\n",
            set(),
            {"d"},
        ),
        (  # a read with no raise is not a gate
            "@route(router, OPS['e'])\nasync def e(p):\n"
            "    if not v2_feature_on('X', p.t, s):\n        return None\n",
            set(),
            {"e"},
        ),
    ],
    ids=["inline", "helper", "xlsx", "capability", "no_raise"],
)
def test_the_derivation_sees_each_gate_shape(source: str, gated: set[str], reads: set[str]) -> None:
    assert derive(source) == (gated, reads)


# ---- the 501s ----


@pytest.fixture
def client(
    make_app: Callable[[], FastAPI], monkeypatch: pytest.MonkeyPatch
) -> Iterator[Callable[..., TestClient]]:
    """`client(**env)`: a fresh app, fake auth (an owner of FAKE_TENANT), the switch at `env`."""

    def factory(**env: str) -> TestClient:
        for key in ("LISTING_HEALTH_ENABLED", "V2_PILOT_TENANT_IDS"):
            monkeypatch.delenv(key, raising=False)
        for key, value in env.items():
            monkeypatch.setenv(key, value)
        get_settings.cache_clear()
        return TestClient(make_app(), raise_server_exceptions=False)

    yield factory
    get_settings.cache_clear()


@pytest.mark.parametrize("env", list(CLOSED_ENVS.values()), ids=list(CLOSED_ENVS))
def test_every_gated_op_is_501_while_the_switch_is_closed(
    client: Callable[..., TestClient], env: dict[str, str]
) -> None:
    app = client(**env)
    wrong: dict[str, Any] = {}
    for op_id in sorted(GATED | V2_STUB_OPS):
        response = valid_request(OPS[op_id]).send(app)
        error = response.json().get("error", {}) if response.content else {}
        if not (
            response.status_code == 501
            and error.get("type") == ErrorCode.NOT_IMPLEMENTED.value
            and op_id in error.get("message", "")
        ):
            wrong[op_id] = (response.status_code, response.text[:200])
    assert wrong == {}
    assert str(FAKE_TENANT) != OTHER_TENANT
