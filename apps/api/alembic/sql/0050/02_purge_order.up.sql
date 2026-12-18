-- 0050/02_purge_order.up.sql: purge_tenant_order() is the head's body (0048/02_purge_order)
-- with `comparables` on its own line right after `listing_keyword_sets`: ahead of the job runs,
-- scans, listings and marketplace accounts it references. `photo_links` and `image_candidates`
-- stay first.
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
    'brand_profiles', 'business_parties', 'password_reset_links', 'invitations', 'rules'];
END;
