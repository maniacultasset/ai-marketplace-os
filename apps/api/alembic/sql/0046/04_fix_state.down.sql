-- 0046/04_fix_state.down.sql (local and CI only): 0042's six states. The downgrade guard has
-- already refused while a fix is `validated` or has a `validated_at`.
ALTER TABLE public.optimization_versions DROP CONSTRAINT ck_optimization_versions_validated;
ALTER TABLE public.optimization_versions DROP COLUMN validated_at;
ALTER TABLE public.optimization_versions
  DROP CONSTRAINT IF EXISTS ck_optimization_versions_state,
  ADD CONSTRAINT ck_optimization_versions_state CHECK (state IN (
    'proposed', 'approved', 'rejected', 'published', 'verified_live', 'verify_failed')) NOT VALID;
ALTER TABLE public.optimization_versions VALIDATE CONSTRAINT ck_optimization_versions_state;
