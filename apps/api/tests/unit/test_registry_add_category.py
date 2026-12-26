"""W3C-10 (PLAN AC8): a new category is added as data only.

The fixture registry is today's file plus two synthetic rows (`tests/fixtures/registry/
two_more.json`): `shirts_x` on Amazon SHIRT, which is `unguarded`, and `testtype_x` on a new
Amazon type with no `send`, so it reads as `guarded`. The probe (`registry_probe.py`) runs in a
fresh interpreter on that file, with no Python edited, and every consumer, both generators and
the RuleSet renderer pick the two rows up. Today's 9 categories give byte for byte what the
golden pins.
"""

from __future__ import annotations

import copy
import json
import os
import subprocess
import sys
from functools import cache
from pathlib import Path
from typing import Any

from app.core import category_registry as cr
from tests.unit.registry_snapshot import GOLDEN
from tests.unit.test_registry_snapshot import TODAY, drift

API = Path(__file__).resolve().parents[2]
TWO_MORE = API / "tests" / "fixtures" / "registry" / "two_more.json"
NEW = ("shirts_x", "testtype_x")


def two_more() -> dict[str, Any]:
    """Today's shipped registry plus the fixture's types and rows."""
    data: dict[str, Any] = json.loads(cr.REGISTRY_PATH.read_text("utf-8"))
    extra = json.loads(TWO_MORE.read_text("utf-8"))
    data = copy.deepcopy(data)
    data["product_types"]["amazon"].update(extra["product_types"]["amazon"])
    data["categories"].extend(extra["categories"])
    return data


def run_probe(data: dict[str, Any], tmp: Path) -> dict[str, Any]:
    path = tmp / "registry.json"
    path.write_text(json.dumps(data, indent=2), encoding="utf-8")
    done = subprocess.run(
        [sys.executable, "-m", "tests.unit.registry_probe", str(path)],
        cwd=API,
        env=os.environ.copy(),
        capture_output=True,
        text=True,
        timeout=300,
        check=False,
    )
    assert done.returncode == 0, done.stderr[-4000:]
    out: dict[str, Any] = json.loads(done.stdout.strip().splitlines()[-1])
    return out


@cache
def _probe_two_more(tmp: str) -> dict[str, Any]:
    return run_probe(two_more(), Path(tmp))


def probed(tmp_path_factory: Any) -> dict[str, Any]:
    return _probe_two_more(str(tmp_path_factory.getbasetemp()))


def test_the_fixture_is_valid_and_adds_only_the_two_rows() -> None:
    reg = cr.parse(two_more())
    assert [r.slug for r in reg.categories] == [*TODAY, *NEW]
    for slug in NEW:
        row = cr.row(reg, slug)
        assert row is not None and not row.health_scored and row.rules_from == "tshirts"


def test_both_rows_reach_every_consumer(tmp_path_factory: Any) -> None:
    rows = probed(tmp_path_factory)["rows"]
    for slug, label in zip(NEW, ("Shirts X", "Test type X"), strict=True):
        got = rows[slug]
        assert got["label"] == label and got["group"] == "topwear", slug
        assert got["enabled_lamps_off"] and got["hsn"] == "6109", slug
        assert got["sku_code"] == {"shirts_x": "SHX", "testtype_x": "TTX"}[slug]
        assert got["package_range"] and got["size_profile"], slug
        assert got["amazon_extra_needs"] == ["gender"], slug
        for mp in ("amazon", "flipkart"):
            assert got[mp]["template"] is not None, (slug, mp)
            assert got[mp]["photo_checklist"] > 0, (slug, mp)
            assert got[mp]["needs"] == rows["tshirts"][mp]["needs"], (slug, mp)
        assert got["flipkart"]["type_name"] == "T-shirt"
    assert rows["shirts_x"]["amazon"]["type_name"] == "Shirt"
    assert rows["testtype_x"]["amazon"]["type_name"] == "Test type"


def test_the_generators_emit_templates_and_rule_sets(tmp_path_factory: Any) -> None:
    out = probed(tmp_path_factory)
    templates = {(mp, slug): (pt, v) for mp, slug, pt, v in out["templates"]}
    assert templates["amazon", "shirts_x"] == ("SHIRT", 1)
    assert templates["amazon", "testtype_x"] == ("TESTTYPE", 1)
    assert (
        templates["flipkart", "shirts_x"] == templates["flipkart", "testtype_x"] == ("t_shirt", 1)
    )
    sets = {tuple(s["key"]): s for s in out["rule_sets"]}
    for slug in NEW:
        for mp in ("amazon", "flipkart"):
            added = sets[mp, slug]
            assert added["required"] == sets[mp, "tshirts"]["required"], (mp, slug)
            assert not set(added["ids"]) & set(sets[mp, "tshirts"]["ids"])
    assert set(NEW) <= set(out["offers"])


def test_the_meta_checks_pass_on_the_probe_output(tmp_path_factory: Any) -> None:
    assert probed(tmp_path_factory)["meta"] == []


def test_send_state_follows_the_type(tmp_path_factory: Any) -> None:
    rows = probed(tmp_path_factory)["rows"]
    assert rows["shirts_x"]["send_state"] == "unguarded"
    assert not rows["shirts_x"]["ptd_required"]
    assert rows["testtype_x"]["send_state"] == "guarded"
    assert rows["testtype_x"]["ptd_required"] and rows["testtype_x"]["audience"]


def test_todays_categories_are_unchanged_under_the_fixture(tmp_path_factory: Any) -> None:
    """Every output the golden pins for today's 9 categories is the same with the two rows
    added; only the maps and lists that list every row grow, by the two new keys."""
    golden = json.loads(GOLDEN.read_text("utf-8"))
    snap = probed(tmp_path_factory)["snapshot"]
    moved = drift(golden, snap)
    allowed_growth = {
        "$.constants.catalog_categories.CATEGORY_LABELS keys",
        "$.constants.catalog_categories.CATEGORY_GROUPS keys",
        "$.constants.hsn_suggest.HSN_BY_CATEGORY keys",
        "$.constants.sku_help.CATEGORY_CODES keys",
        "$.constants.package_sense.RANGES keys",
        "$.constants.amazon.EXTRA_NEEDS keys",
        "$.constants.amazon.PRODUCT_TYPE_NAMES keys",
        "$.constants.amazon.AUDIENCE_PRODUCT_TYPES length",
        "$.constants.amazon.PTD_REQUIRED_PRODUCT_TYPES length",
        "$.generated.render_platform_templates()",
        "$.generated.templates length",
    }
    assert set(moved) <= allowed_growth, sorted(set(moved) - allowed_growth)
    for name in (
        "catalog_categories.CATEGORY_LABELS",
        "catalog_categories.CATEGORY_GROUPS",
        "hsn_suggest.HSN_BY_CATEGORY",
        "sku_help.CATEGORY_CODES",
        "package_sense.RANGES",
        "amazon.EXTRA_NEEDS",
        "amazon.PRODUCT_TYPE_NAMES",
    ):
        grown = snap["constants"][name]
        assert {k: grown[k] for k in golden["constants"][name]} == golden["constants"][name], name
    assert set(snap["constants"]["amazon.PTD_REQUIRED_PRODUCT_TYPES"]) == {
        *golden["constants"]["amazon.PTD_REQUIRED_PRODUCT_TYPES"],
        "TESTTYPE",
    }
    live = [t for t in snap["generated"]["templates"] if t[0].split(":")[1] in TODAY]
    assert live == golden["generated"]["templates"]


def test_guard_must_fail_a_changed_live_row_is_caught(tmp_path: Path) -> None:
    data = two_more()
    next(r for r in data["categories"] if r["slug"] == "jeans")["hsn"] = "6204"
    snap = run_probe(data, tmp_path)["snapshot"]
    golden = json.loads(GOLDEN.read_text("utf-8"))
    assert "$.per_slug.jeans.hsn.value" in drift(golden, snap)
