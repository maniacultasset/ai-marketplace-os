-- 0046/02_marketplace_capabilities.up.sql (Week 1 v1.1 items 3, 6; DOC:284, 322, 335, 337, 466):
-- what each marketplace's API lets Kuinn read and write, one row per marketplace x capability x
-- `version`, the contract's `CapabilityRow` (mkos_schemas.marketplace_config). A platform table:
-- no tenant_id, no RLS. Versioned like `evaluation_checks` (0042/03): content is immutable, only
-- `is_current` moves (a changed cell loads as version n+1), and nothing is ever deleted. Written
-- only by the `capabilities load` CLI as migrator; the app roles read it. A missing row reads as
-- `unsupported` (fail closed, DOC:335).
CREATE TABLE public.marketplace_capabilities (
  id uuid NOT NULL DEFAULT gen_random_uuid(),
  marketplace text NOT NULL,
  capability text NOT NULL,
  version integer NOT NULL,
  access text NOT NULL,
  status text NOT NULL,
  fields text[] NOT NULL DEFAULT '{}'::text[],
  restrictions text,
  rate_limit text,
  effective_from timestamptz NOT NULL,
  is_current boolean NOT NULL,
  created_at timestamptz NOT NULL DEFAULT now(),
  CONSTRAINT pk_marketplace_capabilities PRIMARY KEY (id),
  CONSTRAINT uq_marketplace_capabilities_key UNIQUE (marketplace, capability, version),
  CONSTRAINT ck_marketplace_capabilities_marketplace
    CHECK (marketplace IN ('amazon', 'flipkart', 'myntra', 'meesho', 'nykaa')),
  CONSTRAINT ck_marketplace_capabilities_capability CHECK (capability IN (
    'read_listing', 'read_issues', 'read_offer', 'write', 'validate_dry_run', 'schema_source',
    'search_terms_field', 'catalog_search', 'reports')),
  CONSTRAINT ck_marketplace_capabilities_version CHECK (version >= 1),
  CONSTRAINT ck_marketplace_capabilities_access CHECK (access IN ('yes', 'no', 'role_pending')),
  CONSTRAINT ck_marketplace_capabilities_status CHECK (status IN (
    'unsupported', 'limited', 'api_validated', 'schema_validated', 'sandbox_tested',
    'live_tested')),
  -- the contract rule: no access means unsupported
  CONSTRAINT ck_marketplace_capabilities_no_access CHECK (access <> 'no' OR status = 'unsupported'),
  CONSTRAINT ck_marketplace_capabilities_fields
    CHECK (cardinality(fields) <= 200 AND array_position(fields, NULL) IS NULL),
  CONSTRAINT ck_marketplace_capabilities_restrictions
    CHECK (char_length(restrictions) BETWEEN 1 AND 1000),
  CONSTRAINT ck_marketplace_capabilities_rate_limit CHECK (char_length(rate_limit) BETWEEN 1 AND 200)
);

CREATE UNIQUE INDEX uq_marketplace_capabilities_current
  ON public.marketplace_capabilities (marketplace, capability) WHERE is_current;

-- 0042/03's guard, unchanged: content immutable, only is_current moves, never deleted (GRD01)
CREATE TRIGGER marketplace_capabilities_guard
  BEFORE UPDATE OR DELETE ON public.marketplace_capabilities
  FOR EACH ROW EXECUTE FUNCTION public.evaluation_defs_guard();

REVOKE INSERT, UPDATE, DELETE, TRUNCATE ON public.marketplace_capabilities FROM app_rw;
GRANT SELECT ON public.marketplace_capabilities TO app_rw, app_ro, app_platform_ro;
