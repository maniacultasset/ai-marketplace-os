-- 0046/01_v2_marketplaces.down.sql (local and CI only): back to 0042's two values. The downgrade
-- guard has already refused while a definition row names myntra, meesho or nykaa.
ALTER TABLE public.evaluation_checks
  DROP CONSTRAINT IF EXISTS ck_evaluation_checks_marketplace,
  ADD CONSTRAINT ck_evaluation_checks_marketplace
    CHECK (marketplace IN ('amazon', 'flipkart')) NOT VALID;
ALTER TABLE public.evaluation_checks VALIDATE CONSTRAINT ck_evaluation_checks_marketplace;
ALTER TABLE public.evaluation_dimensions
  DROP CONSTRAINT IF EXISTS ck_evaluation_dimensions_marketplace,
  ADD CONSTRAINT ck_evaluation_dimensions_marketplace
    CHECK (marketplace IN ('amazon', 'flipkart')) NOT VALID;
ALTER TABLE public.evaluation_dimensions VALIDATE CONSTRAINT ck_evaluation_dimensions_marketplace;
