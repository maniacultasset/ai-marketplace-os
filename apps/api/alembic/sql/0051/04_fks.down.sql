-- 0051/04_fks.down.sql (local and CI only)
ALTER TABLE public.fee_tables
  DROP CONSTRAINT IF EXISTS fk_fee_tables_updated_by,
  DROP CONSTRAINT IF EXISTS fk_fee_tables_tenant_id_tenants;
