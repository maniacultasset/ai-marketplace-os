"""v2-0 T25 (AC16; M1-02): each V2 stub (Listing Health, then W4-P1 profit) checks the role
before it answers 501.

A role without the op's action gets 403 `PERMISSION_DENIED`; a role with it reaches the stub's
501 `NOT_IMPLEMENTED`. Reviewers hold `LISTING_REGENERATE`, so they may ask for a fix: v2-5 relies
on the listing versions' maker-checker to stop them approving their own fix (CODE-PLAN D10).
"""

from __future__ import annotations

from collections.abc import Iterator
from typing import get_args

import pytest
from app.api.v1 import deps
from app.api.v1.surface import OPS, Operation
from app.core.rbac import MATRIX, Principal
from fastapi import FastAPI
from fastapi.testclient import TestClient
from mkos_schemas.auth import Role
from mkos_schemas.codes import ErrorCode
from tests.api_requests import V2_STUB_OPS, valid_request
from tests.support.fake_auth import FAKE_TENANT, FAKE_USER
from tests.unit.test_case_matrix_guard import IMPLEMENTED

# W4-P1: the profit stubs (v2-6) join the Listing Health ones
STUB_GROUPS = ("listing_health", "profit", "competitors")
STUBS = [o for o in OPS.values() if o.group in STUB_GROUPS and o.op_id not in IMPLEMENTED]
ROLES: tuple[Role, ...] = get_args(Role)
CASES = [(op, role) for op in STUBS for role in ROLES]


@pytest.fixture(scope="module")
def client(v1_app: FastAPI) -> Iterator[TestClient]:
    with TestClient(v1_app, raise_server_exceptions=False) as c:
        yield c


def test_the_listing_health_stubs() -> None:
    # the shared list the 5xx-sensitive DB suites skip is exactly the stubs on the surface
    assert {o.op_id for o in STUBS} == V2_STUB_OPS
    # v2-3 built the scans, v2-5 the fix request, the read and the adopt, v2-1 Week 2 the
    # snapshot list: no Listing Health stub is left; W4-P3 leaves the profit fee-table update
    assert not any(OPS[o].group == "listing_health" for o in V2_STUB_OPS)
    assert {OPS[o].group for o in V2_STUB_OPS} == {"profit", "competitors"}


@pytest.mark.parametrize(("op", "role"), CASES, ids=[f"{o.op_id}-{r}" for o, r in CASES])
def test_role_check_before_501(
    v1_app: FastAPI, client: TestClient, op: Operation, role: Role
) -> None:
    async def as_role() -> Principal:
        return Principal(FAKE_USER, FAKE_TENANT, role, f"{role}@fabrica.example", "fake-jti")

    saved = v1_app.dependency_overrides[deps.get_current_principal]
    v1_app.dependency_overrides[deps.get_current_principal] = as_role
    try:
        response = valid_request(op).send(client)
    finally:
        v1_app.dependency_overrides[deps.get_current_principal] = saved
    body = response.json()
    assert op.action is not None
    if op.action in MATRIX[role]:
        assert response.status_code == 501, response.text
        assert body["error"]["type"] == ErrorCode.NOT_IMPLEMENTED.value
        assert op.op_id in body["error"]["message"]
    else:
        assert response.status_code == 403, response.text
        assert body["error"]["type"] == ErrorCode.PERMISSION_DENIED.value


def test_reviewers_may_ask_for_a_fix() -> None:
    assert OPS["listing_health_scans_fix"].action in MATRIX["reviewer"]
    assert OPS["listing_health_scans_create"].action not in MATRIX["reviewer"]
