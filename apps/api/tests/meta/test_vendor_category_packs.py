"""W3C-13: scripts/ci/vendor_category_packs.py, which copies the engine's released packs into the
backend with their lock.

`tests/fixtures/category_packs_engine/` is that command's output for the engine's packs of
23 Dec 2026 (mkos-pipeline 03400ad0, not a release). It proves the mechanism on real packs and is
never read by the app. The engine side here is a temp git repo in the engine's layout, built from
those files, whose own `__init__` files raise: the command must import the packs alone.
"""

from __future__ import annotations

import json
import shutil
import subprocess
import sys
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest
from app.services.category_pack_index import LOCK_NAME, PackLockError, load_index
from app.services.category_packs import released_categories

SCRIPT = Path("scripts/ci/vendor_category_packs.py")
FIXTURE = Path(__file__).resolve().parents[1] / "fixtures" / "category_packs_engine"
NAMES = sorted(p.name for p in FIXTURE.glob("*.v*.json"))
KNOWLEDGE = Path("src/mkos_pipeline/health/knowledge")
IDENT = ["-c", "user.name=t", "-c", "user.email=t@example.invalid"]
IDENT += ["-c", "core.hooksPath=/dev/null"]


class Engine:
    """A git repo that holds packs the way the engine does."""

    def __init__(self, root: Path) -> None:
        self.root = root
        (root / KNOWLEDGE).mkdir(parents=True)
        for folder in (KNOWLEDGE, KNOWLEDGE.parent, KNOWLEDGE.parent.parent):
            (root / folder / "__init__.py").write_text("raise RuntimeError('not the packs')\n")
        self._git("init", "-q")

    def _git(self, *args: str) -> str:
        done = subprocess.run(
            ["git", *IDENT, *args], cwd=self.root, check=True, capture_output=True, text=True
        )
        return done.stdout.strip()

    def store(self, packs: list[dict[str, Any]]) -> None:
        lines = []
        for number, pack in enumerate(packs):
            module = f"pack_{number}"
            (self.root / KNOWLEDGE / f"{module}.py").write_text(f"PACK = {pack!r}\n", "utf-8")
            lines.append(f"from mkos_pipeline.health.knowledge import {module}")
        names = ", ".join(f"pack_{n}.PACK" for n in range(len(packs)))
        lines.append(f"RAW_PACKS = ({names},)")
        (self.root / KNOWLEDGE / "registry.py").write_text("\n".join(lines) + "\n", "utf-8")

    def commit(self, packs: list[dict[str, Any]]) -> str:
        self.store(packs)
        self._git("add", "-A")
        self._git("commit", "-q", "--allow-empty", "-m", "packs")
        return self._git("rev-parse", "HEAD")


@pytest.fixture
def engine(tmp_path: Path) -> Engine:
    return Engine(tmp_path / "engine")


@pytest.fixture
def out(tmp_path: Path) -> Path:
    return tmp_path / "out"


def packs() -> list[dict[str, Any]]:
    return [json.loads((FIXTURE / name).read_text("utf-8")) for name in NAMES]


def run(
    repo_root: Path, engine: Engine, ref: str, out: Path, *more: str
) -> subprocess.CompletedProcess[str]:
    args = ["--engine", str(engine.root), "--ref", ref, "--out", str(out), *more]
    return subprocess.run(
        [sys.executable, str(repo_root / SCRIPT), *args],
        capture_output=True,
        text=True,
        check=False,
    )


def content(folder: Path) -> dict[str, bytes]:
    return {p.name: p.read_bytes() for p in folder.iterdir()} if folder.is_dir() else {}


# ---- the vendored files against their lock ----


def test_the_engines_current_packs_load_with_their_lock() -> None:
    index = load_index(FIXTURE)
    assert len(NAMES) == 7
    assert released_categories(index, datetime(2026, 12, 23, tzinfo=UTC)) == {
        name.split(".")[0] for name in NAMES
    }


@pytest.mark.parametrize("name", NAMES)
def test_guard_must_fail_a_vendored_file_that_differs_from_the_lock(
    tmp_path: Path, name: str
) -> None:
    copy = Path(shutil.copytree(FIXTURE, tmp_path / "copy"))
    (copy / name).write_bytes((copy / name).read_bytes() + b"\n")
    with pytest.raises(PackLockError, match=f"{name} changed after release"):
        load_index(copy)


def test_guard_must_fail_a_lock_that_differs_from_the_vendored_file(tmp_path: Path) -> None:
    copy = Path(shutil.copytree(FIXTURE, tmp_path / "copy"))
    lock = json.loads((copy / LOCK_NAME).read_text("utf-8"))
    lock["packs"][NAMES[0]] = "0" * 64
    (copy / LOCK_NAME).write_text(json.dumps(lock), "utf-8")
    with pytest.raises(PackLockError, match=f"{NAMES[0]} changed after release"):
        load_index(copy)


# ---- the command ----


def test_the_command_writes_the_files_and_the_lock(
    repo_root: Path, engine: Engine, out: Path
) -> None:
    ref = engine.commit(packs())
    result = run(repo_root, engine, ref, out)
    assert result.returncode == 0, result.stderr
    assert f"7 added, 0 kept, from {ref}" in result.stdout
    assert content(out) == content(FIXTURE)
    again = run(repo_root, engine, ref, out)
    assert "0 added, 7 kept" in again.stdout and content(out) == content(FIXTURE)
    checked = run(repo_root, engine, ref, out, "--check")
    assert checked.returncode == 0, checked.stderr


def test_check_writes_nothing_and_names_what_is_missing(
    repo_root: Path, engine: Engine, out: Path
) -> None:
    result = run(repo_root, engine, engine.commit(packs()), out, "--check")
    assert result.returncode == 1 and NAMES[0] in result.stderr
    assert content(out) == {}


def test_the_packs_are_the_commits_not_the_working_files(
    repo_root: Path, engine: Engine, out: Path
) -> None:
    ref = engine.commit(packs())
    engine.store([{**pack, "name": "Edited"} for pack in packs()])
    assert run(repo_root, engine, ref, out).returncode == 0
    assert content(out) == content(FIXTURE)


def test_a_draft_is_not_vendored_and_a_new_version_is_added(
    repo_root: Path, engine: Engine, out: Path
) -> None:
    first = packs()
    draft = {**first[0], "version": 2, "status": "draft"}
    assert run(repo_root, engine, engine.commit([*first, draft]), out).returncode == 0
    assert content(out) == content(FIXTURE)
    released = {**draft, "status": "released"}
    result = run(repo_root, engine, engine.commit([*first, released]), out)
    assert "1 added, 7 kept" in result.stdout, result.stderr
    assert set(content(out)) - set(content(FIXTURE)) == {f"{first[0]['category']}.v2.json"}


def test_guard_must_fail_a_changed_or_dropped_release(
    repo_root: Path, engine: Engine, out: Path
) -> None:
    first = packs()
    assert run(repo_root, engine, engine.commit(first), out).returncode == 0
    changed = run(repo_root, engine, engine.commit([{**first[0], "name": "X"}, *first[1:]]), out)
    assert changed.returncode == 1 and "changed after its release" in changed.stderr
    dropped = run(repo_root, engine, engine.commit(first[1:]), out)
    assert dropped.returncode == 1 and "does not carry released versions" in dropped.stderr
    assert content(out) == content(FIXTURE)


def test_guard_must_fail_a_pack_the_backend_cannot_read(
    repo_root: Path, engine: Engine, out: Path
) -> None:
    ref = engine.commit([*packs()[1:], {**packs()[0], "new_field": 1}])
    result = run(repo_root, engine, ref, out)
    assert result.returncode == 1 and "does not fit this backend's CategoryPack" in result.stderr
    assert content(out) == {}


def test_guard_must_fail_a_ref_that_is_not_a_full_sha(
    repo_root: Path, engine: Engine, out: Path
) -> None:
    ref = engine.commit(packs())
    for bad in ("HEAD", ref[:12]):
        result = run(repo_root, engine, bad, out)
        assert result.returncode == 1 and "full 40-character" in result.stderr
    assert run(repo_root, engine, "0" * 40, out).returncode == 1
    assert content(out) == {}
