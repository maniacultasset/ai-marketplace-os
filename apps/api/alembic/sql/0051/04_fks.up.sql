-- 0051/04_fks.up.sql: every FK of `fee_tables`, at the tail. ADD FOREIGN KEY takes SHARE ROW
-- EXCLUSIVE on the referenced table (its writers wait, its readers do not) until the commit,
-- milliseconds later; nothing is scanned and the new table is empty. `tenants` first (its own
-- statement), then `tenant_memberships` (written on every sign-in, so last). NO ACTION but
-- `tenants`: a membership is only deactivated, never deleted, until the final purge's tenants
-- CASCADE (as 0048/03).
ALTER TABLE public.fee_tables
  ADD CONSTRAINT fk_fee_tables_tenant_id_tenants FOREIGN KEY (tenant_id)
    REFERENCES public.tenants (id) ON DELETE CASCADE;
ALTER TABLE public.fee_tables
  ADD CONSTRAINT fk_fee_tables_updated_by FOREIGN KEY (tenant_id, updated_by)
    REFERENCES public.tenant_memberships (tenant_id, user_id);
