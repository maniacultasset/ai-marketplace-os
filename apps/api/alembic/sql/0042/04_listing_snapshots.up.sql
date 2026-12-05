-- 0042/04_listing_snapshots.up.sql (V2 M1-03; TL:455): what a marketplace showed for one seller SKU
-- at `fetched_at`, read by the status sync, the catalog import, monitoring or a fix check
-- (`origin`). Append-only by grant: app_rw may SELECT and INSERT, never UPDATE or DELETE; the
-- tenant and account purges run as migrator. Written by v2-1.
-- `listing_id` is the Kuinn listing the SKU belongs to (NULL = not in Kuinn); deleting the listing
-- clears only `listing_id` (`SET NULL (listing_id)`, PG 15+, as 0003 import_rows), never
-- `tenant_id`. `(marketplace_account_id, marketplace)` matches the account's own marketplace
-- (`uq_ma_id_marketplace`). The five jsonb columns hold seller and marketplace text, so the read
-- roles get every other column, and each is capped at 1 MiB.
CREATE TABLE public.listing_snapshots (
  id uuid NOT NULL DEFAULT gen_random_uuid(),
  tenant_id uuid NOT NULL,
  marketplace_account_id uuid NOT NULL,
  marketplace text NOT NULL,
  seller_sku text NOT NULL,
  asin text,
  listing_id uuid,
  origin text NOT NULL,
  product_type text,
  statuses text[] NOT NULL DEFAULT '{}'::text[],
  suppressed boolean NOT NULL DEFAULT false,
  suppressed_signal text,
  attributes jsonb NOT NULL DEFAULT '{}'::jsonb,
  issues jsonb NOT NULL DEFAULT '[]'::jsonb,
  offers jsonb NOT NULL DEFAULT '[]'::jsonb,
  content jsonb NOT NULL DEFAULT '{}'::jsonb,
  content_digest bytea NOT NULL,
  changes jsonb,
  fetched_at timestamptz NOT NULL,
  created_at timestamptz NOT NULL DEFAULT now(),
  CONSTRAINT pk_listing_snapshots PRIMARY KEY (id),
  CONSTRAINT uq_listing_snapshots_tenant_id_id UNIQUE (tenant_id, id),
  CONSTRAINT fk_listing_snapshots_tenant_id_tenants FOREIGN KEY (tenant_id)
    REFERENCES public.tenants (id) ON DELETE CASCADE,
  CONSTRAINT fk_listing_snapshots_marketplace_account_id
    FOREIGN KEY (tenant_id, marketplace_account_id)
    REFERENCES public.marketplace_accounts (tenant_id, id),
  CONSTRAINT fk_listing_snapshots_marketplace_account_id_marketplace
    FOREIGN KEY (marketplace_account_id, marketplace)
    REFERENCES public.marketplace_accounts (id, marketplace),
  CONSTRAINT fk_listing_snapshots_listing_id FOREIGN KEY (tenant_id, listing_id)
    REFERENCES public.listings (tenant_id, id) ON DELETE SET NULL (listing_id),
  CONSTRAINT ck_listing_snapshots_marketplace CHECK (marketplace IN ('amazon', 'flipkart')),
  CONSTRAINT ck_listing_snapshots_seller_sku CHECK (char_length(seller_sku) BETWEEN 1 AND 200),
  CONSTRAINT ck_listing_snapshots_origin
    CHECK (origin IN ('status_sync', 'catalog_import', 'monitor', 'fix_verify')),
  CONSTRAINT ck_listing_snapshots_suppressed_signal CHECK (
    suppressed_signal IN ('search_suppressed', 'listing_suppressed', 'buyable_not_discoverable')
  ),
  -- a signal exactly when the listing is suppressed (O19, v2-1's request)
  CONSTRAINT ck_listing_snapshots_suppressed CHECK ((suppressed_signal IS NULL) = (NOT suppressed)),
  CONSTRAINT ck_listing_snapshots_content_digest CHECK (octet_length(content_digest) = 32),
  CONSTRAINT ck_listing_snapshots_attributes CHECK (
    jsonb_typeof(attributes) = 'object' AND pg_column_size(attributes) <= 1048576
  ),
  CONSTRAINT ck_listing_snapshots_issues CHECK (
    jsonb_typeof(issues) = 'array' AND pg_column_size(issues) <= 1048576
  ),
  CONSTRAINT ck_listing_snapshots_offers CHECK (
    jsonb_typeof(offers) = 'array' AND pg_column_size(offers) <= 1048576
  ),
  CONSTRAINT ck_listing_snapshots_content CHECK (
    jsonb_typeof(content) = 'object' AND pg_column_size(content) <= 1048576
  ),
  CONSTRAINT ck_listing_snapshots_changes CHECK (
    jsonb_typeof(changes) = 'object' AND pg_column_size(changes) <= 1048576
  )
);

-- the latest row per SKU (v2-1), per listing (v2-3 CR2), and digest reuse
CREATE INDEX ix_listing_snapshots_sku ON public.listing_snapshots
  (tenant_id, marketplace_account_id, seller_sku, fetched_at DESC);
CREATE INDEX ix_listing_snapshots_listing ON public.listing_snapshots
  (tenant_id, listing_id, fetched_at DESC);
CREATE INDEX ix_listing_snapshots_digest ON public.listing_snapshots (tenant_id, content_digest);

-- append-only by grant: the 0000 default privileges also gave app_rw UPDATE and DELETE
REVOKE UPDATE, DELETE, TRUNCATE ON public.listing_snapshots FROM app_rw;
GRANT SELECT (id, tenant_id, marketplace_account_id, marketplace, seller_sku, asin, listing_id,
              origin, product_type, statuses, suppressed, suppressed_signal, content_digest,
              fetched_at, created_at)
  ON public.listing_snapshots TO app_ro, app_platform_ro;

ALTER TABLE public.listing_snapshots ENABLE ROW LEVEL SECURITY;
ALTER TABLE public.listing_snapshots FORCE ROW LEVEL SECURITY;
CREATE POLICY t_tenant ON public.listing_snapshots TO app_rw
  USING (tenant_id = (SELECT public.app_tenant_id()))
  WITH CHECK (tenant_id = (SELECT public.app_tenant_id()));
CREATE POLICY t_platform ON public.listing_snapshots FOR SELECT TO app_platform_ro, app_ro
  USING ((current_user IN ('app_platform_ro', 'app_ro')));
CREATE POLICY t_migrator ON public.listing_snapshots TO migrator USING (true) WITH CHECK (true);
