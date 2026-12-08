-- 0046/06_fix_guard.up.sql (Week 1 v1.1 item 4; DOC:379, 385-389, 652): optimization_versions_guard()
-- is 0042/09's body with the `validated` state:
--   proposed → validated | approved | rejected; validated → approved | rejected;
--   approved → published | rejected; published → verified_live | verify_failed.
-- * Into `validated`: the fix has its after-version and a passing `validation` event for exactly
--   that version (the app writes the event first, in the same transaction).
-- * `proposed → approved` (the legacy edge the deployed image uses: it never writes validation
--   events) stays open only while the fix has no `validation` event. A fix the new code checked
--   goes through `validated` (DOC:652). A later contract migration removes the edge once no older
--   image can be redeployed.
-- * Frozen once the state leaves `proposed`: both versions, `after_digest` and `validated_at`.
-- * Approval still needs an after-version a person approved (unchanged).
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
       (OLD.state = 'proposed' AND NEW.state IN ('validated', 'approved', 'rejected'))
       OR (OLD.state = 'validated' AND NEW.state IN ('approved', 'rejected'))
       OR (OLD.state = 'approved' AND NEW.state IN ('published', 'rejected'))
       OR (OLD.state = 'published' AND NEW.state IN ('verified_live', 'verify_failed'))) THEN
    RAISE EXCEPTION 'a fix moves forward only, not % to %', OLD.state, NEW.state
      USING ERRCODE = 'GRD01';
  END IF;
  IF OLD.state <> 'proposed'
     AND (NEW.before_version_id IS DISTINCT FROM OLD.before_version_id
          OR NEW.after_version_id IS DISTINCT FROM OLD.after_version_id
          OR NEW.after_digest IS DISTINCT FROM OLD.after_digest
          OR NEW.validated_at IS DISTINCT FROM OLD.validated_at) THEN
    RAISE EXCEPTION 'a fix''s versions are frozen once it leaves proposed'
      USING ERRCODE = 'GRD01';
  END IF;
  IF NEW.state = 'validated' AND OLD.state <> 'validated'
     AND (NEW.after_version_id IS NULL
          OR NOT EXISTS (SELECT 1 FROM public.fix_events e
                          WHERE e.tenant_id = NEW.tenant_id AND e.fix_id = NEW.id
                            AND e.kind = 'validation' AND e.passed
                            AND e.version_id = NEW.after_version_id)) THEN
    RAISE EXCEPTION 'a fix is validated only with a passing check of its after-version'
      USING ERRCODE = 'GRD01';
  END IF;
  IF OLD.state = 'proposed' AND NEW.state = 'approved'
     AND EXISTS (SELECT 1 FROM public.fix_events e
                  WHERE e.tenant_id = NEW.tenant_id AND e.fix_id = NEW.id
                    AND e.kind = 'validation') THEN
    RAISE EXCEPTION 'a checked fix is approved only from validated'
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
