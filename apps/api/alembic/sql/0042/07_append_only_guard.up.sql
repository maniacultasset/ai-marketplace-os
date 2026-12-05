-- 0042/07_append_only_guard.up.sql (V2 M1-03; TL:456-458): `health_scans` and
-- `health_check_results` are append-only. The model is 0004/03's `append_only_guard()`, kept
-- separate so the V1 tables keep their exact rule. The trigger refuses an UPDATE, DELETE or
-- TRUNCATE by anyone, a superuser included, with GRD01, except:
--   * DELETE when the session user is `migrator` and either `app.purge_tenant` names the row's
--     tenant (purge_tenant and purge_marketplace_account both set it) or `app.prune_table` names
--     this table (a future prune);
--   * on `health_scans`, the UPDATE whose only change is `job_run_id` going to NULL: the FK's own
--     `ON DELETE SET NULL (job_run_id)` when job retention deletes an old job. It runs under the
--     app session, so it cannot be keyed on the session user; app_rw holds no UPDATE grant, so
--     only that referential action reaches it.
-- TRUNCATE has no row to match, so it is always refused.
CREATE FUNCTION public.listing_health_append_only() RETURNS trigger
  LANGUAGE plpgsql
  SET search_path = pg_catalog, public, pg_temp
AS $$
DECLARE
  purge uuid := nullif(current_setting('app.purge_tenant', true), '')::uuid;
  prune text := nullif(current_setting('app.prune_table', true), '');
BEGIN
  IF TG_OP = 'DELETE' AND session_user = 'migrator' THEN
    IF purge IS NOT NULL AND OLD.tenant_id = purge THEN
      RETURN OLD;
    END IF;
    IF prune IS NOT NULL AND prune::regclass = TG_RELID THEN
      RETURN OLD;
    END IF;
  END IF;
  IF TG_OP = 'UPDATE' AND TG_TABLE_NAME = 'health_scans' THEN
    IF to_jsonb(OLD) ->> 'job_run_id' IS NOT NULL AND to_jsonb(NEW) ->> 'job_run_id' IS NULL
       AND to_jsonb(NEW) - 'job_run_id' = to_jsonb(OLD) - 'job_run_id' THEN
      RETURN NEW;
    END IF;
  END IF;
  RAISE EXCEPTION '% on append-only table % refused', TG_OP, TG_TABLE_NAME
    USING ERRCODE = 'GRD01';
END
$$;

CREATE TRIGGER listing_health_append_only BEFORE UPDATE OR DELETE ON public.health_scans
  FOR EACH ROW EXECUTE FUNCTION public.listing_health_append_only();
CREATE TRIGGER listing_health_append_only_truncate BEFORE TRUNCATE ON public.health_scans
  FOR EACH STATEMENT EXECUTE FUNCTION public.listing_health_append_only();
CREATE TRIGGER listing_health_append_only BEFORE UPDATE OR DELETE ON public.health_check_results
  FOR EACH ROW EXECUTE FUNCTION public.listing_health_append_only();
CREATE TRIGGER listing_health_append_only_truncate BEFORE TRUNCATE ON public.health_check_results
  FOR EACH STATEMENT EXECUTE FUNCTION public.listing_health_append_only();
