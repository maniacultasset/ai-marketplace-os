-- 0042/10_purge_order.up.sql: purge_tenant_order() is the head's body (0040/03_purge_order; 0041
-- leaves it alone) with the five listing-health tables ahead of what they reference: results and
-- issues before their scans, fixes before the scans and versions they name, scans before their
-- snapshots, and all five before listing_issues, job_runs, listing_versions, listings and
-- marketplace_accounts. The scan chain (`previous_scan_id`) is deleted in one statement, so its check passes at statement end.
CREATE OR REPLACE FUNCTION public.purge_tenant_order() RETURNS text[]
  LANGUAGE sql IMMUTABLE PARALLEL SAFE
BEGIN ATOMIC
  RETURN ARRAY[
    'photo_links',
    'image_candidates', 'listing_repairs', 'publish_field_results', 'listing_submissions',
    'health_check_results', 'health_issues', 'optimization_versions', 'health_scans',
    'listing_snapshots',
    'listing_issues',
    'human_tasks',
    'listing_items', 'review_decisions', 'validation_runs', 'agent_runs', 'performance',
    'import_rows', 'imports', 'import_column_maps', 'idempotency_keys', 'job_runs', 'batches',
    'listing_versions',
    'listings', 'oauth_states', 'refresh_tokens', 'variant_matrix_cells', 'images',
    'product_colourways', 'brand_chunks', 'brand_documents', 'marketplace_accounts', 'products',
    'sku_counters',
    'brand_profiles', 'business_parties', 'password_reset_links', 'invitations', 'rules'];
END;
