-- 0050/04_fks.down.sql (local and CI only)
ALTER TABLE public.comparables
  DROP CONSTRAINT IF EXISTS fk_comparables_job_run_id,
  DROP CONSTRAINT IF EXISTS fk_comparables_marketplace_account_id,
  DROP CONSTRAINT IF EXISTS fk_comparables_listing_id,
  DROP CONSTRAINT IF EXISTS fk_comparables_tenant_id_tenants;
