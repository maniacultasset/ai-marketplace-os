-- 0042/03_platform_guards.up.sql: the `category_templates` rule (0004/14) on the two definition
-- tables: content is immutable and only `is_current` moves (a promotion is two ordered UPDATEs);
-- no DELETE at all (a scan pins its `checks_version` forever, and these rows have no tenant, so no
-- purge GUC applies). Refusals → GRD01. app_rw keeps SELECT only (the 0000 default privileges
-- also gave it INSERT, UPDATE and DELETE); the two read-only roles get SELECT.
-- audit_allowlist() is the head's body (0038/02_audit_allowlist; 0039 to 0041 leave it alone) with
-- `evaluation_checks` on `is_current`: the `checks load` CLI audits each promotion, as `rules load`
-- audits `rules`.
CREATE FUNCTION public.evaluation_defs_guard() RETURNS trigger
  LANGUAGE plpgsql
  SET search_path = pg_catalog, public, pg_temp
AS $$
BEGIN
  IF TG_OP = 'DELETE' THEN
    RAISE EXCEPTION '% rows are never deleted (a new checks_version supersedes them)',
      TG_TABLE_NAME USING ERRCODE = 'GRD01';
  END IF;
  IF (to_jsonb(NEW) - 'is_current') IS DISTINCT FROM (to_jsonb(OLD) - 'is_current') THEN
    RAISE EXCEPTION '% content is immutable; only is_current moves', TG_TABLE_NAME
      USING ERRCODE = 'GRD01';
  END IF;
  RETURN NEW;
END
$$;

CREATE TRIGGER evaluation_defs_guard BEFORE UPDATE OR DELETE ON public.evaluation_dimensions
  FOR EACH ROW EXECUTE FUNCTION public.evaluation_defs_guard();
CREATE TRIGGER evaluation_defs_guard BEFORE UPDATE OR DELETE ON public.evaluation_checks
  FOR EACH ROW EXECUTE FUNCTION public.evaluation_defs_guard();

REVOKE INSERT, UPDATE, DELETE, TRUNCATE
  ON public.evaluation_dimensions, public.evaluation_checks FROM app_rw;
GRANT SELECT ON public.evaluation_dimensions, public.evaluation_checks
  TO app_rw, app_ro, app_platform_ro;

CREATE OR REPLACE FUNCTION public.audit_allowlist(p_entity_type text) RETURNS text[]
  LANGUAGE plpgsql IMMUTABLE PARALLEL SAFE
  SET search_path = pg_catalog, public, pg_temp
AS $$
BEGIN
  RETURN CASE p_entity_type
    WHEN 'product' THEN ARRAY['attributes', 'provenance']
    WHEN 'brand_profile' THEN ARRAY['provenance', 'brand_voice']
    WHEN 'listing' THEN ARRAY['status', 'status_reason', 'paused_at', 'archived_at']
    WHEN 'rules' THEN ARRAY['enabled']
    WHEN 'membership' THEN ARRAY['role', 'is_active']
    WHEN 'tenant' THEN ARRAY['name', 'tone', 'guidelines', 'glossary', 'owner_self_approval',
                                  'auto_fix_enabled']
    WHEN 'marketplace_account' THEN ARRAY['status', 'settings']
    WHEN 'business_party' THEN ARRAY['roles', 'source']
    WHEN 'category_template' THEN ARRAY['marketplace', 'category']
    WHEN 'job_run' THEN ARRAY['kind', 'status', 'parent_job_id']
    WHEN 'image' THEN ARRAY['slot', 'status', 'deleted_at']
    WHEN 'listing_issue' THEN ARRAY['status', 'resolution']
    WHEN 'marketplace_error_map' THEN ARRAY['enabled']
    WHEN 'brand_document' THEN ARRAY[]::text[]
    WHEN 'user' THEN ARRAY[]::text[]
    WHEN 'product_type_definition' THEN ARRAY['marketplace_id', 'product_type', 'requirements',
                                              'locale', 'product_type_version']
    WHEN 'invitation' THEN ARRAY['role']
    WHEN 'image_candidate' THEN ARRAY['kind', 'status']
    WHEN 'listing_repair' THEN ARRAY['rule', 'attribute']
    WHEN 'marketplace_error_proposal' THEN ARRAY['status']
    WHEN 'evaluation_checks' THEN ARRAY['is_current']
    ELSE public.audit_unknown_entity(p_entity_type)
  END;
END
$$;
