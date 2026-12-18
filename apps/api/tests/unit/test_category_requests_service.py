"""W3C-38 (v2-7 T24): the category request service and route without a database.

- `words_key`: casefolded, NFC, whitespace runs single-spaced; idempotent; at most 3x the words
  (`ß` -> `ss`, the ligature `ﬁ` -> `fi`), so the 0048 key CHECK (1..360) always holds.
- `create`: a product that is missing or deleted is 404 at `product_id`; with no product the
  tenant's daily lock is taken before the count (so parallel requests at 99 cannot all pass),
  the 100th request of the day is the last (cap at 99 allows, at 100 refuses 429 with
  `Retry-After` the database's seconds to the next UTC midnight); with a product neither the
  lock nor the cap is touched; else one upsert with the key.
- The route answers 501 while CATEGORY_REQUESTS_ENABLED is off (or `pilot` without the caller's
  tenant), before the service runs; on, it answers the service's 201.
- The words never enter a prompt: no AI, prompt, pipeline or agent module imports the service
  or the repository."""

from __future__ import annotations

import ast
import uuid
from collections.abc import Callable, Iterator
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, Mock, call

import pytest
from app.api.v1.examples import SUCCESS_EXAMPLES
from app.api.v1.surface import OPS
from app.core.config import get_settings
from app.core.errors import LimitError, NotFoundError
from app.core.rbac import Principal
from app.services import category_requests as svc
from fastapi import FastAPI
from fastapi.testclient import TestClient
from hypothesis import given
from hypothesis import strategies as st
from mkos_schemas.codes import ErrorCode
from tests.api_requests import BEARER, PREFIX
from tests.support.fake_auth import FAKE_TENANT

APP = Path(__file__).resolve().parents[2] / "app"
URL = f"{PREFIX}/catalog/category-requests"
OP = "catalog_category_requests_create"
PRINCIPAL = Principal(uuid.UUID(int=1), uuid.UUID(int=2), "operator", "o@acme.test", "jti")
NOW = datetime(2026, 12, 14, tzinfo=UTC)


# ---- words_key ----


@pytest.mark.parametrize(
    ("words", "key"),
    [
        ("Nehru Jackets", "nehru jackets"),
        ("Nehru \u00a0  Jackets", "nehru jackets"),
        ("ß" * 120, "ss" * 120),
        ("\ufb01ne", "fine"),
        ("कुर्ता सेट", "कुर्ता सेट"),
        ("Café", "café"),
    ],
)
def test_words_key(words: str, key: str) -> None:
    assert svc.words_key(words) == key


@given(st.text(min_size=1, max_size=120).map(str.strip).filter(bool))
def test_words_key_is_idempotent_and_at_most_three_times_longer(words: str) -> None:
    key = svc.words_key(words)
    assert svc.words_key(key) == key
    assert len(key) <= 3 * len(words)


# ---- create ----


LEFT_TODAY = 4321  # the repository fake's seconds to the next UTC midnight


def _uow(*, product: Any = None, today: int = 0) -> Any:
    row = SimpleNamespace(
        id=uuid.UUID(int=9),
        words="Ghagra",
        product_id=None,
        created_at=NOW,
        updated_at=NOW,
    )
    requests = Mock()  # one parent, so the order of the awaited calls is recorded
    requests.lock_tenant_day = AsyncMock()
    requests.count_today_without_product = AsyncMock(return_value=today)
    requests.seconds_until_utc_midnight = AsyncMock(return_value=LEFT_TODAY)
    requests.upsert = AsyncMock(return_value=row)
    return SimpleNamespace(
        products=SimpleNamespace(get_by_id=AsyncMock(return_value=product)),
        category_requests=requests,
    )


async def test_cap_at_99_allows_and_at_100_refuses() -> None:
    uow = _uow(today=svc.MAX_A_DAY - 1)
    await svc.create(uow, PRINCIPAL, words="Ghagra", product_id=None)
    uow.category_requests.upsert.assert_awaited_once_with(
        product_id=None, words="Ghagra", words_key="ghagra", created_by=PRINCIPAL.user_id
    )
    full = _uow(today=svc.MAX_A_DAY)
    with pytest.raises(LimitError) as refused:
        await svc.create(full, PRINCIPAL, words="Ghagra", product_id=None)
    assert refused.value.code is ErrorCode.RATE_LIMITED
    full.category_requests.upsert.assert_not_awaited()


async def test_the_daily_lock_is_taken_before_the_count() -> None:
    """Review finding 1: the count and the insert run under the tenant's daily lock, so parallel
    requests at 99 serialise and only the first passes."""
    uow = _uow(today=svc.MAX_A_DAY - 1)
    await svc.create(uow, PRINCIPAL, words="Ghagra", product_id=None)
    names = [c[0] for c in uow.category_requests.mock_calls]
    assert names[:3] == ["lock_tenant_day", "count_today_without_product", "upsert"]
    assert uow.category_requests.lock_tenant_day.await_args == call()


async def test_the_429_retries_after_the_next_utc_midnight() -> None:
    """Review finding 2: the cap ends at the next UTC midnight (the database's clock, the one that
    stamps `created_at`), so Retry-After is the time left, never the 30 s default."""
    full = _uow(today=svc.MAX_A_DAY)
    with pytest.raises(LimitError) as refused:
        await svc.create(full, PRINCIPAL, words="Ghagra", product_id=None)
    assert refused.value.retry_after_s == LEFT_TODAY
    assert refused.value.limit == svc.LIMIT
    full.category_requests.seconds_until_utc_midnight.assert_awaited_once()


async def test_under_the_cap_the_midnight_is_not_read() -> None:
    uow = _uow(today=0)
    await svc.create(uow, PRINCIPAL, words="Ghagra", product_id=None)
    uow.category_requests.seconds_until_utc_midnight.assert_not_awaited()


async def test_with_a_product_the_cap_is_not_counted() -> None:
    product = uuid.UUID(int=5)
    uow = _uow(product=SimpleNamespace(deleted_at=None), today=10_000)
    await svc.create(uow, PRINCIPAL, words="Ghagra", product_id=product)
    uow.category_requests.count_today_without_product.assert_not_awaited()
    uow.category_requests.lock_tenant_day.assert_not_awaited()
    assert uow.category_requests.upsert.await_args.kwargs["product_id"] == product


@pytest.mark.parametrize("product", [None, SimpleNamespace(deleted_at=NOW)])
async def test_a_missing_or_deleted_product_is_404(product: Any) -> None:
    uow = _uow(product=product)
    with pytest.raises(NotFoundError):
        await svc.create(uow, PRINCIPAL, words="Ghagra", product_id=uuid.UUID(int=5))
    uow.category_requests.upsert.assert_not_awaited()
    uow.category_requests.lock_tenant_day.assert_not_awaited()


def test_body_of_matches_the_example_shape() -> None:
    row = SimpleNamespace(
        id=uuid.UUID(int=9), words="Ghagra", product_id=None, created_at=NOW, updated_at=NOW
    )
    assert set(svc.body_of(row)) == set(SUCCESS_EXAMPLES[OP])


# ---- the route ----


@pytest.fixture
def client(
    make_app: Callable[[], FastAPI], monkeypatch: pytest.MonkeyPatch
) -> Iterator[Callable[..., TestClient]]:
    def factory(**env: str) -> TestClient:
        for key, value in env.items():
            monkeypatch.setenv(key, value)
        get_settings.cache_clear()
        return TestClient(make_app(), raise_server_exceptions=False)

    yield factory
    get_settings.cache_clear()


@pytest.fixture
def served(monkeypatch: pytest.MonkeyPatch) -> list[dict[str, Any]]:
    seen: list[dict[str, Any]] = []

    async def fake(*args: Any, **kwargs: Any) -> tuple[int, dict[str, Any]]:
        seen.append(kwargs)
        return 201, dict(SUCCESS_EXAMPLES[OP])

    monkeypatch.setattr(svc, "accept_category_request", fake)
    return seen


def _post(app: TestClient, body: dict[str, Any]) -> Any:
    return app.post(URL, json=body, headers={**BEARER, "Idempotency-Key": str(uuid.uuid4())})


@pytest.mark.parametrize(
    "env",
    [{}, {"CATEGORY_REQUESTS_ENABLED": "off"}, {"CATEGORY_REQUESTS_ENABLED": "pilot"}],
)
def test_off_is_501_before_the_service(
    client: Callable[..., TestClient], served: list[Any], env: dict[str, str]
) -> None:
    response = _post(client(**env), {"words": "Ghagra"})
    assert response.status_code == 501, response.text
    assert response.json()["error"]["type"] == ErrorCode.NOT_IMPLEMENTED.value
    assert served == []


@pytest.mark.parametrize(
    "env",
    [
        {"CATEGORY_REQUESTS_ENABLED": "on"},
        {"CATEGORY_REQUESTS_ENABLED": "pilot", "V2_PILOT_TENANT_IDS": str(FAKE_TENANT)},
    ],
)
def test_on_answers_the_services_201(
    client: Callable[..., TestClient], served: list[Any], env: dict[str, str]
) -> None:
    response = _post(client(**env), {"words": "  Nehru jackets "})
    assert response.status_code == 201, response.text
    assert response.json() == SUCCESS_EXAMPLES[OP]
    assert served == [{"words": "Nehru jackets", "product_id": None}]


def test_the_op_row() -> None:
    op = OPS[OP]
    assert (op.method, op.path, op.status, op.owner_step) == (
        "POST",
        "/catalog/category-requests",
        201,
        "v2-7",
    )
    assert op.idempotency and op.body_ids == ("product_id",)
    assert set(op.extra_codes) == {501, 429}


# ---- the words never enter a prompt ----

# the only app modules that may import the words (the service, its repository, the stats read)
WORDS_IMPORTERS = {
    "api/v1/routers/catalog.py": {"app.services.category_requests"},
    "repositories/uow.py": {"app.repositories.category_requests"},
    "cli.py": {"app.repositories.category_request_stats"},
}
WORDS_MODULES = (
    "app.services.category_requests",
    "app.repositories.category_requests",
    "app.repositories.category_request_stats",
)


def _imports(tree: ast.AST) -> set[str]:
    found: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom) and node.module:
            found |= {node.module, *(f"{node.module}.{a.name}" for a in node.names)}
        elif isinstance(node, ast.Import):
            found |= {a.name for a in node.names}
    return found


def test_only_the_allowed_modules_import_the_words() -> None:
    """No prompt, classify, generation or agent module can reach the words: the allow-list is
    the router, the unit of work and the staff CLI (the modules themselves excepted)."""
    found: dict[str, set[str]] = {}
    for path in sorted(APP.rglob("*.py")):
        rel = str(path.relative_to(APP))
        hits = {
            m
            for m in WORDS_MODULES
            for name in _imports(ast.parse(path.read_text(encoding="utf-8")))
            if name == m or name.startswith(m + ".")
        }
        own = rel.replace("/", ".").removesuffix(".py")
        hits = {h for h in hits if not h.endswith(own)}
        if hits:
            found[rel] = hits
    assert found == WORDS_IMPORTERS


def test_the_service_imports_nothing_that_reaches_a_model() -> None:
    names = _imports(ast.parse((APP / "services" / "category_requests.py").read_text("utf-8")))
    assert not [n for n in names if n.startswith(("app.adapters", "app.workers", "mkos_pipeline"))]
