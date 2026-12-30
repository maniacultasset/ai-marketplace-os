"""Has the marketplace refused this account before, with nothing answered since? Read from the rows
that are stored anyway: `job_runs` (each job that reads the marketplace) and `audit_log` (each
session that used the credential, and each connect).

An earlier refusal is a listing read or a catalog import that ended `failed` with
`ACCOUNT_PERMISSION_DENIED` before the marketplace had answered anything in it. It counts when it
ended at least `APART` ago and nothing after it may have been answered. What cannot be told is taken
as an answer: a job still at work, one that ended any other way, a session no known job owns. A job
that never started, or was skipped, asked nothing, and a health check reads the marketplace only when
a person starts it (`app.workers.scan_refresh`).

Two refusals of one listing may be about that listing, so the two must name different listings, or
one of them must be the import, which asks for the whole account."""

from __future__ import annotations

import uuid
from datetime import timedelta
from typing import Final

from mkos_schemas.codes import ErrorCode
from sqlalchemy import text

from app.db.models.ops import JobRun
from app.repositories.base import TenantScopedRepository

APART: Final = timedelta(hours=1)
"""Amazon asks for up to 60 minutes before a refused request is tried again."""
LOOKBACK: Final = timedelta(days=7)  # both kinds of row are kept for longer
SESSION_MAX: Final = timedelta(minutes=30)
"""How long after it began a session outside the known jobs may still have had an answer."""

_REFUSED_BEFORE: Final = text("""
    WITH reads AS (
      SELECT j.listing_id, j.status, j.finished_at, j.request_id,
             coalesce(j.status = 'failed' AND j.error_code = :refused AND (
               (j.kind = 'listing_status_sync' AND j.payload_json->>'op' IS DISTINCT FROM 'preview')
               OR (j.entity_type = 'catalog_import' AND j.result_json->>'op' = 'catalog_import'
                   AND j.result_json->>'report_id' IS NULL)), false) AS refused,
             j.attempt = 0 OR coalesce(j.result_json->>'skipped' = 'true', false) AS idle
        FROM job_runs j
        LEFT JOIN listings l ON l.tenant_id = j.tenant_id AND l.id = j.listing_id
       WHERE j.tenant_id = :t AND j.id <> :job AND j.queued_at > now() - :lookback
         AND (j.kind IN ('listing_status_sync', 'listing_publish')
              OR (j.kind = 'health_scan' AND j.payload_json->>'reason' IN ('manual', 'bulk'))
              OR (j.kind = 'bulk_import'
                  AND (j.entity_type = 'competitor_refresh'
                       OR (j.entity_type = 'catalog_import' AND j.entity_id = :a))))
         AND (l.marketplace_account_id IS NULL OR l.marketplace_account_id = :a)
    ),
    answered AS (
      SELECT CASE WHEN r.status IN ('queued', 'running') THEN now() ELSE r.finished_at END AS at
        FROM reads r WHERE NOT r.refused AND NOT r.idle
      UNION ALL
      SELECT CASE WHEN u.action = 'marketplace_account.credential_used'
                  THEN u.occurred_at + :session ELSE u.occurred_at END
        FROM audit_log u
       WHERE u.tenant_id = :t AND u.entity_type = 'marketplace_account' AND u.entity_id = :a
         AND u.occurred_at > now() - :lookback
         AND (u.action IN ('marketplace_account.connected', 'marketplace_account.reconnected')
              OR (u.action = 'marketplace_account.credential_used'
                  AND u.reason = 'marketplace_call'
                  AND (u.request_id IS NULL
                       OR (u.request_id <> :request_id AND NOT EXISTS (
                             SELECT 1 FROM reads r WHERE r.request_id = u.request_id)))))
    )
    SELECT EXISTS (
      SELECT 1 FROM reads r
       WHERE r.refused AND r.finished_at <= now() - :apart
         AND r.finished_at > coalesce((SELECT max(at) FROM answered), '-infinity')
         AND (r.listing_id IS NULL OR CAST(:listing AS uuid) IS NULL
              OR r.listing_id <> CAST(:listing AS uuid)))
    """)

_TOKEN_IN_DOUBT: Final = text("""
    SELECT EXISTS (
      SELECT 1 FROM marketplace_accounts a
       WHERE a.tenant_id = :t AND a.id = :a
         AND (a.last_refresh_error_code IS NOT NULL OR a.expires_at <= now()))
    """)


class AccountRefusalRepository(TenantScopedRepository[JobRun]):
    model = JobRun

    async def token_in_doubt(self, account_id: uuid.UUID) -> bool:
        """Did the last renewal of the token fail, or is the stored token past its time? A refused
        call then speaks of the token (or of our app, which renews it), not of the account."""
        params = {"t": self.tenant_id, "a": account_id}
        return bool((await self.db.execute(_TOKEN_IN_DOUBT, params)).scalar_one())

    async def refused_before(
        self,
        account_id: uuid.UUID,
        *,
        job_id: uuid.UUID,
        request_id: str,
        listing_id: uuid.UUID | None,
    ) -> bool:
        """Was the account refused before the refusal of `job_id` (module docstring)? `listing_id`:
        the listing that job reads, None for a catalog import."""
        params = {
            "t": self.tenant_id,
            "a": account_id,
            "job": job_id,
            "request_id": request_id,
            "listing": listing_id,
            "refused": ErrorCode.ACCOUNT_PERMISSION_DENIED.value,
            "apart": APART,
            "lookback": LOOKBACK,
            "session": SESSION_MAX,
        }
        return bool((await self.db.execute(_REFUSED_BEFORE, params)).scalar_one())
