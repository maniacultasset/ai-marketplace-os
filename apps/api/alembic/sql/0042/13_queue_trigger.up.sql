-- 0042/13_queue_trigger.up.sql (V2 M1-03): job_runs_set_queue() is 0003's body with the V2 scan
-- kinds on their own `scan` queue (`app/workers/policy.py` POLICIES, `app/db/queue.py` QUEUES),
-- so scans never starve drafting. The trigger itself (0003) is unchanged.
CREATE OR REPLACE FUNCTION public.job_runs_set_queue() RETURNS trigger
  LANGUAGE plpgsql
AS $$
BEGIN
  NEW.queue := CASE WHEN NEW.kind IN ('listing_publish', 'listing_status_sync') THEN 'publish'
                    WHEN NEW.kind IN ('health_scan', 'monitor_pass') THEN 'scan'
                    ELSE 'default' END;
  RETURN NEW;
END
$$;
