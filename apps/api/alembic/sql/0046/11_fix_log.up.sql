-- 0046/11_fix_log.up.sql (Week 1 v1.1 item 4; DOC:283): the last step, so the lock on
-- optimization_versions is held only for B's tail. SHARE ROW EXCLUSIVE first: the fix's writers
-- wait (its readers do not) from here to the commit, so no fix is inserted or moved between the
-- backfill and the log triggers.
LOCK TABLE public.optimization_versions IN SHARE ROW EXCLUSIVE MODE;

-- NO ACTION: both purges delete the events before the fix. The key carries the listing, so an
-- event can only name its fix's own listing (phase A built the unique key concurrently).
ALTER TABLE public.fix_events
  ADD CONSTRAINT fk_fix_events_fix_id FOREIGN KEY (tenant_id, fix_id, listing_id)
    REFERENCES public.optimization_versions (tenant_id, id, listing_id);

-- one `state` row per fix that exists now (Week 1 fixes may exist; the table is small), before
-- the log triggers
INSERT INTO public.fix_events (tenant_id, fix_id, listing_id, kind, to_state, reason_code,
                               created_at)
SELECT o.tenant_id, o.id, o.listing_id, 'state', o.state, 'backfilled_0046', o.updated_at
  FROM public.optimization_versions o
 ORDER BY o.created_at, o.id;

-- the log: every new fix and every state move is a `state` row (05's function), written as the
-- writer, whichever image wrote the fix
CREATE TRIGGER optimization_versions_log_insert AFTER INSERT ON public.optimization_versions
  FOR EACH ROW EXECUTE FUNCTION public.optimization_versions_log();
CREATE TRIGGER optimization_versions_log_state AFTER UPDATE OF state
  ON public.optimization_versions
  FOR EACH ROW WHEN (OLD.state IS DISTINCT FROM NEW.state)
  EXECUTE FUNCTION public.optimization_versions_log();
