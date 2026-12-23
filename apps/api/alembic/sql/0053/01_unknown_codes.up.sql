-- 0053/01_unknown_codes.up.sql (ERR-01; DATABASE.md Appendix I): the unknown codes the catalog
-- import, the monitor and a scan refresh stored in `listing_snapshots.normalised_errors`, for the
-- staff error catalogue. The read roles hold no grant on that column (it carries the marketplace's
-- message text), so staff read only this function: migrator-owned and SECURITY DEFINER, as
-- `category_request_counts` (0048). It returns codes, counts and dates: no text, tenant, account,
-- SKU or listing id. Only a value shaped like a code leaves it, never `none` (an issue that
-- came with no code). A code an enabled map row now names is left out: the stored items keep the
-- class they were read with.
-- EXECUTE: app_platform_ro only (app_ro inherits it, 0000 bootstrap).
CREATE FUNCTION public.snapshot_unknown_codes()
  RETURNS TABLE (marketplace text, marketplace_code text, error_code text, listings bigint,
                 occurrences bigint, tenants bigint, first_seen timestamptz, last_seen timestamptz)
  LANGUAGE sql STABLE SECURITY DEFINER
  SET search_path = pg_catalog, public, pg_temp
BEGIN ATOMIC
  SELECT s.marketplace, e.item ->> 'raw_code', e.item ->> 'error_code',
         count(DISTINCT (s.marketplace_account_id, s.seller_sku)), count(DISTINCT s.id),
         count(DISTINCT s.tenant_id), min(s.fetched_at), max(s.fetched_at)
    FROM public.listing_snapshots s
   CROSS JOIN LATERAL jsonb_array_elements(s.normalised_errors) AS e(item)
   WHERE s.normalised_errors @> '[{"error_class": "unknown"}]'::jsonb
     AND e.item ->> 'error_class' = 'unknown'
     AND e.item ->> 'raw_code' ~ '^[0-9A-Za-z_.:-]{1,128}$'
     AND e.item ->> 'raw_code' <> 'none'
     AND e.item ->> 'error_code' ~ '^[A-Z_]{1,64}$'
     AND NOT EXISTS (SELECT 1 FROM public.marketplace_error_map m
                      WHERE m.enabled AND m.marketplace = s.marketplace AND m.match_on = 'code'
                        AND m.raw_value = e.item ->> 'raw_code')
   GROUP BY s.marketplace, e.item ->> 'raw_code', e.item ->> 'error_code';
END;

REVOKE ALL ON FUNCTION public.snapshot_unknown_codes() FROM PUBLIC;
GRANT EXECUTE ON FUNCTION public.snapshot_unknown_codes() TO app_platform_ro;
