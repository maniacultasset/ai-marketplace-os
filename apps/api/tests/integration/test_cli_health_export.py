"""GHEALTH-EXPORT-CLI [DB]: `ops health-export` writes a scanned listing as the request its scan sent,
less what `eval_export` leaves out, and refuses another brand's listing and an existing file."""

from __future__ import annotations

import json
import stat
import uuid
from collections.abc import Iterator
from pathlib import Path

import pytest
from app import cli
from mkos_schemas.health import EvaluateRequest

from .conftest import LOCAL_HOSTS
from .generation_support import GenWorld, gen_world
from .health_support import switch
from .test_health_fix_api import _scanned, demo_defs

__all__ = ["demo_defs", "gen_world"]
pytestmark = [pytest.mark.allow_hosts(LOCAL_HOSTS), pytest.mark.stub_only]


@pytest.fixture(autouse=True)
def _on(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    switch(monkeypatch)
    yield


async def _run(slug: str, listing_id: uuid.UUID, out: Path) -> int:
    import asyncio

    argv = ["ops", "health-export", "--tenant-slug", slug, "--listing", str(listing_id)]
    argv += ["--staff-email", "Ops@kuinn.test", "--reason", "benchmark set"]
    # `main` opens its own event loop, as on the command line
    return await asyncio.to_thread(cli.main, [*argv, "--out", str(out)])


async def test_a_scanned_listing_is_written_once(
    gen_world: GenWorld, demo_defs: str, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    made, scan_id = await _scanned(gen_world)
    out = tmp_path / "requests.jsonl"
    assert await _run("acme", made.listing_id, out) == cli.EXIT_OK, capsys.readouterr().err
    [line] = out.read_text(encoding="utf-8").splitlines()
    body = EvaluateRequest.model_validate(json.loads(line))
    assert body.ref.listing_version_id == made.version_id
    assert body.listing.title and body.listing.facts and body.listing.price is None
    assert body.as_of == gen_world.scalar(
        "SELECT created_at FROM health_scans WHERE id = %s", [scan_id]
    )
    tenant = gen_world.tenant("acme")
    assert str(tenant) not in line and tenant.hex not in line
    mode = stat.S_IMODE(out.stat().st_mode)
    assert mode & 0o077 == 0
    rows = (
        "SELECT count(*) FROM audit_log WHERE action = 'listing.health_export' AND entity_id = %s "
        "AND actor_type = 'staff' AND actor_email = 'ops@kuinn.test' AND reason = 'benchmark set'"
    )
    assert gen_world.scalar(rows, [str(made.listing_id)]) == 1
    # the file is never written over, and a run that writes nothing leaves no row
    before = out.read_bytes()
    assert await _run("acme", made.listing_id, out) == cli.EXIT_FAILED
    assert out.read_bytes() == before
    assert gen_world.scalar(rows, [str(made.listing_id)]) == 1


async def test_another_brands_listing_is_refused_and_no_file_is_made(
    gen_world: GenWorld, demo_defs: str, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    made, _ = await _scanned(gen_world)
    out = tmp_path / "requests.jsonl"
    assert await _run("bharat", made.listing_id, out) == cli.EXIT_FAILED
    assert "no scan in this brand" in capsys.readouterr().err
    assert not out.exists()
