"""The list bounds of the health scan and bulk fix posts.

At most MAX_BODY_ITEMS targets or items per body (a 422 before any item is read), and a smaller
body cap on both paths (a 413 before parsing). Neither changes the published contract.
"""

from __future__ import annotations

import json
import uuid
from collections.abc import Callable
from typing import Any

import pytest
from app.api.errors import ErrorEnvelope, install_error_handlers
from app.api.v1.routers.listing_health import (
    FIXES_MAX_BODY_BYTES,
    FIXES_PATH,
    SCANS_MAX_BODY_BYTES,
    SCANS_PATH,
)
from app.api.v1.schemas.listing_health import (
    MAX_BODY_ITEMS,
    MAX_FIX_ISSUES,
    HealthFixBatchIn,
    HealthScanCreateIn,
)
from app.services.health_fix_requests import MAX_FIX_ITEMS
from app.services.listing_health.scans import MAX_SCAN_TARGETS
from fastapi import FastAPI
from fastapi.testclient import TestClient
from mkos_schemas.codes import ErrorCode
from mkos_schemas.health import MAX_KEY_LENGTH
from pydantic import ValidationError


def _targets(count: int) -> list[dict[str, str]]:
    return [{"listing_id": str(uuid.uuid4())} for _ in range(count)]


def _items(count: int) -> list[dict[str, str]]:
    return [{"scan_id": str(uuid.uuid4())} for _ in range(count)]


def test_the_bound_sits_above_the_service_caps() -> None:
    assert MAX_BODY_ITEMS == 1000
    assert MAX_BODY_ITEMS > MAX_SCAN_TARGETS
    assert MAX_BODY_ITEMS > MAX_FIX_ITEMS


def test_scan_targets_at_the_bound_pass() -> None:
    body = {"targets": _targets(MAX_BODY_ITEMS)}
    assert len(HealthScanCreateIn.model_validate(body).targets) == MAX_BODY_ITEMS


def test_scan_targets_over_the_bound_are_refused() -> None:
    with pytest.raises(ValidationError, match="at most 1000"):
        HealthScanCreateIn.model_validate({"targets": _targets(MAX_BODY_ITEMS + 1)})


def test_fix_items_at_the_bound_pass() -> None:
    body = {"items": _items(MAX_BODY_ITEMS)}
    assert len(HealthFixBatchIn.model_validate(body).items) == MAX_BODY_ITEMS


def test_fix_items_over_the_bound_are_refused() -> None:
    with pytest.raises(ValidationError, match="at most 1000"):
        HealthFixBatchIn.model_validate({"items": _items(MAX_BODY_ITEMS + 1)})


def test_over_the_bound_is_refused_before_any_item_is_read() -> None:
    # 1001 broken items give one list error, never 1001 item errors
    broken = [{"scan_id": "not-a-uuid"}] * (MAX_BODY_ITEMS + 1)
    with pytest.raises(ValidationError) as caught:
        HealthFixBatchIn.model_validate({"items": broken})
    assert [e["loc"] for e in caught.value.errors()] == [("items",)]


def test_the_bound_leaves_the_contract_alone() -> None:
    for model, field in ((HealthScanCreateIn, "targets"), (HealthFixBatchIn, "items")):
        schema = model.model_json_schema()["properties"][field]
        assert "maxItems" not in schema
        assert schema["minItems"] == 1


def _app(calls: list[int]) -> FastAPI:
    from app.core.asgi import MkosApp

    app = MkosApp()
    install_error_handlers(app)

    @app.post("/scans")
    async def scans(body: HealthScanCreateIn) -> dict[str, int]:
        calls.append(len(body.targets))
        return {"count": len(body.targets)}

    @app.post("/fixes")
    async def fixes(body: HealthFixBatchIn) -> dict[str, int]:
        calls.append(len(body.items))
        return {"count": len(body.items)}

    return app


@pytest.mark.parametrize(
    ("path", "key", "build"), [("/scans", "targets", _targets), ("/fixes", "items", _items)]
)
def test_route_refuses_over_the_bound_and_runs_nothing(
    path: str, key: str, build: Callable[[int], list[dict[str, str]]]
) -> None:
    calls: list[int] = []
    client = TestClient(_app(calls), raise_server_exceptions=False)

    over = client.post(path, json={key: build(MAX_BODY_ITEMS + 1)})
    assert over.status_code == 422
    body = over.json()
    ErrorEnvelope.model_validate(body)
    assert body["error"]["type"] == ErrorCode.VALIDATION_FAILED.value
    assert calls == []

    at = client.post(path, json={key: build(MAX_BODY_ITEMS)})
    assert at.status_code == 200
    assert calls == [MAX_BODY_ITEMS]


def test_largest_fix_body_the_service_takes_fits_the_cap() -> None:
    def item(n: int) -> dict[str, Any]:
        keys = [f"{n}.{k}.".ljust(MAX_KEY_LENGTH, "a") for k in range(MAX_FIX_ISSUES)]
        return {"scan_id": str(uuid.uuid4()), "issue_keys": keys}

    body = {"items": [item(n) for n in range(MAX_FIX_ITEMS)]}
    HealthFixBatchIn.model_validate(body)
    assert len(json.dumps(body, indent=2).encode()) < FIXES_MAX_BODY_BYTES


def test_scan_body_at_the_bound_fits_the_cap() -> None:
    body = {"targets": _targets(MAX_BODY_ITEMS)}
    assert len(json.dumps(body, indent=2).encode()) < SCANS_MAX_BODY_BYTES


@pytest.mark.parametrize(
    ("path", "cap"), [(SCANS_PATH, SCANS_MAX_BODY_BYTES), (FIXES_PATH, FIXES_MAX_BODY_BYTES)]
)
def test_path_cap_refuses_one_byte_over(
    make_app: Callable[[], FastAPI], path: str, cap: int
) -> None:
    client = TestClient(make_app(), raise_server_exceptions=False)
    headers = {"content-type": "application/json"}
    over = client.post("/api/v1" + path, content=b" " * (cap + 1), headers=headers)
    assert over.status_code == 413
    assert over.json()["error"]["type"] == ErrorCode.PAYLOAD_TOO_LARGE.value
    at_cap = client.post("/api/v1" + path, content=b" " * cap, headers=headers)
    assert at_cap.status_code != 413
