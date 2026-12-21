-- 0051/01_fee_tables.up.sql (v2-6 PROFIT-06a, Week 4; DATABASE.md Appendix H): a brand's own fee
-- table for one marketplace and category (Q37: tenant-owned; nothing is seeded, so a missing row
-- reads `not_set` in the service). `rules` is opaque here: the API model (`FeeRules`) checks its
-- shape; the DB checks only that it is an object of at most 16 KiB. No fee, rate or GST value
-- lives in this file. `id` has no default: the service derives it (uuid5 of the tenant,
-- marketplace and category). `version` starts at 1 and goes up by one per saved change (the
-- If-Match of the update). The marketplace list is all 5 `Marketplace` values (Q48). `category`
-- is a `Slug`; it is checked against category_templates in the service, not by an FK (Q49).
-- No FK here: every FK is added in 04, so the referenced tables are locked only at the tail.
CREATE TABLE public.fee_tables (
  id uuid NOT NULL,
  tenant_id uuid NOT NULL,
  marketplace text NOT NULL,
  category text NOT NULL,
  rules jsonb NOT NULL,
  version integer NOT NULL,
  updated_by uuid NOT NULL,
  updated_at timestamptz NOT NULL DEFAULT now(),
  created_at timestamptz NOT NULL DEFAULT now(),
  CONSTRAINT pk_fee_tables PRIMARY KEY (id),
  CONSTRAINT uq_fee_tables_tenant_id_id UNIQUE (tenant_id, id),
  CONSTRAINT uq_fee_tables_pair UNIQUE (tenant_id, marketplace, category),
  CONSTRAINT ck_fee_tables_marketplace
    CHECK (marketplace IN ('amazon', 'flipkart', 'myntra', 'meesho', 'nykaa')),
  CONSTRAINT ck_fee_tables_category CHECK (category ~ '^[a-z0-9_]{2,64}$'),
  CONSTRAINT ck_fee_tables_rules
    CHECK (jsonb_typeof(rules) = 'object' AND pg_column_size(rules) <= 16384),
  CONSTRAINT ck_fee_tables_version CHECK (version >= 1)
);

-- the membership FK's referencing side
CREATE INDEX ix_fee_tables_updated_by ON public.fee_tables (tenant_id, updated_by);

CREATE TRIGGER set_updated_at BEFORE UPDATE ON public.fee_tables
  FOR EACH ROW EXECUTE FUNCTION public.set_updated_at();

-- app_rw: SELECT, INSERT, and UPDATE of the rules, the version, who and when only (the 0000
-- default privileges also gave UPDATE of every column and DELETE). So `tenant_id`, `marketplace`
-- and `category` never change, and nothing deletes a row but the tenant purge. The read roles
-- never see the rules.
REVOKE UPDATE, DELETE, TRUNCATE ON public.fee_tables FROM app_rw;
GRANT UPDATE (rules, version, updated_by, updated_at) ON public.fee_tables TO app_rw;
GRANT SELECT (id, tenant_id, marketplace, category, version, updated_by, updated_at, created_at)
  ON public.fee_tables TO app_ro, app_platform_ro;

ALTER TABLE public.fee_tables ENABLE ROW LEVEL SECURITY;
ALTER TABLE public.fee_tables FORCE ROW LEVEL SECURITY;
CREATE POLICY t_tenant ON public.fee_tables TO app_rw
  USING (tenant_id = (SELECT public.app_tenant_id()))
  WITH CHECK (tenant_id = (SELECT public.app_tenant_id()));
CREATE POLICY t_platform ON public.fee_tables FOR SELECT TO app_platform_ro, app_ro
  USING ((current_user IN ('app_platform_ro', 'app_ro')));
CREATE POLICY t_migrator ON public.fee_tables TO migrator USING (true) WITH CHECK (true);
