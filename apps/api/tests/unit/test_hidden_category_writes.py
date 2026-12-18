"""W3C-24: suggestion and recategorise respect NEW_CATEGORIES_ENABLED; no path lands a slug the
tenant cannot see. `refuse_hidden` is called by every seller category write (create, PATCH,
recategorise); the suggestion's offers are the tenant's (`category_offers(..., tenant_id=)`), and
the worker re-reads them before it stores (their slugs are in the digest), so a suggestion made
while pilot was on is stale once the switch is off. Lamps and every V1 category are untouched."""

from __future__ import annotations

import ast
import uuid
from pathlib import Path

import pytest
from app.core.errors import InputError
from app.services import category_gate as gate
from mkos_schemas.codes import ErrorCode
from tests.unit.test_new_categories_switch import GATED, OTHER, PILOT, REG, _settings

APP = Path(__file__).resolve().parents[2] / "app"


@pytest.fixture(autouse=True)
def _registry(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(gate, "registry", lambda: REG)


@pytest.mark.parametrize(("value", "tenant"), [("off", PILOT), ("off", OTHER), ("pilot", OTHER)])
def test_a_hidden_slug_is_refused(value: str, tenant: uuid.UUID) -> None:
    for slug in GATED:
        with pytest.raises(InputError) as refused:
            gate.refuse_hidden(slug, _settings(value), tenant_id=tenant)
        assert refused.value.code is ErrorCode.VALIDATION_FAILED


@pytest.mark.parametrize(("value", "tenant"), [("on", OTHER), ("pilot", PILOT)])
def test_a_shown_slug_lands(value: str, tenant: uuid.UUID) -> None:
    for slug in GATED:
        gate.refuse_hidden(slug, _settings(value), tenant_id=tenant)


@pytest.mark.parametrize("slug", [gate.LAMPS, "tshirts", "jeans", "not_a_slug_x", None])
@pytest.mark.parametrize("lamps", [False, True])
def test_v1_and_unknown_slugs_are_never_refused(slug: str | None, lamps: bool) -> None:
    """Lamps recategorise and PATCH stay as today even with CATEGORY_LAMPS_ENABLED off."""
    gate.refuse_hidden(slug, _settings("off", lamps=lamps), tenant_id=OTHER)


WRITES = {
    "services/products.py": "_create_product",
    "services/product_edit.py": "_update_product",
    "services/product_recategorize.py": "recategorize_product",
}


@pytest.mark.parametrize(("rel", "function"), list(WRITES.items()))
def test_every_category_write_refuses_a_hidden_slug(rel: str, function: str) -> None:
    tree = ast.parse((APP / rel).read_text(encoding="utf-8"))
    fn = next(
        n
        for n in ast.walk(tree)
        if isinstance(n, ast.FunctionDef | ast.AsyncFunctionDef) and n.name == function
    )
    calls = [
        c
        for c in ast.walk(fn)
        if isinstance(c, ast.Call) and getattr(c.func, "id", None) == "refuse_hidden"
    ]
    assert calls and all(any(k.arg == "tenant_id" for k in c.keywords) for c in calls)


def test_the_suggestion_offers_are_the_tenants() -> None:
    source = (APP / "services" / "category_suggest.py").read_text(encoding="utf-8")
    assert "category_offers(uow, settings, tenant_id=product.tenant_id)" in source


def test_an_import_treats_a_hidden_category_as_unmapped() -> None:
    """The import's rows of a hidden category fail CATEGORY_NOT_MAPPED, as with no template."""
    tree = ast.parse((APP / "services" / "imports" / "runner.py").read_text(encoding="utf-8"))
    fn = next(
        n for n in ast.walk(tree) if isinstance(n, ast.AsyncFunctionDef) and n.name == "_run_batch"
    )
    calls = [
        c
        for c in ast.walk(fn)
        if isinstance(c, ast.Call) and getattr(c.func, "id", None) == "category_hidden"
    ]
    assert calls and all(any(k.arg == "tenant_id" for k in c.keywords) for c in calls)
