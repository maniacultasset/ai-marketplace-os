"""The one `bulk_import` body (v2-2 T18; B1, B9): a router on the payload's `op`.

`JobContext` carries no entity type, and one body is registered per kind, so the jobs that share
`bulk_import` say what they are in their payload (the V1 precedent: `op: preview`, `op:
diagnose`):

- no `op` (or an empty one): the spreadsheet import, `run_import` (unchanged);
- `op: "import_draft"`: the bulk draft driver, `run_draft` (v2-2), which loads its own job row and
  refuses to run unless its entity type is `import_draft`;
- `op: "catalog_import"`: the catalog import of a seller's existing listings,
  `run_catalog_import` (v2-1 T22), which refuses to run unless its entity type is
  `catalog_import` and its entity the payload's account;
- `op: "competitor_refresh"`: the competitor refresh of one listing or product,
  `run_competitor_refresh` (v2-6 W3CA-25), under the platform-wide `market_read` lock;
- any other `op`: `ValueError`, a bug (the job fails `INTERNAL_ERROR`, never retried). A later
  step adds a route here, never a second body.
"""

from __future__ import annotations

from typing import Final

from app.services.bulk_draft.driver import run_draft
from app.services.imports.runner import run_import
from app.workers.catalog_import import run_catalog_import
from app.workers.market_data import run_competitor_refresh
from app.workers.registry import JobContext, Outcome

DRAFT_OP: Final = "import_draft"
CATALOG_IMPORT_OP: Final = "catalog_import"
COMPETITOR_REFRESH_OP: Final = "competitor_refresh"


async def run_bulk_import_job(ctx: JobContext) -> Outcome:
    op = ctx.payload.get("op")
    if not op:
        return await run_import(ctx)
    if op == DRAFT_OP:
        return await run_draft(ctx)
    if op == CATALOG_IMPORT_OP:
        return await run_catalog_import(ctx)
    if op == COMPETITOR_REFRESH_OP:
        return await run_competitor_refresh(ctx)
    raise ValueError("unknown bulk_import op")
