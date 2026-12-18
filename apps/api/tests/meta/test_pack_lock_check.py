"""W3C-13: scripts/ci/pack_lock_check.py, the add-only rule on the category pack lock
(run by `make contracts` against the base branch).

`load_index` only sees one side of a change: it passes when a pack file and its lock entry change
together. This check compares the lock with the base branch's copy, so a released version that is
removed, edited or un-released fails even when its lock entry was edited to match. Temp git repos,
no network.
"""

from __future__ import annotations

import json
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

SCRIPT = Path("scripts/ci/pack_lock_check.py")
LOCK = Path("apps/api/app/core/data/category_packs/category_packs.lock.json")
IDENT = [
    "-c",
    "user.name=t",
    "-c",
    "user.email=t@example.invalid",
    "-c",
    "core.hooksPath=/dev/null",
]
A = "a" * 64
B = "b" * 64


def _git(repo: Path, *args: str) -> None:
    subprocess.run(["git", *IDENT, *args], cwd=repo, check=True, capture_output=True)


def _lock(repo: Path, packs: dict[str, str]) -> None:
    path = repo / LOCK
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({"version": 1, "packs": packs}, indent=2) + "\n", "utf-8")


def _commit(repo: Path) -> None:
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "base")


@pytest.fixture
def repo(tmp_path: Path, repo_root: Path) -> Path:
    root = tmp_path / "repo"
    (root / SCRIPT.parent).mkdir(parents=True)
    shutil.copy(repo_root / SCRIPT, root / SCRIPT)
    _git(root, "init", "-q")
    _lock(root, {"tshirts.v1.json": A, "tshirts.v2.json": B})
    _commit(root)
    return root


def _run(repo: Path, base: str = "HEAD") -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, str(SCRIPT), base], cwd=repo, capture_output=True, text=True, check=False
    )


def test_an_unchanged_lock_passes(repo: Path) -> None:
    result = _run(repo)
    assert result.returncode == 0, result.stderr
    assert "pack lock: add-only against HEAD (2 released, 0 new)" in result.stdout


def test_a_new_entry_passes(repo: Path) -> None:
    _lock(repo, {"tshirts.v1.json": A, "tshirts.v2.json": B, "tshirts.v3.json": A})
    result = _run(repo)
    assert result.returncode == 0, result.stderr
    assert "(2 released, 1 new)" in result.stdout


def test_guard_must_fail_a_file_and_its_entry_removed_together(repo: Path) -> None:
    """Example 1: the pack file and its lock entry deleted in one commit."""
    _lock(repo, {"tshirts.v2.json": B})
    result = _run(repo)
    assert result.returncode == 1
    assert "released versions were removed from the lock: ['tshirts.v1.json']" in result.stderr


def test_guard_must_fail_a_release_unreleased_by_dropping_its_entry(repo: Path) -> None:
    """Example 2: set to draft and the entry dropped; the lock just loses the key."""
    _lock(repo, {"tshirts.v1.json": A})
    assert _run(repo).returncode == 1


def test_guard_must_fail_bytes_and_digest_changed_together(repo: Path) -> None:
    _lock(repo, {"tshirts.v1.json": B, "tshirts.v2.json": B})
    result = _run(repo)
    assert result.returncode == 1
    assert "released versions changed digest: ['tshirts.v1.json']" in result.stderr


def test_guard_must_fail_a_deleted_lock(repo: Path) -> None:
    (repo / LOCK).unlink()
    result = _run(repo)
    assert result.returncode == 1
    assert "was removed" in result.stderr


def test_guard_must_fail_an_unreadable_lock(repo: Path) -> None:
    (repo / LOCK).write_text("[", "utf-8")
    result = _run(repo)
    assert result.returncode == 1
    assert "is not a pack lock" in result.stderr


def test_a_base_without_the_lock_is_a_logged_pass(repo: Path) -> None:
    (repo / LOCK).unlink()
    _commit(repo)
    _lock(repo, {"tshirts.v1.json": A})
    result = _run(repo)
    assert result.returncode == 0, result.stderr
    assert "base has no pack lock, skipped" in result.stdout


def test_an_unknown_base_ref_is_an_error(repo: Path) -> None:
    result = _run(repo, "no-such-ref")
    assert result.returncode == 1
    assert "base ref no-such-ref not found" in result.stderr


def test_contracts_runs_the_pack_lock_check(repo_root: Path) -> None:
    text = (repo_root / "scripts/ci/contracts.sh").read_text("utf-8")
    line = '"$venv/bin/python" scripts/ci/pack_lock_check.py "${CONTRACTS_BASE_REF:-origin/main}"'
    assert line in text
    assert text.index(line) < text.index("scripts/ci/oasdiff_check.sh")


def test_the_lock_path_is_the_shipped_lock(repo_root: Path) -> None:
    assert (repo_root / LOCK).is_file()
    assert str(LOCK) in (repo_root / SCRIPT).read_text("utf-8")
