"""v2-2 T1 (AC18; D8, B11): the XLSX dependencies are pinned exactly, locked at those pins, and
openpyxl runs with its defusedxml hardening on."""

from __future__ import annotations

import importlib
import tomllib

import pytest
from pytest_socket import SocketBlockedError
from tests.conftest import REPO_ROOT

PINNED = ("openpyxl", "defusedxml")


def _pins() -> dict[str, str]:
    project = tomllib.loads((REPO_ROOT / "apps/api/pyproject.toml").read_text(encoding="utf-8"))
    pins: dict[str, str] = {}
    for requirement in project["project"]["dependencies"]:
        name, sep, version = requirement.partition("==")
        if sep and name in PINNED:
            pins[name] = version
    return pins


def test_openpyxl_uses_defusedxml() -> None:
    xml = importlib.import_module("openpyxl.xml")
    assert xml.DEFUSEDXML is True


def test_import_opens_no_socket() -> None:
    # pytest-socket is on (`--disable-socket`): any socket opened while importing fails here.
    import socket

    with pytest.warns(UserWarning, match="socket"), pytest.raises(SocketBlockedError):
        socket.socket()
    importlib.reload(importlib.import_module("openpyxl"))


@pytest.mark.parametrize("name", PINNED)
def test_lock_matches_exact_pin(name: str) -> None:
    pins = _pins()
    assert name in pins, f"{name} must be pinned with == in apps/api/pyproject.toml"
    lock = tomllib.loads((REPO_ROOT / "uv.lock").read_text(encoding="utf-8"))
    versions = [p["version"] for p in lock["package"] if p["name"] == name]
    assert versions == [pins[name]]


def test_et_xmlfile_is_locked_as_openpyxl_dependency() -> None:
    lock = tomllib.loads((REPO_ROOT / "uv.lock").read_text(encoding="utf-8"))
    openpyxl = next(p for p in lock["package"] if p["name"] == "openpyxl")
    assert [d["name"] for d in openpyxl["dependencies"]] == ["et-xmlfile"]
