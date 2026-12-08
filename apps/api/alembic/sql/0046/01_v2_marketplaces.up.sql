-- 0046/01_v2_marketplaces.up.sql (Week 1 v1.1 item 3; DOC:134, 344, 462): the two listing-health
-- definition tables take the five contract marketplaces (`Marketplace`: amazon, flipkart, myntra,
-- meesho, nykaa), so a pack can be seeded for a marketplace before it has an adapter. Both tables
-- are small platform tables, so the CHECK is dropped, added again NOT VALID under the same name
-- and validated inside the transaction. The V1 tables (listings, accounts, templates, error maps)
-- keep `amazon` and `flipkart`.
ALTER TABLE public.evaluation_dimensions
  DROP CONSTRAINT IF EXISTS ck_evaluation_dimensions_marketplace,
  ADD CONSTRAINT ck_evaluation_dimensions_marketplace
    CHECK (marketplace IN ('amazon', 'flipkart', 'myntra', 'meesho', 'nykaa')) NOT VALID;
ALTER TABLE public.evaluation_dimensions VALIDATE CONSTRAINT ck_evaluation_dimensions_marketplace;
ALTER TABLE public.evaluation_checks
  DROP CONSTRAINT IF EXISTS ck_evaluation_checks_marketplace,
  ADD CONSTRAINT ck_evaluation_checks_marketplace
    CHECK (marketplace IN ('amazon', 'flipkart', 'myntra', 'meesho', 'nykaa')) NOT VALID;
ALTER TABLE public.evaluation_checks VALIDATE CONSTRAINT ck_evaluation_checks_marketplace;
