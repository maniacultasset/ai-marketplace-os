#!/usr/bin/env python3
"""Golden fixture checks for the contracts gate (stdlib + mkos_schemas only)."""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

from mkos_schemas.export import MODELS
from mkos_schemas.images import ImageReport


def is_seed_fixture(path: Path) -> bool:
    """`<name>.seed.json` is seed data validated by its own tests (S9 D10), not a golden fixture."""
    return path.stem.endswith(".seed") and path.stem != ".seed"


def _fail(reason: str) -> int:
    print(f"contracts_check: {reason}", file=sys.stderr)
    return 1


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="contracts_check")
    parser.add_argument("--fixtures", required=True, type=Path)
    args = parser.parse_args(argv)
    fixtures_dir = args.fixtures
    if not fixtures_dir.is_dir():
        return _fail("no golden fixtures")
    paths = sorted(p for p in fixtures_dir.glob("*.json") if not is_seed_fixture(p))
    if not paths:
        return _fail("no golden fixtures")
    by_stem = {p.stem: p for p in paths}
    for model in MODELS:
        name = model.__name__
        path = by_stem.get(name)
        if path is None:
            return _fail(f"missing golden fixture: {name}")
    # `<Model>.<variant>.json` is a second golden fixture of an exported model (3.0.0).
    by_name = {m.__name__: m for m in MODELS}
    for path in paths:
        if path.stem.split(".")[0] not in by_name:
            return _fail(f"orphan fixture: {path.name}")
    for path in paths:
        model = by_name[path.stem.split(".")[0]]
        raw = json.loads(path.read_text(encoding="utf-8"))
        try:
            obj = model.model_validate(raw)
        except Exception:
            return _fail(f"invalid fixture: {path.stem}")
        dumped = obj.model_dump(by_alias=True, mode="json")
        if dumped != raw:
            return _fail(f"round-trip changed: {path.stem}")
    # AC 3: the serialization schema and a plain model_dump() (no by_alias) both say `pass`.
    props = ImageReport.model_json_schema(mode="serialization").get("properties", {})
    if "pass_" in props or "pass" not in props:
        return _fail("pass_ emitted")
    dumped = ImageReport.model_validate(
        {
            "image_id": "11111111-1111-1111-1111-111111111111",
            "marketplace": "amazon",
            "slot": "main",
            "pass": True,
            "processed_at": "2026-01-01T00:00:00Z",
        }
    ).model_dump(mode="json")
    if "pass_" in dumped or "pass" not in dumped:
        return _fail("pass_ emitted")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
