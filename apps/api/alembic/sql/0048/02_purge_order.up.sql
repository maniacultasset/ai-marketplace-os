-- 0048/02_purge_order.up.sql: purge_tenant_order() is the head's body (0047/02_purge_order)
-- with `category_requests` on its own line right before the `products` line: ahead of the
-- products it references (NO ACTION) and behind every listing table. `photo_links` and
-- `image_candidates` stay first. Its membership FK needs no place: `tenant_memberships` is never
-- in the array (the final purge's tenants CASCADE removes it after the data phase).
CREATE OR REPLACE FUNCTION public.purge_tenant_order() RETURNS text[]
  LANGUAGE sql IMMUTABLE PARALLEL SAFE
BEGIN ATOMIC
  RETURN ARRAY[
    'photo_links',
    'image_candidates', 'listing_repairs', 'publish_field_results', 'listing_submissions',
    'listing_keyword_sets',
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
