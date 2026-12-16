-- 0047/04_fks.down.sql (local and CI only)
ALTER TABLE public.listing_keyword_sets
  DROP CONSTRAINT IF EXISTS fk_listing_keyword_sets_scan_id,
  DROP CONSTRAINT IF EXISTS fk_listing_keyword_sets_snapshot_id,
  DROP CONSTRAINT IF EXISTS fk_listing_keyword_sets_listing_id_listing_version_id,
  DROP CONSTRAINT IF EXISTS fk_listing_keyword_sets_listing_version_id,
  DROP CONSTRAINT IF EXISTS fk_listing_keyword_sets_listing_id,
  DROP CONSTRAINT IF EXISTS fk_listing_keyword_sets_tenant_id_tenants;
