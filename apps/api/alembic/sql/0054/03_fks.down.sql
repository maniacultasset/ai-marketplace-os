-- 0054/03_fks.down.sql (local and CI only).
ALTER TABLE public.comparables DROP CONSTRAINT IF EXISTS fk_comparables_product_id;
