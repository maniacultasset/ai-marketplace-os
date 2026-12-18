-- 0048/01_category_requests.down.sql (local and CI only): 03's down has dropped the FKs; the
-- downgrade guard has already refused while a request exists. The trigger and policies go with it.
DROP TABLE public.category_requests;
