"""The acceptance run's product CSV (scripts/e2e/acceptance.sh), checked without a stack.

Nightly red since 19 Nov: the T-shirt style row had no neckline, so Amazon `style` (#218) had no
seller value and the Rules Engine blocked the listing on attributes.style. This guards the CSV
the script writes: its header passes the import header check, every row has the header's width,
and the style row's neckline resolves `style` for the tshirts template.
"""

from __future__ import annotations

import re
from pathlib import Path

SCRIPT = "scripts/e2e/acceptance.sh"


def _rows(repo_root: Path) -> tuple[list[str], list[list[str]]]:
    text = (repo_root / SCRIPT).read_text(encoding="utf-8")
    block = text.split('} >"$work/products.csv"')[0].rsplit("\n{\n", 1)[1]
    lines = re.findall(r'^\s*echo "([^"]*)"$', block, re.MULTILINE)
    header, *rows = (line.split(",") for line in lines)
    return header, rows


def test_acceptance_csv_header_passes_the_import_check(repo_root: Path) -> None:
    from app.services.imports.headers import check_header

    header, rows = _rows(repo_root)
    assert check_header(header) == []
    assert "neckline" in header
    assert len(rows) == 2  # the style row, then the per-size variant row
    for row in rows:
        assert len(row) == len(header), row


def test_acceptance_style_row_resolves_amazon_style(repo_root: Path) -> None:
    from app.services.seller_facts import style_value
    from tests.unit.test_amazon_style import facts, template

    header, rows = _rows(repo_root)
    style = dict(zip(header, rows[0], strict=True))
    assert style["parent_style_id"] == "" and style["category"] == "tshirts"
    neckline = style["neckline"]
    assert neckline, "the T-shirt style row needs a neckline: Amazon `style` comes from it"
    resolved = style_value(facts(neckline=neckline, fabric_type="Cotton"), template("tshirts"))
    assert resolved is not None and resolved[1] == "neckline"
