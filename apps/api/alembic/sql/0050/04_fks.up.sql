-- 0050/04_fks.up.sql: every FK of `comparables`, at the tail. ADD FOREIGN KEY takes SHARE ROW
-- EXCLUSIVE on the referenced table (its writers wait, its readers do not) until the commit,
-- milliseconds later; nothing is scanned on the busy side and the new table is empty.
-- Lock order: `tenants` first (its own statement), then listings, marketplace accounts and job
-- runs. The listing FK cascades (a set has no meaning without its listing); the job FK clears
-- only `job_run_id` when job retention deletes the job row (`SET NULL (job_run_id)`, PG 15+, as
-- 0042 health_scans); the account FK is NO ACTION: the account purge deletes the account's sets
-- first (03).
ALTER TABLE public.comparables
  ADD CONSTRAINT fk_comparables_tenant_id_tenants FOREIGN KEY (tenant_id)
    REFERENCES public.tenants (id) ON DELETE CASCADE;
ALTER TABLE public.comparables
  ADD CONSTRAINT fk_comparables_listing_id FOREIGN KEY (tenant_id, listing_id)
    REFERENCES public.listings (tenant_id, id) ON DELETE CASCADE,
  ADD CONSTRAINT fk_comparables_marketplace_account_id
    FOREIGN KEY (tenant_id, marketplace_account_id)
    REFERENCES public.marketplace_accounts (tenant_id, id),
  ADD CONSTRAINT fk_comparables_job_run_id FOREIGN KEY (tenant_id, job_run_id)
    REFERENCES public.job_runs (tenant_id, id) ON DELETE SET NULL (job_run_id);
