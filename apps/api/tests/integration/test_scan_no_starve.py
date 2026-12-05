"""v2-2 T25 (AC16; D17 route B): 50 queued health scans on the `scan` queue never stand in front
of a generation: the first fetch from `default` takes the generation."""

from __future__ import annotations

import json
from uuid import uuid4

import pytest

from .conftest import Conn

pytestmark = pytest.mark.allow_hosts(["localhost", "127.0.0.1", "::1"])
DEFER = (
    "SELECT procrastinate_defer_jobs_v1(ARRAY[ROW(%s, %s, 0, NULL, NULL, %s::jsonb, NULL)"
    "::procrastinate_job_to_defer_v1])"
)


def test_default_fetch_takes_the_generation_first(db: Conn) -> None:
    db.execute("SET LOCAL ROLE app_rw")
    for _ in range(50):
        db.execute(DEFER, ("scan", "health_scan", json.dumps({"job_run_id": str(uuid4())})))
    generation = json.dumps({"job_run_id": str(uuid4())})
    db.execute(DEFER, ("default", "listing_generate", generation))
    fetched = db.execute(
        "SELECT task_name, args FROM procrastinate_fetch_job_v2(ARRAY['default'], NULL)"
    ).fetchone()
    assert fetched is not None
    assert fetched[0] == "listing_generate" and fetched[1] == json.loads(generation)
