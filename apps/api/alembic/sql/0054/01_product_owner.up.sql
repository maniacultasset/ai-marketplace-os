-- 0054/01_product_owner.up.sql (V2 Week 2, T10; DATABASE.md Appendix I): a stored research can
-- belong to a product that has no listing and no Amazon item yet. A row has exactly one owner:
-- `listing_id` or `product_id`. Every row stored before keeps its listing and needs no backfill;
-- code that knows only `listing_id` keeps writing and reading its own rows.
-- `product_id` is the style or the single product (a size uses its style's research).
-- `own_price` is the own price that was used, with where it came from and when: {amount, currency,
-- source, at} (`services/market_data/own_price.py`). It has a column of its own because the answer
-- models refuse an unknown key inside `own` and `items`.
-- Nothing is dropped or tightened. The CHECKs read the table once; it holds at most 10 rows per
-- listing. No FK here: it comes last (03), so `products` is locked only at the tail.
ALTER TABLE public.comparables
  ALTER COLUMN listing_id DROP NOT NULL,
  ADD COLUMN product_id uuid,
  ADD COLUMN own_price jsonb,
  ADD CONSTRAINT ck_comparables_owner CHECK (num_nonnulls(listing_id, product_id) = 1),
  ADD CONSTRAINT ck_comparables_own_price CHECK (
    own_price IS NULL OR (jsonb_typeof(own_price) = 'object' AND pg_column_size(own_price) <= 1024)
  );

-- the latest set of a product and its keep-10 prune; also the product FK's referencing side
CREATE INDEX ix_comparables_product
  ON public.comparables (tenant_id, product_id, fetched_at DESC) WHERE product_id IS NOT NULL;

-- the read roles see whose research it is, never the own price (as `own`, `items`, `query`)
GRANT SELECT (product_id) ON public.comparables TO app_ro, app_platform_ro;
