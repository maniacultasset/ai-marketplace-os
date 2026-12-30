# Incidents: who, where to look, how to recover (prod)

Purpose: the first page to open when an alert fires or a brand reports that something is stuck.
Deploy steps live in `DEPLOY-GCP.md`; the edge in `EDGE-CLOUDFLARE.md`; staff account steps in
`MFA-STAFF.md`. Never paste a secret, a token or brand data into a ticket or chat.

## Who

| Role | Who | Owns |
|---|---|---|
| Owner | the `ALERT_EMAIL` address in `scripts/deploy/gcp/prod.env` (blank today: the owner fills it in) | Cloud Monitoring mails, GCP access, Secret Manager values, OpenRouter top-ups |
| On-call engineer | named by the owner, one at a time | Sentry issues and Sentry alert rules, the Slack alert channel, the steps below |
| Brand contact | the tenant's owner | reconnecting Amazon, re-approving listings |

The prod worker is meant to be on (`WORKER_ENABLED=true` in `prod.env`, worker pool
`aimos-worker`). A worker that is not running is an incident, never the normal state.

## Where to look

- **Cloud Monitoring** (project `aimos-prod`): the policies `aimos-edge uptime failing`,
  `aimos-worker heartbeat missing`, `aimos-worker restarting`, `aimos-worker job lag`,
  the nine `aimos-app` ones (a refused send, a step for our team, each other alert kind),
  `aimos-maintenance errors`, `aimos-db cpu high`, `aimos-db disk filling`,
  `aimos-db connections high`, `aimos-api 5xx` (`DEPLOY-GCP.md` "Alerts and Slack").
- **Logs Explorer**: the api (`resource.type="cloud_run_revision"`, service `aimos-api`), the
  worker pool (`aimos-worker`), the job `aimos-maintenance`. Lines are JSON: search
  `jsonPayload.message`, then follow `request_id` or `job_run_id`. Lines carry ids and codes only.
- **Sentry**: crashes of the api and of job bodies (tagged `job_kind`, `request_id`), and every
  alert kind of `app/core/alerts.py`.
- **Slack** (once `ALERT_SLACK_WEBHOOK` has a value): `llm_budget`, `llm_credit`,
  `llm_provider_refused`, `queue_latency`, `scan_budget`, `monitor_pass_missed`,
  `token_refresh_failed`, `job_dead_lettered`, `email_failed` (the worker's own mail only: the
  api has no webhook, so a decision mail's alert reaches Sentry).
- **State**: `scripts/deploy/gcp/deploy.sh prod status` (revisions, worker pool, recent job runs);
  `scripts/deploy/gcp/deploy.sh prod smoke`.

## One section per alert

### API or database down (`aimos-edge uptime failing`)

1. `deploy.sh prod smoke`. If `/readyz` says the database is not ok, check the Cloud SQL instance
   `aimos-db` in the console (state, CPU, storage, maintenance).
2. If the last release broke it, roll back the api (below). If Cloudflare is the problem, follow
   `EDGE-CLOUDFLARE.md` (its rollback sets `ORIGIN_AUTH=off`).
3. If the database is lost or corrupted, restore (below). Never restore over the live instance.

### Worker down or hung (`aimos-worker heartbeat missing`, `aimos-worker restarting`)

1. Logs of `aimos-worker` around the last `periodic.alerts_checked`: a `FATAL: refusing to boot`
   line names a missing or bad setting (a secret without a value, a pipeline ref); a crash shows
   in Sentry.
2. Fix the setting, then `deploy.sh prod deploy`. To go back to the previous image, roll back the
   worker (below).
3. Queued jobs wait in `job_runs` and run when the worker is back; the reaper re-queues jobs whose
   lease expired. Nothing needs replaying by hand.

### AI paused (`llm_provider_refused`, `llm_credit`)

1. `GET /api/v1/admin/ai-credit` (a platform admin) shows the pause reason, the last key check and
   today's spend.
2. Credit used up: top up OpenRouter. Key refused: put a new `OPENROUTER_API_KEY` version in Secret
   Manager (the `read -rsp` command `setup` prints) and `deploy.sh prod deploy`.
3. `POST /api/v1/admin/ai-credit/resume` clears the pause at once (the worker also clears it on its
   own when the credit is back above the floor).

### Token refresh failed (`token_refresh_failed`)

The alert's `error_code` says which of three things happened.

- `AUTH_EXPIRED`: the marketplace refused the seller's connection. The account moves to
  `needs_reconnect`, and its brand sees a reconnect task. The brand's owner reconnects Amazon from
  the dashboard (Marketplaces, Reconnect). Publishes of that account wait on the task. Nothing is
  lost for 20 days; after 20 days without a connection the daily purge deletes the account with its
  listings (`app.repositories.account_purge`), so the brand must reconnect before that.
- `ACCOUNT_PERMISSION_DENIED`: Amazon refused to let Kuinn read the account two times, at least one
  hour apart, with nothing answered in between. The brand sees the same task, but the account stays
  `active`, is still read, and the 20 days do not start. Ask the brand to check in Seller Central
  (Manage Your Apps) that Kuinn still has access, then to reconnect. Many brands at once:
  Amazon may have taken a permission away from our own app, so check the app's status and roles in
  the Amazon developer console before asking brands.
- `invalid_client` or `unauthorized_client`, with `scope=app` and no account: Amazon refused our own
  app, for every brand. Never ask a brand to reconnect. Check the LWA client secret's date and the
  app's status in the Amazon developer console, put a new `AMAZON_CLIENT_SECRET` version in Secret
  Manager and `deploy.sh prod deploy`. The accounts stay `active` and are tried again by themselves.
  The alert comes once a day while it lasts.

### Failed jobs and sends (`job_dead_lettered`)

1. `deploy.sh prod ops failed-jobs --days 1` lists the failed jobs of every brand: time, brand,
   kind, status, listing, error code, job id. The report is in the job log and names brands: keep it
   private.
2. The cause: search the logs by `job_run_id`. The job's last line has `kind`, `listing_id` and
   `reason`. Its `request_id` finds the `marketplace.call` lines of the same job: `issue_codes`,
   `issue_fields` and `amazon_request_id`, the number Amazon's support asks for.
3. `deploy.sh prod ops unknown-codes` lists the marketplace codes the error map does not know. A new
   code needs a new error map row in a release.
4. **A failed send** (kind `listing_publish`): never requeue a send. The command always refuses it
   (exit 4). Marketplace outage or throttling: wait. Code bug: fix and release. Then the seller
   opens the listing and presses **Send again**. Kuinn first reads what the marketplace has, so a
   send that did arrive is not made again. If the listing shows another step first (a field to
   correct, an account to reconnect), the seller does that step before the new send.
5. **Other jobs.** The seller asks again on the page for a draft, a listing scan or a photo edit,
   and the scheduler repeats a status read: the requeue command refuses these too. For a product
   file import or a brand document, `python -m app.cli jobs requeue <job_id> --staff-email E
   --reason R` makes a new job. `deploy.sh` has no subcommand for it: it runs as the staff CLI in a
   one-off job of the release image (the `tenant` subcommand shows how its job is built).

### Scan spend near its cap (`scan_budget`)

A brand's scan spend (`scope=tenant`, with its `tenant_id`) or all scans (`scope=global`) reached
80 or 100 % of today's scan cap. At 100 % new scans end `failed` `BUDGET_EXCEEDED` until the next
UTC day; drafting is not affected. Check the brand's spend view for what ran. Raising
`HEALTH_SCAN_TENANT_DAILY_BUDGET_USD` or `HEALTH_SCAN_DAILY_BUDGET_USD` is the owner's call, never
a guess.

### Monitor pass missed (`monitor_pass_missed`)

Monitoring is on, but `count` of `total` accounts had no real pass for 26 h or more (`oldest_s`
is the longest gap). Check the heartbeat first. Then read the `periodic.monitor_pass_scheduled`
line of the 21:00 UTC run, any `monitor.schedule_failed` lines, and the `monitor_pass` jobs in
`/admin/ops/queue` or `python -m app.cli jobs dead-letter list`. A stuck `scan` queue also shows
as `aimos-worker job lag`. Fix the cause; the next daily run queues a new pass.

An account that was out of monitoring (switch or pilot entry off, account not active, or no
published listing) is not counted until the 21:00 UTC run queues it again, and then only 2 h
after that if its pass did not succeed. One case still alerts at once: when no pass was queued
anywhere for 26 h (for example the only pilot brand is turned back on after a pause), the check
reads it as a stopped scheduler. Expect that one alert on the day monitoring comes back; it
clears when the 21:00 UTC pass succeeds.

### Sign-up mail not sent (`email_failed`)

A sign-up mail was refused or did not go out. `scope` is the mail (`signup_approved`,
`signup_info_requested`, `signup_rejected` to the applicant, `signup_admin_digest` to the admin),
`error_code` is why (`HTTP_403` and other answers of the mail provider, or an error class). At most
one alert per mail kind and code an hour, so count the `email.failed` log lines for the total. The
sign-up decision itself is saved, and nothing is sent again by itself.

1. `HTTP_401` or `HTTP_403`: check the API key and that the sending domain is verified at the mail
   provider. `HTTP_429`: the sending limit. A 5xx or an error class: the provider's status page.
2. Find the request ids in the `email.failed` lines (`ref`) and tell those applicants by hand from
   the admin queue. Never copy an address into a ticket or a log.

### Maintenance job errors (`aimos-maintenance errors`)

The job exits 1 when a step failed or the Amazon DPP purge could not finish an account. Read the
`maintenance.step_failed` / `maintenance.step_incomplete` lines, fix the cause, then rerun it:
`gcloud run jobs execute aimos-maintenance --region=asia-south1 --project=aimos-prod --wait`. Every
step is idempotent. An account left unpurged must be purged within the DPP 20-day window.

### Jobs waiting too long (`aimos-worker job lag`)

The worker saw a queue whose oldest job waited past its limit. Check the heartbeat first: a
worker that is alive but behind still logs `periodic.alerts_checked`. The admin page
`/admin/ops/queue` shows depth and oldest age per queue. A burst of imports or generations clears by itself; a
queue that does not move points at a stuck job (`job.timeout`, `job.body_failed`) or at the AI
provider (see "AI paused"). Scaling the worker is a `WORKER_INSTANCES` change and a deploy.

### Database under load (`aimos-db cpu high`, `aimos-db connections high`, `aimos-db disk filling`)

Cloud SQL Query Insights (console, instance `aimos-db`) names the heaviest queries. Connections
near `SQL_MAX_CONNECTIONS` (100) usually mean too many api instances or a leak: compare with the
api's instance count (`API_MAX_INSTANCES`) and look for `idle in transaction` sessions (app_rw
ends them after 60 s). Disk: storage auto-increase is on, so a disk alert means fast growth;
check the biggest tables before raising the tier. A tier change restarts the instance: plan it.

### Api errors (`aimos-api 5xx`)

More than 10 api 5xx answers in 5 minutes. Sentry groups the crashes by route and `request_id`.
Just after a deploy: roll back the api (below). With the database alerts firing too, start there.

## Roll back

**Api.** Move traffic to the last good revision (instant, no rebuild):
```bash
gcloud run revisions list --service=aimos-api --region=asia-south1 --project=aimos-prod
gcloud run services update-traffic aimos-api --to-revisions=<GOOD_REVISION>=100 \
  --region=asia-south1 --project=aimos-prod
```

**Worker and maintenance job.** No traffic split: redeploy the previous image,
`scripts/deploy/gcp/deploy.sh prod deploy --sha <previous 12-char sha>` (tags are immutable, so
the image is still there). Migrations are forward-only: roll code back only to a release that
still works on the current schema (expand then contract).

**Open monitor rows (V2).** While any `listing_issues` row with `source='monitor'` is open, never
roll the api or the worker back to an image older than the first release in `deploy.sh`
`MONITORING_INERT_RELEASES`, even with `MONITORING_ENABLED=false`: an older image treats those
rows as blocking errors. Steps: `DEPLOY-GCP.md`, "Rolling back past the inert monitor rule".

**Adopted listings (V2).** Once any listing has been brought into Kuinn (a `listing_versions` root
with `origin='import'`), never roll the api or the worker back to an image older than the first
release in `deploy.sh` `ADOPT_INERT_RELEASES`, even with `LISTING_HEALTH_ADOPT_ENABLED=false`: an
older image publishes an adopted listing with a full PUT that replaces the seller's listing. Steps:
`DEPLOY-GCP.md`, "Rolling back past the adopted-publish rule".

**The AI pipeline or model.** `prod.env` keeps the rollback values beside the live ones:
- `PIPELINE_REF`: the comment above it names the previous commits (today v0.4.2
  `a3d54fbc842f8ad81c954bb50837c23021476471`, only together with reverting the white padding, and
  v0.4.1 `bf6214d6231347ca9a676ebcd9ed493da8477443`). Set the value, commit, `deploy.sh prod release`.
- `LLM_MODEL_DEFAULT`: the comment names the fallback model (`deepseek/deepseek-chat`). Set it,
  commit, `deploy.sh prod deploy`.

## Restore the database (prod commands)

Never over the live instance: clone into a new one, check it, then switch (DEPLOY-GCP.md "Restore
the database" has the switch-over steps). The restore drill (launch gate 6, under 15 minutes) is
`scripts/deploy/gcp/deploy.sh prod restore-drill` (`--dry-run` first): it restores the latest
backup into a throwaway instance, checks it, times it and deletes it (DEPLOY-GCP.md "Restore
drill"). It has not been run on prod yet; record the first timing here. The commands below are
the same steps by hand, for a real restore.

```bash
# 1. clone to a point in time (UTC) inside the 7-day PITR window
time gcloud sql instances clone aimos-db aimos-db-restore \
  --point-in-time=<YYYY-MM-DDTHH:MM:SSZ> --project=aimos-prod
# or a daily backup into a new instance
gcloud sql backups list --instance=aimos-db --project=aimos-prod
# 2. check it as app_ro through the proxy (a second terminal), never as postgres
cloud-sql-proxy aimos-prod:asia-south1:aimos-db-restore --port 6543
psql "host=127.0.0.1 port=6543 dbname=marketplace_os user=app_ro" -c \
  "SELECT count(*) FROM tenants; SELECT max(created_at) FROM job_runs;"
# 3. sealed tokens are present: kms_key_version is set together with token_enc (app_ro cannot
#    read token_enc itself); decrypting needs the KMS key, which a clone does not change
psql "host=127.0.0.1 port=6543 dbname=marketplace_os user=app_ro" -c \
  "SELECT status, count(*) FILTER (WHERE kms_key_version IS NOT NULL) FROM marketplace_accounts GROUP BY status;"
# 4. a drill ends by deleting the clone
gcloud sql instances delete aimos-db-restore --project=aimos-prod
```

The decrypt check of a restored `token_enc`: only `aimos-worker` may decrypt with the prod key,
so it cannot be run against a throwaway clone. After a real switch-over, the first token refresh
(`marketplace_token_refresh`, every 5 minutes) proves it: watch for `token_refresh_failed`.
Backups sit in `asia-south1`, the same region as the zonal primary: cross-region backups
(asia-south2) are prepared and wait for the client's decision (DEPLOY-GCP.md "Cross-region
backups").
