"""Worker settings as code constants (S13 PLAN D6; ADR-0001:32, :44; spike REPORT §5 item 6), not
environment variables: one process runs the `default`, `publish`, `scan` (V2) and `periodic` queues, each
with its own concurrency (V1 hardening #7: the periodic tasks, the reaper, the token refresh,
the alert and AI-credit checks among them, have their own two slots, so a run of long business
jobs never holds them back); SIGTERM gives running jobs `GRACE_S` (Cloud Run allows 10 s) before they are aborted
and released uncounted; heartbeats every `HEARTBEAT_S`; a fallback poll every `POLL_S` besides
LISTEN/NOTIFY (which also sets retry-backoff resolution); a worker silent for `STALLED_WORKER_S`
is pruned. Connections per worker process (ADR-0001:44): the app pool (DATABASE_POOL_SIZE +
DATABASE_MAX_OVERFLOW = 10) plus the procrastinate pool (5) plus one LISTEN connection per queue
(4 queues): 19, and 38 for two workers (ADR-0001 ledger, 2026-12-05). The jobs one process runs
at once (4 + 2 + 1 + 2 = 9) stay below its app pool of 10.
"""

from __future__ import annotations

from typing import Final

from app.db.queue import QUEUE_POOL_MAX_SIZE

DEFAULT_CONCURRENCY: Final = 4
PUBLISH_CONCURRENCY: Final = 2
# V2 (v2-0 CODE-PLAN B9): one scan at a time per process keeps job concurrency (9) below the app
# pool (10).
SCAN_CONCURRENCY: Final = 1
PERIODIC_CONCURRENCY: Final = 2
PERIODIC_QUEUE: Final = "periodic"
GRACE_S: Final = 8
HEARTBEAT_S: Final = 10
POLL_S: Final = 2
STALLED_WORKER_S: Final = 30
APP_POOL_MAX: Final = 10
QUEUE_POOL_MAX: Final = QUEUE_POOL_MAX_SIZE
WORKER_SERVICE_NAME: Final = "marketplace-os-worker"
# queue -> its concurrency, in start order
QUEUE_CONCURRENCY: Final = (
    ("default", DEFAULT_CONCURRENCY),
    ("publish", PUBLISH_CONCURRENCY),
    ("scan", SCAN_CONCURRENCY),
    (PERIODIC_QUEUE, PERIODIC_CONCURRENCY),
)
