-- 0046/04_fix_state.up.sql (Week 1 v1.1 items 3, 4; DOC:283, 379, 385-389, 652): a fix gains the
-- state `validated` (it passed the four safety checks and waits for review) and its time
-- `validated_at`. `optimization_versions` is a small V2 table (no prod rows), so the state CHECK is
-- dropped, added again NOT VALID under the same name and validated here. Every fix-safety payload
-- lives in `fix_events` (05): this table keeps exactly one free-text column, `state`.
ALTER TABLE public.optimization_versions ADD COLUMN validated_at timestamptz;
ALTER TABLE public.optimization_versions
  DROP CONSTRAINT IF EXISTS ck_optimization_versions_state,
  ADD CONSTRAINT ck_optimization_versions_state CHECK (state IN (
    'proposed', 'validated', 'approved', 'rejected', 'published', 'verified_live',
    'verify_failed')) NOT VALID;
ALTER TABLE public.optimization_versions VALIDATE CONSTRAINT ck_optimization_versions_state;
-- a validated fix has its time and its drafted after-version
ALTER TABLE public.optimization_versions ADD CONSTRAINT ck_optimization_versions_validated
  CHECK (state <> 'validated' OR (validated_at IS NOT NULL AND after_version_id IS NOT NULL));
GRANT UPDATE (validated_at) ON public.optimization_versions TO app_rw;
