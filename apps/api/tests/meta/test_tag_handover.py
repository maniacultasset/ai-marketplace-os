"""W4-T01: the tag handover list (`docs/v2/TAG-HANDOVER.md`) names the shas the repo holds.

The pipeline shas are the ones `scripts/deploy/gcp/prod.env` pins and names for rollback, and a
schema tag that exists here points at the sha the list gives. The list creates no tag."""

from __future__ import annotations

import re
import subprocess
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[4]
DOC = REPO / "docs/v2/TAG-HANDOVER.md"
PROD_ENV = REPO / "scripts/deploy/gcp/prod.env"
PIPELINE_TAGS = (
    "v0.8.4",
    "v0.9.0",
    "v0.10.0",
    "v0.11.0",
    "v0.13.0",
    "v0.14.0",
    "v0.14.1",
    "v0.15.0",
    "v0.16.0",
    "v0.16.1",
    "v0.16.2",
)
SCHEMA_TAGS = ("schemas-v1.0.0", "schemas-v1.1.0", "schemas-v1.2.0", "schemas-v3.0.0")


def _rows(text: str) -> dict[str, list[str]]:
    rows: dict[str, list[str]] = {}
    for line in text.splitlines():
        if line.startswith("| `"):
            cells = [c.strip() for c in line.strip().strip("|").split("|")]
            rows[cells[0].strip("`")] = cells
    return rows


def _sha(cell: str) -> str | None:
    found = re.search(r"\b[0-9a-f]{40}\b", cell)
    return found.group(0) if found else None


def test_pipeline_shas_are_the_prod_env_shas() -> None:
    rows = _rows(DOC.read_text(encoding="utf-8"))
    env = PROD_ENV.read_text(encoding="utf-8")
    pinned = re.search(r"^PIPELINE_REF=([0-9a-f]{40})$", env, re.M)
    assert pinned
    for tag in PIPELINE_TAGS:
        sha = _sha(rows[tag][1])
        assert sha, tag
        assert sha in env, tag
    assert _sha(rows["v0.16.2"][1]) == pinned.group(1)  # the prod pin
    for tag in ("v0.9.0", "v0.10.0"):
        assert "Q36" in rows[tag][2] and rows[tag][3] == "done", tag  # pushed with the owner's OK


def test_pipeline_rows_name_each_version_next_to_its_sha_in_prod_env() -> None:
    rows = _rows(DOC.read_text(encoding="utf-8"))
    env = PROD_ENV.read_text(encoding="utf-8")
    for tag in ("v0.8.4", "v0.9.0", "v0.10.0", "v0.11.0", "v0.13.0"):
        sha = _sha(rows[tag][1])
        assert f"{tag} = {sha}" in env, tag  # each rollback line names the pair


@pytest.mark.parametrize("tag", SCHEMA_TAGS)
def test_schema_tag_rows_match_the_local_tags(tag: str) -> None:
    rows = _rows(DOC.read_text(encoding="utf-8"))
    sha = _sha(rows[tag][1])
    assert sha, tag
    got = subprocess.run(
        ["git", "-C", str(REPO), "rev-list", "-n", "1", tag],
        capture_output=True,
        text=True,
        check=False,
    )
    if got.returncode != 0:
        pytest.skip(f"{tag} is not fetched in this checkout")
    assert got.stdout.strip() == sha


def test_the_old_contract_versions_stay_untagged_and_3_0_0_is_final() -> None:
    rows = _rows(DOC.read_text(encoding="utf-8"))
    for tag in ("schemas-v2.0.0", "schemas-v2.1.0"):
        assert "candidate" in rows[tag][1] and "Not tagged" in rows[tag][2], tag
        assert rows[tag][3] == "Ashish", tag
    # Final since the owner's approval: the list and the CHANGELOG heading say the same.
    assert "Tagged" in rows["schemas-v3.0.0"][2] and "Final" in rows["schemas-v3.0.0"][2]
    assert rows["schemas-v3.0.0"][3] == "done"
    changelog = (REPO / "packages/schemas/CHANGELOG.md").read_text(encoding="utf-8")
    assert re.search(r"^## 3\.0\.0 \(\d{4}-\d{2}-\d{2}\)$", changelog, re.M)
