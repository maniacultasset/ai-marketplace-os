-- 0046/10_late_fks.down.sql (local and CI only)
ALTER TABLE public.batch_items
  DROP CONSTRAINT fk_batch_items_batch_id,
  DROP CONSTRAINT fk_batch_items_product_id,
  DROP CONSTRAINT fk_batch_items_listing_id;
ALTER TABLE public.fix_events
  DROP CONSTRAINT fk_fix_events_listing_id_version_id,
  DROP CONSTRAINT fk_fix_events_listing_id_prior_approved_version_id,
  DROP CONSTRAINT fk_fix_events_listing_id;
