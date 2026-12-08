-- 0046/05_fix_events.down.sql (local and CI only): the log function, then the table (11_fix_log's
-- down has dropped the triggers and the FK to the fix). The downgrade guard has already refused
-- while any event other than a backfilled one exists.
DROP FUNCTION public.optimization_versions_log();
DROP TABLE public.fix_events;
