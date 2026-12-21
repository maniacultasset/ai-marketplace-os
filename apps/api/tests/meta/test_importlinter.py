"""S14b T2 (AC 4): the pipeline import contracts exist in `.importlinter`."""

from __future__ import annotations

import configparser
from pathlib import Path


def test_pipeline_contracts_present(repo_root: Path) -> None:
    parser = configparser.ConfigParser()
    parser.read(repo_root / ".importlinter", encoding="utf-8")
    roots = parser["importlinter"]["root_packages"].split()
    assert "mkos_pipeline" in roots
    pure = parser["importlinter:contract:pipeline-never-imports-app"]
    assert pure["type"] == "forbidden"
    assert pure["source_modules"].split() == ["mkos_pipeline"]
    assert {"app", "sqlalchemy", "fastapi", "starlette", "psycopg", "procrastinate"} <= set(
        pure["forbidden_modules"].split()
    )
    only = parser["importlinter:contract:only-workers-import-pipeline"]
    assert only["forbidden_modules"].split() == ["mkos_pipeline"]
    sources = set(only["source_modules"].split())
    assert {"app.api", "app.services", "app.repositories", "app.adapters", "app.core"} <= sources
    assert {"app.db", "app.main", "app.cli"} <= sources
    assert "app.workers" not in sources


def test_admin_contract_present(repo_root: Path) -> None:
    parser = configparser.ConfigParser()
    parser.read(repo_root / ".importlinter", encoding="utf-8")
    admin = parser["importlinter:contract:only-main-imports-admin"]
    assert admin["forbidden_modules"].split() == ["app.admin"]
    sources = set(admin["source_modules"].split())
    assert "app.main" not in sources
    assert {"app.api", "app.services", "app.repositories", "app.workers", "app.core"} <= sources
    assert (
        "app.admin"
        in parser["importlinter:contract:only-workers-import-pipeline"]["source_modules"].split()
    )


def test_mfa_contract_present(repo_root: Path) -> None:
    """DPP-1 AC9: only `app.services.mfa` imports the MFA secret unseal."""
    parser = configparser.ConfigParser()
    parser.read(repo_root / ".importlinter", encoding="utf-8")
    mfa = parser["importlinter:contract:mfa-secret-unseal-only-in-mfa-service"]
    assert mfa["type"] == "forbidden"
    assert mfa["forbidden_modules"].split() == ["app.adapters.mfa_secrets"]
    sources = set(mfa["source_modules"].split())
    assert {
        "app.api",
        "app.services",
        "app.repositories",
        "app.cli",
        "app.core",
        "app.db",
        "app.main",
        "app.workers",
        "app.admin",
    } == sources
    assert [line.strip() for line in mfa["ignore_imports"].strip().splitlines()] == [
        "app.services.mfa -> app.adapters.mfa_secrets"
    ]
    assert "allow_indirect_imports" not in mfa


def test_probe_import_from_api_fails(repo_root: Path) -> None:
    """DPP-1 AC9: a router importing the MFA unseal turns `lint-imports` red."""
    import os
    import subprocess

    probe = repo_root / "apps/api/app/api/_probe_mfa.py"
    probe.write_text("import app.adapters.mfa_secrets  # noqa: F401\n", encoding="utf-8")
    try:
        result = subprocess.run(
            ["uv", "run", "--frozen", "lint-imports", "--config", ".importlinter"],
            cwd=repo_root,
            env={**os.environ, "PYTHONPATH": str(repo_root / "apps/api")},
            capture_output=True,
            text=True,
            timeout=300,
            check=False,
        )
    finally:
        probe.unlink()
    assert result.returncode != 0
    assert "mfa_secrets" in result.stdout + result.stderr


def test_listing_health_pure_contract_present(repo_root: Path) -> None:
    """v2-1 T31 (AC12): listing health never imports a marketplace client or adapter, the fake,
    a worker or the pipeline. W3C-12: the category pack version rules are held to it too."""
    parser = configparser.ConfigParser()
    parser.read(repo_root / ".importlinter", encoding="utf-8")
    pure = parser["importlinter:contract:listing-health-pure"]
    assert pure["type"] == "forbidden"
    assert pure["source_modules"].split() == [
        "app.services.listing_health",
        "app.services.category_packs",
    ]
    assert {
        "app.adapters.amazon.client",
        "app.adapters.amazon.adapter",
        "app.adapters.flipkart.client",
        "app.adapters.flipkart.adapter",
        "app.adapters.fake",
        "app.workers",
        "mkos_pipeline",
    } <= set(pure["forbidden_modules"].split())


def test_profit_import_contracts_present(repo_root: Path) -> None:
    """W4-P4 PROFIT-15: money imports no DB, web or worker module, even indirectly; the profit
    check and the fee-table service import no sqlalchemy or app.db directly."""
    parser = configparser.ConfigParser()
    parser.read(repo_root / ".importlinter", encoding="utf-8")
    money = parser["importlinter:contract:money-is-pure"]
    assert money["type"] == "forbidden"
    assert money["source_modules"].split() == ["app.services.market_data.money"]
    assert {"app.db", "app.repositories", "sqlalchemy", "psycopg", "app.api"} <= set(
        money["forbidden_modules"].split()
    )
    assert "allow_indirect_imports" not in money
    profit = parser["importlinter:contract:profit-imports-no-db"]
    assert profit["type"] == "forbidden"
    assert set(profit["source_modules"].split()) == {
        "app.services.market_data.profit_check",
        "app.services.market_data.fee_tables",
    }
    assert {"sqlalchemy", "app.db"} <= set(profit["forbidden_modules"].split())
