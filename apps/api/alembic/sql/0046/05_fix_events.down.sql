-- 0046/05_fix_events.down.sql (local and CI only): the log triggers, their function, then the
-- table. The downgrade guard has already refused while any event other than a backfilled one
-- exists.
DROP TRIGGER optimization_versions_log_state ON public.optimization_versions;
DROP TRIGGER optimization_versions_log_insert ON public.optimization_versions;
DROP FUNCTION public.optimization_versions_log();
DROP TABLE public.fix_events;
