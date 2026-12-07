-- 0042/07_append_only_guard.down.sql (local and CI only)
DROP TRIGGER listing_health_append_only_truncate ON public.health_check_results;
DROP TRIGGER listing_health_append_only ON public.health_check_results;
DROP TRIGGER listing_health_append_only_truncate ON public.health_scans;
DROP TRIGGER listing_health_append_only ON public.health_scans;
DROP FUNCTION public.listing_health_append_only();
