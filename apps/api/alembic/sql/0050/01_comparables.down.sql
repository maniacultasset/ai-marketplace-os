-- 0050/01_comparables.down.sql (local and CI only): 04's down has dropped the FKs; the downgrade
-- guard has already refused while a set exists. The policies go with it.
DROP TABLE public.comparables;
