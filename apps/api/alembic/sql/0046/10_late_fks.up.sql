-- 0046/10_late_fks.up.sql: the FKs of the two new (empty in prod) tables that point at busy
-- tables, added last. ADD FOREIGN KEY takes SHARE ROW EXCLUSIVE on the referenced table, which
-- blocks its writers, so it is taken only here, in the final step, and held for the milliseconds
-- until the commit. Nothing is scanned on the busy side: the referencing tables are new.
ALTER TABLE public.fix_events
  ADD CONSTRAINT fk_fix_events_listing_id FOREIGN KEY (tenant_id, listing_id)
    REFERENCES public.listings (tenant_id, id),
  -- each version belongs to the event's listing
  ADD CONSTRAINT fk_fix_events_listing_id_prior_approved_version_id
    FOREIGN KEY (listing_id, prior_approved_version_id)
    REFERENCES public.listing_versions (listing_id, id),
  ADD CONSTRAINT fk_fix_events_listing_id_version_id FOREIGN KEY (listing_id, version_id)
    REFERENCES public.listing_versions (listing_id, id);
ALTER TABLE public.batch_items
  ADD CONSTRAINT fk_batch_items_listing_id FOREIGN KEY (tenant_id, listing_id)
    REFERENCES public.listings (tenant_id, id) ON DELETE SET NULL (listing_id),
  -- NO ACTION: products are soft-deleted; only the tenant purge removes them, after the items
  ADD CONSTRAINT fk_batch_items_product_id FOREIGN KEY (tenant_id, product_id)
    REFERENCES public.products (tenant_id, id);
