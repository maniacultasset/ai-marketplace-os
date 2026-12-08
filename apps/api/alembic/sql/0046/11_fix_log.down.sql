-- 0046/11_fix_log.down.sql (local and CI only): the log triggers and the FK to the fix. The
-- backfilled rows go with the table (05).
DROP TRIGGER optimization_versions_log_state ON public.optimization_versions;
DROP TRIGGER optimization_versions_log_insert ON public.optimization_versions;
ALTER TABLE public.fix_events DROP CONSTRAINT fk_fix_events_fix_id;
