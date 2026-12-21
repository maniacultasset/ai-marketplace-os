-- 0051/02_audit_allowlist.up.sql: audit_allowlist() is the head's body (0046/03_audit_allowlist;
-- 0047, 0048, 0050 and 0052 leave it alone) with `fee_table`: a fee-table save is audited with its
-- pair, its version and a digest of the rules, never the rules themselves (v2-6 B6).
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
    WHEN 'marketplace_capabilities' THEN ARRAY['is_current']
    WHEN 'fee_table' THEN ARRAY['marketplace', 'category', 'version', 'rules_digest']
    ELSE public.audit_unknown_entity(p_entity_type)
  END;
END
$$;
