-- 0048/04_category_request_counts.down.sql (local and CI only): runs first in the downgrade, so
-- the table it reads is dropped after it (01's down).
DROP FUNCTION public.category_request_counts(timestamptz);
