-- 0047/04_fks.up.sql: every FK of `listing_keyword_sets`, at B's tail. ADD FOREIGN KEY takes
-- SHARE ROW EXCLUSIVE on the referenced table (its writers wait, its readers do not) until the
-- commit, milliseconds later; nothing is scanned on the busy side and the new table is empty.
-- Lock order: `tenants` first (its own statement), then listings, versions, snapshots, scans: the
-- order status sync (listing, then snapshot) and the scan store (snapshot, then scan) take them.
-- All NO ACTION except `tenants`; both purges delete the sets before what they reference.
ALTER TABLE public.listing_keyword_sets
  ADD CONSTRAINT fk_listing_keyword_sets_tenant_id_tenants FOREIGN KEY (tenant_id)
    REFERENCES public.tenants (id) ON DELETE CASCADE;
ALTER TABLE public.listing_keyword_sets
  ADD CONSTRAINT fk_listing_keyword_sets_listing_id FOREIGN KEY (tenant_id, listing_id)
    REFERENCES public.listings (tenant_id, id),
  ADD CONSTRAINT fk_listing_keyword_sets_listing_version_id
    FOREIGN KEY (tenant_id, listing_version_id) REFERENCES public.listing_versions (tenant_id, id),
  -- the version belongs to the set's listing (uq_listing_versions_listing_id_id)
  ADD CONSTRAINT fk_listing_keyword_sets_listing_id_listing_version_id
    FOREIGN KEY (listing_id, listing_version_id) REFERENCES public.listing_versions (listing_id, id),
  ADD CONSTRAINT fk_listing_keyword_sets_snapshot_id FOREIGN KEY (tenant_id, snapshot_id)
    REFERENCES public.listing_snapshots (tenant_id, id),
  ADD CONSTRAINT fk_listing_keyword_sets_scan_id FOREIGN KEY (tenant_id, scan_id)
    REFERENCES public.health_scans (tenant_id, id);
