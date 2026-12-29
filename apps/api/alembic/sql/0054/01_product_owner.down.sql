-- 0054/01_product_owner.down.sql (local and CI only): 03's down has dropped the FK; the downgrade
-- guard has already refused while a row has a product or an own price, so every row left has a
-- listing. Dropping the column takes its grant with it.
DROP INDEX public.ix_comparables_product;
ALTER TABLE public.comparables
  DROP CONSTRAINT ck_comparables_own_price,
  DROP CONSTRAINT ck_comparables_owner,
  DROP COLUMN own_price,
  DROP COLUMN product_id,
  ALTER COLUMN listing_id SET NOT NULL;
