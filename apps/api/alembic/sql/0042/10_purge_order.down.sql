-- 0042/10_purge_order.down.sql (local and CI only): the parent's body (0040/03_purge_order)
-- It refuses first while any listing-health row exists: dropping the five tables would lose them.
DO $$
BEGIN
  IF EXISTS (SELECT 1 FROM public.listing_snapshots)
     OR EXISTS (SELECT 1 FROM public.health_scans)
     OR EXISTS (SELECT 1 FROM public.health_check_results)
     OR EXISTS (SELECT 1 FROM public.health_issues)
     OR EXISTS (SELECT 1 FROM public.optimization_versions) THEN
    RAISE EXCEPTION '0042 downgrade refused: listing-health rows exist'
      USING ERRCODE = 'GRD01';
  END IF;
END
$$;
CREATE OR REPLACE FUNCTION public.purge_tenant_order() RETURNS text[]
  LANGUAGE sql IMMUTABLE PARALLEL SAFE
BEGIN ATOMIC
  RETURN ARRAY[
    'photo_links',
    'image_candidates', 'listing_repairs', 'publish_field_results', 'listing_submissions', 'listing_issues',
    'human_tasks',
    'listing_items', 'review_decisions', 'validation_runs', 'agent_runs', 'performance',
    'import_rows', 'imports', 'import_column_maps', 'idempotency_keys', 'job_runs', 'batches',
    'listing_versions',
    'listings', 'oauth_states', 'refresh_tokens', 'variant_matrix_cells', 'images',
    'product_colourways', 'brand_chunks', 'brand_documents', 'marketplace_accounts', 'products',
    'sku_counters',
    'brand_profiles', 'business_parties', 'password_reset_links', 'invitations', 'rules'];
END;
