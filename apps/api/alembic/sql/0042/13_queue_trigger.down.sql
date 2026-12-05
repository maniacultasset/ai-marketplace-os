-- 0042/13_queue_trigger.down.sql (local and CI only): 0003's body
CREATE OR REPLACE FUNCTION public.job_runs_set_queue() RETURNS trigger
  LANGUAGE plpgsql
AS $$
BEGIN
  NEW.queue := CASE WHEN NEW.kind IN ('listing_publish', 'listing_status_sync')
                    THEN 'publish' ELSE 'default' END;
  RETURN NEW;
END
$$;
