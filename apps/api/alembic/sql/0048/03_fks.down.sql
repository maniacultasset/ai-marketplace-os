-- 0048/03_fks.down.sql (local and CI only)
ALTER TABLE public.category_requests
  DROP CONSTRAINT IF EXISTS fk_category_requests_created_by,
  DROP CONSTRAINT IF EXISTS fk_category_requests_product_id,
  DROP CONSTRAINT IF EXISTS fk_category_requests_tenant_id_tenants;
