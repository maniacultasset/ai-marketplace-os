-- 0048/04_category_request_counts.up.sql (v2-7 CODE-PLAN B7; DATABASE.md Appendix E): the staff
-- aggregate, the only read of `words_key` outside a tenant. The read roles hold no grant on the
-- words or the key, so the staff CLI (`categories requests`, W3C-39) reads only this function,
-- through `platform_scope()` as app_platform_ro. Owned by the migrator and SECURITY DEFINER, so
-- it reads every tenant through `t_migrator`; only aggregates leave it. A key counts by name only
-- when at least two tenants typed it since `since`; every other key is folded into one
-- `(other, single tenant)` row, left out when there is nothing to fold. It never returns a tenant,
-- product or member id. EXECUTE: app_platform_ro only (app_ro inherits it, 0000 bootstrap).
-- BEGIN ATOMIC binds the body to the table, so the table cannot be dropped before the function.
CREATE FUNCTION public.category_request_counts(since timestamptz)
  RETURNS TABLE (words_key text, requests bigint, tenants bigint)
  LANGUAGE sql STABLE SECURITY DEFINER
  SET search_path = pg_catalog, public, pg_temp
BEGIN ATOMIC
  WITH recent AS (
    SELECT r.words_key, r.tenant_id FROM public.category_requests r WHERE r.created_at >= since
  ), shared AS (
    SELECT r.words_key FROM recent r GROUP BY r.words_key
    HAVING count(DISTINCT r.tenant_id) >= 2
  )
  SELECT r.words_key, count(*), count(DISTINCT r.tenant_id)
    FROM recent r WHERE r.words_key IN (SELECT s.words_key FROM shared s)
    GROUP BY r.words_key
  UNION ALL
  SELECT '(other, single tenant)', count(*), count(DISTINCT r.tenant_id)
    FROM recent r WHERE r.words_key NOT IN (SELECT s.words_key FROM shared s)
    HAVING count(*) > 0;
END;

REVOKE ALL ON FUNCTION public.category_request_counts(timestamptz) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION public.category_request_counts(timestamptz) TO app_platform_ro;
