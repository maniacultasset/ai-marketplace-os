-- 0046/05_fix_events.up.sql (Week 1 v1.1 item 4; DOC:283, 379, 389, 411, 464, 543, 625): one row
-- per thing that happened to a fix, append-only. `kind`:
--   * `state`: a change of state, written by the log trigger below for every insert and every
--     state move, under the old image too (DOC:283);
--   * `request`: the fix request, recording the listing's status, reason and approved-version
--     pointer as they were before the fix job took the listing (recording only: nothing reads
--     them back into the listing here);
--   * `validation`: one safety-check round (`FixValidation`, its changes, its re-score report,
--     its cost), pass or fail;
--   * `seller_edit`: the seller's own edit of the fix version in review;
--   * `feedback`: why a fix was turned down (an open reason code and the seller's words).
-- `seq` orders the rows (`created_at` is the transaction start, so rows of one transaction share
-- it). `round` and the reason vocabulary are bounded loosely on purpose: the round cap and the
-- reason list live in code, and the founder has not fixed the retry count (DOC:379).
-- `actor_user_id` and `job_run_id` are soft references: an append-only row outlives a membership,
-- and `job_runs` is pruned (a SET NULL would be an UPDATE the guard refuses).
-- The FKs to listings and listing_versions are added last (10_late_fks), so the lock on those busy
-- tables is held only for the tail of the transaction.
CREATE TABLE public.fix_events (
  id uuid NOT NULL DEFAULT gen_random_uuid(),
  tenant_id uuid NOT NULL,
  fix_id uuid NOT NULL,
  listing_id uuid NOT NULL,
  seq bigint GENERATED ALWAYS AS IDENTITY,
  kind text NOT NULL,
  from_state text,
  to_state text,
  round smallint,
  prior_status text,
  prior_status_reason text,
  prior_approved_version_id uuid,
  issue_keys text[],
  target_fields text[],
  version_id uuid,
  validation jsonb,
  passed boolean,
  changes jsonb,
  report jsonb,
  changed_paths text[],
  reason_code text,
  note text,
  cost_usd numeric(12, 6) NOT NULL DEFAULT 0,
  actor_user_id uuid,
  job_run_id uuid,
  created_at timestamptz NOT NULL DEFAULT now(),
  CONSTRAINT pk_fix_events PRIMARY KEY (id),
  CONSTRAINT uq_fix_events_tenant_id_id UNIQUE (tenant_id, id),
  CONSTRAINT fk_fix_events_tenant_id_tenants FOREIGN KEY (tenant_id)
    REFERENCES public.tenants (id) ON DELETE CASCADE,
  -- NO ACTION: both purges delete the events before the fix
  CONSTRAINT fk_fix_events_fix_id FOREIGN KEY (tenant_id, fix_id)
    REFERENCES public.optimization_versions (tenant_id, id),
  CONSTRAINT ck_fix_events_kind
    CHECK (kind IN ('state', 'request', 'validation', 'seller_edit', 'feedback')),
  CONSTRAINT ck_fix_events_from_state CHECK (from_state IN (
    'proposed', 'validated', 'approved', 'rejected', 'published', 'verified_live',
    'verify_failed')),
  CONSTRAINT ck_fix_events_to_state CHECK (to_state IN (
    'proposed', 'validated', 'approved', 'rejected', 'published', 'verified_live',
    'verify_failed')),
  -- a state row names its new state; only a state row names an old one
  CONSTRAINT ck_fix_events_state CHECK (
    (kind = 'state') = (to_state IS NOT NULL) AND (kind = 'state' OR from_state IS NULL)
  ),
  CONSTRAINT ck_fix_events_round CHECK (round >= 1),
  CONSTRAINT ck_fix_events_validation_round CHECK (kind <> 'validation' OR round IS NOT NULL),
  -- a listing status as recorded (a shape only: the listing's own CHECK owns the vocabulary)
  CONSTRAINT ck_fix_events_prior_status CHECK (prior_status ~ '^[a-z][a-z_]{0,31}$'),
  CONSTRAINT ck_fix_events_request CHECK ((kind = 'request') = (prior_status IS NOT NULL)),
  CONSTRAINT ck_fix_events_prior_status_reason
    CHECK (prior_status_reason ~ '^[a-z][a-z0-9_]{0,63}$'),
  CONSTRAINT ck_fix_events_issue_keys CHECK (
    cardinality(issue_keys) BETWEEN 1 AND 50
    AND array_position(issue_keys, NULL) IS NULL
    AND array_to_string(issue_keys, ',') ~ '^[a-z0-9_.:-]{1,120}(,[a-z0-9_.:-]{1,120})*$'
  ),
  -- 1..50 non-empty paths; per-item length is bounded by the total (no subquery in a CHECK)
  CONSTRAINT ck_fix_events_target_fields CHECK (
    cardinality(target_fields) BETWEEN 1 AND 50
    AND array_position(target_fields, NULL) IS NULL
    AND '' <> ALL (target_fields)
    AND char_length(array_to_string(target_fields, '')) <= 10000
  ),
  CONSTRAINT ck_fix_events_validation CHECK (
    jsonb_typeof(validation) = 'object' AND pg_column_size(validation) <= 65536
  ),
  CONSTRAINT ck_fix_events_validation_kind
    CHECK ((kind = 'validation') = (validation IS NOT NULL)),
  -- `passed` is the FixValidation's own verdict, which must be a JSON boolean (a missing or null
  -- verdict would make the comparison NULL, and a CHECK passes on NULL)
  CONSTRAINT ck_fix_events_passed CHECK (
    kind <> 'validation'
    OR (passed IS NOT NULL AND coalesce(jsonb_typeof(validation -> 'passed'), '') = 'boolean'
        AND passed = (validation ->> 'passed')::boolean)
  ),
  CONSTRAINT ck_fix_events_changes CHECK (
    jsonb_typeof(changes) = 'array' AND pg_column_size(changes) <= 1048576
  ),
  CONSTRAINT ck_fix_events_report CHECK (
    jsonb_typeof(report) = 'object' AND pg_column_size(report) <= 1048576
  ),
  CONSTRAINT ck_fix_events_changed_paths CHECK (
    cardinality(changed_paths) <= 50
    AND array_position(changed_paths, NULL) IS NULL
    AND '' <> ALL (changed_paths)
    AND char_length(array_to_string(changed_paths, '')) <= 10000
  ),
  CONSTRAINT ck_fix_events_seller_edit CHECK (
    kind <> 'seller_edit' OR (version_id IS NOT NULL AND changed_paths IS NOT NULL)
  ),
  CONSTRAINT ck_fix_events_reason_code CHECK (reason_code ~ '^[a-z][a-z0-9_.]{0,63}$'),
  CONSTRAINT ck_fix_events_feedback CHECK (kind <> 'feedback' OR reason_code IS NOT NULL),
  CONSTRAINT ck_fix_events_note CHECK (char_length(note) BETWEEN 1 AND 1000),
  CONSTRAINT ck_fix_events_cost_usd CHECK (cost_usd >= 0 AND cost_usd <> 'NaN')
);

-- replay in order, and the fix guard's EXISTS lookups (06)
CREATE INDEX ix_fix_events_fix ON public.fix_events (tenant_id, fix_id, seq);
-- a listing's fix history
CREATE INDEX ix_fix_events_listing ON public.fix_events (tenant_id, listing_id, created_at DESC);

-- one `state` row per fix that exists now, before the log triggers (prod has none)
INSERT INTO public.fix_events (tenant_id, fix_id, listing_id, kind, to_state, reason_code,
                               created_at)
SELECT o.tenant_id, o.id, o.listing_id, 'state', o.state, 'backfilled_0046', o.updated_at
  FROM public.optimization_versions o
 ORDER BY o.created_at, o.id;

-- append-only: 0042/07's guard, unchanged (DELETE only for the migrator's purge or prune)
CREATE TRIGGER listing_health_append_only BEFORE UPDATE OR DELETE ON public.fix_events
  FOR EACH ROW EXECUTE FUNCTION public.listing_health_append_only();
CREATE TRIGGER listing_health_append_only_truncate BEFORE TRUNCATE ON public.fix_events
  FOR EACH STATEMENT EXECUTE FUNCTION public.listing_health_append_only();

-- app_rw: SELECT and INSERT only; the read roles never see listing text or the seller's words
REVOKE UPDATE, DELETE, TRUNCATE ON public.fix_events FROM app_rw;
GRANT SELECT (id, tenant_id, fix_id, listing_id, seq, kind, from_state, to_state, round,
              prior_status, prior_status_reason, prior_approved_version_id, issue_keys,
              target_fields, version_id, passed, changed_paths, reason_code, cost_usd,
              actor_user_id, job_run_id, created_at)
  ON public.fix_events TO app_ro, app_platform_ro;

ALTER TABLE public.fix_events ENABLE ROW LEVEL SECURITY;
ALTER TABLE public.fix_events FORCE ROW LEVEL SECURITY;
CREATE POLICY t_tenant ON public.fix_events TO app_rw
  USING (tenant_id = (SELECT public.app_tenant_id()))
  WITH CHECK (tenant_id = (SELECT public.app_tenant_id()));
CREATE POLICY t_platform ON public.fix_events FOR SELECT TO app_platform_ro, app_ro
  USING ((current_user IN ('app_platform_ro', 'app_ro')));
CREATE POLICY t_migrator ON public.fix_events TO migrator USING (true) WITH CHECK (true);

-- the log: every new fix and every state move is a `state` row, written as the writer (app_rw
-- under its tenant, or the migrator), whichever image wrote the fix
CREATE FUNCTION public.optimization_versions_log() RETURNS trigger
  LANGUAGE plpgsql SECURITY INVOKER
  SET search_path = pg_catalog, public, pg_temp
AS $$
BEGIN
  INSERT INTO public.fix_events (tenant_id, fix_id, listing_id, kind, from_state, to_state,
                                 actor_user_id, job_run_id)
  VALUES (NEW.tenant_id, NEW.id, NEW.listing_id, 'state',
          CASE WHEN TG_OP = 'UPDATE' THEN OLD.state END, NEW.state,
          public.app_user_id(), public.app_job_id());
  RETURN NULL;
END
$$;

CREATE TRIGGER optimization_versions_log_insert AFTER INSERT ON public.optimization_versions
  FOR EACH ROW EXECUTE FUNCTION public.optimization_versions_log();
CREATE TRIGGER optimization_versions_log_state AFTER UPDATE OF state
  ON public.optimization_versions
  FOR EACH ROW WHEN (OLD.state IS DISTINCT FROM NEW.state)
  EXECUTE FUNCTION public.optimization_versions_log();
