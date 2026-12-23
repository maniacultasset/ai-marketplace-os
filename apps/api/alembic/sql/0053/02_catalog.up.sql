-- 0053/02_catalog.up.sql: `marketplace_error_catalog` is 0022's body plus one trailing column,
-- `from_snapshot` (false on every 0022 row), plus the codes only a stored snapshot has shown
-- (`from_snapshot` true, `issues` = the listings it was read on, no resolution). A code an adapter
-- issue already names keeps its one row. Still security_invoker, counts and dates only, and the
-- grants stay (CREATE OR REPLACE keeps them).
CREATE OR REPLACE VIEW public.marketplace_error_catalog WITH (security_invoker = true) AS
SELECT g.marketplace, g.marketplace_code, g.error_code, g.error_class, g.mapped, g.issues,
       g.occurrences, g.tenants, g.first_seen, g.last_seen, g.preview,
       (SELECT jsonb_object_agg(r.resolution, r.n)
          FROM (SELECT coalesce(i.resolution, 'open') AS resolution, count(*) AS n
                  FROM public.listing_issues i
                 WHERE i.source IN ('amazon_adapter', 'flipkart_adapter')
                   AND i.marketplace = g.marketplace
                   AND i.marketplace_code IS NOT DISTINCT FROM g.marketplace_code
                   AND i.error_code = g.error_code AND i.error_class = g.error_class
                 GROUP BY 1) r) AS resolutions,
       g.recurrence_rate,
       false AS from_snapshot
  FROM (SELECT li.marketplace, li.marketplace_code, li.error_code, li.error_class,
               bool_or(li.error_map_id IS NOT NULL) AS mapped,
               count(*) AS issues,
               sum(li.occurrences)::bigint AS occurrences,
               count(DISTINCT li.tenant_id) AS tenants,
               min(li.first_seen_at) AS first_seen,
               max(li.last_seen_at) AS last_seen,
               bool_or(li.dedupe_key LIKE '%|preview') AS preview,
               round(count(li.recurrence_of_id)::numeric / count(*), 3) AS recurrence_rate
          FROM public.listing_issues li
         WHERE li.source IN ('amazon_adapter', 'flipkart_adapter')
         GROUP BY li.marketplace, li.marketplace_code, li.error_code, li.error_class) g
UNION ALL
SELECT u.marketplace, u.marketplace_code, u.error_code, 'unknown', false, u.listings,
       u.occurrences, u.tenants, u.first_seen, u.last_seen, false, NULL::jsonb, 0::numeric, true
  FROM public.snapshot_unknown_codes() u
 WHERE NOT EXISTS (SELECT 1 FROM public.listing_issues i
                    WHERE i.source IN ('amazon_adapter', 'flipkart_adapter')
                      AND i.marketplace = u.marketplace
                      AND i.marketplace_code = u.marketplace_code);
