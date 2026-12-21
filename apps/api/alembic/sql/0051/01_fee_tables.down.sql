-- 0051/01_fee_tables.down.sql (local and CI only): 04's down has dropped the FKs; the downgrade
-- guard has already refused while a row exists. The trigger and policies go with it.
DROP TABLE public.fee_tables;
