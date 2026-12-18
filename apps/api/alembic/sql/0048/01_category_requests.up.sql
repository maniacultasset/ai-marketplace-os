-- 0048/01_category_requests.up.sql (v2-7 P4, Week 3; DATABASE.md Appendix E): the seller's own
-- words for a category Kuinn does not offer ("My category isn't here"), at most one row per
-- product (`uq_category_requests_product`; the service's upsert replaces the words in place) and
-- any number without a product (the service caps those at 100 a day per tenant).
-- `words` is NFC-normalised and trimmed by the service, which also refuses every Cc, Cf, Zl and
-- Zp character except U+200C and U+200D (the Indic joiners, kept on purpose); the CHECK here is
-- the narrower backstop (`[[:cntrl:]]`, which the joiners and U+2028 pass). `words_key` is the
-- words casefolded with whitespace runs single-spaced: a casefold can grow a string up to 3x
-- (`ß` -> `ss`), so 1..360. Both are the seller's text, so neither is granted to the read roles
-- (the staff read is the 04 aggregate).
-- No FK here: every FK is added in 03, so the referenced tables are locked only at the tail.
CREATE TABLE public.category_requests (
  id uuid NOT NULL DEFAULT gen_random_uuid(),
  tenant_id uuid NOT NULL,
  product_id uuid,
  words text NOT NULL,
  words_key text NOT NULL,
  created_by uuid NOT NULL,
  created_at timestamptz NOT NULL DEFAULT now(),
  updated_at timestamptz NOT NULL DEFAULT now(),
  CONSTRAINT pk_category_requests PRIMARY KEY (id),
  CONSTRAINT uq_category_requests_tenant_id_id UNIQUE (tenant_id, id),
  CONSTRAINT ck_category_requests_words
    CHECK (char_length(words) BETWEEN 1 AND 120 AND words !~ '[[:cntrl:]]'),
  CONSTRAINT ck_category_requests_words_key
    CHECK (char_length(words_key) BETWEEN 1 AND 360 AND words_key !~ '[[:cntrl:]]')
);

-- one request per product; also the product FK's referencing side (`product_id = $1` implies
-- NOT NULL, so the RI check of a product DELETE uses it)
CREATE UNIQUE INDEX uq_category_requests_product
  ON public.category_requests (tenant_id, product_id) WHERE product_id IS NOT NULL;
-- the daily cap without a product (count since UTC midnight), and the tenant FK's side
CREATE INDEX ix_category_requests_created
  ON public.category_requests (tenant_id, created_at);
-- the membership FK's referencing side
CREATE INDEX ix_category_requests_created_by
  ON public.category_requests (tenant_id, created_by);

CREATE TRIGGER set_updated_at BEFORE UPDATE ON public.category_requests
  FOR EACH ROW EXECUTE FUNCTION public.set_updated_at();

-- app_rw: SELECT, INSERT, and UPDATE of the words, the key and the time only (the 0000 default
-- privileges also gave UPDATE of every column and DELETE); the read roles never see the words
REVOKE UPDATE, DELETE, TRUNCATE ON public.category_requests FROM app_rw;
GRANT UPDATE (words, words_key, updated_at) ON public.category_requests TO app_rw;
GRANT SELECT (id, tenant_id, product_id, created_by, created_at, updated_at)
  ON public.category_requests TO app_ro, app_platform_ro;

ALTER TABLE public.category_requests ENABLE ROW LEVEL SECURITY;
ALTER TABLE public.category_requests FORCE ROW LEVEL SECURITY;
CREATE POLICY t_tenant ON public.category_requests TO app_rw
  USING (tenant_id = (SELECT public.app_tenant_id()))
  WITH CHECK (tenant_id = (SELECT public.app_tenant_id()));
CREATE POLICY t_platform ON public.category_requests FOR SELECT TO app_platform_ro, app_ro
  USING ((current_user IN ('app_platform_ro', 'app_ro')));
CREATE POLICY t_migrator ON public.category_requests TO migrator USING (true) WITH CHECK (true);
