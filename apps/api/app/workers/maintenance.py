"""The daily maintenance run: `python -m app.workers.maintenance` (Amazon DPP 1.7, 2.1).

Prod runs it as the Cloud Run job `aimos-maintenance`, started once a day by Cloud Scheduler
(`scripts/deploy/gcp/deploy.sh`), so retention and the account purge do not wait for the worker
(`WORKER_ENABLED=false` until the AI package lands). It reuses the worker's own periodic steps,
in this order, each in its own transactions:

1. `prune_oauth_states`: expired OAuth state and pending rows (sealed pending tokens included).
2. `prune_idempotency_keys`: expired HTTP idempotency keys.
   `prune_login_flows` (ADR-0020): expired Google sign-in flows, and a warning when more than
   200 sign-up requests are pending.
3. `retention_daily`: import rows, imports and job chains past their cutoffs, old refresh tokens,
   closed invitations, inactive brand chunks, then the image orphan sweep, the deleted images'
   objects and (SI7) the image candidates older than 30 days that were never accepted. The
   queue's own entries are the worker's (no queue app here).
4. `purge_disconnected_accounts`: every marketplace account revoked or disconnected for 20 days,
   as `migrator` (ALEMBIC_DATABASE_URL).
5. `prune_listing_health` (readiness Q7): the listing-health growth tables (keyword sets, scans
   with their results and issues, snapshots) past their retention windows, as `migrator`, after
   the DPP purge so that deadline never waits on it. Off unless `LISTING_HEALTH_PRUNE_ENABLED` is
   true (`deploy.sh` forwards it to this job): off, the step logs a skip and touches nothing.

Every step is idempotent, so a second run the same day, or a run beside a worker, deletes nothing
twice. A failing step is logged and the next one still runs; the exit code is 1 when any step
failed (Cloud Run then marks the execution failed), else 0. A step that returns counts with
`failed > 0` (an account the purge could not finish, so its data may outlive the DPP 20-day
deadline) is a failed step too: it logs `maintenance.step_incomplete` at ERROR, which Sentry's
logging integration turns into an error event (the job carries SENTRY_DSN), and the run exits 1.
Logs carry counts and ids only.
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable, Mapping
from typing import Any, Final

from app.core.config import get_settings
from app.core.logging import configure_logging, get_logger
from app.core.observability import init_sentry
from app.core.request_context import new_request_id, request_context
from app.db.session import dispose_engine
from app.workers import periodic

log = get_logger(__name__)

Step = Callable[[], Awaitable[Any]]
STEPS: Final[tuple[tuple[str, Step], ...]] = (
    ("oauth_states", periodic.prune_oauth_states),
    ("idempotency_keys", periodic.prune_idempotency_keys),
    ("login_flows", periodic.prune_login_flows),
    ("retention", periodic.retention_daily),
    ("account_purge", periodic.purge_disconnected_accounts),
    ("listing_health_prune", periodic.prune_listing_health),
)


def _failed_count(result: Any) -> int:
    """The `failed` count a step reported (the account purge), else 0."""
    if isinstance(result, Mapping):
        value = result.get("failed", 0)
        if isinstance(value, int) and value > 0:
            return value
    return 0


async def run(steps: tuple[tuple[str, Step], ...] = STEPS) -> int:
    """Every step in order; 0 when all succeeded, else 1."""
    failed: list[str] = []
    try:
        for name, step in steps:
            try:
                with request_context(new_request_id()):
                    result = await step()
            except Exception as exc:
                log.exception("maintenance.step_failed", step=name, error_class=type(exc).__name__)
                failed.append(name)
                continue
            incomplete = _failed_count(result)
            if incomplete:
                log.error("maintenance.step_incomplete", step=name, failed=incomplete)
                failed.append(name)
    finally:
        await dispose_engine()
    log.info("maintenance.done", steps=len(steps), failed=",".join(failed))
    return 1 if failed else 0


def main() -> int:
    settings = get_settings()
    configure_logging(settings)
    init_sentry(settings)
    return asyncio.run(run())


if __name__ == "__main__":
    raise SystemExit(main())
