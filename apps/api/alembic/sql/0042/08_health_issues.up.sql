-- 0042/08_health_issues.up.sql (V2 M1-03; TL:461): the issues one scan reported, written by v2-3
-- with the scan. `approval_required` is always true (TL:475, TL:922: a human approves every
-- change), so a stored issue can never say a change skips review. `status` (values proposed to
-- Ashish at M1-01): `open`, `resolved`, `dismissed`. Only Critical and High issues on Kuinn
-- listings are mirrored into the Inbox (`listing_issue_id`; v2-3); deleting that Inbox row clears
-- only the link (`SET NULL (listing_issue_id)`). `recommendation` and `fix` are seller-facing text
-- and model output, never granted to the read roles. app_rw may change `status` and the Inbox
-- link only.
CREATE TABLE public.health_issues (
  id uuid NOT NULL DEFAULT gen_random_uuid(),
  tenant_id uuid NOT NULL,
  scan_id uuid NOT NULL,
  issue_key text NOT NULL,
  check_ids text[] NOT NULL,
  severity text NOT NULL,
  impact numeric(4, 3) NOT NULL,
  confidence numeric(4, 3) NOT NULL,
  effort smallint NOT NULL,
  priority numeric(4, 3) NOT NULL,
  root_cause text,
  label text NOT NULL,
  recommendation text NOT NULL,
  approval_required boolean NOT NULL DEFAULT true,
  status text NOT NULL DEFAULT 'open',
  fix jsonb,
  listing_issue_id uuid,
  created_at timestamptz NOT NULL DEFAULT now(),
  updated_at timestamptz NOT NULL DEFAULT now(),
  CONSTRAINT pk_health_issues PRIMARY KEY (id),
  CONSTRAINT uq_health_issues_tenant_id_id UNIQUE (tenant_id, id),
  CONSTRAINT uq_health_issues_scan_issue UNIQUE (tenant_id, scan_id, issue_key),
  CONSTRAINT fk_health_issues_tenant_id_tenants FOREIGN KEY (tenant_id)
    REFERENCES public.tenants (id) ON DELETE CASCADE,
  CONSTRAINT fk_health_issues_scan_id FOREIGN KEY (tenant_id, scan_id)
    REFERENCES public.health_scans (tenant_id, id),
  CONSTRAINT fk_health_issues_listing_issue_id FOREIGN KEY (tenant_id, listing_issue_id)
    REFERENCES public.listing_issues (tenant_id, id) ON DELETE SET NULL (listing_issue_id),
  CONSTRAINT ck_health_issues_issue_key
    CHECK (char_length(issue_key) BETWEEN 1 AND 120 AND issue_key ~ '^[a-z0-9_.:-]+$'),
  CONSTRAINT ck_health_issues_check_ids CHECK (
    cardinality(check_ids) BETWEEN 1 AND 20 AND array_position(check_ids, NULL) IS NULL
    AND array_to_string(check_ids, ',') ~ '^[TSAKC][0-9]{2}(,[TSAKC][0-9]{2})*$'
  ),
  CONSTRAINT ck_health_issues_severity CHECK (severity IN ('critical', 'high', 'medium', 'low')),
  CONSTRAINT ck_health_issues_impact CHECK (impact BETWEEN 0 AND 1),
  CONSTRAINT ck_health_issues_confidence CHECK (confidence BETWEEN 0 AND 1),
  CONSTRAINT ck_health_issues_effort CHECK (effort BETWEEN 1 AND 3),
  CONSTRAINT ck_health_issues_priority CHECK (priority BETWEEN 0 AND 1),
  CONSTRAINT ck_health_issues_root_cause CHECK (root_cause IN (
    'keyword_mapping_incomplete', 'facts_incomplete', 'wrong_fact', 'required_attribute_missing',
    'wrong_product_type')),
  CONSTRAINT ck_health_issues_label CHECK (label IN (
    'confirmed_violation', 'suspected_policy', 'content_quality', 'technical', 'unknown')),
  CONSTRAINT ck_health_issues_recommendation
    CHECK (char_length(recommendation) BETWEEN 1 AND 1000),
  CONSTRAINT ck_health_issues_approval_required CHECK (approval_required),
  CONSTRAINT ck_health_issues_status CHECK (status IN ('open', 'resolved', 'dismissed')),
  CONSTRAINT ck_health_issues_fix CHECK (
    jsonb_typeof(fix) = 'object' AND pg_column_size(fix) <= 65536
  )
);

CREATE TRIGGER set_updated_at BEFORE UPDATE ON public.health_issues
  FOR EACH ROW EXECUTE FUNCTION public.set_updated_at();

REVOKE UPDATE, DELETE, TRUNCATE ON public.health_issues FROM app_rw;
GRANT UPDATE (status, listing_issue_id) ON public.health_issues TO app_rw;
GRANT SELECT (id, tenant_id, scan_id, issue_key, check_ids, severity, impact, confidence, effort,
              priority, root_cause, label, approval_required, status, listing_issue_id, created_at,
              updated_at)
  ON public.health_issues TO app_ro, app_platform_ro;

ALTER TABLE public.health_issues ENABLE ROW LEVEL SECURITY;
ALTER TABLE public.health_issues FORCE ROW LEVEL SECURITY;
CREATE POLICY t_tenant ON public.health_issues TO app_rw
  USING (tenant_id = (SELECT public.app_tenant_id()))
  WITH CHECK (tenant_id = (SELECT public.app_tenant_id()));
CREATE POLICY t_platform ON public.health_issues FOR SELECT TO app_platform_ro, app_ro
  USING ((current_user IN ('app_platform_ro', 'app_ro')));
CREATE POLICY t_migrator ON public.health_issues TO migrator USING (true) WITH CHECK (true);
