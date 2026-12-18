-- 0048/03_fks.up.sql: every FK of `category_requests`, at the tail. ADD FOREIGN KEY takes SHARE
-- ROW EXCLUSIVE on the referenced table (its writers wait, its readers do not) until the commit,
-- milliseconds later; nothing is scanned and the new table is empty. `tenants` first (its own
-- statement), then `products` and `tenant_memberships` (written on every sign-in, so last).
-- All NO ACTION except `tenants`: the tenant purge deletes the requests before the products, and
-- a membership is only deactivated, never deleted, until the final purge's tenants CASCADE.
ALTER TABLE public.category_requests
  ADD CONSTRAINT fk_category_requests_tenant_id_tenants FOREIGN KEY (tenant_id)
    REFERENCES public.tenants (id) ON DELETE CASCADE;
ALTER TABLE public.category_requests
  -- products are soft-deleted: a request outlives its product's delete until the tenant purge
  ADD CONSTRAINT fk_category_requests_product_id FOREIGN KEY (tenant_id, product_id)
    REFERENCES public.products (tenant_id, id),
  ADD CONSTRAINT fk_category_requests_created_by FOREIGN KEY (tenant_id, created_by)
    REFERENCES public.tenant_memberships (tenant_id, user_id);
