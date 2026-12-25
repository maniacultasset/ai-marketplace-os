"""Any clothing category, slice 1 [DB]: the sheet and the product routes with `other_clothing`.

A sheet family in the brand's own words makes one style with its sizes and colours. A row with a
category Kuinn does not know still fails, and now says how to fix it, naming only what this brand
may use. A brand outside the pilot never sees or saves the category, by any route.
"""

from __future__ import annotations

import uuid
from collections.abc import Iterator
from typing import Any

import httpx
import pytest
from mkos_schemas.errors import ErrorReport

from .conftest import LOCAL_HOSTS
from .imports_support import (
    csv_bytes,
    import_fixture,
    imports_db,
    row,
    row_results,
    run_job,
    seed_templates,
)
from .jobs_support import JobWorld, as_member

pytestmark = pytest.mark.allow_hosts(LOCAL_HOSTS)
__all__ = ["imports_db"]
CATEGORY = "other_clothing"
OPERATOR = "operator@acme.test"
HOW = "rite other_clothing in category and your own words in product_type, for example tank tops."
UNKNOWN = "category has no marketplace template yet"


@pytest.fixture(autouse=True)
def _settings_cache() -> Iterator[None]:
    from app.core.config import get_settings

    get_settings.cache_clear()
    yield
    get_settings.cache_clear()


def _pilot(monkeypatch: pytest.MonkeyPatch, jw: JobWorld, slug: str) -> None:
    from app.core.config import get_settings

    seed_templates(jw.conn, (CATEGORY, "jeans"))
    monkeypatch.setenv("NEW_CATEGORIES_ENABLED", "pilot")
    monkeypatch.setenv("V2_PILOT_TENANT_IDS", str(jw.tenant(slug)))
    get_settings.cache_clear()


async def _import(
    jw: JobWorld, api: httpx.AsyncClient, rows: list[dict[str, str]]
) -> dict[int, tuple[str, list[str]]]:
    """Row number -> (status, messages of its errors)."""
    import_id, job_id = await import_fixture(jw, api, csv_bytes(rows))
    await run_job(job_id)
    return {
        number: (
            status,
            (
                [e.message for e in ErrorReport.model_validate(report).errors]
                if status == "failed"
                else []
            ),
        )
        for number, status, _sku, _pid, report in row_results(jw.conn, import_id)
    }


@pytest.mark.parametrize("on_every_row", [False, True])
async def test_a_sheet_family_in_the_brands_own_words(
    imports_db: JobWorld,
    api: httpx.AsyncClient,
    monkeypatch: pytest.MonkeyPatch,
    on_every_row: bool,
) -> None:
    """The words on the style's row alone, or filled down the whole column."""
    _pilot(monkeypatch, imports_db, "acme")
    base = {"product_name": "Ribbed Tank", "category": CATEGORY, "main_image": ""}
    rows = [row(1, seller_sku="TANK", product_type="Tank tops", **base)]
    words = {"product_type": "tank tops"} if on_every_row else {}
    pairs = [(c, s) for c in ("Black", "White") for s in ("S", "M")]
    for n, (colour, size) in enumerate(pairs, start=2):
        rows.append(
            row(
                n,
                seller_sku=f"TANK-{colour}-{size}",
                parent_style_id="TANK",
                color_name=colour,
                size_name=size,
                **words,
                **base,
            )
        )
    results = await _import(imports_db, api, rows)
    assert {status for status, _ in results.values()} == {"imported"}, results
    tenant = imports_db.tenant("acme")
    style = imports_db.conn.execute(
        "SELECT id, category, product_type, provenance -> 'product_type' ->> 'source' "
        "FROM products WHERE tenant_id = %s AND sku = 'TANK'",
        [tenant],
    ).fetchone()
    assert style is not None and style[1:3] == (CATEGORY, "tank_tops") and style[3]
    children = imports_db.conn.execute(
        "SELECT category FROM products WHERE tenant_id = %s AND parent_product_id = %s",
        [tenant, style[0]],
    ).fetchall()
    assert children == [(CATEGORY,)] * 4


async def test_an_unknown_category_fails_and_says_how_to_fix_it(
    imports_db: JobWorld, api: httpx.AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    _pilot(monkeypatch, imports_db, "acme")
    results = await _import(
        imports_db,
        api,
        [
            row(1, category="jaens"),
            row(2, category="tank_tops"),
            row(3, category="Tank Tops"),
            row(4, category="jeans"),
        ],
    )
    by_line = [results[n] for n in sorted(results)]
    assert by_line[0] == ("failed", [f"{UNKNOWN}. Did you mean jeans? If not, w{HOW}"])
    assert by_line[1] == ("failed", [f"{UNKNOWN}. W{HOW}"])
    assert by_line[2] == ("failed", [f"category must be 2-64 of a-z, 0-9 and _. W{HOW}"])
    assert by_line[3] == ("imported", [])


async def test_a_brand_outside_the_pilot_never_sees_or_saves_it(
    imports_db: JobWorld, api: httpx.AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    _pilot(monkeypatch, imports_db, "bharat")
    # the sheet: refused, and the hint never names the category
    results = await _import(
        imports_db, api, [row(1, category=CATEGORY), row(2, category="tank_tops"), row(3)]
    )
    by_line = [results[n] for n in sorted(results)]
    assert [status for status, _ in by_line] == ["failed", "failed", "imported"]
    assert by_line[1][1] == [UNKNOWN]
    assert not any(CATEGORY in m for _, messages in by_line for m in messages)

    # the form's list, the create and the edit
    headers = {**as_member(imports_db, OPERATOR), "Idempotency-Key": str(uuid.uuid4())}
    listed = await api.get("/api/v1/catalog/categories", headers=as_member(imports_db, OPERATOR))
    assert listed.status_code == 200, listed.text
    offered = {c["category"] for c in listed.json()["categories"] if c["enabled"]}
    assert "jeans" in offered and CATEGORY not in offered
    body: dict[str, Any] = {"sku": "OUT-1", "title": "Ribbed Tank", "category": CATEGORY}
    refused = await api.post("/api/v1/products", headers=headers, json=body)
    assert refused.status_code == 422, refused.text
    made = await api.post(
        "/api/v1/products",
        headers={**headers, "Idempotency-Key": str(uuid.uuid4())},
        json={**body, "category": "jeans"},
    )
    assert made.status_code == 201, made.text
    edit = await api.patch(
        f"/api/v1/products/{made.json()['id']}",
        headers={**as_member(imports_db, OPERATOR), "If-Match": made.headers["ETag"]},
        json={"category": CATEGORY},
    )
    assert edit.status_code == 422, edit.text
