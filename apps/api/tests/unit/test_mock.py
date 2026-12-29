"""S3 T20 (AC12): the local mock serves openapi.json examples on loopback only."""

from __future__ import annotations

import json
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
from app_mock.__main__ import main as mock_main
from app_mock.server import create_mock_app
from starlette.testclient import TestClient

REPO = Path(__file__).resolve().parents[4]
SPEC = REPO / "packages/schemas/jsonschema/openapi.json"
P = "/api/v1"
PID = "0b1c2d3e-0000-4000-8000-000000000101"


@pytest.fixture(scope="module")
def spec() -> dict[str, Any]:
    data: dict[str, Any] = json.loads(SPEC.read_text("utf-8"))
    return data


@pytest.fixture(scope="module")
def client() -> Iterator[TestClient]:
    with TestClient(create_mock_app(SPEC)) as c:
        yield c


def _ops(spec: dict[str, Any]) -> list[tuple[str, str]]:
    return sorted(
        (method.upper(), path)
        for path, item in spec["paths"].items()
        if path.startswith(P + "/")
        for method in item
    )


def test_mock_products_fixture(client: TestClient) -> None:
    response = client.get(f"{P}/products")
    assert response.status_code == 200
    body = response.json()
    assert len(body["data"]) >= 1
    assert body["data"][0]["sku"]
    # FastAPI drops null-valued keys from examples (exclude_none), so `next_cursor: null` is absent.
    assert {"has_more", "limit"} <= set(body["page"]) <= {"next_cursor", "has_more", "limit"}


def test_mock_prefer_404(client: TestClient) -> None:
    response = client.get(f"{P}/products/{PID}", headers={"Prefer": "code=404"})
    assert response.status_code == 404
    assert response.json()["error"]["type"] == "NOT_FOUND"


def test_mock_prefer_undeclared_422(client: TestClient) -> None:
    response = client.get(f"{P}/products", headers={"Prefer": "code=404"})
    assert response.status_code == 422
    error = response.json()["error"]
    assert error["type"] == "VALIDATION_FAILED"
    assert "code=404 is not declared" in error["message"]


def test_mock_unknown_path_404(client: TestClient) -> None:
    response = client.get(f"{P}/nope")
    assert response.status_code == 404
    assert response.json()["error"]["type"] == "NOT_FOUND"


def test_mock_wrong_method_405(client: TestClient) -> None:
    response = client.delete(f"{P}/products")
    assert response.status_code == 405
    assert response.headers["allow"] == "GET, POST"


def test_mock_literal_beats_template(client: TestClient) -> None:
    validate = client.post(f"{P}/listings/validate")
    assert validate.status_code == 200
    assert validate.json()["passed"] is False


def test_mock_callback_303(client: TestClient) -> None:
    response = client.get(f"{P}/marketplaces/amazon/callback", follow_redirects=False)
    assert response.status_code == 303
    assert response.headers["location"].startswith("/marketplaces/connected?pending=")


def test_mock_every_op_answers(client: TestClient, spec: dict[str, Any]) -> None:
    ops = _ops(spec)
    assert (
        len(ops) == 179
    )  # v2-2 imports list 1, W4 profit 3, W4 competitors 2, W2 similar products of a product 2, W3 AI spend view 1, W3C-38 category requests 1, v2-5 W2-C bulk fix 1, v2-1 catalog import 1, v2-6 keywords 2, v2-4 monitoring 7, photo check before a save 2, W1 audit P0-3 staff snapshot refresh 1, v2-w1 fix history 2, v2-w1 bulk failed rows 3, v2-2 bulk listing 4, v2-5 fix list 1, v2-0 Listing Health 7, S3 35, S10 3, S15 2, S16 3, S20 1, S19 4, S21 2, ADR-0019 6, DPP-1 10, ADR-0020 7, ADR-0023 3, SI1 4, SI3 1, SI5 11, SI7 4, SI9 2, SI10 2, SI11 1, SI12 2, SI14 6, PD1 2, V1.1 2, FB6 1, feedback 5, FB20 1, ADR-0032 1, item 17 1, needs-info 2, item 3 batch 1, photo view 1, FB18 1, item 16 1, item 20 1, product archive 2, G1 2
    for method, template in ops:
        path = template.replace("{marketplace}", "amazon")
        for name in (
            "product_id",
            "import_id",
            "listing_id",
            "image_id",
            "job_id",
            "user_id",
            "map_id",
            "suggestion_id",
            "scan_id",  # v2-0
            "snapshot_id",
            "fix_id",
            "batch_id",  # v2-2
        ):
            path = path.replace("{" + name + "}", PID)
        response = client.request(method, path, follow_redirects=False)
        declared = spec["paths"][template][method.lower()]["responses"]
        success = sorted(s for s in declared if s.isdigit() and int(s) < 400)
        # SI12: an op may declare a second 2xx (`also_status`); the mock answers the lowest
        assert [str(response.status_code)] == success[:1], (method, template)
        for status in (s for s in declared if s.isdigit() and int(s) >= 400):
            preferred = client.request(method, path, headers={"Prefer": f"code={status}"})
            assert preferred.status_code == int(status), (method, template, status)
            assert preferred.json() == declared[status]["content"]["application/json"]["example"]


@pytest.mark.parametrize(
    "host",
    ["0.0.0.0", "::", "192.168.1.5", "example.com", "localhost"],  # noqa: S104
)
def test_mock_refuses_public_host(host: str, capsys: pytest.CaptureFixture[str]) -> None:
    assert mock_main(["--host", host, "--port", "4010", "--spec", str(SPEC)]) == 2
    assert "loopback only" in capsys.readouterr().err


def test_mock_never_imports_app() -> None:
    import ast

    for path in (REPO / "apps/api/app_mock").glob("*.py"):
        tree = ast.parse(path.read_text("utf-8"))
        for node in ast.walk(tree):
            names: list[str] = []
            if isinstance(node, ast.Import):
                names = [a.name for a in node.names]
            elif isinstance(node, ast.ImportFrom) and node.module:
                names = [node.module]
            for name in names:
                assert not (name == "app" or name.startswith("app.")), (path, name)


def test_mock_answers_a_file_success_with_its_text_example(tmp_path: Path) -> None:
    """Week 1 item 5: the failed rows' CSV is the first success that is not JSON; the mock
    answers its `text/csv` example (a minimal spec, so this holds before the contract regen)."""
    body = "position,sku\r\n7,KURTA-07\r\n"
    spec = {
        "paths": {
            "/api/v1/batches/{batch_id}/failed-items.csv": {
                "get": {"responses": {"200": {"content": {"text/csv": {"example": body}}}}}
            }
        }
    }
    path = tmp_path / "openapi.json"
    path.write_text(json.dumps(spec), encoding="utf-8")
    with TestClient(create_mock_app(path)) as c:
        response = c.get(f"{P}/batches/{PID}/failed-items.csv")
    assert response.status_code == 200
    assert response.headers["content-type"].startswith("text/csv")
    assert response.text == body
