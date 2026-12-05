-- 0042/05_health_scans.up.sql (V2 M1-03; TL:456-457): one finished listing-health scan, of a Kuinn
-- draft (`listing_version_id`, with its `listing_id`) or of a marketplace snapshot (`snapshot_id`,
-- `listing_id` NULL), exactly one of the two. **Append-only**: the row is inserted once, when the
-- scan ends (`created_at` is that time), and never updated; job progress (`queued`, `running`)
-- lives on `job_runs`, and the scan id waits in `job_runs.entity_id` (entity `health_scan`) until
-- the row exists. `status`: `succeeded` (a stored report), `unavailable` (no engine answered:
-- no pipeline entry point, switched off, or the v2-0 job body) or `failed` (an untrusted report).
-- A succeeded row carries the report and its summary; the others may carry none.
-- `job_run_id` is cleared, never kept dangling, when job retention deletes an old job
-- (`SET NULL (job_run_id)`; the append-only guard, 07, allows exactly that one UPDATE).
-- `previous_scan_id` (TL:457) chains a listing's scans. It is NOT deferrable (DATABASE.md §1: only
-- the version pointers defer): both purges delete a whole chain in one DELETE, and a NO ACTION
-- foreign key is checked at the end of that statement.
CREATE TABLE public.health_scans (
  id uuid NOT NULL DEFAULT gen_random_uuid(),
  tenant_id uuid NOT NULL,
  listing_id uuid,
  listing_version_id uuid,
  snapshot_id uuid,
  reason text NOT NULL,
  status text NOT NULL,
  job_run_id uuid,
  previous_scan_id uuid,
  engine_version text,
  checks_version integer,
  model_versions jsonb,
  score numeric(5, 2),
  band text,
  coverage numeric(5, 4),
  confidence text,
  hard_gates text[] NOT NULL DEFAULT '{}'::text[],
  not_measured text[] NOT NULL DEFAULT '{}'::text[],
  data_as_of timestamptz,
  report jsonb,
  input_digest bytea,
  cost_usd numeric(10, 4) NOT NULL DEFAULT 0,
  created_at timestamptz NOT NULL DEFAULT now(),
  CONSTRAINT pk_health_scans PRIMARY KEY (id),
  CONSTRAINT uq_health_scans_tenant_id_id UNIQUE (tenant_id, id),
  -- a retried job never writes a second scan
  CONSTRAINT uq_health_scans_job_run_id UNIQUE (tenant_id, job_run_id),
  CONSTRAINT fk_health_scans_tenant_id_tenants FOREIGN KEY (tenant_id)
    REFERENCES public.tenants (id) ON DELETE CASCADE,
  CONSTRAINT fk_health_scans_listing_id FOREIGN KEY (tenant_id, listing_id)
    REFERENCES public.listings (tenant_id, id),
  CONSTRAINT fk_health_scans_listing_version_id FOREIGN KEY (tenant_id, listing_version_id)
    REFERENCES public.listing_versions (tenant_id, id),
  -- the version belongs to the scan's listing (MATCH SIMPLE: ck_health_scans_listing pairs them)
  CONSTRAINT fk_health_scans_listing_id_listing_version_id
    FOREIGN KEY (listing_id, listing_version_id)
    REFERENCES public.listing_versions (listing_id, id),
  CONSTRAINT fk_health_scans_snapshot_id FOREIGN KEY (tenant_id, snapshot_id)
    REFERENCES public.listing_snapshots (tenant_id, id),
  CONSTRAINT fk_health_scans_previous_scan_id FOREIGN KEY (tenant_id, previous_scan_id)
    REFERENCES public.health_scans (tenant_id, id),
  CONSTRAINT fk_health_scans_job_run_id FOREIGN KEY (tenant_id, job_run_id)
    REFERENCES public.job_runs (tenant_id, id) ON DELETE SET NULL (job_run_id),
  CONSTRAINT ck_health_scans_target CHECK (num_nonnulls(listing_version_id, snapshot_id) = 1),
  CONSTRAINT ck_health_scans_listing CHECK ((listing_version_id IS NULL) = (listing_id IS NULL)),
  CONSTRAINT ck_health_scans_reason
    CHECK (reason IN ('creation_gate', 'manual', 'bulk', 'monitor', 'fix_verify')),
  CONSTRAINT ck_health_scans_status CHECK (status IN ('succeeded', 'unavailable', 'failed')),
  CONSTRAINT ck_health_scans_succeeded CHECK (
    status <> 'succeeded'
    OR (report IS NOT NULL AND engine_version IS NOT NULL AND checks_version IS NOT NULL
        AND band IS NOT NULL AND coverage IS NOT NULL AND confidence IS NOT NULL)
  ),
  CONSTRAINT ck_health_scans_engine_version
    CHECK (char_length(engine_version) BETWEEN 1 AND 120),
  CONSTRAINT ck_health_scans_checks_version CHECK (checks_version >= 1),
  CONSTRAINT ck_health_scans_score CHECK (score BETWEEN 0 AND 100),
  CONSTRAINT ck_health_scans_coverage CHECK (coverage BETWEEN 0 AND 1),
  CONSTRAINT ck_health_scans_band
    CHECK (band IN ('healthy', 'needs_work', 'at_risk', 'critical')),
  CONSTRAINT ck_health_scans_confidence CHECK (confidence IN ('high', 'medium', 'low')),
  -- band `critical` exactly when a hard gate fails (the HealthReport validator, TL:166-169)
  CONSTRAINT ck_health_scans_critical
    CHECK (band IS NULL OR (band = 'critical') = (cardinality(hard_gates) > 0)),
  CONSTRAINT ck_health_scans_hard_gates CHECK (cardinality(hard_gates) <= 60),
  CONSTRAINT ck_health_scans_not_measured CHECK (cardinality(not_measured) <= 60),
  CONSTRAINT ck_health_scans_report CHECK (
    jsonb_typeof(report) = 'object' AND pg_column_size(report) <= 1048576
  ),
  CONSTRAINT ck_health_scans_model_versions CHECK (
    jsonb_typeof(model_versions) = 'object' AND pg_column_size(model_versions) <= 16384
  ),
  CONSTRAINT ck_health_scans_input_digest CHECK (octet_length(input_digest) = 32),
  CONSTRAINT ck_health_scans_cost_usd CHECK (cost_usd >= 0 AND cost_usd <> 'NaN')
);

CREATE INDEX ix_health_scans_listing ON public.health_scans (tenant_id, listing_id, created_at DESC);
CREATE INDEX ix_health_scans_snapshot
  ON public.health_scans (tenant_id, snapshot_id, created_at DESC);

-- app_rw: SELECT and INSERT only (TL:456-458); the 0000 defaults also gave UPDATE and DELETE
REVOKE UPDATE, DELETE, TRUNCATE ON public.health_scans FROM app_rw;
-- app_ro: everything but the report (seller text); app_platform_ro: the summary only (v2-8 B5)
GRANT SELECT (id, tenant_id, listing_id, listing_version_id, snapshot_id, reason, status,
              job_run_id, previous_scan_id, engine_version, checks_version, model_versions, score,
              band, coverage, confidence, hard_gates, not_measured, data_as_of, input_digest,
              cost_usd, created_at)
  ON public.health_scans TO app_ro;
GRANT SELECT (id, tenant_id, reason, status, score, band, coverage, confidence, checks_version,
              engine_version, cost_usd, created_at, job_run_id)
  ON public.health_scans TO app_platform_ro;

ALTER TABLE public.health_scans ENABLE ROW LEVEL SECURITY;
ALTER TABLE public.health_scans FORCE ROW LEVEL SECURITY;
CREATE POLICY t_tenant ON public.health_scans TO app_rw
  USING (tenant_id = (SELECT public.app_tenant_id()))
  WITH CHECK (tenant_id = (SELECT public.app_tenant_id()));
CREATE POLICY t_platform ON public.health_scans FOR SELECT TO app_platform_ro, app_ro
  USING ((current_user IN ('app_platform_ro', 'app_ro')));
CREATE POLICY t_migrator ON public.health_scans TO migrator USING (true) WITH CHECK (true);
