-- 0054/02_account_purge.up.sql: purge_marketplace_account() is the head's body
-- (0050/03_account_purge; 0051 and 0052 do not touch it) with one more way to find a competitor
-- refresh job: by the account its payload names. The job of a product research has the product as
-- its entity, which is no listing of the account, so the entity alone never finds it: it would not
-- be seen while it runs, and its row would stay. Both the live-lease check and the job DELETE
-- match it now. The stored sets need no change: they are deleted by their account (0050).
CREATE OR REPLACE FUNCTION public.purge_marketplace_account(t uuid, a uuid, force boolean DEFAULT false)
  RETURNS jsonb
  LANGUAGE plpgsql SECURITY INVOKER
  SET search_path = pg_catalog, public, pg_temp
AS $$
DECLARE
  acct record;
  doomed uuid[];
  subs uuid[];
  scans uuid[];
  keys text[];
  n bigint;
  counts jsonb := '{}'::jsonb;
BEGIN
  SELECT x.marketplace, x.status, x.revoked_at, x.needs_reconnect_since INTO acct
    FROM public.marketplace_accounts x
   WHERE x.tenant_id = t AND x.id = a FOR UPDATE;
  IF NOT FOUND THEN
    RAISE EXCEPTION 'no marketplace account % in tenant %', a, t USING ERRCODE = 'GRD01';
  END IF;
  IF NOT coalesce(force, false) AND NOT coalesce(
       (acct.status = 'revoked' AND acct.revoked_at <= now() - interval '20 days')
       OR (acct.status = 'needs_reconnect'
           AND acct.needs_reconnect_since <= now() - interval '20 days'),
       false) THEN
    RAISE EXCEPTION 'purge_marketplace_account needs an account revoked or disconnected for 20 days (status %)',
      acct.status USING ERRCODE = 'GRD01';
  END IF;
  PERFORM set_config('app.purge_tenant', t::text, true);
  SET CONSTRAINTS ALL DEFERRED;

  SELECT coalesce(array_agg(l.id), ARRAY[]::uuid[]) INTO doomed
    FROM public.listings l
   WHERE l.tenant_id = t AND l.marketplace_account_id = a;
  PERFORM 1 FROM public.listings l WHERE l.id = ANY (doomed) FOR UPDATE;
  IF EXISTS (SELECT 1 FROM public.job_runs j
              WHERE j.tenant_id = t
                AND (j.listing_id = ANY (doomed)
                     OR (j.entity_type = 'competitor_refresh'
                         AND (j.entity_id = ANY (doomed)
                              OR j.payload_json ->> 'marketplace_account_id' = a::text)))
                AND j.status = 'running'
                AND j.lease_expires_at > now()) THEN
    RAISE EXCEPTION 'purge_marketplace_account: a job of the account''s listings holds a live lease'
      USING ERRCODE = 'GRD01';
  END IF;

  SELECT coalesce(array_agg(s.id), ARRAY[]::uuid[]),
         coalesce(array_agg(s.payload_storage_key), ARRAY[]::text[])
           || coalesce(array_agg(s.raw_response_storage_key)
                         FILTER (WHERE s.raw_response_storage_key IS NOT NULL), ARRAY[]::text[])
    INTO subs, keys
    FROM public.listing_submissions s
   WHERE s.tenant_id = t AND s.listing_id = ANY (doomed);

  DELETE FROM public.publish_field_results r
   WHERE r.tenant_id = t AND r.listing_id = ANY (doomed);
  GET DIAGNOSTICS n = ROW_COUNT;
  counts := counts || jsonb_build_object('publish_field_results', n);
  DELETE FROM public.listing_submissions s WHERE s.tenant_id = t AND s.id = ANY (subs);
  GET DIAGNOSTICS n = ROW_COUNT;
  counts := counts || jsonb_build_object('listing_submissions', n);
  -- 0042 (V2): the account's listing-health rows, before the issues, jobs, versions, listings
  -- and the account they reference. A scan goes when it is of a doomed listing's draft or of one
  -- of the account's snapshots (a snapshot scan has no listing), and so does every scan chained
  -- after one of those (previous_scan_id), whatever its listing: the link cannot be nulled (07).
  -- One DELETE takes a whole scan chain; the previous_scan_id check runs at the end of that statement. A fix
  -- goes when it is of a doomed listing or names a doomed scan (its scan FKs are not deferrable).
  WITH RECURSIVE doomed_scans (id) AS (
    SELECT h.id
      FROM public.health_scans h
     WHERE h.tenant_id = t
       AND (h.listing_id = ANY (doomed)
            OR h.snapshot_id IN (SELECT ls.id FROM public.listing_snapshots ls
                                  WHERE ls.tenant_id = t AND ls.marketplace_account_id = a))
    UNION
    SELECT h.id
      FROM public.health_scans h
      JOIN doomed_scans d ON h.previous_scan_id = d.id
     WHERE h.tenant_id = t
  )
  SELECT coalesce(array_agg(d.id), ARRAY[]::uuid[]) INTO scans FROM doomed_scans d;
  -- 0047: the keyword sets of the account's listings, of its scans (the chain included) or of
  -- its snapshots, before the scans, snapshots, versions and listings they reference (NO ACTION)
  DELETE FROM public.listing_keyword_sets k
   WHERE k.tenant_id = t
     AND (k.listing_id = ANY (doomed)
          OR k.scan_id = ANY (scans)
          OR k.snapshot_id IN (SELECT ls.id FROM public.listing_snapshots ls
                                WHERE ls.tenant_id = t AND ls.marketplace_account_id = a));
  GET DIAGNOSTICS n = ROW_COUNT;
  counts := counts || jsonb_build_object('listing_keyword_sets', n);
  -- 0050: the account's comparable sets, of its listings or read through the account (a
  -- reconnect moves the listings, not their older sets), before the jobs, listings and the
  -- account they reference
  DELETE FROM public.comparables cs
   WHERE cs.tenant_id = t
     AND (cs.listing_id = ANY (doomed) OR cs.marketplace_account_id = a);
  GET DIAGNOSTICS n = ROW_COUNT;
  counts := counts || jsonb_build_object('comparables', n);
  -- 0046: a fix's events go before the fix (NO ACTION). An event's listing is its fix's listing
  -- (fk_fix_events_fix_id), so the doomed-listing branch is belt and braces.
  DELETE FROM public.fix_events e
   WHERE e.tenant_id = t
     AND (e.listing_id = ANY (doomed)
          OR e.fix_id IN (SELECT o.id FROM public.optimization_versions o
                           WHERE o.tenant_id = t
                             AND (o.listing_id = ANY (doomed)
                                  OR o.before_scan_id = ANY (scans)
                                  OR o.after_scan_id = ANY (scans)
                                  OR o.verify_scan_id = ANY (scans))));
  GET DIAGNOSTICS n = ROW_COUNT;
  counts := counts || jsonb_build_object('fix_events', n);
  DELETE FROM public.optimization_versions o
   WHERE o.tenant_id = t
     AND (o.listing_id = ANY (doomed)
          OR o.before_scan_id = ANY (scans)
          OR o.after_scan_id = ANY (scans)
          OR o.verify_scan_id = ANY (scans));
  GET DIAGNOSTICS n = ROW_COUNT;
  counts := counts || jsonb_build_object('optimization_versions', n);
  DELETE FROM public.health_check_results r WHERE r.tenant_id = t AND r.scan_id = ANY (scans);
  GET DIAGNOSTICS n = ROW_COUNT;
  counts := counts || jsonb_build_object('health_check_results', n);
  DELETE FROM public.health_issues i WHERE i.tenant_id = t AND i.scan_id = ANY (scans);
  GET DIAGNOSTICS n = ROW_COUNT;
  counts := counts || jsonb_build_object('health_issues', n);
  DELETE FROM public.health_scans h WHERE h.tenant_id = t AND h.id = ANY (scans);
  GET DIAGNOSTICS n = ROW_COUNT;
  counts := counts || jsonb_build_object('health_scans', n);
  DELETE FROM public.listing_snapshots ls
   WHERE ls.tenant_id = t AND ls.marketplace_account_id = a;
  GET DIAGNOSTICS n = ROW_COUNT;
  counts := counts || jsonb_build_object('listing_snapshots', n);
  DELETE FROM public.listing_issues i WHERE i.tenant_id = t AND i.listing_id = ANY (doomed);
  GET DIAGNOSTICS n = ROW_COUNT;
  counts := counts || jsonb_build_object('listing_issues', n);
  DELETE FROM public.human_tasks h WHERE h.tenant_id = t AND h.marketplace_account_id = a;
  GET DIAGNOSTICS n = ROW_COUNT;
  counts := counts || jsonb_build_object('human_tasks', n);
  DELETE FROM public.listing_items i WHERE i.tenant_id = t AND i.listing_id = ANY (doomed);
  GET DIAGNOSTICS n = ROW_COUNT;
  counts := counts || jsonb_build_object('listing_items', n);
  DELETE FROM public.review_decisions d WHERE d.tenant_id = t AND d.listing_id = ANY (doomed);
  GET DIAGNOSTICS n = ROW_COUNT;
  counts := counts || jsonb_build_object('review_decisions', n);
  DELETE FROM public.validation_runs v WHERE v.tenant_id = t AND v.listing_id = ANY (doomed);
  GET DIAGNOSTICS n = ROW_COUNT;
  counts := counts || jsonb_build_object('validation_runs', n);
  DELETE FROM public.agent_runs r WHERE r.tenant_id = t AND r.listing_id = ANY (doomed);
  GET DIAGNOSTICS n = ROW_COUNT;
  counts := counts || jsonb_build_object('agent_runs', n);
  DELETE FROM public.performance p WHERE p.tenant_id = t AND p.listing_id = ANY (doomed);
  GET DIAGNOSTICS n = ROW_COUNT;
  counts := counts || jsonb_build_object('performance', n);
  DELETE FROM public.job_runs j
   WHERE j.tenant_id = t
     AND (j.listing_id = ANY (doomed)
          OR (j.entity_type = 'competitor_refresh'
              AND (j.entity_id = ANY (doomed)
                   OR j.payload_json ->> 'marketplace_account_id' = a::text)));
  GET DIAGNOSTICS n = ROW_COUNT;
  counts := counts || jsonb_build_object('job_runs', n);
  DELETE FROM public.listing_versions v WHERE v.tenant_id = t AND v.listing_id = ANY (doomed);
  GET DIAGNOSTICS n = ROW_COUNT;
  counts := counts || jsonb_build_object('listing_versions', n);
  DELETE FROM public.listings l WHERE l.tenant_id = t AND l.id = ANY (doomed);
  GET DIAGNOSTICS n = ROW_COUNT;
  counts := counts || jsonb_build_object('listings', n);
  DELETE FROM public.marketplace_accounts x WHERE x.tenant_id = t AND x.id = a;
  GET DIAGNOSTICS n = ROW_COUNT;
  counts := counts || jsonb_build_object('marketplace_accounts', n);

  INSERT INTO public.audit_log (tenant_id, actor_type, action, entity_type, entity_id, after)
  VALUES (t, 'system', 'marketplace_account.purged', 'marketplace_account', a,
          jsonb_build_object('marketplace', acct.marketplace, 'row_counts', counts,
                             'objects', cardinality(keys), 'forced', coalesce(force, false),
                             'backups_expire_by', now() + interval '7 days'));
  RETURN jsonb_build_object('row_counts', counts, 'object_keys', to_jsonb(keys));
END
$$;
