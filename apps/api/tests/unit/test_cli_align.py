"""W3C-30: `templates align`, and `templates check --version`, over fixtures and a faked reader (no
database)."""

from __future__ import annotations

import json
import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from types import SimpleNamespace
from typing import Any

import pytest
from app.adapters.amazon.definitions import canonical_digest
from app.adapters.base import ProductTypeSchema
from app.cli import main
from tests.support.fake_marketplace import PTD_FIXTURES, ptd_fixture

ALIGN = ["templates", "align", "--product-type"]


def _file(name: str) -> list[str]:
    return ["--from-file", str(PTD_FIXTURES / name)]


class Store:
    """The definitions table: (version, current, schema) rows of one product type."""

    def __init__(self) -> None:
        self.rows: list[tuple[ProductTypeSchema, bool, dict[str, Any]]] = []
        self.keys: list[dict[str, str]] = []

    def add(self, name: str, version: str, *, current: bool, **extra: Any) -> str:
        schema = {**json.loads(ptd_fixture(name)), **extra}
        digest = canonical_digest(schema)
        row = ProductTypeSchema(uuid.uuid4(), "SHIRT", version, "LISTING", True, digest)
        self.rows.append((row, current, schema))
        return digest.hex()


@pytest.fixture
def store(monkeypatch: pytest.MonkeyPatch) -> Store:
    import app.core.config as config
    import app.db.ptd_loads as loads
    import app.db.session as session
    import app.repositories.product_type_definitions as repository

    held = Store()

    class Repo:
        def __init__(self, db: Any) -> None:
            assert db == "read only"

        async def current(self, **key: str) -> ProductTypeSchema | None:
            held.keys.append(key)
            return next((row for row, current, _ in held.rows if current), None)

        async def by_version(
            self, *, version: str, digest_prefix: str | None, **key: str
        ) -> list[ProductTypeSchema]:
            held.keys.append(key)
            prefix = digest_prefix or ""
            return [
                row
                for row, _, _ in held.rows
                if row.product_type_version == version and row.digest.hex().startswith(prefix)
            ]

        async def schema_json(self, definition_id: uuid.UUID) -> dict[str, Any]:
            return next(s for row, _, s in held.rows if row.definition_id == definition_id)

    @asynccontextmanager
    async def scope() -> AsyncIterator[str]:
        yield "read only"

    async def dispose() -> None:
        return None

    def refuse(*_args: Any, **_kwargs: Any) -> None:
        raise AssertionError("align never writes")

    # DATABASE_URL only: no migrator URL to write with
    settings = SimpleNamespace(database_url="x", amazon_marketplace_id="A21TJRUUN4KGV")
    monkeypatch.setattr(config, "get_settings", lambda: settings)
    monkeypatch.setattr(session, "platform_scope", scope)
    monkeypatch.setattr(session, "dispose_engine", dispose)
    monkeypatch.setattr(repository, "ProductTypeDefinitionRepository", Repo)
    monkeypatch.setattr(loads, "store_definition", refuse)
    monkeypatch.setattr(loads, "promote_definition", refuse)
    return held


def test_file_exits(capsys: pytest.CaptureFixture[str]) -> None:
    assert main([*ALIGN, "SHIRT", *_file("SHIRT.align.schema.json")]) == 0
    out = capsys.readouterr().out
    assert "templates align: SHIRT from a file: 1 template(s), 0 drift(s)" in out
    assert main([*ALIGN, "PANTS", *_file("PANTS.align.schema.json")]) == 1
    out = capsys.readouterr().out
    for line in (
        "jeans -> PANTS: 4 required, 3 drift(s)",
        "  seller_optional finish_type",
        "  unfed finish_type",
        "  unfed recommended_browse_nodes",
        "templates align: PANTS from a file: 3 template(s), 9 drift(s)",
    ):
        assert line in out.splitlines()
    assert "SECRET-ENUM-VALUE" not in out


def test_not_compared(tmp_path: Any, capsys: pytest.CaptureFixture[str]) -> None:
    bad = tmp_path / "bad.json"
    for body, why in (("[1]", "not a JSON schema"), ("{}", "requires no attribute")):
        bad.write_text(body, encoding="utf-8")
        assert main([*ALIGN, "SHIRT", "--from-file", str(bad)]) == 3
        assert why in capsys.readouterr().err
    assert main([*ALIGN, "SAREE", *_file("SHIRT.align.schema.json")]) == 3
    captured = capsys.readouterr()
    assert "no Amazon category template for SAREE" in captured.err and captured.out == ""
    assert main([*ALIGN, "SHIRT", "--from-file", str(tmp_path / "gone")]) == 2


def test_no_database(monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    import app.core.config as config

    monkeypatch.setattr(config, "get_settings", lambda: SimpleNamespace(database_url=None))
    assert main([*ALIGN, "SHIRT"]) == 3
    assert "DATABASE_URL is required" in capsys.readouterr().err


def test_database_failure_by_class_only(
    ci_env: dict[str, str], capsys: pytest.CaptureFixture[str]
) -> None:
    assert main([*ALIGN, "SHIRT"]) == 3
    err = capsys.readouterr().err
    assert err.startswith("templates align: could not compare (") and "@" not in err


def test_current_definition(store: Store, capsys: pytest.CaptureFixture[str]) -> None:
    digest = store.add("SHIRT.align.schema.json", "V1", current=True)
    assert main([*ALIGN, "SHIRT"]) == 0
    assert f"SHIRT version V1 digest {digest[:12]}: 1 template(s)" in capsys.readouterr().out
    assert store.keys == [
        {
            "marketplace_id": "A21TJRUUN4KGV",
            "product_type": "SHIRT",
            "requirements": "LISTING",
            "locale": "en_IN",
        }
    ]


def test_a_staged_version_is_read_by_name_and_stays_staged(
    store: Store, capsys: pytest.CaptureFixture[str]
) -> None:
    store.add("SHIRT.align.schema.json", "V1", current=False)
    assert main([*ALIGN, "SHIRT"]) == 3
    err = capsys.readouterr().err
    assert "no current definition for SHIRT" in err and "--version" in err and "--digest" in err
    assert main([*ALIGN, "SHIRT", "--version", "V1"]) == 0
    assert [current for _, current, _ in store.rows] == [False]
    assert main([*ALIGN, "SHIRT", "--version", "V2"]) == 3
    assert "no such stored version of SHIRT" in capsys.readouterr().err


def test_a_version_stored_twice_needs_the_digest(
    store: Store, capsys: pytest.CaptureFixture[str]
) -> None:
    clean = store.add("SHIRT.align.schema.json", "V1", current=False)
    drift = store.add("SHIRT.align.schema.json", "V1", current=False, required=["battery"])
    assert main([*ALIGN, "SHIRT", "--version", "V1"]) == 4
    assert "add --digest" in capsys.readouterr().err
    assert main([*ALIGN, "SHIRT", "--version", "V1", "--digest", clean[:12].upper()]) == 0
    assert main([*ALIGN, "SHIRT", "--version", "V1", "--digest", drift[:12]]) == 1
    assert "  unfed battery" in capsys.readouterr().out.splitlines()


@pytest.mark.parametrize(
    "extra", [["--digest", "abcd"], ["--version", "V1", *_file("SHIRT.align.schema.json")]]
)
def test_flag_pairs_refused(extra: list[str]) -> None:
    with pytest.raises(SystemExit) as caught:
        main([*ALIGN, "SHIRT", *extra])
    assert caught.value.code == 2


# ---- `templates check --version`: names, values and browse nodes before the promote ----

CHECK = ["templates", "check", "--product-type", "SHIRT"]


def test_check_reads_a_staged_version(store: Store, capsys: pytest.CaptureFixture[str]) -> None:
    clean = json.loads(ptd_fixture("SHIRT.schema.json"))
    node = {"items": {"properties": {"value": {"enum": ["123"], "enumNames": ["Shirts"]}}}}
    properties = {**clean["properties"], "recommended_browse_nodes": node}
    good = store.add("SHIRT.schema.json", "V1", current=False, properties=properties)
    assert main(CHECK) == 3  # nothing current
    capsys.readouterr()
    assert main([*CHECK, "--version", "V1", "--list-browse-nodes"]) == 0
    out = capsys.readouterr().out
    assert f"tshirts -> SHIRT: definition version V1 digest {good[:12]}, 0 drift(s)" in out
    assert "  browse node 123 Shirts" in out.splitlines()

    del properties["color"]
    drift = store.add("SHIRT.schema.json", "V1", current=False, properties=properties)
    assert main([*CHECK, "--version", "V1"]) == 4
    assert "add --digest" in capsys.readouterr().err
    assert main([*CHECK, "--version", "V1", "--digest", drift[:12]]) == 1
    assert "  unknown_attribute color" in capsys.readouterr().out
    assert main([*CHECK, "--version", "V2"]) == 3
    assert "no such stored version of SHIRT" in capsys.readouterr().err
    assert [current for _, current, _ in store.rows] == [False, False]


@pytest.mark.parametrize(
    "argv", [["--version", "V1"], ["--product-type", "SHIRT", "--digest", "abcd"]]
)
def test_check_flag_pairs_refused(argv: list[str]) -> None:
    with pytest.raises(SystemExit) as caught:
        main(["templates", "check", *argv])
    assert caught.value.code == 2
