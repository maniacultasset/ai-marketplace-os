"""W3C-17: the runtime support levels (`app/core/support_levels.py`): the shipped file loads
(its parity with the launch matrix is `tests/meta/test_launch_matrix.py`), and a bad file is
refused, one rule per case."""

from __future__ import annotations

import copy
import json
from pathlib import Path
from typing import Any

import pytest
from app.core import support_levels as sl

SHIPPED: dict[str, Any] = json.loads(sl.SUPPORT_LEVELS_PATH.read_text(encoding="utf-8"))


def _bad(mutate: Any) -> dict[str, Any]:
    data = copy.deepcopy(SHIPPED)
    mutate(data)
    return data


def test_the_shipped_table_loads() -> None:
    table = sl.support_levels()
    assert len(table.categories) == 16
    tshirts = sl.cell(table, "tshirts")
    assert tshirts is not None and tshirts.availability == "draft"
    assert tshirts.support["amazon"] == "api_validated"
    assert sl.cell(table, "home_decor_lamps") is None  # lamps is not in the launch matrix
    assert sl.cell(table, None) is None and sl.cell(table, "") is None


def test_the_table_is_read_only() -> None:
    tshirts = sl.cell(sl.support_levels(), "tshirts")
    assert tshirts is not None
    with pytest.raises(TypeError):
        tshirts.support["amazon"] = "live_tested"  # type: ignore[index]


@pytest.mark.parametrize(
    ("mutate", "message"),
    [
        (lambda d: d["categories"][0].update(availability="released"), "availability"),
        (lambda d: d["categories"][0]["support"].update(amazon="tested"), "support"),
        (lambda d: d["categories"][0]["support"].pop("nykaa"), "support must name"),
        (
            lambda d: d["categories"][0].update(
                support=dict(reversed(list(d["categories"][0]["support"].items())))
            ),
            "in that order",
        ),
        (lambda d: d.update(marketplaces=["amazon"]), "marketplaces must be"),
        (lambda d: d["categories"].append(copy.deepcopy(d["categories"][0])), "ids repeat"),
        (lambda d: d["categories"][0].update(id="T-shirts"), "must match"),
        (lambda d: d["categories"][0].update(note="x"), "Extra inputs"),
        (lambda d: d.update(categories=[]), "at least 1"),
    ],
)
def test_guard_must_fail_a_bad_table(mutate: Any, message: str) -> None:
    with pytest.raises(ValueError, match=message):
        sl.parse(_bad(mutate))


@pytest.mark.parametrize(
    ("text", "message"),
    [
        ('{"version": 1, "version": 1}', "repeated key"),
        ('{"version": NaN}', "NaN is not allowed"),
    ],
)
def test_guard_must_fail_a_bad_file(tmp_path: Path, text: str, message: str) -> None:
    path = tmp_path / "support_levels.json"
    path.write_text(text, encoding="utf-8")
    with pytest.raises(ValueError, match=message):
        sl.load_file(path)
