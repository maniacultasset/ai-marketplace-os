-- 0042/06_health_check_results.up.sql (V2 M1-03; TL:458-459): one check's result in one scan,
-- inserted in the same transaction as its scan row. **Append-only** like the scan (07). The
-- result CHECK mirrors the `CheckResult` validator: `score` carries a 0-100 score and its status
-- (pass >= 80, warn 50-79, fail < 50); `not_applicable` and `no_data` carry neither. `evidence` is
-- the list of `EvidenceItem` (each with `source_type` and `fetched_at`), capped at 64 KiB.
-- The FK to the scan is NO ACTION: both purges delete results before scans.
CREATE TABLE public.health_check_results (
  id uuid NOT NULL DEFAULT gen_random_uuid(),
  tenant_id uuid NOT NULL,
  scan_id uuid NOT NULL,
  check_id text NOT NULL,
  dimension text NOT NULL,
  result text NOT NULL,
  score smallint,
  status text,
  evidence jsonb NOT NULL DEFAULT '[]'::jsonb,
  source text NOT NULL,
  created_at timestamptz NOT NULL DEFAULT now(),
  CONSTRAINT pk_health_check_results PRIMARY KEY (id),
  CONSTRAINT uq_health_check_results_tenant_id_id UNIQUE (tenant_id, id),
  CONSTRAINT uq_health_check_results_scan_check UNIQUE (tenant_id, scan_id, check_id),
  CONSTRAINT fk_health_check_results_tenant_id_tenants FOREIGN KEY (tenant_id)
    REFERENCES public.tenants (id) ON DELETE CASCADE,
  CONSTRAINT fk_health_check_results_scan_id FOREIGN KEY (tenant_id, scan_id)
    REFERENCES public.health_scans (tenant_id, id),
  CONSTRAINT ck_health_check_results_check_id CHECK (check_id ~ '^[TSAKC][0-9]{2}$'),
  CONSTRAINT ck_health_check_results_dimension CHECK (dimension IN ('T', 'S', 'A', 'K', 'C')),
  CONSTRAINT ck_health_check_results_letter CHECK (left(check_id, 1) = dimension),
  CONSTRAINT ck_health_check_results_result
    CHECK (result IN ('score', 'not_applicable', 'no_data')),
  CONSTRAINT ck_health_check_results_source CHECK (source IN ('code', 'judge', 'code_judge')),
  CONSTRAINT ck_health_check_results_score_range CHECK (score BETWEEN 0 AND 100),
  CONSTRAINT ck_health_check_results_scored CHECK (
    CASE WHEN result = 'score'
      THEN score IS NOT NULL AND status IS NOT NULL
           AND status = CASE WHEN score >= 80 THEN 'pass' WHEN score >= 50 THEN 'warn'
                             ELSE 'fail' END
      ELSE score IS NULL AND status IS NULL
    END
  ),
  CONSTRAINT ck_health_check_results_evidence CHECK (
    jsonb_typeof(evidence) = 'array' AND pg_column_size(evidence) <= 65536
  )
);

-- app_rw: SELECT and INSERT only; app_ro: everything but the evidence; app_platform_ro: nothing
REVOKE UPDATE, DELETE, TRUNCATE ON public.health_check_results FROM app_rw;
GRANT SELECT (id, tenant_id, scan_id, check_id, dimension, result, score, status, source,
              created_at)
  ON public.health_check_results TO app_ro;

ALTER TABLE public.health_check_results ENABLE ROW LEVEL SECURITY;
ALTER TABLE public.health_check_results FORCE ROW LEVEL SECURITY;
CREATE POLICY t_tenant ON public.health_check_results TO app_rw
  USING (tenant_id = (SELECT public.app_tenant_id()))
  WITH CHECK (tenant_id = (SELECT public.app_tenant_id()));
CREATE POLICY t_platform ON public.health_check_results FOR SELECT TO app_platform_ro, app_ro
  USING ((current_user IN ('app_platform_ro', 'app_ro')));
CREATE POLICY t_migrator ON public.health_check_results TO migrator USING (true) WITH CHECK (true);
