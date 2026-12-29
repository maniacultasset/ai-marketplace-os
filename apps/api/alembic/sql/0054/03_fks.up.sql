-- 0054/03_fks.up.sql: the product FK of `comparables`, last, so the writers of `products` wait
-- only for the tail (at most the 5 s lock_timeout). The key is (tenant_id, product_id): a brand
-- can never name another brand's product. No stored row has a product yet, so nothing is checked.
-- CASCADE as the listing FK: a research has no meaning without its product.
ALTER TABLE public.comparables
  ADD CONSTRAINT fk_comparables_product_id FOREIGN KEY (tenant_id, product_id)
    REFERENCES public.products (tenant_id, id) ON DELETE CASCADE;
