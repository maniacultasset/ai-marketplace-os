-- 0047/01_listing_keyword_sets.down.sql (local and CI only): 04's down has dropped the FKs; the
-- downgrade guard has already refused while a set exists. The triggers and policies go with it.
DROP TABLE public.listing_keyword_sets;
