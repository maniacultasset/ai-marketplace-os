"""SI11 T19 (AC13): the marketplace error catalogue, staff only. An unknown code answered on two
tenants is one unmapped row (`tenants 2`) with a suggested map row, in `errors catalog
--unmapped` and on the ops page; neither shows a tenant id or any message text."""

from __future__ import annotations

import json
from typing import Any

import pytest
from app import cli
from psycopg.types.json import Jsonb

from . import factories as f
from .admin_support import ADMIN, AdminClient
from .conftest import LOCAL_HOSTS
from .generation_support import GenWorld, gen_world
from .review_support import generated

pytestmark = pytest.mark.allow_hosts(LOCAL_HOSTS)
__all__ = ["gen_world"]
SECRET = "saffron-zari-7731 refused for tenant reasons"


async def _unknown_on_two_tenants(world: GenWorld) -> list[Any]:
    made = [await generated(world), await generated(world, "operator@bharat.test")]
    for slug, listing in zip(("acme", "bharat"), made, strict=True):
        f.listing_issue(
            world.conn,
            world.tenant(slug),
            listing.listing_id,
            source="amazon_adapter",
            field_path="listing",
            error_code="MARKETPLACE_UNKNOWN_ERROR",
            error_class="unknown",
            retry_class="user_action",
            marketplace_code="77777",
            message=SECRET,
            raw_message=SECRET,
            dedupe_key=f"amazon_adapter|listing|MARKETPLACE_UNKNOWN_ERROR|77777|{slug}",
        )
    return made


async def test_the_cli_lists_the_unmapped_code_with_a_suggested_row(
    gen_world: GenWorld, capsys: pytest.CaptureFixture[str]
) -> None:
    await _unknown_on_two_tenants(gen_world)
    assert await cli.run_errors_catalog(unmapped=True, limit=50) == 0
    out = capsys.readouterr().out
    lines = [json.loads(line) for line in out.splitlines() if line.startswith('{"')]
    (row,) = [r for r in lines if r.get("marketplace_code") == "77777"]
    assert (row["mapped"], row["tenants"], row["issues"], row["lane"]) == (False, 2, 2, "staff")
    suggested = row["suggested_row"]
    assert suggested["raw_value"] == "77777" and suggested["policy_ref"]["observed"] is True
    assert suggested["fix_action"] is None
    assert SECRET not in out
    for slug in ("acme", "bharat"):
        assert str(gen_world.tenant(slug)) not in out


async def test_the_ops_page_lists_it_for_staff(
    gen_world: GenWorld, admin_client: AdminClient
) -> None:
    await _unknown_on_two_tenants(gen_world)
    async with admin_client() as client:
        response = await client.get(f"{ADMIN}/ops/errors")
    assert response.status_code == 200, response.text
    html = response.text.split('data-ops="errors"', 1)[1]
    assert "77777" in html and "&#34;raw_value&#34;: &#34;77777&#34;" in html
    assert SECRET not in response.text
    for slug in ("acme", "bharat"):
        assert str(gen_world.tenant(slug)) not in response.text


# ---- ERR-01: the codes only the import, the monitor or a scan refresh read (0053) ----


def _item(code: str, **columns: Any) -> dict[str, Any]:
    return {
        "marketplace": "amazon", "raw_code": code, "raw_text": SECRET, "text": SECRET,
        "error_code": "MARKETPLACE_UNKNOWN_ERROR", "error_class": "unknown", **columns,
    }  # fmt: skip


def _snapshots(world: GenWorld, code: str) -> None:
    """The code on two brands' listings that are not in Kuinn: one of them read twice."""
    for slug, times in (("acme", 2), ("bharat", 1)):
        tenant = world.tenant(slug)
        account = f.marketplace_account(world.conn, tenant)
        for _ in range(times):
            f.listing_snapshot(
                world.conn, tenant, account,
                seller_sku=f"PRIVATE-{slug}", origin="catalog_import",
                normalised_errors=Jsonb([_item(c) for c in (code, code, SECRET, "none")]),
            )  # fmt: skip


async def test_an_import_only_code_reaches_the_cli_and_the_ops_page(
    gen_world: GenWorld, admin_client: AdminClient, capsys: pytest.CaptureFixture[str]
) -> None:
    _snapshots(gen_world, "880011")
    assert await cli.run_errors_catalog(unmapped=True, limit=500) == 0
    out = capsys.readouterr().out
    lines = [json.loads(line) for line in out.splitlines() if line.startswith('{"')]
    (row,) = [r for r in lines if r["from_snapshot"]]
    assert row["marketplace_code"] == "880011"
    assert (row["mapped"], row["lane"], row["resolutions"]) == (False, "staff", {})
    assert (row["tenants"], row["issues"], row["occurrences"]) == (2, 2, 3)
    assert row["suggested_row"]["raw_value"] == "880011"
    async with admin_client() as client:
        response = await client.get(f"{ADMIN}/ops/errors")
    assert response.status_code == 200, response.text
    assert "880011" in response.text and "import or monitor" in response.text
    for text in (out, response.text):
        assert SECRET not in text and "PRIVATE-" not in text
        for slug in ("acme", "bharat"):
            assert str(gen_world.tenant(slug)) not in text


async def test_a_code_a_kuinn_listing_showed_keeps_its_one_row(
    gen_world: GenWorld, capsys: pytest.CaptureFixture[str]
) -> None:
    await _unknown_on_two_tenants(gen_world)
    _snapshots(gen_world, "77777")
    assert await cli.run_errors_catalog(unmapped=True, limit=500) == 0
    out = capsys.readouterr().out
    lines = [json.loads(line) for line in out.splitlines() if line.startswith('{"')]
    (row,) = [r for r in lines if r["marketplace_code"] == "77777"]
    assert row["from_snapshot"] is False and row["issues"] == 2


async def test_a_snapshot_code_never_starts_a_paid_diagnosis(
    gen_world: GenWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    from app.core.config import get_settings
    from app.db.session import platform_scope
    from app.repositories.error_catalog import unmapped_codes
    from app.workers.periodic import schedule_error_diagnosis

    _snapshots(gen_world, "880022")
    async with platform_scope() as session:
        assert ("amazon", "880022") not in await unmapped_codes(session, limit=500)
    monkeypatch.setenv("MARKETPLACE_ERROR_DIAGNOSIS_ENABLED", "true")
    get_settings.cache_clear()
    try:
        assert await schedule_error_diagnosis() == 0
    finally:
        monkeypatch.undo()
        get_settings.cache_clear()


async def test_the_ops_page_is_refused_outside_local(admin_client: AdminClient) -> None:
    async with admin_client("staging") as client:
        response = await client.get(f"{ADMIN}/ops/errors")
    assert response.status_code in (403, 404)


def test_the_catalog_limit_is_bounded() -> None:
    parser = cli.build_parser()
    assert parser.parse_args(["errors", "catalog"]).limit == 200
    for bad in ("0", "501", "x"):
        with pytest.raises(SystemExit):
            parser.parse_args(["errors", "catalog", "--limit", bad])


# ---- SI13 T17 (AC17): the proposal next to the code, and the value-map section ----


async def test_the_ops_page_shows_the_escaped_proposal_and_value_maps(
    gen_world: GenWorld, admin_client: AdminClient
) -> None:
    await _unknown_on_two_tenants(gen_world)
    gen_world.conn.execute("DELETE FROM marketplace_error_proposals")
    gen_world.conn.execute("SET SESSION AUTHORIZATION migrator")
    try:
        gen_world.conn.execute(
            "INSERT INTO marketplace_error_proposals (marketplace, match_on, raw_value, status, "
            "tries, plain_cause, suggested_fix, lane_class, error_class) VALUES ('amazon', "
            "'code', '77777', 'proposed', 1, '<b>x</b> Amazon wants another value', "
            "'Check the value and send again', 'seller', 'invalid_value')"
        )
    finally:
        gen_world.conn.execute("RESET SESSION AUTHORIZATION")
    async with admin_client() as client:
        response = await client.get(f"{ADMIN}/ops/errors")
    assert response.status_code == 200, response.text
    html = response.text
    assert "&lt;b&gt;x&lt;/b&gt; Amazon wants another value" in html and "<b>x</b>" not in html
    assert "proposed (tries 1)" in html
    assert 'data-ops="value-maps"' in html and "No value-map proposal yet." in html
    assert "<form" not in html.split('data-ops="errors"', 1)[1]
    for slug in ("acme", "bharat"):
        assert str(gen_world.tenant(slug)) not in html
