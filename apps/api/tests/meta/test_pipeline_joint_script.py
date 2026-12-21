"""W4-V04/V05 (v2-8 AC13, T20): `scripts/ci/pipeline_joint.sh` (`make pipeline-joint`), offline.

The candidate is a git copy of `packages/pipeline-stub` in `tmp_path`, renamed `mkos-pipeline`
(the name the Dockerfile's check wants), committed, its HEAD the sha (the local proof, PLAN
AC13). A real pipeline sha is a person's run (`make pipeline-joint SHA=... FROM=...`).

1. a sha that is short, upper-case, 41 characters or empty is exit 2, and no venv is made;
2. a checkout whose HEAD is another commit is exit 2; a dirty checkout is exit 2;
3. the renamed copy: exit 0, `mkos_pipeline` resolves inside the throwaway venv under `tmp_path`
   (never the stub), and each entry point is reported; 3b. the copy left named
   `mkos-pipeline-stub` is refused by the Dockerfile's distribution check;
4. the throwaway venv is gone after success and after failure.

Legs 3 and 4 build a venv from uv.lock with `uv sync --offline`; they are skipped, with the
reason, when the uv cache cannot serve it offline.
"""

from __future__ import annotations

import os
import re
import shutil
import subprocess
from pathlib import Path

import pytest

SCRIPT = "scripts/ci/pipeline_joint.sh"
GIT = ["git", "-c", "user.name=joint", "-c", "user.email=joint@example.invalid"]


def _env(tmp: Path) -> dict[str, str]:
    env = {k: v for k, v in os.environ.items() if k != "VIRTUAL_ENV"}
    env["TMPDIR"] = str(tmp)
    return env


def _run(repo_root: Path, tmp: Path, *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [str(repo_root / SCRIPT), *args],
        cwd=repo_root,
        capture_output=True,
        text=True,
        env=_env(tmp),
        timeout=600,
        check=False,
    )


def _candidate(repo_root: Path, where: Path, name: str) -> tuple[Path, str]:
    """A committed copy of the stub with its distribution named `name`; (path, its HEAD)."""
    shutil.copytree(
        repo_root / "packages/pipeline-stub",
        where,
        ignore=shutil.ignore_patterns("__pycache__", "*.pyc"),
    )
    project = where / "pyproject.toml"
    text = project.read_text(encoding="utf-8")
    text = text.replace('name = "mkos-pipeline-stub"', f'name = "{name}"')
    # outside the workspace, as the real pipeline repo is
    text = re.sub(r"\[tool\.uv\.sources\]\nmkos-schemas = \{ workspace = true \}\n\n", "", text)
    project.write_text(text, encoding="utf-8")
    subprocess.run([*GIT, "init", "-q", str(where)], check=True)
    subprocess.run([*GIT, "-C", str(where), "add", "-A"], check=True)
    subprocess.run([*GIT, "-C", str(where), "commit", "-q", "-m", "candidate"], check=True)
    head = subprocess.run(
        ["git", "-C", str(where), "rev-parse", "HEAD"],
        capture_output=True,
        text=True,
        check=True,
    ).stdout.strip()
    return where, head


def _venvs(tmp: Path) -> list[Path]:
    return sorted(tmp.glob("mkos-pipeline-joint.*"))


def _skip_if_offline_cache_misses(result: subprocess.CompletedProcess[str]) -> None:
    text = (result.stdout + result.stderr).lower()
    if result.returncode != 0 and ("offline" in text or "network connectivity" in text):
        pytest.skip("uv cannot build the venv offline from the cache here")


@pytest.mark.parametrize("sha", ["abc123", "A" * 40, "a" * 41, ""])
def test_a_bad_sha_is_refused_before_a_venv(repo_root: Path, tmp_path: Path, sha: str) -> None:
    checkout, _ = _candidate(repo_root, tmp_path / "cand", "mkos-pipeline")
    result = _run(repo_root, tmp_path, sha, "--from", str(checkout))
    assert result.returncode == 2, result.stderr
    if sha:
        assert "40 lower-case hex" in result.stderr, result.stderr
    assert _venvs(tmp_path) == []


def test_usage_is_refused(repo_root: Path, tmp_path: Path) -> None:
    for args in ([], ["a" * 40], ["a" * 40, "--from"], ["a" * 40, "--to", str(tmp_path)]):
        assert _run(repo_root, tmp_path, *args).returncode == 2, args
    assert _venvs(tmp_path) == []


def test_another_head_or_a_dirty_checkout_is_refused(repo_root: Path, tmp_path: Path) -> None:
    checkout, head = _candidate(repo_root, tmp_path / "cand", "mkos-pipeline")
    other = "0" * 40 if head != "0" * 40 else "1" * 40
    result = _run(repo_root, tmp_path, other, "--from", str(checkout))
    assert result.returncode == 2 and "HEAD" in result.stderr, result.stderr
    (checkout / "README.md").write_text("dirty\n", encoding="utf-8")
    result = _run(repo_root, tmp_path, head, "--from", str(checkout))
    assert result.returncode == 2 and "uncommitted" in result.stderr, result.stderr
    assert _venvs(tmp_path) == []


def test_a_relative_from_is_read_from_the_callers_directory(
    repo_root: Path, tmp_path: Path
) -> None:
    """W4-D1 review: the script moves to the repo root, so a relative --from must be resolved
    first. Called from tmp_path with `cand` and a wrong sha: the HEAD refusal names the copy's own
    HEAD (it found the checkout), not "no checkout"."""
    _, head = _candidate(repo_root, tmp_path / "cand", "mkos-pipeline")
    other = "0" * 40 if head != "0" * 40 else "1" * 40
    result = subprocess.run(
        [str(repo_root / SCRIPT), other, "--from", "cand"],
        cwd=tmp_path,
        capture_output=True,
        text=True,
        env=_env(tmp_path),
        timeout=60,
        check=False,
    )
    assert result.returncode == 2, result.stderr
    assert f"HEAD is {head}" in result.stderr, result.stderr
    assert _venvs(tmp_path) == []


def test_a_renamed_copy_of_the_stub_passes_and_resolves_in_the_venv(
    repo_root: Path, tmp_path: Path
) -> None:
    checkout, head = _candidate(repo_root, tmp_path / "cand", "mkos-pipeline")
    result = _run(repo_root, tmp_path, head, "--from", str(checkout))
    _skip_if_offline_cache_misses(result)
    assert result.returncode == 0, result.stdout + result.stderr
    resolved = re.search(r"^pipeline_joint: mkos_pipeline resolves to (\S+)$", result.stdout, re.M)
    assert resolved, result.stdout
    path = Path(resolved.group(1))
    assert path.is_relative_to(tmp_path.resolve()), path
    assert "pipeline-stub" not in path.parts, path
    for name in ("evaluate_listing (V2) present", "propose_fix (V2) present"):
        assert f"pipeline_joint: {name}" in result.stdout, name
    assert f"pipeline_joint: OK ({head})" in result.stdout
    assert _venvs(tmp_path) == []


def test_a_copy_still_named_the_stub_is_refused(repo_root: Path, tmp_path: Path) -> None:
    checkout, head = _candidate(repo_root, tmp_path / "cand", "mkos-pipeline-stub")
    result = _run(repo_root, tmp_path, head, "--from", str(checkout))
    _skip_if_offline_cache_misses(result)
    assert result.returncode != 0
    assert "mkos-pipeline check failed" in result.stderr, result.stderr
    assert _venvs(tmp_path) == []


def test_make_target_calls_the_script(repo_root: Path) -> None:
    makefile = (repo_root / "Makefile").read_text(encoding="utf-8")
    assert (
        '.PHONY: pipeline-joint\npipeline-joint:\n\tscripts/ci/pipeline_joint.sh "$(SHA)" '
        '--from "$(FROM)"'
    ) in makefile
    text = (repo_root / SCRIPT).read_text(encoding="utf-8")
    # as apps/api/Dockerfile: the stub out, the checkout in with --no-deps and the constraints
    assert "uv pip uninstall --python" in text and "mkos-pipeline-stub" in text
    assert "--no-deps" in text and "--build-constraints build-constraints.txt" in text
    assert "--offline" in text and "uv sync --frozen" in text
    assert "trap cleanup EXIT" in text
