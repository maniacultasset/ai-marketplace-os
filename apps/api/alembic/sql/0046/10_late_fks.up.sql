-- 0046/10_late_fks.up.sql: the FKs of the two new tables that point at busy tables, added near the
-- end. ADD FOREIGN KEY takes SHARE ROW EXCLUSIVE on the referenced table (its writers wait, its
-- readers do not), so it is taken only here and held until the commit, milliseconds later. Nothing
-- is scanned on the busy side, and the new tables are empty (the fix events are backfilled in 11).
-- Order: listings, listing_versions, products, batches, then optimization_versions in 11, as the
-- fix request locks listings before optimization_versions.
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
    REFERENCES public.products (tenant_id, id),
  -- NO ACTION: batches are deleted only by the tenant purge, after their items
  ADD CONSTRAINT fk_batch_items_batch_id FOREIGN KEY (tenant_id, batch_id)
    REFERENCES public.batches (tenant_id, id);
