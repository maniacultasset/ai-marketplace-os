-- 0042/09_optimization_versions.up.sql (V2 M1-03; TL:463): one proposed fix of a listing, from
-- the version it was built on (`before_*`) to the fixed version (`after_*`, set once the fix is
-- drafted), with the scans that measured it. Written by v2-5.
-- `state`: proposed → approved | rejected; approved → published | rejected;
-- published → verified_live | verify_failed. The guard below enforces it, with the publish gate
-- of invariants 1 and 3: a fix reaches `approved` only with an after-version a person approved
-- (`listing_versions.approved_by_user_id`, whose maker-checker CHECK already holds), and the two
-- version ids are frozen once the state leaves `proposed`. Each timestamp follows its state.
-- One open fix per listing (`proposed`, `approved` or `published`).
-- `after_digest` pairs with `after_version_id` (v2-5 CR3): both NULL until the fix is drafted.
-- No free-text column: the read roles see the whole row.
CREATE TABLE public.optimization_versions (
  id uuid NOT NULL DEFAULT gen_random_uuid(),
  tenant_id uuid NOT NULL,
  listing_id uuid NOT NULL,
  before_version_id uuid NOT NULL,
  after_version_id uuid,
  before_digest bytea NOT NULL,
  after_digest bytea,
  before_scan_id uuid NOT NULL,
  after_scan_id uuid,
  verify_scan_id uuid,
  state text NOT NULL DEFAULT 'proposed',
  proposed_at timestamptz NOT NULL DEFAULT now(),
  approved_at timestamptz,
  published_at timestamptz,
  verified_at timestamptz,
  created_at timestamptz NOT NULL DEFAULT now(),
  updated_at timestamptz NOT NULL DEFAULT now(),
  CONSTRAINT pk_optimization_versions PRIMARY KEY (id),
  CONSTRAINT uq_optimization_versions_tenant_id_id UNIQUE (tenant_id, id),
  CONSTRAINT fk_optimization_versions_tenant_id_tenants FOREIGN KEY (tenant_id)
    REFERENCES public.tenants (id) ON DELETE CASCADE,
  CONSTRAINT fk_optimization_versions_listing_id FOREIGN KEY (tenant_id, listing_id)
    REFERENCES public.listings (tenant_id, id),
  CONSTRAINT fk_optimization_versions_before_version_id FOREIGN KEY (tenant_id, before_version_id)
    REFERENCES public.listing_versions (tenant_id, id),
  CONSTRAINT fk_optimization_versions_after_version_id FOREIGN KEY (tenant_id, after_version_id)
    REFERENCES public.listing_versions (tenant_id, id),
  -- both versions belong to the fix's listing
  CONSTRAINT fk_optimization_versions_listing_id_before_version_id
    FOREIGN KEY (listing_id, before_version_id)
    REFERENCES public.listing_versions (listing_id, id),
  CONSTRAINT fk_optimization_versions_listing_id_after_version_id
    FOREIGN KEY (listing_id, after_version_id)
    REFERENCES public.listing_versions (listing_id, id),
  CONSTRAINT fk_optimization_versions_before_scan_id FOREIGN KEY (tenant_id, before_scan_id)
    REFERENCES public.health_scans (tenant_id, id),
  CONSTRAINT fk_optimization_versions_after_scan_id FOREIGN KEY (tenant_id, after_scan_id)
    REFERENCES public.health_scans (tenant_id, id),
  CONSTRAINT fk_optimization_versions_verify_scan_id FOREIGN KEY (tenant_id, verify_scan_id)
    REFERENCES public.health_scans (tenant_id, id),
  CONSTRAINT ck_optimization_versions_state CHECK (state IN (
    'proposed', 'approved', 'rejected', 'published', 'verified_live', 'verify_failed')),
  CONSTRAINT ck_optimization_versions_after CHECK ((after_version_id IS NULL) = (after_digest IS NULL)),
  CONSTRAINT ck_optimization_versions_before_digest CHECK (octet_length(before_digest) = 32),
  CONSTRAINT ck_optimization_versions_after_digest CHECK (octet_length(after_digest) = 32),
  -- a rejected fix keeps the approval time it had, if any
  CONSTRAINT ck_optimization_versions_approved_at CHECK (
    state = 'rejected'
    OR (approved_at IS NOT NULL)
       = (state IN ('approved', 'published', 'verified_live', 'verify_failed'))
  ),
  CONSTRAINT ck_optimization_versions_published_at CHECK (
    (published_at IS NOT NULL) = (state IN ('published', 'verified_live', 'verify_failed'))
  ),
  CONSTRAINT ck_optimization_versions_verified_at CHECK (
    (verified_at IS NOT NULL) = (state IN ('verified_live', 'verify_failed'))
  )
);

CREATE UNIQUE INDEX uq_optimization_versions_open ON public.optimization_versions
  (tenant_id, listing_id) WHERE state IN ('proposed', 'approved', 'published');

CREATE TRIGGER set_updated_at BEFORE UPDATE ON public.optimization_versions
  FOR EACH ROW EXECUTE FUNCTION public.set_updated_at();

CREATE FUNCTION public.optimization_versions_guard() RETURNS trigger
  LANGUAGE plpgsql
  SET search_path = pg_catalog, public, pg_temp
AS $$
BEGIN
  IF TG_OP = 'INSERT' THEN
    IF NEW.state <> 'proposed' THEN
      RAISE EXCEPTION 'a fix starts proposed, not %', NEW.state USING ERRCODE = 'GRD01';
    END IF;
    RETURN NEW;
  END IF;
  IF NEW.state <> OLD.state AND NOT (
       (OLD.state = 'proposed' AND NEW.state IN ('approved', 'rejected'))
       OR (OLD.state = 'approved' AND NEW.state IN ('published', 'rejected'))
       OR (OLD.state = 'published' AND NEW.state IN ('verified_live', 'verify_failed'))) THEN
    RAISE EXCEPTION 'a fix moves forward only, not % to %', OLD.state, NEW.state
      USING ERRCODE = 'GRD01';
  END IF;
  IF OLD.state <> 'proposed'
     AND (NEW.before_version_id IS DISTINCT FROM OLD.before_version_id
          OR NEW.after_version_id IS DISTINCT FROM OLD.after_version_id
          OR NEW.after_digest IS DISTINCT FROM OLD.after_digest) THEN
    RAISE EXCEPTION 'a fix''s versions are frozen once it leaves proposed'
      USING ERRCODE = 'GRD01';
  END IF;
  IF NEW.state = 'approved' AND OLD.state <> 'approved'
     AND NOT EXISTS (SELECT 1 FROM public.listing_versions v
                      WHERE v.tenant_id = NEW.tenant_id AND v.id = NEW.after_version_id
                        AND v.listing_id = NEW.listing_id
                        AND v.approved_by_user_id IS NOT NULL) THEN
    RAISE EXCEPTION 'a fix is approved only with an approved after-version'
      USING ERRCODE = 'GRD01';
  END IF;
  RETURN NEW;
END
$$;

CREATE TRIGGER optimization_versions_guard BEFORE INSERT OR UPDATE ON public.optimization_versions
  FOR EACH ROW EXECUTE FUNCTION public.optimization_versions_guard();

REVOKE UPDATE, DELETE, TRUNCATE ON public.optimization_versions FROM app_rw;
GRANT UPDATE (state, approved_at, published_at, verified_at, after_version_id, after_digest,
              after_scan_id, verify_scan_id, updated_at)
  ON public.optimization_versions TO app_rw;
GRANT SELECT ON public.optimization_versions TO app_ro, app_platform_ro;

ALTER TABLE public.optimization_versions ENABLE ROW LEVEL SECURITY;
ALTER TABLE public.optimization_versions FORCE ROW LEVEL SECURITY;
CREATE POLICY t_tenant ON public.optimization_versions TO app_rw
  USING (tenant_id = (SELECT public.app_tenant_id()))
  WITH CHECK (tenant_id = (SELECT public.app_tenant_id()));
CREATE POLICY t_platform ON public.optimization_versions FOR SELECT TO app_platform_ro, app_ro
  USING ((current_user IN ('app_platform_ro', 'app_ro')));
CREATE POLICY t_migrator ON public.optimization_versions TO migrator USING (true) WITH CHECK (true);
