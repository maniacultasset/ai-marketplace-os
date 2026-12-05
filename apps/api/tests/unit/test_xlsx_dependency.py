"""v2-2 T1 (AC18; D8; approval A1 as amended by the reader switch, VD answer 19): openpyxl is a
dev-only dependency that writes and cross-checks XLSX test fixtures, never imported under
`apps/api/app`; defusedxml stays an exact direct pin. Both are locked at their pins."""

from __future__ import annotations

import ast
import configparser
import tomllib
from collections.abc import Callable

import pytest
from tests.conftest import REPO_ROOT

APP = REPO_ROOT / "apps/api/app"


def _exact(requirements: list[str]) -> dict[str, str]:
    pins: dict[str, str] = {}
    for requirement in requirements:
        name, sep, version = requirement.partition("==")
        if sep:
            pins[name.strip()] = version.strip()
    return pins


def _api_requirements() -> list[str]:
    project = tomllib.loads((REPO_ROOT / "apps/api/pyproject.toml").read_text(encoding="utf-8"))
    return list(project["project"]["dependencies"])


def _dev_requirements() -> list[str]:
    root = tomllib.loads((REPO_ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    return list(root["dependency-groups"]["dev"])


def _locked(name: str) -> list[str]:
    lock = tomllib.loads((REPO_ROOT / "uv.lock").read_text(encoding="utf-8"))
    return [p["version"] for p in lock["package"] if p["name"] == name]


def test_openpyxl_is_a_dev_dependency_only() -> None:
    assert "openpyxl" in _exact(_dev_requirements())
    assert not any(r.startswith("openpyxl") for r in _api_requirements())


def test_defusedxml_is_a_direct_api_pin() -> None:
    assert _exact(_api_requirements()).get("defusedxml") == "0.7.1"


@pytest.mark.parametrize(
    ("name", "requirements"),
    [("openpyxl", _dev_requirements), ("defusedxml", _api_requirements)],
)
def test_lock_matches_exact_pin(name: str, requirements: Callable[[], list[str]]) -> None:
    assert _locked(name) == [_exact(requirements())[name]]


def test_et_xmlfile_is_locked_as_openpyxl_dependency() -> None:
    lock = tomllib.loads((REPO_ROOT / "uv.lock").read_text(encoding="utf-8"))
    openpyxl = next(p for p in lock["package"] if p["name"] == "openpyxl")
    assert [d["name"] for d in openpyxl["dependencies"]] == ["et-xmlfile"]
    api = next(p for p in lock["package"] if p["name"] == "mkos-api")
    assert "openpyxl" not in {d["name"] for d in api["dependencies"]}


def test_import_contract_keeps_openpyxl_out_of_the_app() -> None:
    parser = configparser.ConfigParser()
    parser.read(REPO_ROOT / ".importlinter", encoding="utf-8")
    contract = parser["importlinter:contract:openpyxl-test-only"]
    assert contract["type"] == "forbidden"
    assert "app" in contract["source_modules"].split()
    assert {"openpyxl", "et_xmlfile"} <= set(contract["forbidden_modules"].split())
    assert "ignore_imports" not in contract


def _imported_roots(source: str) -> set[str]:
    roots: set[str] = set()
    for node in ast.walk(ast.parse(source)):
        if isinstance(node, ast.Import):
            roots |= {alias.name.split(".")[0] for alias in node.names}
        elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
            roots.add(node.module.split(".")[0])
    return roots


def test_no_app_module_imports_openpyxl() -> None:
    # the same rule as the import contract, also catching an import inside a function body
    offenders = [
        path.relative_to(REPO_ROOT).as_posix()
        for path in sorted(APP.rglob("*.py"))
        if _imported_roots(path.read_text(encoding="utf-8")) & {"openpyxl", "et_xmlfile"}
    ]
    assert offenders == []


def test_import_scan_sees_a_nested_import() -> None:
    # guard-must-fail for the scan above: an import inside a function is found
    assert "openpyxl" in _imported_roots("def f():\n    import openpyxl.reader\n")
    assert "openpyxl" in _imported_roots("def f():\n    from openpyxl import load_workbook\n")
