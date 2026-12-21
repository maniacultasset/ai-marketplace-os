-- 0051/03_purge_order.up.sql: purge_tenant_order() is the head's body (0050/02_purge_order)
-- with `fee_tables` on its own last line: it references no table in the array and none
-- references it, so any place is FK-safe; it sits with `rules` (tenant settings).
CREATE OR REPLACE FUNCTION public.purge_tenant_order() RETURNS text[]
  LANGUAGE sql IMMUTABLE PARALLEL SAFE
BEGIN ATOMIC
  RETURN ARRAY[
    'photo_links',
    'image_candidates', 'listing_repairs', 'publish_field_results', 'listing_submissions',
    'listing_keyword_sets',
    'comparables',
    'health_check_results', 'health_issues', 'fix_events', 'optimization_versions', 'health_scans',
    'listing_snapshots', 'batch_items',
    'listing_issues',
    'human_tasks',
    'listing_items', 'review_decisions', 'validation_runs', 'agent_runs', 'performance',
    'import_rows', 'imports', 'import_column_maps', 'idempotency_keys', 'job_runs', 'batches',
    'listing_versions',
    'listings', 'oauth_states', 'refresh_tokens', 'variant_matrix_cells', 'images',
    'category_requests',
    'product_colourways', 'brand_chunks', 'brand_documents', 'marketplace_accounts', 'products',
    'sku_counters',
    'brand_profiles', 'business_parties', 'password_reset_links', 'invitations', 'rules',
    'fee_tables'];
END;
