"""W3C-07 coverage: the Amazon definition guard through its real build path (a test helper).

`registry_snapshot` pins `PTD_REQUIRED_PRODUCT_TYPES` and `AUDIENCE_PRODUCT_TYPES` as sets. This
pins what their callers do with them, for every Amazon template, with no stored definition, its
own stored definition and another type's: the local check (`check`, `preview`), the repair read
(`build(schema=False)`), the update and dry-run build (`definition_guard=True`), and the
adapter's `create_listing`, `update_listing` and `preview_remote` over the fake marketplace. It
also pins which items send the audience attributes and the drift check's audience names. A lamps
listing that publishes today must still publish. `text()` is the exact bytes of the golden
(`tests/fixtures/registry/ptd_guard_outputs.json`), written once on unchanged code.

Regenerate by hand only when a reviewed change is meant to move an output:
`uv run --frozen python -m tests.unit.registry_guard_snapshot` (from `apps/api`).
"""

from __future__ import annotations

import asyncio
import dataclasses
import json
import uuid
from collections.abc import Sequence
from pathlib import Path
from typing import Any

API = Path(__file__).resolve().parents[2]
GOLDEN = API / "tests" / "fixtures" / "registry" / "ptd_guard_outputs.json"
STORED = ("none", "own", "other")
OTHER_TYPE = "OTHER_TYPE_X"
# a stored definition that accepts any item: the guard, not the schema check, is what is pinned
PERMISSIVE: dict[str, Any] = {"type": "object"}


def _listing(category: str) -> Any:
    """A listing that publishes today for `category` (the lamp: the seeded DECOR-001 fixture)."""
    from tests.adapters.amazon_support import amazon_item, listing, template
    from tests.unit.test_seed_templates import _decor_001

    body = _decor_001("amazon") if category == "home_decor_lamps" else listing()
    body = body.model_copy(
        update={"category": category, "listing_id": uuid.UUID(int=0x5EED), "images": []}
    )
    sent = amazon_item(
        body, sku=f"SNAP-{category[:20]}", key=f"snap-{category}", template=template(category)
    )
    return dataclasses.replace(sent, image_refs={})


async def _stored(product_type: str) -> Any:
    from app.adapters.amazon import schema_check
    from app.adapters.amazon.definitions import canonical_digest
    from app.adapters.base import ProductTypeSchema

    async def load(_: uuid.UUID) -> dict[str, Any]:
        return PERMISSIVE

    ref = ProductTypeSchema(
        definition_id=uuid.UUID(int=0xD0),
        product_type=product_type,
        product_type_version="USNAP0001",
        requirements="LISTING",
        enforced=True,
        digest=canonical_digest(PERMISSIVE),
    )
    return await schema_check.prepare(ref, load)


def _with(sent: Any, schema: Any) -> Any:
    return dataclasses.replace(sent, product_type_schema=schema)


def _errors(errors: Sequence[Any]) -> list[list[str]]:
    """Each blocking error as [field, code], plus the message of a CATEGORY_NOT_MAPPED one (the
    other messages carry SKUs and values, which the guard does not decide)."""
    from mkos_schemas.enums import Severity

    out = []
    for e in errors:
        if e.severity is not Severity.ERROR:
            continue
        code = e.error_code.value
        out.append([e.field, code, e.message] if code == "CATEGORY_NOT_MAPPED" else [e.field, code])
    return sorted(out)


def _audience(items: Sequence[Any]) -> list[list[str]]:
    from app.adapters.amazon import constants as c

    return [
        [
            i.unit.item_role,
            *sorted(k for k in c.AUDIENCE_ATTRIBUTES if k in i.payload["attributes"]),
        ]
        for i in items
    ]


def _adapter(app: Any) -> Any:
    from tests.adapters.amazon_support import amazon_adapter, seed_error_rows

    return amazon_adapter(app, rows=seed_error_rows())


async def _sends(sent: Any, schema: Any, own: Any) -> dict[str, Any]:
    """The adapter's three send paths over a fresh fake each (update: the item is created first
    with its own stored definition, then updated with `schema`)."""
    from tests.support.fake_marketplace import build_fake

    out: dict[str, Any] = {}
    app = build_fake()
    adapter = _adapter(app)
    created = await adapter.create_listing(_with(sent, schema))
    out["create_listing"] = {
        "status": created.status,
        "error": None if created.error is None else _errors(created.error.errors),
        "calls": [c["method"] for c in app.state.fake.calls],
    }
    await adapter.aclose()

    app = build_fake()
    adapter = _adapter(app)
    seeded = await adapter.create_listing(_with(sent, own))
    calls = len(app.state.fake.calls)
    updated = await adapter.update_listing(
        dataclasses.replace(_with(sent, schema), idempotency_key="snap-update"),
        fields=["content.title"],
    )
    out["update_listing"] = {
        "seeded": seeded.status,
        "status": updated.status,
        "error": None if updated.error is None else _errors(updated.error.errors),
        "calls": [c["method"] for c in app.state.fake.calls[calls:]],
    }
    await adapter.aclose()

    app = build_fake()
    adapter = _adapter(app)
    remote = await adapter.preview_remote(_with(sent, schema))
    out["preview_remote"] = {
        "status": remote.status,
        "errors": _errors(remote.errors),
        "preview_calls": app.state.fake.spapi_preview_calls,
    }
    await adapter.aclose()
    return out


async def _category(category: str, product_type: str) -> dict[str, Any]:
    from app.adapters.amazon.mapping import build, check, preview

    sent = _listing(category)
    own = await _stored(product_type)
    schemas = {"none": None, "own": own, "other": await _stored(OTHER_TYPE)}
    out: dict[str, Any] = {}
    for name in STORED:
        item = _with(sent, schemas[name])
        shown = preview(item)
        out[name] = {
            "check": _errors(check(item)),
            "preview": {"status": shown.report.status, "errors": _errors(shown.report.errors)},
            "build_repair_read": _errors(build(item, schema=False)[1]),
            "build_send_guard": _errors(
                build(item, schema=False, require_identifier=False, definition_guard=True)[1]
            ),
            "audience_sent": _audience(build(item)[0]),
            **await _sends(sent, schemas[name], own),
        }
    return out


def _drift_audience() -> dict[str, Any]:
    """`drift.diff` against an empty definition: the audience names join only for an audience
    type (the drift caller of `AUDIENCE_PRODUCT_TYPES`)."""
    from app.adapters.amazon import constants as c
    from app.adapters.amazon.drift import diff

    out: dict[str, Any] = {}
    for product_type in [*sorted(c.PRODUCT_TYPE_NAMES), OTHER_TYPE]:
        found = diff({"properties": {}}, [], product_type)
        out[product_type] = sorted(
            d.attribute for d in found if d.attribute in c.AUDIENCE_ATTRIBUTES
        )
    return out


def render() -> dict[str, Any]:
    from app.adapters.amazon import constants as c
    from app.db.seed_templates import seed_templates

    async def run() -> dict[str, Any]:
        return {
            s.template.category: {
                "product_type": s.product_type,
                **(await _category(s.template.category, s.product_type)),
            }
            for s in seed_templates()
        }

    return {
        "container_types": {
            "amazon.AUDIENCE_PRODUCT_TYPES": type(c.AUDIENCE_PRODUCT_TYPES).__name__,
            "amazon.PTD_REQUIRED_PRODUCT_TYPES": type(c.PTD_REQUIRED_PRODUCT_TYPES).__name__,
        },
        "by_category": asyncio.run(run()),
        "drift_audience_names": _drift_audience(),
    }


def text() -> str:
    """`render()` as the golden's bytes: 2-space JSON, one trailing newline."""
    return json.dumps(render(), indent=2, ensure_ascii=False) + "\n"


if __name__ == "__main__":  # pragma: no cover - the regeneration command, run by hand
    GOLDEN.parent.mkdir(parents=True, exist_ok=True)
    GOLDEN.write_text(text(), encoding="utf-8")
