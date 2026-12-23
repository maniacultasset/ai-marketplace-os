-- 0053/01_unknown_codes.down.sql (local and CI only): runs after 02's down, which drops its reader.
DROP FUNCTION public.snapshot_unknown_codes();
