"""The one `bulk_import` body (v2-2 T18; B1, B9): a router on the payload's `op`.

`JobContext` carries no entity type, and one body is registered per kind, so the jobs that share
`bulk_import` say what they are in their payload (the V1 precedent: `op: preview`, `op:
diagnose`):

- no `op` (or an empty one): the spreadsheet import, `run_import` (unchanged);
- `op: "import_draft"`: the bulk draft driver, `run_draft` (v2-2), which loads its own job row and
  refuses to run unless its entity type is `import_draft`;
- any other `op`: `ValueError`, a bug (the job fails `INTERNAL_ERROR`, never retried). v2-1 adds
  `"catalog_import"` here in Week 2; a later step adds a route, never a second body.
"""

from __future__ import annotations

from typing import Final

from app.services.bulk_draft.driver import run_draft
from app.services.imports.runner import run_import
from app.workers.registry import JobContext, Outcome

DRAFT_OP: Final = "import_draft"


async def run_bulk_import_job(ctx: JobContext) -> Outcome:
    op = ctx.payload.get("op")
    if not op:
        return await run_import(ctx)
    if op == DRAFT_OP:
        return await run_draft(ctx)
    raise ValueError("unknown bulk_import op")
