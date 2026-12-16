-- 0047/01_listing_keyword_sets.up.sql (v2-6 T15, Week 2; design V2-W2-0047 2.3): the trusted
-- keyword clusters of one succeeded scan of a Kuinn listing (`HealthReport.keywords`, stripped
-- from `health_scans.report`). One row per scan (`UNIQUE (tenant_id, scan_id)`).
-- `listing_version_id` is the listing's current version captured when the scan inputs were built
-- (v2-6 CD7), for a draft target and a snapshot target alike; `snapshot_id` is set for a snapshot
-- target (a monitor rescan), since the scan row carries only one target.
-- App_rw may SELECT and INSERT only, and the append-only guard refuses UPDATE, DELETE and
-- TRUNCATE except in a purge. `clusters` and `coverage` are the engine's text, never granted to
-- the read roles. The DB keeps the shape only (an array, at most 5 entries, 256 KiB): the keyword
-- `source` list and the empty-demand rule live in the contract (`KeywordTerm`) and the store hook.
-- No FK here: every FK is added in 04, so the busy tables are locked only at B's tail.
CREATE TABLE public.listing_keyword_sets (
  id uuid NOT NULL DEFAULT gen_random_uuid(),
  tenant_id uuid NOT NULL,
  listing_id uuid NOT NULL,
  scan_id uuid NOT NULL,
  listing_version_id uuid NOT NULL,
  snapshot_id uuid,
  engine_version text NOT NULL,
  clusters jsonb NOT NULL DEFAULT '[]'::jsonb,
  coverage jsonb NOT NULL DEFAULT '[]'::jsonb,
  created_at timestamptz NOT NULL DEFAULT now(),
  CONSTRAINT pk_listing_keyword_sets PRIMARY KEY (id),
  CONSTRAINT uq_listing_keyword_sets_tenant_id_id UNIQUE (tenant_id, id),
  CONSTRAINT uq_listing_keyword_sets_scan_id UNIQUE (tenant_id, scan_id),
  CONSTRAINT ck_listing_keyword_sets_engine_version
    CHECK (char_length(engine_version) BETWEEN 1 AND 120),
  CONSTRAINT ck_listing_keyword_sets_clusters CHECK (
    jsonb_typeof(clusters) = 'array' AND jsonb_array_length(clusters) <= 5
    AND pg_column_size(clusters) <= 262144
  ),
  CONSTRAINT ck_listing_keyword_sets_coverage CHECK (
    jsonb_typeof(coverage) = 'array' AND jsonb_array_length(coverage) <= 5
    AND pg_column_size(coverage) <= 262144
  )
);

-- the latest set of a listing (keywords_listing_get, the apply's latest-set check)
CREATE INDEX ix_listing_keyword_sets_listing
  ON public.listing_keyword_sets (tenant_id, listing_id, created_at DESC);
-- the snapshot FK's referencing side: without it every snapshot DELETE in the account purge
-- seq-scans this table for the NO ACTION check
CREATE INDEX ix_listing_keyword_sets_snapshot
  ON public.listing_keyword_sets (tenant_id, snapshot_id) WHERE snapshot_id IS NOT NULL;
-- the two version FKs' referencing side, (tenant_id, listing_version_id) and (listing_id,
-- listing_version_id): both RI checks filter on listing_version_id, so a version DELETE in the
-- purges looks the sets up by it instead of seq-scanning this table
CREATE INDEX ix_listing_keyword_sets_version
  ON public.listing_keyword_sets (listing_version_id);

-- append-only: 0042/07's guard, unchanged, as on health_scans and fix_events (DELETE only for the
-- migrator's purge, which sets app.purge_tenant, or a prune)
CREATE TRIGGER listing_health_append_only BEFORE UPDATE OR DELETE ON public.listing_keyword_sets
  FOR EACH ROW EXECUTE FUNCTION public.listing_health_append_only();
CREATE TRIGGER listing_health_append_only_truncate BEFORE TRUNCATE ON public.listing_keyword_sets
  FOR EACH STATEMENT EXECUTE FUNCTION public.listing_health_append_only();

-- app_rw: SELECT and INSERT only (the 0000 default privileges also gave UPDATE and DELETE); the
-- read roles never see the clusters or the coverage
REVOKE UPDATE, DELETE, TRUNCATE ON public.listing_keyword_sets FROM app_rw;
GRANT SELECT (id, tenant_id, listing_id, scan_id, listing_version_id, snapshot_id,
              engine_version, created_at)
  ON public.listing_keyword_sets TO app_ro, app_platform_ro;

ALTER TABLE public.listing_keyword_sets ENABLE ROW LEVEL SECURITY;
ALTER TABLE public.listing_keyword_sets FORCE ROW LEVEL SECURITY;
CREATE POLICY t_tenant ON public.listing_keyword_sets TO app_rw
  USING (tenant_id = (SELECT public.app_tenant_id()))
  WITH CHECK (tenant_id = (SELECT public.app_tenant_id()));
CREATE POLICY t_platform ON public.listing_keyword_sets FOR SELECT TO app_platform_ro, app_ro
  USING ((current_user IN ('app_platform_ro', 'app_ro')));
CREATE POLICY t_migrator ON public.listing_keyword_sets TO migrator USING (true) WITH CHECK (true);
