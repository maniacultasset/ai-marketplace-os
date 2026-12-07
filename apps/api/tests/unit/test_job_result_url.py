"""v2-2 T15 (AC19; B8): `jobs_get`'s `result_url`. An import job's URL is unchanged; a bulk draft
driver's is its batch; a bad id gives none."""

from __future__ import annotations

import uuid
from types import SimpleNamespace
from typing import Any

import pytest
from app.services.jobs import _result_url

IMPORT = uuid.uuid4()
BATCH = uuid.uuid4()


def job(entity_type: str, result: dict[str, Any] | None, kind: str = "bulk_import") -> Any:
    return SimpleNamespace(kind=kind, entity_type=entity_type, listing_id=None, result_json=result)


def test_an_import_job_keeps_its_import_url() -> None:
    assert _result_url(job("import", {"import_id": str(IMPORT)})) == f"/api/v1/imports/{IMPORT}"


def test_a_driver_points_at_its_batch() -> None:
    assert _result_url(job("import_draft", {"batch_id": str(BATCH)})) == f"/api/v1/batches/{BATCH}"


@pytest.mark.parametrize("result", [None, {}, {"batch_id": "nope"}, {"batch_id": 7}])
def test_a_driver_without_a_good_batch_id_has_none(result: dict[str, Any] | None) -> None:
    assert _result_url(job("import_draft", result)) is None


def test_a_driver_never_reads_an_import_id() -> None:
    """B8: even a stray `import_id` in a driver's result never makes an import URL."""
    assert _result_url(job("import_draft", {"import_id": str(IMPORT)})) is None
