-- 0050/01_comparables.up.sql (v2-6 W3CA-08, Week 3; DATABASE.md Appendix F): one stored
-- competitor refresh of a Kuinn listing: up to 10 other sellers' products of the same product
-- type (`items`), the seller's own item (`own`) and the search terms used (`query`), each in the
-- frozen competitor model's JSON (`api/v1/schemas/competitors.py`, W3CA-07). Prices inside are a
-- `MarketAmount` (Amazon's amount text exactly as given plus its currency): no column converts,
-- rounds or stores minor units (A3a open). The price position is derived from them at read.
-- One row per refresh job (`UNIQUE (tenant_id, job_run_id)`: a retried attempt writes one row);
-- the job row may be pruned later (`job_run_id` SET NULL in 04). The repository keeps the newest
-- 10 sets of a listing, so app_rw may SELECT, INSERT and DELETE, and never UPDATE. The gaps
-- columns of the v2-6 DDL are left out (W3-ADV-PRE; Q14: a later nullable expand).
-- `items`, `own` and `query` are other sellers' text or the search, never granted to the read
-- roles. No FK here: every FK is added in 04, so the busy tables are locked only at the tail.
CREATE TABLE public.comparables (
  id uuid NOT NULL DEFAULT gen_random_uuid(),
  tenant_id uuid NOT NULL,
  listing_id uuid NOT NULL,
  marketplace_account_id uuid NOT NULL,
  job_run_id uuid,
  anchor_sku text NOT NULL,
  anchor_asin text,
  query jsonb NOT NULL DEFAULT '[]'::jsonb,
  own jsonb,
  items jsonb NOT NULL DEFAULT '[]'::jsonb,
  pricing text NOT NULL,
  cannot_measure text[] NOT NULL DEFAULT '{}'::text[],
  partial boolean NOT NULL DEFAULT false,
  fetched_at timestamptz NOT NULL,
  created_at timestamptz NOT NULL DEFAULT now(),
  CONSTRAINT pk_comparables PRIMARY KEY (id),
  CONSTRAINT uq_comparables_tenant_id_id UNIQUE (tenant_id, id),
  CONSTRAINT uq_comparables_job_run_id UNIQUE (tenant_id, job_run_id),
  CONSTRAINT ck_comparables_anchor_sku CHECK (char_length(anchor_sku) BETWEEN 1 AND 200),
  CONSTRAINT ck_comparables_anchor_asin CHECK (anchor_asin ~ '^[A-Z0-9]{10}$'),
  CONSTRAINT ck_comparables_query CHECK (
    jsonb_typeof(query) = 'array' AND jsonb_array_length(query) <= 3
    AND pg_column_size(query) <= 262144
  ),
  CONSTRAINT ck_comparables_own CHECK (
    own IS NULL OR (jsonb_typeof(own) = 'object' AND pg_column_size(own) <= 262144)
  ),
  CONSTRAINT ck_comparables_items CHECK (
    jsonb_typeof(items) = 'array' AND jsonb_array_length(items) <= 10
    AND pg_column_size(items) <= 262144
  ),
  CONSTRAINT ck_comparables_pricing CHECK (pricing IN ('ok', 'partial', 'role_missing')),
  -- the closed `CannotMeasure` list of the competitor models, at most 10 entries, no NULL (the
  -- models refuse a repeat; the DB does not check it)
  CONSTRAINT ck_comparables_cannot_measure CHECK (
    cannot_measure <@ ARRAY['reviews', 'ratings', 'product_type', 'sales_rank', 'price',
                            'currency', 'too_few_prices', 'pricing_role_missing',
                            'marketplace_unsupported', 'marketplace_access_pending']::text[]
    AND cardinality(cannot_measure) <= 10
    AND array_position(cannot_measure, NULL) IS NULL
  )
);

-- the latest set of a listing and the keep-10 prune; also the listing FK's referencing side
CREATE INDEX ix_comparables_listing
  ON public.comparables (tenant_id, listing_id, fetched_at DESC);
-- the account FK's referencing side (NO ACTION): without it the account DELETE in the account
-- purge seq-scans this table
CREATE INDEX ix_comparables_marketplace_account
  ON public.comparables (tenant_id, marketplace_account_id);

-- app_rw: SELECT, INSERT and DELETE (the keep-10 prune); the 0000 default privileges also gave
-- UPDATE. The read roles never see the items, the own item, the query or the pricing state.
REVOKE UPDATE, TRUNCATE ON public.comparables FROM app_rw;
GRANT SELECT (id, tenant_id, listing_id, marketplace_account_id, job_run_id, anchor_sku,
              anchor_asin, cannot_measure, partial, fetched_at, created_at)
  ON public.comparables TO app_ro, app_platform_ro;

ALTER TABLE public.comparables ENABLE ROW LEVEL SECURITY;
ALTER TABLE public.comparables FORCE ROW LEVEL SECURITY;
CREATE POLICY t_tenant ON public.comparables TO app_rw
  USING (tenant_id = (SELECT public.app_tenant_id()))
  WITH CHECK (tenant_id = (SELECT public.app_tenant_id()));
CREATE POLICY t_platform ON public.comparables FOR SELECT TO app_platform_ro, app_ro
  USING ((current_user IN ('app_platform_ro', 'app_ro')));
CREATE POLICY t_migrator ON public.comparables TO migrator USING (true) WITH CHECK (true);
