-- 0046/06_fix_guard.down.sql (local and CI only): optimization_versions_guard() back to 0042's body
-- (0042/09_optimization_versions).
CREATE OR REPLACE FUNCTION public.optimization_versions_guard() RETURNS trigger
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
