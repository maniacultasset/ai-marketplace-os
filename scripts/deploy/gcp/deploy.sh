#!/usr/bin/env bash
# The by-hand GCP deploy toolkit (docs/runbooks/DEPLOY-GCP.md): one image, Cloud SQL, GCS, Secret
# Manager and Cloud KMS in asia-south1 (ADR-0001), run by a person in their own terminal.
#
#   scripts/deploy/gcp/deploy.sh <staging|prod> <subcommand> [--dry-run] [--sha SHA] [args]
#
#   preflight   gcloud, account, project, billing, APIs
#   setup       APIs, Artifact Registry, service accounts, KMS, buckets, HMAC key, Cloud SQL,
#               database, generated secrets; stops if SENTRY_DSN or the worker's model key is missing
#   build       Cloud Build of apps/api/Dockerfile from a clean HEAD, tagged sha-<12> (PIPELINE_REF: real pipeline)
#   db-init     0000_bootstrap.sql and the role passwords, as postgres, in a one-off job
#   migrate     the migrate job (alembic upgrade head, dictionary sync, rules, templates, errors, capabilities, checks load), waited on
#   deploy      the api service and the worker pool, then smoke
#   release     build, migrate, deploy
#   smoke       GET /healthz and /readyz on the service URL
#   restore-drill  [--pitr YYYY-MM-DDTHH:MM:SSZ] [--keep]: the latest backup (or a point in time) into a
#               throwaway <SQL_INSTANCE>-drill-<stamp>; alembic, row count and smoke checks, timed, deleted
#   tenant      create | add-member | set-password | make-admin | unlock | reset-mfa (staff CLI job)
#   templates   refresh | promote-definition | align | check | diff: Amazon product type definitions (DW2; the last three read only);
#               refresh ... --via-tenant SLUG: through an allow-listed tenant's connection (ADR-0033)
#   categories  requests [--since DAYS]: the words sellers typed for a missing category (read only)
#   ops         v2-reads [--days N] | fix-checks [--days N] | cost-report --from DATE --to DATE | failed-jobs [--days N] | unknown-codes: staff reports over every brand (read only)
#   amazon-check  (--slug S | --seller-id ID) --staff-email E [--ean EAN] [--asin ASIN]: the read-only
#               Amazon connection check of one tenant (GET only, worker identity, one-off job)
#   amazon-preview  --slug S --listing-id L --staff-email E [--precheck]: the owner's one-off Amazon
#               dry run (VALIDATION_PREVIEW, saves nothing) of one listing; a one-off job, deleted after
#   images      recheck (--tenant ID | --slug S | --seller-id ID) --staff-email E: queue the photo checks again (worker identity; rerun to remaining=0)
#   checks      load --file PATH: a new checks_version with no new image (V2 M1-04; ops identity, one-off job)
#   sentry-alerts  the Sentry issue alert rules of sentry_rules.py (needs SENTRY_ORG, SENTRY_PROJECT, SENTRY_API_URL, SENTRY_ALERTS_TOKEN)
#   status      service URL, revisions, job runs, secret names
#   edge        setup | rules | enforce | lock-ingress | unlock-ingress | alerts | cors | status (prod; needs EDGE_DOMAIN;
#               EDGE_PROVIDER=cloudflare keeps alerts (uptime, worker, SQL, 5xx), cors and status, ADR-0025)
#
# Every subcommand describes before it creates, so a rerun is safe. Each gcloud command is printed
# before it runs; --dry-run prints them and runs none (its only gcloud call is a local `--help`
# probe for the worker-pool command, which never contacts Google Cloud). No secret value is printed
# or passed as an argument: generated values go from openssl straight into `gcloud secrets versions
# add --data-file=-`, the postgres password reaches Cloud SQL through a 0600 temp flags file removed
# at once, and jobs read the secrets Cloud Run mounts or injects. Bash 3.2 compatible (macOS).
set -euo pipefail

HERE="$(cd "$(dirname "$0")" && pwd)"
ROOT="$(cd "$HERE/../../.." && pwd)"
PLACEHOLDER="__FILL_ME__"
# The worker's model keys (MODEL_KEYS) join USER_SECRETS and WORKER_SECRETS by LLM_GATEWAY, below.
USER_SECRETS="SENTRY_DSN GOOGLE_OAUTH_CLIENT_SECRET AMAZON_CLIENT_SECRET ALERT_SLACK_WEBHOOK RESEND_API_KEY"
# Optional user secrets: `setup` creates and grants them, but a process gets one only once it has
# an enabled version (an empty secret would fail the deploy). ALERT_SLACK_WEBHOOK: the worker's
# Slack sink for the alert kinds in app/core/alerts.py SLACK_KINDS (V1 hardening #2).
OPTIONAL_SECRETS="ALERT_SLACK_WEBHOOK"
REQUIRED_APIS="run.googleapis.com sqladmin.googleapis.com artifactregistry.googleapis.com cloudbuild.googleapis.com secretmanager.googleapis.com cloudkms.googleapis.com storage.googleapis.com iam.googleapis.com logging.googleapis.com cloudresourcemanager.googleapis.com serviceusage.googleapis.com cloudscheduler.googleapis.com"
# ADMIN_SESSION_SECRET joins API_SECRETS outside production only, once the env file is read (below).
API_SECRETS="DATABASE_URL JWT_SECRET S3_ACCESS_KEY S3_SECRET_KEY SENTRY_DSN"
WORKER_SECRETS="DATABASE_URL S3_ACCESS_KEY S3_SECRET_KEY SENTRY_DSN ALERT_SLACK_WEBHOOK"
MIGRATE_SECRETS="ALEMBIC_DATABASE_URL"
DB_INIT_SECRETS="POSTGRES_PASSWORD APP_RW_PASSWORD APP_RO_PASSWORD MIGRATOR_PASSWORD"
OPS_SECRETS="ALEMBIC_DATABASE_URL"
# The daily maintenance job (DPP 1.7): app_rw for retention, migrator for the account purge, the
# HMAC pair for the submission and image object deletes, and Sentry, so a failed step or an
# incomplete purge raises an error event.
MAINT_SECRETS="DATABASE_URL ALEMBIC_DATABASE_URL S3_ACCESS_KEY S3_SECRET_KEY SENTRY_DSN"
PW_MOUNT="/secrets/initial-password/value"

# The header comment from line 5 to the bare `#` before "Every subcommand describes".
usage() {
  sed -n '5,/^# Every subcommand describes/p' "$0" | sed -e '$d' | sed -e '$d' -e 's/^# \{0,1\}//' >&2
  exit 2
}

say() { printf 'deploy: %s\n' "$*"; }
die() {
  printf 'deploy: %s\n' "$*" >&2
  exit 1
}

# ---- arguments and the env file ----
[ $# -ge 2 ] || usage
ENV_NAME="$1"
CMD="$2"
shift 2
case "$ENV_NAME" in staging | prod) ;; *) usage ;; esac
DRY_RUN=0
SHA=""
REST=()
while [ $# -gt 0 ]; do
  case "$1" in
    --dry-run) DRY_RUN=1; shift ;;
    --sha) [ $# -ge 2 ] || usage; SHA="$2"; shift 2 ;;
    *) REST+=("$1"); shift ;;
  esac
done
# shellcheck disable=SC1090
. "$HERE/$ENV_NAME.env"
# The DPP-2 edge keys (docs/runbooks/EDGE-CUTOVER.md); an env file older than DPP-2 has none.
EDGE_DOMAIN="${EDGE_DOMAIN-}"
INGRESS="${INGRESS-all}"
EDGE_ENFORCE="${EDGE_ENFORCE-}"
JWT_ISSUER="${JWT_ISSUER-}"
ALERT_EMAIL="${ALERT_EMAIL-}"
# The display name of a Cloud Monitoring Slack channel the owner made once in the console (Slack
# needs Google's app authorised there). Blank: the Cloud Monitoring alerts go to email only.
ALERT_SLACK_CHANNEL="${ALERT_SLACK_CHANNEL-}"
# ADR-0025: the interim edge. Blank or armor: the ADR-0022 load balancer path, unchanged.
# cloudflare: a Cloudflare Worker in front of run.app (docs/runbooks/EDGE-CLOUDFLARE.md); the api
# gets the Worker's origin secret, and ORIGIN_AUTH=enforce makes it refuse every other caller.
EDGE_PROVIDER="${EDGE_PROVIDER-}"
ORIGIN_AUTH="${ORIGIN_AUTH-off}"
# SI1 (ADR-0026): the public image copies. Passed to the api, the worker and the maintenance job
# only when both are set; the owner provisions the bucket, its IAM and the image domain. Unset,
# a publish that would send images fails closed (never a signed URL).
GCS_BUCKET_IMAGES_PUBLIC="${GCS_BUCKET_IMAGES_PUBLIC-}"
IMAGE_PUBLIC_BASE_URL="${IMAGE_PUBLIC_BASE_URL-}"
ORIGIN_HEADER_NAME="x-kuinn-origin-auth"
ORIGIN_SECRET="EDGE_ORIGIN_SECRET"
# Refused before any gcloud call, for every subcommand.
check_edge_provider() {
  case "$EDGE_PROVIDER" in
    "" | armor | cloudflare) ;;
    *) die "EDGE_PROVIDER must be blank, armor or cloudflare, not '$EDGE_PROVIDER' (in $ENV_NAME.env)" ;;
  esac
  case "$ORIGIN_AUTH" in
    off | enforce) ;;
    *) die "ORIGIN_AUTH must be off or enforce, not '$ORIGIN_AUTH' (in $ENV_NAME.env)" ;;
  esac
  if [ "$EDGE_PROVIDER" = "cloudflare" ]; then
    [ -n "$EDGE_DOMAIN" ] || die "EDGE_PROVIDER=cloudflare needs EDGE_DOMAIN (in $ENV_NAME.env)"
    [ "$INGRESS" = "all" ] ||
      die "EDGE_PROVIDER=cloudflare needs INGRESS=all: a locked ingress would cut Cloudflare off (in $ENV_NAME.env)"
  elif [ "$ORIGIN_AUTH" = "enforce" ]; then
    die "ORIGIN_AUTH=enforce needs EDGE_PROVIDER=cloudflare (in $ENV_NAME.env)"
  fi
}
check_edge_provider
cloudflare() { [ "$EDGE_PROVIDER" = "cloudflare" ]; }
origin_enforced() { cloudflare && [ "$ORIGIN_AUTH" = "enforce" ]; }
# Only an environment with an edge domain on the load balancer gets the load balancer and
# monitoring APIs, so staging (and the Cloudflare edge) never gets an auto-created default VPC.
EDGE_APIS="compute.googleapis.com monitoring.googleapis.com"
[ -z "$EDGE_DOMAIN" ] || cloudflare || REQUIRED_APIS="$REQUIRED_APIS $EDGE_APIS"
# The staff admin never mounts in production (app/main.py; the config refuses ADMIN_ENABLED=true
# there), so the production api does not get its session secret. Staging keeps the mount as a
# conservative choice only: this script deploys ADMIN_ENABLED=false everywhere, so staging does
# not read it either today.
[ "$APP_ENV" = "production" ] || API_SECRETS="$API_SECRETS ADMIN_SESSION_SECRET"
# The api alone reads the Worker's origin secret, bound in both ORIGIN_AUTH modes (off still uses
# it to trust the Worker's client-IP header).
! cloudflare || API_SECRETS="$API_SECRETS $ORIGIN_SECRET"
# Process env, not env-file keys: how often and how far apart a smoke retries.
SMOKE_TRIES="${SMOKE_TRIES:-10}"
SMOKE_SLEEP="${SMOKE_SLEEP:-6}"

# ---- DPP-1 (ADR-0021): the MFA switch, refused before any gcloud call ----
# `MFA_ENFORCEMENT=all` with no grace date would lock every user out at once, and a value set by
# hand on Cloud Run is wiped by the next deploy (`--env-vars-file` replaces every env var), so the
# switch lives only in the env file and is checked here for every subcommand.
MFA_ENFORCEMENT="${MFA_ENFORCEMENT:-off}"
MFA_GRACE_UNTIL="${MFA_GRACE_UNTIL:-}"
KMS_MFA_KEY="${KMS_MFA_KEY:-mfa-secret-key}"
# DPP 1.7: the daily maintenance job (retention and the account purge, app.workers.maintenance),
# its runtime and scheduler identities and its Cloud Scheduler trigger. An env file older than
# these keys gets the defaults.
MAINT_JOB="${MAINT_JOB:-aimos-maintenance}"
# DW2 (docs/runbooks/PTD-REFRESH.md): the one-off job that fetches Amazon product type definitions
# with the platform-owned SP-API authorization. Its own job, so the platform refresh token is
# mounted nowhere else (the api and the worker refuse to boot with it).
PTD_JOB="${PTD_JOB:-aimos-ptd}"
# Its own runtime identity: secret access is granted per identity, not per job, so the platform
# token on the shared ops identity would be readable by every staff job.
SA_PTD="${SA_PTD:-aimos-ptd}"
PTD_TOKEN_SECRET="AMAZON_PLATFORM_REFRESH_TOKEN"
# ADR-0033: `templates refresh ... --via-tenant SLUG` borrows an allow-listed tenant's stored
# Amazon connection instead of the platform token, in its own job under its own identity: SA_PTD
# never gets the token key or DATABASE_URL, and SA_PTD_TENANT never gets the platform token.
PTD_TENANT_JOB="${PTD_TENANT_JOB:-aimos-ptd-tenant}"
SA_PTD_TENANT="${SA_PTD_TENANT:-aimos-ptd-tenant}"
# W3C-31: `templates align | check | diff` read stored definitions and nothing else, so they run in
# their own job under their own identity with DATABASE_URL only: no Amazon secret, no token key, no
# migrator URL.
PTD_READ_JOB="${PTD_READ_JOB:-aimos-ptd-read}"
SA_PTD_READ="${SA_PTD_READ:-aimos-ptd-read}"
# The read-only Amazon connection check (app.workers.amazon_check): a one-off job under the worker
# identity, which already opens the tenant tokens (KMS) and reads DATABASE_URL and the LWA secret.
AMZCHECK_JOB="${AMZCHECK_JOB:-aimos-amazon-check}"
# The owner's one-off Amazon dry run (2026-11-12; docs/runbooks/AMAZON-PREVIEW-ONEOFF.md): the
# same identity and secrets as the check; created, executed once and deleted by `amazon-preview`.
AMZPREVIEW_JOB="${AMZPREVIEW_JOB:-aimos-amazon-preview}"
# Photo rules 2.1.0: `images recheck` (app.cli images recheck) re-queues the photo checks of one
# tenant in a one-off job under the worker identity, with DATABASE_URL only (app_rw, tenant scope).
IMGRECHECK_JOB="${IMGRECHECK_JOB:-aimos-images-recheck}"
# V2 M1-04: `checks load --file PATH` loads a new checks_version without a new image. The file goes
# to its own bucket (nothing else in it, so the ops identity reads no tenant data), mounted
# read-only into CHECKS_JOB, the ops identity's one-off job with the migrator URL only.
CHECKS_JOB="${CHECKS_JOB:-aimos-checks-load}"
CHECKS_BUCKET="${CHECKS_BUCKET:-$PROJECT-checks}"
CHECKS_MOUNT="/mnt/checks"
SA_MAINT="${SA_MAINT:-aimos-maint}"
SA_SCHED="${SA_SCHED:-aimos-sched}"
MAINT_SCHEDULE="${MAINT_SCHEDULE:-0 3 * * *}"
MAINT_TIME_ZONE="${MAINT_TIME_ZONE:-Asia/Kolkata}"
# DPP 2.7.4: where Cloud SQL keeps its automated backups; an env file without the key keeps them in
# the instance's region, as before.
SQL_BACKUP_LOCATION="${SQL_BACKUP_LOCATION:-$REGION}"
# Ops readiness (d): the backups stay in India. asia-south2 (Delhi) is the cross-region choice,
# prepared and off until the client decides (DEPLOY-GCP.md "Cross-region backups").
case "$SQL_BACKUP_LOCATION" in
  asia-south1 | asia-south2) ;;
  *) die "SQL_BACKUP_LOCATION must be asia-south1 or asia-south2, not '$SQL_BACKUP_LOCATION' (in $ENV_NAME.env)" ;;
esac
case "$MFA_ENFORCEMENT" in
  off | all) ;;
  *) die "MFA_ENFORCEMENT must be off or all (in $ENV_NAME.env)" ;;
esac
if [ "$MFA_ENFORCEMENT" = "all" ] && [ -z "$MFA_GRACE_UNTIL" ]; then
  die "MFA_ENFORCEMENT=all needs MFA_GRACE_UNTIL (a past date means no grace)"
fi
if [ -n "$MFA_GRACE_UNTIL" ]; then
  python3 -c 'import datetime as d, sys; sys.exit(0 if d.datetime.fromisoformat(sys.argv[1]).utcoffset() is not None else 1)' \
    "$MFA_GRACE_UNTIL" 2>/dev/null ||
    die "MFA_GRACE_UNTIL must be ISO 8601 with an offset, e.g. 2026-11-20T00:00:00+05:30"
fi

# ---- ADR-0020: the Google sign-in switch, refused before any gcloud call ----
# Off by default. Its client secret is bound to the api (and required by `setup`) only while the
# switch is on, so a hotfix with the switch off never needs the secret. Switch it only in the env
# file plus a same-image redeploy (docs/runbooks/GOOGLE-SIGNIN.md).
GOOGLE_OAUTH_ENABLED="${GOOGLE_OAUTH_ENABLED:-false}"
GOOGLE_OAUTH_CLIENT_ID="${GOOGLE_OAUTH_CLIENT_ID:-}"
case "$GOOGLE_OAUTH_ENABLED" in
  true | false) ;;
  *) die "GOOGLE_OAUTH_ENABLED must be true or false (in $ENV_NAME.env)" ;;
esac
if [ "$GOOGLE_OAUTH_ENABLED" = "true" ]; then
  case "$GOOGLE_OAUTH_CLIENT_ID" in
    ?*.apps.googleusercontent.com) ;;
    *) die "GOOGLE_OAUTH_ENABLED=true needs GOOGLE_OAUTH_CLIENT_ID (<id>.apps.googleusercontent.com, in $ENV_NAME.env)" ;;
  esac
  API_SECRETS="$API_SECRETS GOOGLE_OAUTH_CLIENT_SECRET"
fi
# ADR-0032: an owner adds another brand (POST /tenants) without a new sign-up review. Off by
# default; the cap on live brands one user owns is the Settings default (10) unless set.
TENANT_CREATE_ENABLED="${TENANT_CREATE_ENABLED:-false}"
TENANT_CREATE_MAX_OWNED="${TENANT_CREATE_MAX_OWNED-}"
case "$TENANT_CREATE_ENABLED" in
  true | false) ;;
  *) die "TENANT_CREATE_ENABLED must be true or false (in $ENV_NAME.env)" ;;
esac
case "$TENANT_CREATE_MAX_OWNED" in
  '' | [1-9] | [1-9][0-9] | 100) ;;
  *) die "TENANT_CREATE_MAX_OWNED must be 1-100 or blank (in $ENV_NAME.env)" ;;
esac

# ADR-0019 amendment (16 Dec 2026): the sign-up mails through Resend. Off by default. On, the api
# (the applicant's approved / needs more info / rejected mail) mounts RESEND_API_KEY, and so does
# the worker while EMAIL_ADMIN_NOTIFY_TO names a recipient (the admin's new sign-up mail, sent by
# its periodic loop); `setup` asks for the key and the deploy refuses without it. EMAIL_FROM blank
# keeps the Settings sender ("Kuinn <no-reply@notify.kuinn.in>"), whose domain must be verified
# in Resend first.
EMAIL_ENABLED="${EMAIL_ENABLED:-false}"
EMAIL_FROM="${EMAIL_FROM-}"
EMAIL_REPLY_TO="${EMAIL_REPLY_TO-}"
EMAIL_ADMIN_NOTIFY_TO="${EMAIL_ADMIN_NOTIFY_TO-}"
case "$EMAIL_ENABLED" in
  true | false) ;;
  *) die "EMAIL_ENABLED must be true or false (in $ENV_NAME.env)" ;;
esac
for email_value in "$EMAIL_REPLY_TO" "$EMAIL_ADMIN_NOTIFY_TO"; do
  case "$email_value" in
    '') ;;
    *[[:space:]]* | *[\<\>\"]*) die "EMAIL_REPLY_TO and EMAIL_ADMIN_NOTIFY_TO must be plain addresses (in $ENV_NAME.env)" ;;
    ?*@?*.?*) ;;
    *) die "EMAIL_REPLY_TO and EMAIL_ADMIN_NOTIFY_TO must be plain addresses (in $ENV_NAME.env)" ;;
  esac
done
if [ "$EMAIL_ENABLED" = "true" ]; then
  API_SECRETS="$API_SECRETS RESEND_API_KEY"
  [ -z "$EMAIL_ADMIN_NOTIFY_TO" ] || WORKER_SECRETS="$WORKER_SECRETS RESEND_API_KEY"
fi

# ADR-0033: comma separated tenant slugs; blank (an older env file too) refuses every one.
AMAZON_PTD_TENANT_SLUGS="${AMAZON_PTD_TENANT_SLUGS:-}"
case "$AMAZON_PTD_TENANT_SLUGS" in
  *[!a-z0-9,-]*) die "AMAZON_PTD_TENANT_SLUGS must be comma separated tenant slugs (in $ENV_NAME.env)" ;;
esac

# ---- the Amazon publish kill switch, refused before any gcloud call ----
# true | false, set explicitly in the env file: a missing or misspelt value never deploys (the
# Settings default is on). Sent to every role (api, worker, maintenance), so no process that could
# reach Amazon runs with the code default.
AMAZON_PUBLISH_ENABLED="${AMAZON_PUBLISH_ENABLED-}"
case "$AMAZON_PUBLISH_ENABLED" in
  true | false) ;;
  *) die "AMAZON_PUBLISH_ENABLED must be true or false (in $ENV_NAME.env)" ;;
esac

# ---- the Amazon SP-API app, refused before any gcloud call ----
# The switch is AMAZON_APP_ID: blank keeps Amazon connect off (it answers 501) and binds no
# secret. Set, it needs the LWA client id and the https consent page, and the api and the worker
# (which refreshes the tokens) get AMAZON_CLIENT_SECRET. Change it only in the env file plus a
# same-image redeploy (`--env-vars-file` replaces every env var; docs/EXTERNAL-SETUP.md).
AMAZON_APP_ID="${AMAZON_APP_ID-}"
AMAZON_CLIENT_ID="${AMAZON_CLIENT_ID-}"
AMAZON_AUTHORIZE_URL="${AMAZON_AUTHORIZE_URL-}"
if [ -n "$AMAZON_APP_ID" ]; then
  printf '%s\n' "$AMAZON_APP_ID" |
    grep -Eqx 'amzn1\.sp\.solution\.[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}' ||
    die "AMAZON_APP_ID must look like amzn1.sp.solution.<uuid> (in $ENV_NAME.env)"
  [ -n "$AMAZON_CLIENT_ID" ] ||
    die "AMAZON_APP_ID set needs AMAZON_CLIENT_ID, the LWA client id (in $ENV_NAME.env)"
  case "$AMAZON_AUTHORIZE_URL" in
    *[[:space:]]*) die "AMAZON_APP_ID set needs AMAZON_AUTHORIZE_URL as an https URL (in $ENV_NAME.env)" ;;
    https://?*) ;;
    *) die "AMAZON_APP_ID set needs AMAZON_AUTHORIZE_URL as an https URL (in $ENV_NAME.env)" ;;
  esac
  API_SECRETS="$API_SECRETS AMAZON_CLIENT_SECRET"
  WORKER_SECRETS="$WORKER_SECRETS AMAZON_CLIENT_SECRET"
fi

# ---- ADR-0024: the AI pipeline and the model gateway, refused before any gcloud call ----
# PIPELINE_REF empty builds the in-repo stub image with cloudbuild.yaml, as before. A full
# 40-character mkos-pipeline commit sha builds the AI team's package instead
# (cloudbuild-pipeline.yaml), fetched with the read-only deploy key in PIPELINE_KEY_SECRET, which
# only the build account may read. A production worker refuses the stub at boot, so production
# with WORKER_ENABLED=true needs the ref (staging keeps running the stub). The ref lives in the
# committed env file, so a new ref is a new commit and a new sha-<12> tag. An env file older than
# these keys gets the stub and the Settings defaults.
PIPELINE_REF="${PIPELINE_REF-}"
PIPELINE_KEY_SECRET="MKOS_PIPELINE_DEPLOY_KEY"
LLM_GATEWAY="${LLM_GATEWAY:-direct}"
LLM_PROVIDER="${LLM_PROVIDER:-openai}"
LLM_MODEL_DEFAULT="${LLM_MODEL_DEFAULT-}"
# The vision model (photo facts; an OpenAI id, sent as openai/<model> under openrouter; blank: the
# Settings default gpt-4o-mini) and SI12's size-chart read model (blank: LLM_MODEL_VISION)
LLM_MODEL_VISION="${LLM_MODEL_VISION-}"
LLM_MODEL_VISION_SIZE_CHART="${LLM_MODEL_VISION_SIZE_CHART-}"
# SI12: the size-chart read switch. Off by default: the api answers `unavailable` with no job and
# the worker settles a queued read `unavailable` with no call.
SIZE_CHART_READ_ENABLED="${SIZE_CHART_READ_ENABLED:-false}"
case "$SIZE_CHART_READ_ENABLED" in
  true | false) ;;
  *) die "SIZE_CHART_READ_ENABLED must be true or false (in $ENV_NAME.env)" ;;
esac
# SI14: the V1.1 assist switches (docs/runbooks/V1-1-SWITCHES.md), each off by default and live
# only after its gate: the classifier, the column mapper's AI step, the lamps category and the
# photo QA warnings. One value on the api and the worker, so the ask and the job agree.
# V1.1 (client feedback item 9): PHOTO_MATCH_ENABLED, the variant photo match (queue and gate on
# the api, the check on the worker).
# Bulk test 15 Nov: INBOX_GROUPS_ENABLED (answer a repeated Inbox question once for all products)
# and SHEET_PHOTOS_ENABLED (download a sheet's photo links after import; the job runs on the worker).
for switch in CATEGORY_SUGGEST_ENABLED COLUMN_MAP_AI_ENABLED CATEGORY_LAMPS_ENABLED PHOTO_QA_ENABLED \
  PHOTO_VIEWS_ENABLED PHOTO_MATCH_ENABLED INBOX_GROUPS_ENABLED SHEET_PHOTOS_ENABLED; do
  value="${!switch:-false}"
  case "$value" in
    true | false) ;;
    *) die "$switch must be true or false (in $ENV_NAME.env)" ;;
  esac
  printf -v "$switch" '%s' "$value"
done
# Client feedback 11 and 19: copy v5, read by mkos-pipeline (>= 0.8.0) itself from the worker's
# env. Off by default; true | false here, sent to the worker only (the one role that generates).
MKOS_CONTENT_V5="${MKOS_CONTENT_V5:-false}"
case "$MKOS_CONTENT_V5" in
  true | false) ;;
  *) die "MKOS_CONTENT_V5 must be true or false (in $ENV_NAME.env)" ;;
esac
# V2 (M4-03): the creation gate of a new draft. Off by default; off | score | fix here, sent to the
# worker only (the one role that generates).
CREATION_GATE_MODE="${CREATION_GATE_MODE:-off}"
case "$CREATION_GATE_MODE" in
  off | score | fix) ;;
  *) die "CREATION_GATE_MODE must be off, score or fix (in $ENV_NAME.env)" ;;
esac
# V2 (v2-0 M1-02): the V2 switches, each true | false | pilot here. Prod and staging never take
# `on` (a GA set needs the owner's OK); `pilot` opens a switch only for V2_PILOT_TENANT_IDS, a comma
# list of lower-case tenant UUIDs (blank: none). All reach the api (routes) and the worker (jobs).
# Listing Health (v2-0), then the Weeks 2-4 switches registered ahead of their steps: catalog import
# (v2-1), monitoring (v2-4), adopt (v2-5), keywords (v2-6), new categories and category requests
# (v2-7), the AI spend view (v2-8), the Listing Health fixes, then Week 3: competitors (v2-6), then Week 4: profit (v2-6).
V2_SWITCHES=(LISTING_HEALTH_ENABLED CATALOG_IMPORT_ENABLED MONITORING_ENABLED
  LISTING_HEALTH_ADOPT_ENABLED KEYWORDS_ENABLED NEW_CATEGORIES_ENABLED CATEGORY_REQUESTS_ENABLED
  AI_SPEND_VIEW_ENABLED LISTING_HEALTH_FIXES_ENABLED
  COMPETITORS_ENABLED PROFIT_ENABLED)
for switch in "${V2_SWITCHES[@]}"; do
  value="${!switch:-false}"
  case "$value" in
    true | false | pilot) ;;
    *) die "$switch must be true, false or pilot (in $ENV_NAME.env)" ;;
  esac
  printf -v "$switch" '%s' "$value"
done
V2_PILOT_TENANT_IDS="${V2_PILOT_TENANT_IDS:-}"
# Readiness Q7: the listing-health retention prune, the maintenance job's last step. Off by default
# (the step logs a skip and touches nothing); true | false here, sent to the shell role only (the
# maintenance job is the one process that runs it).
LISTING_HEALTH_PRUNE_ENABLED="${LISTING_HEALTH_PRUNE_ENABLED:-false}"
case "$LISTING_HEALTH_PRUNE_ENABLED" in
  true | false) ;;
  *) die "LISTING_HEALTH_PRUNE_ENABLED must be true or false (in $ENV_NAME.env)" ;;
esac
# V2 Week 2 (design 0047 6.1): a monitor issue row is inert (never a blocking error, never a
# resolution lane) only in images that carry the inert rule. Prod may run MONITORING_ENABLED other
# than false only while its recorded rollback target, MONITORING_ROLLBACK_SHA (the backend sha a
# code rollback goes to), is a released sha with that rule.
# Released with the rule (each checked at its sha by tests/meta/test_gcp_deploy.py): 423928aa, the
# Week 2 release R-W2 (#259); 58484cb8 (#260, the fixes switch, released with it off); 2591655720b1
# (#261, released 2026-12-16, smoke OK), the Week 2 pilot flip's rollback; b7a3a7776e6f (#262, the
# Staff pilot, released 2026-12-17, smoke OK), the rollback the Week 2 all-brands flip records.
MONITORING_INERT_RELEASES=(423928aa8a5dfe6ede0e5f0ee156c897747faf2b
  58484cb880a028108bcf301c733eeaf51686ab27
  2591655720b186f90882bffa9e35b9eece8e5a24
  b7a3a7776e6f5fde8e35f75c321f82773f7914d3)
MONITORING_ROLLBACK_SHA="${MONITORING_ROLLBACK_SHA:-}"
if [ "$ENV_NAME" = prod ] && [ "$MONITORING_ENABLED" != false ]; then
  inert_ok=false
  for released in ${MONITORING_INERT_RELEASES[@]+"${MONITORING_INERT_RELEASES[@]}"}; do
    [ "$MONITORING_ROLLBACK_SHA" = "$released" ] && inert_ok=true
  done
  [ "$inert_ok" = true ] ||
    die "MONITORING_ENABLED=$MONITORING_ENABLED needs MONITORING_ROLLBACK_SHA set to a released sha with the inert monitor rule (in $ENV_NAME.env)"
fi
# V2 Week 2 (Bring into Kuinn): a listing adopted from the marketplace may only ever be sent a
# PATCH of its approved text diff, and only images with the adopted-publish rule know that; an
# older image sends a full PUT that replaces the seller's listing (images and attributes Kuinn
# never held). The adopted rows outlive the switch, so prod may run LISTING_HEALTH_ADOPT_ENABLED
# other than false only while its recorded rollback target, ADOPT_ROLLBACK_SHA, is a released sha
# with that rule.
# Released with the rule (each checked at its sha by tests/meta/test_gcp_deploy.py): 423928aa, the
# Week 2 release R-W2 (#259); 58484cb8 (#260, the fixes switch, released with it off); 2591655720b1
# (#261, released 2026-12-16, smoke OK), the Week 2 pilot flip's rollback; b7a3a7776e6f (#262, the
# Staff pilot, released 2026-12-17, smoke OK), the rollback the Week 2 all-brands flip records.
ADOPT_INERT_RELEASES=(423928aa8a5dfe6ede0e5f0ee156c897747faf2b
  58484cb880a028108bcf301c733eeaf51686ab27
  2591655720b186f90882bffa9e35b9eece8e5a24
  b7a3a7776e6f5fde8e35f75c321f82773f7914d3)
ADOPT_ROLLBACK_SHA="${ADOPT_ROLLBACK_SHA:-}"
if [ "$ENV_NAME" = prod ] && [ "$LISTING_HEALTH_ADOPT_ENABLED" != false ]; then
  adopt_ok=false
  for released in ${ADOPT_INERT_RELEASES[@]+"${ADOPT_INERT_RELEASES[@]}"}; do
    [ "$ADOPT_ROLLBACK_SHA" = "$released" ] && adopt_ok=true
  done
  [ "$adopt_ok" = true ] ||
    die "LISTING_HEALTH_ADOPT_ENABLED=$LISTING_HEALTH_ADOPT_ENABLED needs ADOPT_ROLLBACK_SHA set to a released sha with the adopted-publish rule (in $ENV_NAME.env)"
fi
v2_uuid='[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}'
if [ -n "$V2_PILOT_TENANT_IDS" ] && ! [[ "$V2_PILOT_TENANT_IDS" =~ ^${v2_uuid}(,${v2_uuid})*$ ]]; then
  die "V2_PILOT_TENANT_IDS must be comma-separated lower-case tenant UUIDs (in $ENV_NAME.env)"
fi
# V2 (v2-3 T31): the listing-health scan budget in USD per UTC day, the platform's and one tenant's.
# Blank keeps the Settings defaults (2.00 and 0.50). The worker reserves under them; the api refuses
# a scan request once the tenant's is spent.
HEALTH_SCAN_DAILY_BUDGET_USD="${HEALTH_SCAN_DAILY_BUDGET_USD-}"
HEALTH_SCAN_TENANT_DAILY_BUDGET_USD="${HEALTH_SCAN_TENANT_DAILY_BUDGET_USD-}"
for scan_cap in HEALTH_SCAN_DAILY_BUDGET_USD HEALTH_SCAN_TENANT_DAILY_BUDGET_USD; do
  if [ -n "${!scan_cap}" ] && ! [[ "${!scan_cap}" =~ ^[0-9]+(\.[0-9]+)?$ && "${!scan_cap}" =~ [1-9] ]]; then
    die "$scan_cap must be a positive USD amount such as 2.00 (in $ENV_NAME.env)"
  fi
done
# The classifier's model route: vision (LLM_MODEL_VISION with photos) or text (LLM_MODEL_DEFAULT,
# product text only). One value on the api (the reservation) and the worker (the call).
CATEGORY_SUGGEST_MODEL="${CATEGORY_SUGGEST_MODEL:-vision}"
case "$CATEGORY_SUGGEST_MODEL" in
  vision | text) ;;
  *) die "CATEGORY_SUGGEST_MODEL must be vision or text (in $ENV_NAME.env)" ;;
esac
LLM_DAILY_BUDGET_USD="${LLM_DAILY_BUDGET_USD-}"
LLM_TENANT_DAILY_BUDGET_USD="${LLM_TENANT_DAILY_BUDGET_USD-}"
# SI7 (ADR-0030): the AI white-background edit. Off by default; the api answers 422 and hides the
# button while it is off, and the worker makes the call, only through OpenRouter. Blank values keep
# the Settings defaults (google/gemini-2.5-flash-image, 10 edits per tenant per day, half the
# platform cap).
IMAGE_EDIT_ENABLED="${IMAGE_EDIT_ENABLED:-false}"
LLM_MODEL_IMAGE_EDIT="${LLM_MODEL_IMAGE_EDIT-}"
IMAGE_EDIT_TENANT_DAILY_LIMIT="${IMAGE_EDIT_TENANT_DAILY_LIMIT-}"
IMAGE_EDIT_PLATFORM_DAILY_SHARE="${IMAGE_EDIT_PLATFORM_DAILY_SHARE-}"
case "$IMAGE_EDIT_ENABLED" in
  true | false) ;;
  *) die "IMAGE_EDIT_ENABLED must be true or false (in $ENV_NAME.env)" ;;
esac
if [ "$IMAGE_EDIT_ENABLED" = "true" ] && [ "$LLM_GATEWAY" != "openrouter" ]; then
  die "IMAGE_EDIT_ENABLED=true needs LLM_GATEWAY=openrouter: the worker refuses it otherwise (in $ENV_NAME.env)"
fi
# SI5: the per-tenant request rate on the api (blank: the Settings default, 120 a minute)
RATE_LIMIT_PER_TENANT_PER_MIN="${RATE_LIMIT_PER_TENANT_PER_MIN-}"
if [ -n "$RATE_LIMIT_PER_TENANT_PER_MIN" ] &&
  ! printf '%s\n' "$RATE_LIMIT_PER_TENANT_PER_MIN" | grep -Eqx '[1-9][0-9]{0,5}'; then
  die "RATE_LIMIT_PER_TENANT_PER_MIN must be a whole number of requests a minute (in $ENV_NAME.env)"
fi
# V1 hardening #9: the image check children one worker runs at once (blank: the Settings default,
# 1). Each child may map up to 1 GiB, so the worker needs that many GiB plus 1 for itself, and a
# second child only runs in parallel with a second vCPU.
IMAGE_CHECK_CONCURRENCY="${IMAGE_CHECK_CONCURRENCY-}"
if [ -n "$IMAGE_CHECK_CONCURRENCY" ]; then
  printf '%s\n' "$IMAGE_CHECK_CONCURRENCY" | grep -Eqx '[1-4]' ||
    die "IMAGE_CHECK_CONCURRENCY must be 1 to 4 (in $ENV_NAME.env)"
  if [ "$IMAGE_CHECK_CONCURRENCY" -gt 1 ]; then
    worker_gib="$(printf '%s\n' "$WORKER_MEMORY" | sed -n 's/^\([0-9][0-9]*\)Gi$/\1/p')"
    [ -n "$worker_gib" ] && [ "$worker_gib" -ge $((IMAGE_CHECK_CONCURRENCY + 1)) ] ||
      die "IMAGE_CHECK_CONCURRENCY=$IMAGE_CHECK_CONCURRENCY needs WORKER_MEMORY of at least $((IMAGE_CHECK_CONCURRENCY + 1))Gi (in $ENV_NAME.env)"
    printf '%s\n' "$WORKER_CPU" | grep -Eqx '[2-8]' ||
      die "IMAGE_CHECK_CONCURRENCY=$IMAGE_CHECK_CONCURRENCY needs WORKER_CPU of at least 2 (in $ENV_NAME.env)"
  fi
fi
if [ -n "$PIPELINE_REF" ] && ! printf '%s\n' "$PIPELINE_REF" | grep -Eqx '[0-9a-f]{40}'; then
  die "PIPELINE_REF must be a full 40-character lowercase commit sha (in $ENV_NAME.env)"
fi
if [ "$APP_ENV" = "production" ] && [ "$WORKER_ENABLED" = "true" ] && [ -z "$PIPELINE_REF" ]; then
  die "WORKER_ENABLED=true in production needs PIPELINE_REF: a production worker refuses mkos-pipeline-stub (in $ENV_NAME.env)"
fi
case "$LLM_PROVIDER" in
  openai | deepseek) ;;
  *) die "LLM_PROVIDER must be openai or deepseek (in $ENV_NAME.env)" ;;
esac
# The keys the worker's model calls carry. direct: OpenAI for embedding and vision, plus DeepSeek's
# own key when it generates. openrouter: one key for every call; the base URL is a constant in
# app/core/config.py, never a value here. Only the worker calls a model, so only it gets them.
case "$LLM_GATEWAY" in
  direct)
    MODEL_KEYS="OPENAI_API_KEY"
    [ "$LLM_PROVIDER" != "deepseek" ] || MODEL_KEYS="$MODEL_KEYS DEEPSEEK_API_KEY"
    ;;
  openrouter)
    MODEL_KEYS="OPENROUTER_API_KEY"
    # OpenRouter names a model vendor/model; a bare id (or the Settings default gpt-4o-mini) would
    # boot and then fail every generation call, so the worker refuses it and so does this.
    case "$LLM_MODEL_DEFAULT" in
      ?*/?*) ;;
      *) die "LLM_GATEWAY=openrouter needs LLM_MODEL_DEFAULT as an OpenRouter model id, such as deepseek/deepseek-chat (in $ENV_NAME.env)" ;;
    esac
    ;;
  *) die "LLM_GATEWAY must be direct or openrouter (in $ENV_NAME.env)" ;;
esac
# Every model key either gateway uses: setup removes the worker's access to the ones outside
# MODEL_KEYS (revoke_stale_model_keys).
ALL_MODEL_KEYS="OPENAI_API_KEY DEEPSEEK_API_KEY OPENROUTER_API_KEY"
USER_SECRETS="$USER_SECRETS $MODEL_KEYS"
WORKER_SECRETS="$WORKER_SECRETS $MODEL_KEYS"

LABELS="app=aimos,env=$APP_ENV"
CONN="$PROJECT:$REGION:$SQL_INSTANCE"
AR_HOST="$REGION-docker.pkg.dev"
IMAGE="$AR_HOST/$PROJECT/$AR_REPO/$IMAGE_NAME"
KMS_KEY_URI="projects/$PROJECT/locations/$REGION/keyRings/$KMS_KEYRING/cryptoKeys/$KMS_KEY"
# DPP-1 (ADR-0021): the MFA secrets' own key, for the api service only.
MFA_KMS_KEY_URI="projects/$PROJECT/locations/$REGION/keyRings/$KMS_KEYRING/cryptoKeys/$KMS_MFA_KEY"
S3_ENDPOINT_URL="https://storage.googleapis.com"
if [ "$AMAZON_USE_SANDBOX" = "true" ]; then
  AMAZON_SPAPI_ENDPOINT="https://sandbox.sellingpartnerapi-eu.amazon.com"
else
  AMAZON_SPAPI_ENDPOINT="https://sellingpartnerapi-eu.amazon.com"
fi
sa_email() { printf '%s@%s.iam.gserviceaccount.com' "$1" "$PROJECT"; }

WORK="$(mktemp -d "${TMPDIR:-/tmp}/aimos-deploy.XXXXXX")"
chmod 0700 "$WORK"
# On every exit (success, die, error, Ctrl-C): a locked deploy's `candidate` tag is removed
# (candidate_close, ADR-0022), then the work dir.
CANDIDATE_ARMED=0
# restore-drill: set once the throwaway instance may exist, so any exit deletes it (drill_cleanup).
DRILL_ARMED=0
# amazon-preview: set once its job (with AMAZON_PUBLISH_ENABLED=true in its env) may exist, so any
# exit before the command's own delete deletes it (amazon_preview_cleanup).
AMZPREVIEW_ARMED=0
on_exit() {
  local rc=$?
  set +e
  [ "$CANDIDATE_ARMED" -eq 0 ] || candidate_close
  [ "$DRILL_ARMED" -eq 0 ] || drill_cleanup
  [ "$AMZPREVIEW_ARMED" -eq 0 ] || amazon_preview_cleanup
  rm -rf "$WORK"
  exit "$rc"
}
trap on_exit EXIT
trap 'exit 129' HUP
trap 'exit 130' INT
trap 'exit 143' TERM

# ---- printing and running ----
show() {
  printf '+'
  printf ' %q' "$@"
  printf '\n'
}

# A mutating gcloud call: printed, then run unless --dry-run.
gc() {
  show gcloud "$@" --project="$PROJECT" --quiet
  [ "$DRY_RUN" -eq 1 ] || gcloud "$@" --project="$PROJECT" --quiet
}

# A read-only gcloud query: printed; its stdout is the result. Under --dry-run it runs nothing and
# fails, so every "exists?" check reads as "absent" and the create commands print.
gq() {
  show gcloud "$@" --project="$PROJECT" >&2
  [ "$DRY_RUN" -eq 0 ] || return 1
  gcloud "$@" --project="$PROJECT" --quiet 2>/dev/null
}

# A pipeline that carries a secret value: only its description is printed, never the value.
pipe_note() { printf '+ %s\n' "$*"; }

# IAM on a just-created service account can lag; a binding is retried a few times.
retry() {
  local n=1
  until "$@"; do
    [ "$DRY_RUN" -eq 0 ] && [ "$n" -lt 5 ] || return 1
    n=$((n + 1))
    say "retrying in 10 s (IAM propagation)"
    sleep 10
  done
}

project_number() {
  local number
  if number="$(gq projects describe "$PROJECT" --format='value(projectNumber)')"; then
    printf '%s' "$number"
  else
    printf '<PROJECT_NUMBER>'
  fi
}

# ---- secrets ----
secret_exists() { gq secrets describe "$1" --format='value(name)' >/dev/null; }

secret_has_version() {
  local found
  found="$(gq secrets versions list "$1" --filter='state:ENABLED' --limit=1 --format='value(name)')" || return 1
  [ -n "$found" ]
}

ensure_secret() {
  secret_exists "$1" ||
    gc secrets create "$1" --replication-policy=user-managed --locations="$REGION" --labels="$LABELS"
}

# NAME BYTES: a random hex value of BYTES bytes, generated only when the secret has none.
generate_secret() {
  ensure_secret "$1"
  if secret_has_version "$1"; then
    say "secret $1: kept (it has an enabled version)"
    return 0
  fi
  pipe_note "openssl rand -hex $2 | gcloud secrets versions add $1 --data-file=- --project=$PROJECT"
  [ "$DRY_RUN" -eq 1 ] && return 0
  openssl rand -hex "$2" | tr -d '\n' |
    gcloud secrets versions add "$1" --data-file=- --project="$PROJECT" --quiet
}

# NAME ROLE PASSWORD_SECRET: the psycopg URL over the Cloud SQL unix socket, from the role's
# password secret (ENV.md DATABASE_URL; host=/cloudsql/<PROJECT>:<REGION>:<INSTANCE>).
dsn_secret() {
  ensure_secret "$1"
  if secret_has_version "$1"; then
    say "secret $1: kept (it has an enabled version)"
    return 0
  fi
  pipe_note "printf 'postgresql+psycopg://$2:<$3>@/$DB_NAME?host=/cloudsql/$CONN' | gcloud secrets versions add $1 --data-file=- --project=$PROJECT"
  [ "$DRY_RUN" -eq 1 ] && return 0
  local password
  password="$(gcloud secrets versions access latest --secret="$3" --project="$PROJECT")"
  [ -n "$password" ] || die "$3 is empty"
  printf 'postgresql+psycopg://%s:%s@/%s?host=/cloudsql/%s' "$2" "$password" "$DB_NAME" "$CONN" |
    gcloud secrets versions add "$1" --data-file=- --project="$PROJECT" --quiet
  password=""
}

grant_secret() {
  retry gc secrets add-iam-policy-binding "$1" --member="serviceAccount:$(sa_email "$2")" \
    --role=roles/secretmanager.secretAccessor --format=none
}

# ADR-0024: a gateway switch must not leave the worker able to read the other gateway's keys. An
# earlier `setup` granted them (before ADR-0024 every worker got OPENAI_API_KEY), and
# --set-secrets only stops mounting them, so each model key outside MODEL_KEYS loses the
# worker's access wherever the secret exists and grants it.
revoke_stale_model_keys() {
  local name member
  member="serviceAccount:$(sa_email "$SA_WORKER")"
  for name in $ALL_MODEL_KEYS; do
    case " $MODEL_KEYS " in *" $name "*) continue ;; esac
    secret_grants_accessor "$name" "$member" || continue
    retry gc secrets remove-iam-policy-binding "$name" --member="$member" \
      --role=roles/secretmanager.secretAccessor --format=none
  done
}

# SECRET MEMBER: MEMBER holds secretAccessor on SECRET. A dry run reads as yes, so the removal
# prints; a real run with no such secret reads as no.
secret_grants_accessor() {
  local bindings
  if ! bindings="$(gq secrets get-iam-policy "$1" --flatten='bindings[].members' \
    --format='csv[no-heading](bindings.role,bindings.members)')"; then
    [ "$DRY_RUN" -eq 1 ]
    return
  fi
  printf '%s\n' "$bindings" | grep -qxF "roles/secretmanager.secretAccessor,$2"
}

# "ENV=SECRET:latest,..." for --set-secrets, from a space-separated list of names (each env var
# is named after its secret).
secret_refs() {
  local out="" name
  for name in $1; do out="${out:+$out,}$name=$name:latest"; done
  printf '%s' "$out"
}

# LIST: the names in LIST a process can mount now: every required one, and each optional one
# (OPTIONAL_SECRETS) only while it has an enabled version. A dry run reads them as absent.
bound_secrets() {
  local out="" name
  for name in $1; do
    case " $OPTIONAL_SECRETS " in
      *" $name "*)
        if ! secret_has_version "$name"; then
          say "secret $name has no value: not bound (optional)" >&2
          continue
        fi
        ;;
    esac
    out="${out:+$out }$name"
  done
  printf '%s' "$out"
}

# ---- preflight ----
check_filled() {
  local name value
  for name in ALLOWED_ORIGINS DASHBOARD_BASE_URL; do
    value="${!name}"
    case "$value" in
      "" | *"$PLACEHOLDER"*) die "$name is not filled in scripts/deploy/gcp/$ENV_NAME.env" ;;
      https://*) ;;
      *) die "$name must be https origins (scripts/deploy/gcp/$ENV_NAME.env)" ;;
    esac
  done
  case "$JWT_ISSUER" in
    "" | https://*) ;;
    *) die "JWT_ISSUER, when set, must be https (scripts/deploy/gcp/$ENV_NAME.env)" ;;
  esac
}

cmd_preflight() {
  command -v gcloud >/dev/null || die "gcloud is not installed"
  command -v openssl >/dev/null || die "openssl is not installed"
  command -v python3 >/dev/null || die "python3 is not installed"
  local account="" project="" billing="" enabled="" missing="" api
  show gcloud config get-value account
  [ "$DRY_RUN" -eq 1 ] || account="$(gcloud config get-value account 2>/dev/null || true)"
  show gcloud config get-value project
  [ "$DRY_RUN" -eq 1 ] || project="$(gcloud config get-value project 2>/dev/null || true)"
  show gcloud billing projects describe "$PROJECT" --format='value(billingEnabled)'
  [ "$DRY_RUN" -eq 1 ] || billing="$(gcloud billing projects describe "$PROJECT" --format='value(billingEnabled)')"
  show gcloud services list --enabled --project="$PROJECT" --format='value(config.name)'
  [ "$DRY_RUN" -eq 1 ] || enabled="$(gcloud services list --enabled --project="$PROJECT" --format='value(config.name)')"
  if [ "$DRY_RUN" -eq 1 ]; then
    say "required APIs: $REQUIRED_APIS"
    return 0
  fi
  [ -n "$account" ] || die "no gcloud account: run gcloud auth login"
  [ "$project" = "$PROJECT" ] ||
    die "gcloud project is '$project', want $PROJECT: run gcloud config set project $PROJECT"
  [ "$billing" = "True" ] || die "billing is not enabled on $PROJECT"
  for api in $REQUIRED_APIS; do
    printf '%s\n' "$enabled" | grep -qx "$api" || missing="$missing $api"
  done
  say "account $account, project $PROJECT, billing on"
  if [ -n "$missing" ]; then
    say "APIs not enabled yet (setup enables them):$missing"
  else
    say "all required APIs are enabled"
  fi
}

# ---- setup ----
# The dashboard PUTs to and GETs from V4 signed URLs straight from the browser (S17b); `setup` and
# `edge cors` both set this.
bucket_cors() {
  local bucket
  ALLOWED_ORIGINS="$ALLOWED_ORIGINS" python3 -c '
import json, os
origins = [o.strip() for o in os.environ["ALLOWED_ORIGINS"].split(",") if o.strip()]
print(json.dumps([{"origin": origins, "method": ["GET", "HEAD", "PUT"],
                   "responseHeader": ["Content-Type", "If-None-Match"], "maxAgeSeconds": 3600}]))' >"$WORK/cors.json"
  if [ "$DRY_RUN" -eq 1 ]; then
    say "cors $WORK/cors.json:"
    sed 's/^/    /' "$WORK/cors.json"
  fi
  for bucket in "$BUCKET_IMAGES" "$BUCKET_CSV"; do
    gc storage buckets update "gs://$bucket" --cors-file="$WORK/cors.json"
  done
}

setup_apis() {
  # shellcheck disable=SC2086
  gc services enable $REQUIRED_APIS
  gc logging buckets update _Default --location=global --retention-days="$LOG_RETENTION_DAYS"
}

# The 400-day security-logs bucket (DPP 2.6.1: security logs kept at least 12 months). Shared by
# `setup` (the api's own events) and `edge alerts` (the load balancer's).
ensure_security_bucket() {
  if gq logging buckets describe "$EDGE_LOG_BUCKET" --location=global --format='value(name)' >/dev/null; then
    gc logging buckets update "$EDGE_LOG_BUCKET" --location=global --retention-days=400
  else
    gc logging buckets create "$EDGE_LOG_BUCKET" --location=global --retention-days=400
  fi
}

# DPP 2.6.1: the api's security events outlive the 30-day _Default bucket. The sink copies the
# sign-in events (`auth.*` log lines: ids and an ip hash only, app/services/auth_events.py) and the
# refused requests (401, 403, 429) from Cloud Run's request log into security-logs. OAuth callback
# URLs carry code and state, so they are never copied.
setup_security_logs() {
  local filter dest
  ensure_security_bucket
  filter="resource.type=\"cloud_run_revision\" AND resource.labels.service_name=\"$API_SERVICE\" AND (jsonPayload.message=~\"^auth\\\\.\" OR (logName:\"run.googleapis.com%2Frequests\" AND (httpRequest.status=401 OR httpRequest.status=403 OR httpRequest.status=429) AND NOT httpRequest.requestUrl:\"/callback\"))"
  dest="logging.googleapis.com/projects/$PROJECT/locations/global/buckets/$EDGE_LOG_BUCKET"
  if gq logging sinks describe "$APP_SECURITY_SINK" --format='value(name)' >/dev/null; then
    gc logging sinks update "$APP_SECURITY_SINK" "$dest" --log-filter="$filter"
  else
    gc logging sinks create "$APP_SECURITY_SINK" "$dest" --log-filter="$filter"
  fi
}

setup_registry() {
  gq artifacts repositories describe "$AR_REPO" --location="$REGION" --format='value(name)' >/dev/null ||
    gc artifacts repositories create "$AR_REPO" --location="$REGION" --repository-format=docker \
      --immutable-tags --labels="$LABELS"
  cat >"$WORK/ar-cleanup.json" <<'JSON'
[{"name":"keep-recent","action":{"type":"Keep"},"mostRecentVersions":{"keepCount":20}},
 {"name":"drop-untagged","action":{"type":"Delete"},"condition":{"tagState":"untagged","olderThan":"14d"}},
 {"name":"drop-old-sha","action":{"type":"Delete"},"condition":{"tagState":"tagged","tagPrefixes":["sha-"],"olderThan":"30d"}}]
JSON
  gc artifacts repositories set-cleanup-policies "$AR_REPO" --location="$REGION" \
    --policy="$WORK/ar-cleanup.json" --no-dry-run --format=none
}

setup_accounts() {
  local pair name
  for pair in "$SA_API:API runtime" "$SA_WORKER:worker runtime" "$SA_MIGRATE:migrate job" \
    "$SA_OPS:one-off staff jobs" "$SA_STORAGE:GCS HMAC identity" "$SA_BUILD:Cloud Build" \
    "$SA_MAINT:daily maintenance job" "$SA_SCHED:maintenance scheduler"; do
    name="${pair%%:*}"
    gq iam service-accounts describe "$(sa_email "$name")" --format='value(email)' >/dev/null ||
      gc iam service-accounts create "$name" --display-name="aimos ${pair#*:}"
  done
  for name in "$SA_API" "$SA_WORKER" "$SA_MIGRATE" "$SA_OPS" "$SA_MAINT"; do
    retry gc projects add-iam-policy-binding "$PROJECT" --member="serviceAccount:$(sa_email "$name")" \
      --role=roles/cloudsql.client --condition=None --format=none
  done
  retry gc projects add-iam-policy-binding "$PROJECT" --member="serviceAccount:$(sa_email "$SA_BUILD")" \
    --role=roles/logging.logWriter --condition=None --format=none
  retry gc artifacts repositories add-iam-policy-binding "$AR_REPO" --location="$REGION" \
    --member="serviceAccount:$(sa_email "$SA_BUILD")" --role=roles/artifactregistry.writer --format=none
}

setup_kms() {
  gq kms keyrings describe "$KMS_KEYRING" --location="$REGION" --format='value(name)' >/dev/null ||
    gc kms keyrings create "$KMS_KEYRING" --location="$REGION"
  if ! gq kms keys describe "$KMS_KEY" --keyring="$KMS_KEYRING" --location="$REGION" \
    --format='value(name)' >/dev/null; then
    local next
    next="$(python3 -c 'import datetime as d; print((d.datetime.now(d.timezone.utc) + d.timedelta(days=90)).strftime("%Y-%m-%dT%H:%M:%SZ"))')"
    gc kms keys create "$KMS_KEY" --keyring="$KMS_KEYRING" --location="$REGION" \
      --purpose=encryption --rotation-period=90d --next-rotation-time="$next" --labels="$LABELS"
  fi
  # ADR-0018: the api only seals (encrypt); the worker seals and unseals (encrypt and decrypt).
  local pair
  for pair in "$SA_API:roles/cloudkms.cryptoKeyEncrypter" \
    "$SA_WORKER:roles/cloudkms.cryptoKeyEncrypterDecrypter"; do
    retry gc kms keys add-iam-policy-binding "$KMS_KEY" --keyring="$KMS_KEYRING" --location="$REGION" \
      --member="serviceAccount:$(sa_email "${pair%%:*}")" --role="${pair#*:}" --format=none
  done
  # DPP-1 (ADR-0021): the MFA secrets' own key. Only the api seals and opens them (encrypt and
  # decrypt on this key alone); the worker and the jobs get no binding.
  if ! gq kms keys describe "$KMS_MFA_KEY" --keyring="$KMS_KEYRING" --location="$REGION" \
    --format='value(name)' >/dev/null; then
    local next_mfa
    next_mfa="$(python3 -c 'import datetime as d; print((d.datetime.now(d.timezone.utc) + d.timedelta(days=90)).strftime("%Y-%m-%dT%H:%M:%SZ"))')"
    gc kms keys create "$KMS_MFA_KEY" --keyring="$KMS_KEYRING" --location="$REGION" \
      --purpose=encryption --rotation-period=90d --next-rotation-time="$next_mfa" --labels="$LABELS"
  fi
  retry gc kms keys add-iam-policy-binding "$KMS_MFA_KEY" --keyring="$KMS_KEYRING" --location="$REGION" \
    --member="serviceAccount:$(sa_email "$SA_API")" --role=roles/cloudkms.cryptoKeyEncrypterDecrypter \
    --format=none
}

ensure_bucket() {
  gq storage buckets describe "gs://$1" --format='value(name)' >/dev/null ||
    gc storage buckets create "gs://$1" --location="$REGION" --uniform-bucket-level-access \
      --public-access-prevention --default-storage-class=STANDARD
}

setup_buckets() {
  local bucket
  for bucket in "$BUCKET_IMAGES" "$BUCKET_CSV" "$BUCKET_SUBMISSIONS" "$BUILD_BUCKET"; do
    ensure_bucket "$bucket"
  done
  printf '{"rule":[{"action":{"type":"Delete"},"condition":{"age":%s}}]}\n' "$CSV_RETENTION_DAYS" >"$WORK/csv-lifecycle.json"
  gc storage buckets update "gs://$BUCKET_CSV" --lifecycle-file="$WORK/csv-lifecycle.json"
  printf '{"rule":[{"action":{"type":"Delete"},"condition":{"age":7}}]}\n' >"$WORK/build-lifecycle.json"
  gc storage buckets update "gs://$BUILD_BUCKET" --lifecycle-file="$WORK/build-lifecycle.json"
  bucket_cors
  for bucket in "$BUCKET_IMAGES" "$BUCKET_CSV" "$BUCKET_SUBMISSIONS"; do
    retry gc storage buckets add-iam-policy-binding "gs://$bucket" \
      --member="serviceAccount:$(sa_email "$SA_STORAGE")" --role=roles/storage.objectAdmin --format=none
  done
  retry gc storage buckets add-iam-policy-binding "gs://$BUILD_BUCKET" \
    --member="serviceAccount:$(sa_email "$SA_BUILD")" --role=roles/storage.objectViewer --format=none
}

# The app reaches GCS through the S3-compatible XML API (app/adapters/storage.py), so it signs
# with an HMAC key of the storage identity; the key's access id and secret go straight into
# S3_ACCESS_KEY / S3_SECRET_KEY. Only the storage identity holds bucket roles.
setup_hmac() {
  ensure_secret S3_ACCESS_KEY
  ensure_secret S3_SECRET_KEY
  local have=0
  ! secret_has_version S3_ACCESS_KEY || have=$((have + 1))
  ! secret_has_version S3_SECRET_KEY || have=$((have + 1))
  if [ "$have" -eq 2 ]; then
    say "secrets S3_ACCESS_KEY, S3_SECRET_KEY: kept"
    return 0
  fi
  # Half a pair means an earlier run stopped between the two adds: a new key would leave the
  # first one active and unused, so a person resolves it.
  [ "$have" -eq 0 ] || die "only one of S3_ACCESS_KEY / S3_SECRET_KEY has a version: deactivate \
and delete that HMAC key (gcloud storage hmac list --project=$PROJECT), disable the lone secret \
version, then rerun setup"
  pipe_note "gcloud storage hmac create $(sa_email "$SA_STORAGE") --format=json | (access id -> S3_ACCESS_KEY, secret -> S3_SECRET_KEY)"
  [ "$DRY_RUN" -eq 1 ] && return 0
  local key
  key="$(gcloud storage hmac create "$(sa_email "$SA_STORAGE")" --project="$PROJECT" --format=json)"
  printf '%s' "$key" | python3 -c 'import json,sys; sys.stdout.write(json.load(sys.stdin)["metadata"]["accessId"])' |
    gcloud secrets versions add S3_ACCESS_KEY --data-file=- --project="$PROJECT" --quiet
  printf '%s' "$key" | python3 -c 'import json,sys; sys.stdout.write(json.load(sys.stdin)["secret"])' |
    gcloud secrets versions add S3_SECRET_KEY --data-file=- --project="$PROJECT" --quiet
  key=""
}

# The flags 0000_role_passwords.sql needs before it sets a password (no statement or failing
# statement is logged or kept with its verifier), plus the ADR-0001 connection cap.
sql_flags() {
  local flags="log_min_error_statement=panic,pg_stat_statements.track_utility=off"
  [ -z "$SQL_MAX_CONNECTIONS" ] || flags="$flags,max_connections=$SQL_MAX_CONNECTIONS"
  printf '%s' "$flags"
}

wait_sql_runnable() {
  [ "$DRY_RUN" -eq 1 ] && return 0
  local state waited=0
  until state="$(gq sql instances describe "$SQL_INSTANCE" --format='value(state)')" && [ "$state" = "RUNNABLE" ]; do
    [ "$waited" -lt 2400 ] || die "Cloud SQL $SQL_INSTANCE is not RUNNABLE after 40 min (state '$state')"
    sleep 30
    waited=$((waited + 30))
  done
}

setup_sql() {
  local protection="--no-deletion-protection"
  [ "$SQL_DELETION_PROTECTION" != "true" ] || protection="--deletion-protection"
  if gq sql instances describe "$SQL_INSTANCE" --format='value(name)' >/dev/null; then
    local current want
    want="$(printf '%s' "$(sql_flags)" | tr ',' '\n' | sort | paste -sd, -)"
    current="$(gq sql instances describe "$SQL_INSTANCE" --format=json |
      python3 -c 'import json,sys; f=json.load(sys.stdin)["settings"].get("databaseFlags",[]); print(",".join(sorted(x["name"]+"="+x["value"] for x in f)))')"
    if [ "$current" != "$want" ]; then
      say "Cloud SQL flags differ ('$current'); patching to '$want' (this may restart the instance)"
      gc sql instances patch "$SQL_INSTANCE" --database-flags="$(sql_flags)"
    fi
    # DPP 2.7.4: new backups go to SQL_BACKUP_LOCATION; existing backups stay where they were taken.
    current="$(gq sql instances describe "$SQL_INSTANCE" --format='value(settings.backupConfiguration.location)')"
    if [ "$current" != "$SQL_BACKUP_LOCATION" ]; then
      say "Cloud SQL backups are in '$current'; moving new backups to $SQL_BACKUP_LOCATION"
      gc sql instances patch "$SQL_INSTANCE" --backup-location="$SQL_BACKUP_LOCATION"
    fi
  else
    gc sql instances create "$SQL_INSTANCE" --database-version=POSTGRES_17 --edition=ENTERPRISE \
      --tier="$SQL_TIER" --region="$REGION" --availability-type=zonal --storage-type=SSD \
      --storage-size="${SQL_STORAGE_GB}GB" --storage-auto-increase \
      --backup-start-time=20:30 --backup-location="$SQL_BACKUP_LOCATION" --retained-backups-count=7 \
      --enable-point-in-time-recovery --retained-transaction-log-days="$SQL_PITR_DAYS" \
      --retain-backups-on-delete --maintenance-window-day=SUN --maintenance-window-hour=21 \
      --database-flags="$(sql_flags)" --insights-config-query-insights-enabled \
      --assign-ip --connector-enforcement=REQUIRED --ssl-mode=ENCRYPTED_ONLY \
      "$protection" --async
  fi
  wait_sql_runnable
  gq sql databases describe "$DB_NAME" --instance="$SQL_INSTANCE" --format='value(name)' >/dev/null ||
    gc sql databases create "$DB_NAME" --instance="$SQL_INSTANCE"
}

# The postgres password goes to Cloud SQL through a 0600 flags file (never argv), then is removed.
sync_postgres_password() {
  pipe_note "gcloud sql users set-password postgres --instance=$SQL_INSTANCE --flags-file=<0600 temp file holding POSTGRES_PASSWORD> --project=$PROJECT"
  [ "$DRY_RUN" -eq 1 ] && return 0
  local flags="$WORK/postgres-password.yaml" password
  # an assignment, so a failed read stops the script instead of setting an empty password
  password="$(gcloud secrets versions access latest --secret=POSTGRES_PASSWORD --project="$PROJECT")"
  [ -n "$password" ] || die "POSTGRES_PASSWORD is empty"
  (
    umask 077
    printf -- '--password: "%s"\n' "$password" >"$flags"
  )
  password=""
  gcloud sql users set-password postgres --instance="$SQL_INSTANCE" --flags-file="$flags" \
    --project="$PROJECT" --quiet
  rm -f "$flags"
}

setup_secrets() {
  generate_secret JWT_SECRET 32
  generate_secret ADMIN_SESSION_SECRET 32
  generate_secret POSTGRES_PASSWORD 24
  generate_secret APP_RW_PASSWORD 24
  generate_secret APP_RO_PASSWORD 24
  generate_secret MIGRATOR_PASSWORD 24
  dsn_secret DATABASE_URL app_rw APP_RW_PASSWORD
  dsn_secret ALEMBIC_DATABASE_URL migrator MIGRATOR_PASSWORD
  # ADR-0025: the Worker's origin secret (64 hex characters), kept once it has a version
  ! cloudflare || generate_secret "$ORIGIN_SECRET" 32
  local name
  for name in $USER_SECRETS; do ensure_secret "$name"; done
  for name in $API_SECRETS; do grant_secret "$name" "$SA_API"; done
  for name in $WORKER_SECRETS; do grant_secret "$name" "$SA_WORKER"; done
  revoke_stale_model_keys
  for name in $MIGRATE_SECRETS; do grant_secret "$name" "$SA_MIGRATE"; done
  for name in $DB_INIT_SECRETS $OPS_SECRETS; do grant_secret "$name" "$SA_OPS"; done
  for name in $MAINT_SECRETS; do grant_secret "$name" "$SA_MAINT"; done
  # ADR-0024: the read-only mkos-pipeline deploy key, readable by the build account alone. No
  # value is written here: check_user_secrets prints the owner's command.
  if [ -n "$PIPELINE_REF" ]; then
    ensure_secret "$PIPELINE_KEY_SECRET"
    grant_secret "$PIPELINE_KEY_SECRET" "$SA_BUILD"
  fi
}

# ADR-0024: how the owner makes the read-only deploy key and stores it (the value never passes
# through this script). Printed by `setup` and by a `build` that finds no key. The `$d` in the
# printed command is for the owner's shell, so it stays unexpanded here.
# shellcheck disable=SC2016
pipeline_key_help() {
  say "secret $PIPELINE_KEY_SECRET has no value. In your own terminal: make a key, add its public half"
  say "to maniacultasset/mkos-pipeline as a READ-ONLY deploy key, store the private half, delete both:"
  printf '  d="$(mktemp -d)" && ssh-keygen -q -t ed25519 -N "" -C aimos-cloud-build-%s -f "$d/key" \\\n' "$APP_ENV"
  printf '    && gh repo deploy-key add "$d/key.pub" --repo maniacultasset/mkos-pipeline --title aimos-cloud-build-%s \\\n' "$APP_ENV"
  printf '    && gcloud secrets versions add %s --data-file="$d/key" --project=%s; rm -rf "$d"\n' \
    "$PIPELINE_KEY_SECRET" "$PROJECT"
}

# The two values only a person can supply. Each missing one gets a command for the user's OWN
# terminal: `read -s` keeps the value off the screen, out of argv and out of shell history.
check_user_secrets() {
  local name missing=0 wanted="SENTRY_DSN"
  # Only the worker calls a model (S16, ADR-0024): a deployment without the worker pool needs no
  # model key yet. MODEL_KEYS follows LLM_GATEWAY.
  [ "$WORKER_ENABLED" != "true" ] || wanted="$wanted $MODEL_KEYS"
  # ADR-0020: the Google client secret, only while Google sign-in is switched on
  [ "$GOOGLE_OAUTH_ENABLED" != "true" ] || wanted="$wanted GOOGLE_OAUTH_CLIENT_SECRET"
  # The Amazon app's LWA client secret, only while AMAZON_APP_ID is set
  [ -z "$AMAZON_APP_ID" ] || wanted="$wanted AMAZON_CLIENT_SECRET"
  # ADR-0019 amendment: the Resend key, only while the sign-up mails are switched on
  [ "$EMAIL_ENABLED" != "true" ] || wanted="$wanted RESEND_API_KEY"
  for name in $wanted; do
    if secret_has_version "$name"; then
      say "secret $name: present"
    else
      missing=1
      say "secret $name has no value. Add it in your own terminal (the value is never echoed):"
      printf "  bash -c 'read -rsp \"%s: \" v; echo; printf %%s \"\$v\" | gcloud secrets versions add %s --data-file=- --project=%s'\n" \
        "$name" "$name" "$PROJECT"
    fi
  done
  # V1 hardening #2: optional, so it never stops setup; the worker binds it once it has a value
  for name in $OPTIONAL_SECRETS; do
    if secret_has_version "$name"; then
      say "secret $name: present (optional)"
    else
      say "secret $name has no value (optional; the worker's Slack alerts stay off). To add it:"
      printf "  bash -c 'read -rsp \"%s: \" v; echo; printf %%s \"\$v\" | gcloud secrets versions add %s --data-file=- --project=%s'\n" \
        "$name" "$name" "$PROJECT"
    fi
  done
  # ADR-0024: the deploy key is a multi-line private key file, so the owner adds it from the file
  if [ -n "$PIPELINE_REF" ]; then
    if secret_has_version "$PIPELINE_KEY_SECRET"; then
      say "secret $PIPELINE_KEY_SECRET: present"
    else
      missing=1
      pipeline_key_help
    fi
  fi
  if [ "$missing" -eq 1 ]; then
    [ "$DRY_RUN" -eq 1 ] && return 0
    die "setup stops here: add the secrets above, then rerun: scripts/deploy/gcp/deploy.sh $ENV_NAME setup"
  fi
}

cmd_setup() {
  check_filled
  cmd_preflight
  setup_apis
  setup_security_logs
  setup_registry
  setup_accounts
  setup_kms
  setup_buckets
  setup_hmac
  setup_sql
  setup_secrets
  sync_postgres_password
  check_user_secrets
  if [ "$DRY_RUN" -eq 1 ]; then
    say "setup dry run for $PROJECT: nothing was changed"
  else
    say "setup done for $PROJECT"
  fi
}

# ---- build ----
git_sha() {
  if [ -n "$SHA" ]; then
    printf '%s' "$SHA"
  else
    git -C "$ROOT" rev-parse --short=12 HEAD
  fi
}

cmd_build() {
  [ -z "$SHA" ] || die "build always builds HEAD; drop --sha"
  if [ -n "$(git -C "$ROOT" status --porcelain --untracked-files=no)" ]; then
    die "the tree has uncommitted changes: commit or stash them (the image must be one commit)"
  fi
  local sha tag
  sha="$(git_sha)"
  tag="sha-$sha"
  if gq artifacts docker images describe "$IMAGE:$tag" --format='value(image_summary.digest)' >/dev/null; then
    say "image $IMAGE:$tag exists (tags are immutable); nothing to build"
    return 0
  fi
  local config="$HERE/cloudbuild.yaml" subs="_IMAGE=$IMAGE:$tag,_GIT_SHA=$sha"
  if [ -n "$PIPELINE_REF" ]; then
    pipeline_guard
    config="$HERE/cloudbuild-pipeline.yaml"
    subs="$subs,_PIPELINE_REF=$PIPELINE_REF"
  fi
  show git -C "$ROOT" archive --format=tar.gz -o "$WORK/source.tgz" HEAD
  git -C "$ROOT" archive --format=tar.gz -o "$WORK/source.tgz" HEAD
  gc builds submit "$WORK/source.tgz" --config="$config" --region="$REGION" \
    --service-account="projects/$PROJECT/serviceAccounts/$(sa_email "$SA_BUILD")" \
    --gcs-source-staging-dir="gs://$BUILD_BUCKET/source" \
    --substitutions="$subs"
}

# ADR-0024: a pipeline build reads the deploy key from Secret Manager; without a value Cloud Build
# would fail after the upload, so the build refuses first.
pipeline_guard() {
  say "build: mkos-pipeline at $PIPELINE_REF (cloudbuild-pipeline.yaml)"
  if [ "$DRY_RUN" -eq 1 ]; then
    say "pipeline guard: skipped (dry run)"
    return 0
  fi
  if ! secret_has_version "$PIPELINE_KEY_SECRET"; then
    pipeline_key_help
    die "secret $PIPELINE_KEY_SECRET has no value in $PROJECT: run scripts/deploy/gcp/deploy.sh $ENV_NAME setup, add the key, then build"
  fi
  say "pipeline guard: OK ($PIPELINE_KEY_SECRET)"
}

# IMAGE@sha256:... of the built sha (deploys go by digest, never by a movable tag).
image_ref() {
  local tag digest
  tag="sha-$(git_sha)"
  if digest="$(gq artifacts docker images describe "$IMAGE:$tag" --format='value(image_summary.digest)')"; then
    [ -n "$digest" ] || die "no digest for $IMAGE:$tag"
    printf '%s@%s' "$IMAGE" "$digest"
  elif [ "$DRY_RUN" -eq 1 ]; then
    printf '%s:%s' "$IMAGE" "$tag"
  else
    die "no image $IMAGE:$tag: run scripts/deploy/gcp/deploy.sh $ENV_NAME build (or pass --sha)"
  fi
}

# ---- jobs ----
# JOB: execute, wait, and fail unless the execution succeeded.
run_job() {
  show gcloud run jobs execute "$1" --region="$REGION" --wait --format='value(metadata.name)' --project="$PROJECT"
  [ "$DRY_RUN" -eq 1 ] && return 0
  local execution succeeded
  if ! execution="$(gcloud run jobs execute "$1" --region="$REGION" --wait \
    --format='value(metadata.name)' --project="$PROJECT" --quiet)"; then
    job_logs_hint "$1"
    die "job $1 failed"
  fi
  succeeded="$(gcloud run jobs executions describe "$execution" --region="$REGION" \
    --format='value(status.succeededCount)' --project="$PROJECT")"
  if [ "$succeeded" != "1" ]; then
    job_logs_hint "$1"
    die "job $1 execution $execution did not succeed"
  fi
  say "job $1: execution $execution succeeded"
}

job_logs_hint() {
  say "logs: gcloud logging read 'resource.type=\"cloud_run_job\" AND resource.labels.job_name=\"$1\"' --project=$PROJECT --freshness=1h --limit=100 --format='value(textPayload)'"
}

cmd_db_init() {
  local image args mounts="" name dir
  image="$(image_ref)"
  args="/src/scripts/db/run_bootstrap.py,--host,/cloudsql/$CONN,--dbname,$DB_NAME,--user,postgres"
  args="$args,--password-file,/secrets/postgres/value"
  for name in app_rw app_ro migrator; do
    args="$args,--$(printf '%s' "$name" | tr '_' '-')-password-file,/secrets/$name/value"
  done
  for name in $DB_INIT_SECRETS; do
    dir="$(printf '%s' "${name%_PASSWORD}" | tr '[:upper:]' '[:lower:]')"
    mounts="${mounts:+$mounts,}/secrets/$dir/value=$name:latest"
  done
  gc run jobs deploy "$DB_INIT_JOB" --image="$image" --region="$REGION" \
    --service-account="$(sa_email "$SA_OPS")" --set-cloudsql-instances="$CONN" \
    --set-env-vars="APP_ROLE=shell" --set-secrets="$mounts" --args="$args" \
    --tasks=1 --max-retries=0 --task-timeout=600s --cpu=1 --memory=512Mi --labels="$LABELS"
  run_job "$DB_INIT_JOB"
}

cmd_migrate() {
  local image
  image="$(image_ref)"
  gc run jobs deploy "$MIGRATE_JOB" --image="$image" --region="$REGION" \
    --service-account="$(sa_email "$SA_MIGRATE")" --set-cloudsql-instances="$CONN" \
    --set-env-vars="APP_ENV=$APP_ENV,APP_ROLE=migrate,LOG_FORMAT=json,GIT_SHA=$(git_sha)" \
    --set-secrets="$(secret_refs "$MIGRATE_SECRETS")" \
    --tasks=1 --max-retries=0 --task-timeout=900s --cpu=1 --memory=1Gi --labels="$LABELS"
  run_job "$MIGRATE_JOB"
}

# ---- deploy ----
service_url() { gq run services describe "$API_SERVICE" --region="$REGION" --format='value(status.url)'; }

# The API's public origin: the domain when one is set, else the live service URL, else the
# deterministic Cloud Run URL a new service gets (https://<service>-<project number>.<region>.run.app).
api_url() {
  local url
  if [ -n "$API_PUBLIC_URL" ]; then
    printf '%s' "$API_PUBLIC_URL"
  elif url="$(service_url)" && [ -n "$url" ]; then
    printf '%s' "$url"
  else
    printf 'https://%s-%s.%s.run.app' "$API_SERVICE" "$(project_number)" "$REGION"
  fi
}

# ROLE URL: KEY<TAB>VALUE lines, the non-secret settings of a deployed api or worker (ENV.md).
app_env() {
  local role="$1" url="$2"
  printf '%s\t%s\n' \
    APP_ENV "$APP_ENV" APP_ROLE "$role" LOG_FORMAT json LOG_LEVEL INFO GIT_SHA "$(git_sha)" \
    GCP_PROJECT_ID "$PROJECT" GCP_REGION "$REGION" SECRET_MANAGER_ENABLED true \
    ALLOWED_ORIGINS "$ALLOWED_ORIGINS" DASHBOARD_BASE_URL "$DASHBOARD_BASE_URL" ADMIN_ENABLED false \
    STORAGE_BACKEND gcs S3_ENDPOINT_URL "$S3_ENDPOINT_URL" GCS_BUCKET_IMAGES "$BUCKET_IMAGES" \
    GCS_BUCKET_CSV "$BUCKET_CSV" GCS_BUCKET_SUBMISSIONS "$BUCKET_SUBMISSIONS" \
    KMS_KEY_URI "$KMS_KEY_URI" AMAZON_USE_SANDBOX "$AMAZON_USE_SANDBOX" \
    AMAZON_SPAPI_ENDPOINT "$AMAZON_SPAPI_ENDPOINT" \
    AMAZON_OAUTH_REDIRECT_URI "$url/api/v1/marketplaces/amazon/callback" \
    AMAZON_PUBLISH_ENABLED "$AMAZON_PUBLISH_ENABLED" FLIPKART_ENABLED "$FLIPKART_ENABLED" \
    FLIPKART_OAUTH_REDIRECT_URI "$url/api/v1/marketplaces/flipkart/callback" \
    APP_NAME "marketplace-os-$role" OTEL_SERVICE_NAME "marketplace-os-$role"
  [ "$role" != "api" ] || printf 'JWT_ISSUER\t%s\n' "${JWT_ISSUER:-$url}"
  if [ -n "$GCS_BUCKET_IMAGES_PUBLIC" ] && [ -n "$IMAGE_PUBLIC_BASE_URL" ]; then
    printf 'GCS_BUCKET_IMAGES_PUBLIC\t%s\nIMAGE_PUBLIC_BASE_URL\t%s\n' \
      "$GCS_BUCKET_IMAGES_PUBLIC" "$IMAGE_PUBLIC_BASE_URL"
  fi
  # ADR-0025: the origin guard's switch, on the api only
  [ "$role" != "api" ] || printf 'ORIGIN_AUTH\t%s\n' "$ORIGIN_AUTH"
  # SI5: the per-tenant rate, on the api only (the worker serves no HTTP), when set
  [ "$role" != "api" ] || [ -z "$RATE_LIMIT_PER_TENANT_PER_MIN" ] ||
    printf 'RATE_LIMIT_PER_TENANT_PER_MIN\t%s\n' "$RATE_LIMIT_PER_TENANT_PER_MIN"
  # ADR-0024: the gateway, provider and model, on the worker only (the one role that calls a model)
  if [ "$role" = "worker" ]; then
    printf 'LLM_GATEWAY\t%s\nLLM_PROVIDER\t%s\n' "$LLM_GATEWAY" "$LLM_PROVIDER"
    [ -z "$LLM_MODEL_DEFAULT" ] || printf 'LLM_MODEL_DEFAULT\t%s\n' "$LLM_MODEL_DEFAULT"
    [ -z "$LLM_MODEL_VISION" ] || printf 'LLM_MODEL_VISION\t%s\n' "$LLM_MODEL_VISION"
    [ -z "$LLM_MODEL_VISION_SIZE_CHART" ] ||
      printf 'LLM_MODEL_VISION_SIZE_CHART\t%s\n' "$LLM_MODEL_VISION_SIZE_CHART"
    # V1 hardening #9: the parallel image check children (the worker runs every image job)
    [ -z "$IMAGE_CHECK_CONCURRENCY" ] ||
      printf 'IMAGE_CHECK_CONCURRENCY\t%s\n' "$IMAGE_CHECK_CONCURRENCY"
    # feedback 11 and 19: the pipeline's copy v5 switch (its own env name)
    printf 'MKOS_CONTENT_V5\t%s\n' "$MKOS_CONTENT_V5"
    printf 'CREATION_GATE_MODE\t%s\n' "$CREATION_GATE_MODE"
  fi
  # The daily caps on the api and the worker alike: the api's generate precheck and the worker's
  # claim must refuse at the same cap.
  case "$role" in
    api | worker)
      [ -z "$LLM_DAILY_BUDGET_USD" ] || printf 'LLM_DAILY_BUDGET_USD\t%s\n' "$LLM_DAILY_BUDGET_USD"
      [ -z "$LLM_TENANT_DAILY_BUDGET_USD" ] ||
        printf 'LLM_TENANT_DAILY_BUDGET_USD\t%s\n' "$LLM_TENANT_DAILY_BUDGET_USD"
      # SI7: the image-edit switch, model and limits, so the api's create check and the worker's
      # reservation use one switch and one limit, and the api keys and labels candidates by the
      # model the worker calls
      printf 'IMAGE_EDIT_ENABLED\t%s\n' "$IMAGE_EDIT_ENABLED"
      # SI12: the size-chart read switch, so the api's ask and the worker's job agree
      printf 'SIZE_CHART_READ_ENABLED\t%s\n' "$SIZE_CHART_READ_ENABLED"
      # SI14: the V1.1 assist switches
      printf 'CATEGORY_SUGGEST_ENABLED\t%s\nCOLUMN_MAP_AI_ENABLED\t%s\n' \
        "$CATEGORY_SUGGEST_ENABLED" "$COLUMN_MAP_AI_ENABLED"
      printf 'CATEGORY_LAMPS_ENABLED\t%s\nPHOTO_QA_ENABLED\t%s\n' \
        "$CATEGORY_LAMPS_ENABLED" "$PHOTO_QA_ENABLED"
      # feedback 7 and 8: the photo view checklist and size chart check (read and gates alike)
      printf 'PHOTO_VIEWS_ENABLED\t%s\n' "$PHOTO_VIEWS_ENABLED"
      # V1.1: the variant photo match, so the api's product read and approve gate and the
      # worker's check agree
      printf 'PHOTO_MATCH_ENABLED\t%s\n' "$PHOTO_MATCH_ENABLED"
      # Bulk test 15 Nov: the Inbox groups and the sheet photo links, one value on api and worker
      printf 'INBOX_GROUPS_ENABLED\t%s\nSHEET_PHOTOS_ENABLED\t%s\n' \
        "$INBOX_GROUPS_ENABLED" "$SHEET_PHOTOS_ENABLED"
      # V2 (v2-0 M1-02): every V2 switch and the pilot tenants, one value on api and worker
      for switch in "${V2_SWITCHES[@]}"; do
        printf '%s\t%s\n' "$switch" "${!switch}"
      done
      printf 'V2_PILOT_TENANT_IDS\t%s\n' "$V2_PILOT_TENANT_IDS"
      # v2-3: the scan budget, one value on api (the request check) and worker (the reservation)
      [ -z "$HEALTH_SCAN_DAILY_BUDGET_USD" ] ||
        printf 'HEALTH_SCAN_DAILY_BUDGET_USD\t%s\n' "$HEALTH_SCAN_DAILY_BUDGET_USD"
      [ -z "$HEALTH_SCAN_TENANT_DAILY_BUDGET_USD" ] ||
        printf 'HEALTH_SCAN_TENANT_DAILY_BUDGET_USD\t%s\n' "$HEALTH_SCAN_TENANT_DAILY_BUDGET_USD"
      printf 'CATEGORY_SUGGEST_MODEL\t%s\n' "$CATEGORY_SUGGEST_MODEL"
      [ -z "$LLM_MODEL_IMAGE_EDIT" ] || printf 'LLM_MODEL_IMAGE_EDIT\t%s\n' "$LLM_MODEL_IMAGE_EDIT"
      [ -z "$IMAGE_EDIT_TENANT_DAILY_LIMIT" ] ||
        printf 'IMAGE_EDIT_TENANT_DAILY_LIMIT\t%s\n' "$IMAGE_EDIT_TENANT_DAILY_LIMIT"
      [ -z "$IMAGE_EDIT_PLATFORM_DAILY_SHARE" ] ||
        printf 'IMAGE_EDIT_PLATFORM_DAILY_SHARE\t%s\n' "$IMAGE_EDIT_PLATFORM_DAILY_SHARE"
      ;;
  esac
  # Readiness Q7: the listing-health prune switch, on the shell role only (the maintenance job)
  [ "$role" != "shell" ] ||
    printf 'LISTING_HEALTH_PRUNE_ENABLED\t%s\n' "$LISTING_HEALTH_PRUNE_ENABLED"
  # DPP-1 (ADR-0021): the MFA switch and its key, on the api only (the worker refuses the key)
  [ "$role" != "api" ] || printf 'MFA_ENFORCEMENT\t%s\nMFA_GRACE_UNTIL\t%s\nMFA_KMS_KEY_URI\t%s\n' \
    "$MFA_ENFORCEMENT" "$MFA_GRACE_UNTIL" "$MFA_KMS_KEY_URI"
  # ADR-0020: the Google sign-in switch and its public client id, on the api only (the redirect
  # URI is derived from DASHBOARD_BASE_URL by the api itself)
  [ "$role" != "api" ] || printf 'GOOGLE_OAUTH_ENABLED\t%s\nGOOGLE_OAUTH_CLIENT_ID\t%s\n' \
    "$GOOGLE_OAUTH_ENABLED" "$GOOGLE_OAUTH_CLIENT_ID"
  # ADR-0019 amendment: the sign-up mail switch and addresses, on the api (the applicant's mail)
  # and the worker (the admin's new sign-up mail; only it reads the admin recipient)
  case "$role" in
    api | worker)
      printf 'EMAIL_ENABLED\t%s\n' "$EMAIL_ENABLED"
      [ -z "$EMAIL_FROM" ] || printf 'EMAIL_FROM\t%s\n' "$EMAIL_FROM"
      [ -z "$EMAIL_REPLY_TO" ] || printf 'EMAIL_REPLY_TO\t%s\n' "$EMAIL_REPLY_TO"
      ;;
  esac
  [ "$role" != "worker" ] || [ -z "$EMAIL_ADMIN_NOTIFY_TO" ] ||
    printf 'EMAIL_ADMIN_NOTIFY_TO\t%s\n' "$EMAIL_ADMIN_NOTIFY_TO"
  # ADR-0032: the add-another-brand switch and its cap, on the api only
  if [ "$role" = "api" ]; then
    printf 'TENANT_CREATE_ENABLED\t%s\n' "$TENANT_CREATE_ENABLED"
    [ -z "$TENANT_CREATE_MAX_OWNED" ] ||
      printf 'TENANT_CREATE_MAX_OWNED\t%s\n' "$TENANT_CREATE_MAX_OWNED"
  fi
  # The Amazon SP-API app's public ids and consent page, on the api (connect) and the worker
  # (token refresh), only while AMAZON_APP_ID is set
  if [ -n "$AMAZON_APP_ID" ]; then
    case "$role" in
      api | worker)
        printf 'AMAZON_APP_ID\t%s\nAMAZON_CLIENT_ID\t%s\nAMAZON_AUTHORIZE_URL\t%s\n' \
          "$AMAZON_APP_ID" "$AMAZON_CLIENT_ID" "$AMAZON_AUTHORIZE_URL"
        ;;
    esac
  fi
}

yaml_quote() { printf '"%s"' "$(printf '%s' "$1" | sed -e 's/\\/\\\\/g' -e 's/"/\\"/g')"; }

# ROLE URL FILE: the --env-vars-file YAML (KEY: "value"; it replaces every env var).
env_file() {
  local key value
  : >"$3"
  while IFS=$'\t' read -r key value; do
    printf '%s: %s\n' "$key" "$(yaml_quote "$value")" >>"$3"
  done <<EOF
$(app_env "$1" "$2")
EOF
  if [ "$DRY_RUN" -eq 1 ]; then
    say "env file $3:"
    sed 's/^/    /' "$3"
  fi
}

# TAG: the tagged revision URL of the api service.
tag_url() {
  gq run services describe "$API_SERVICE" --region="$REGION" --format=json |
    python3 -c 'import json,sys; t=sys.argv[1]; print(next(x["url"] for x in json.load(sys.stdin)["status"]["traffic"] if x.get("tag")==t))' "$1"
}

# Every `sha-*` revision tag is a public URL straight to that revision, which bypasses settings a
# later revision changed (an old revision answers with MFA off or without the lockout). Once the new
# revision takes all traffic, every such tag goes, its own included; a rollback goes by revision name.
drop_revision_tags() {
  local stale
  if [ "$DRY_RUN" -eq 1 ]; then
    show gcloud run services update-traffic "$API_SERVICE" --region="$REGION" --remove-tags="<every sha-* tag>" --project="$PROJECT" --quiet
    return 0
  fi
  stale="$(gq run services describe "$API_SERVICE" --region="$REGION" --format=json |
    python3 -c 'import json,sys; print(",".join(x["tag"] for x in json.load(sys.stdin)["status"].get("traffic", []) if x.get("tag", "").startswith("sha-")))')" ||
    die "could not list the revision tags of $API_SERVICE"
  [ -z "$stale" ] || gc run services update-traffic "$API_SERVICE" --region="$REGION" --remove-tags="$stale"
}

deploy_api() {
  local image="$1" url="$2" tag existed=0 now value
  local -a args
  tag="sha-$(git_sha)"
  env_file api "$url" "$WORK/api-env.yaml"
  if service_url >/dev/null; then existed=1; fi
  args=(run deploy "$API_SERVICE" --image="$image" --region="$REGION"
    --service-account="$(sa_email "$SA_API")" --allow-unauthenticated --ingress="$INGRESS" --port=8080
    --cpu="$API_CPU" --memory="$API_MEMORY" --min-instances="$API_MIN_INSTANCES"
    --max-instances="$API_MAX_INSTANCES" --concurrency="$API_CONCURRENCY" --cpu-boost
    --execution-environment=gen2 --set-cloudsql-instances="$CONN"
    --env-vars-file="$WORK/api-env.yaml" --set-secrets="$(secret_refs "$API_SECRETS")"
    --labels="$LABELS")
  if [ "$existed" -eq 1 ] && [ "$INGRESS" = "$EDGE_LOCKED" ]; then
    # ADR-0022: run.app is refused, so the zero-traffic revision carries the `candidate` tag and is
    # smoked through the load balancer's header route, which matches only the random value
    # `edge setup` wrote into the URL map. The tag exists only for this deploy: it is removed on
    # every exit (on_exit), so between deploys the candidate backend has no target.
    value="$(candidate_value)" || exit 1
    CANDIDATE_ARMED=1
    gc "${args[@]}" --no-traffic --tag=candidate
    if [ "$DRY_RUN" -eq 0 ] && ! smoke "https://$EDGE_DOMAIN" "$CANDIDATE_HEADER_NAME: $value"; then
      candidate_close
      die "revision candidate failed smoke; traffic stays on the previous revision"
    fi
    gc run services update-traffic "$API_SERVICE" --region="$REGION" --to-latest
    candidate_close
  elif [ "$existed" -eq 1 ]; then
    # ADR-0001: the new revision takes no traffic until its tagged URL passes the smoke test.
    gc "${args[@]}" --no-traffic --tag="$tag"
    if [ "$DRY_RUN" -eq 0 ]; then
      smoke "$(tag_url "$tag")" || die "revision $tag failed smoke; traffic stays on the previous revision"
    fi
    # ADR-0025: under enforce the smoke above wants 403 (the revision carries the guard); this one
    # wants 401 with the origin secret, so the revision accepts the Secret Manager value.
    if [ "$DRY_RUN" -eq 0 ] && origin_enforced; then
      origin_smoke "$tag" || die "revision $tag refused the $ORIGIN_SECRET value; traffic stays on the previous revision"
    fi
    gc run services update-traffic "$API_SERVICE" --region="$REGION" --to-latest
    drop_revision_tags
    if origin_enforced; then
      smoke "https://$EDGE_DOMAIN" ||
        die "edge smoke failed; check the Worker and zone (docs/runbooks/EDGE-CLOUDFLARE.md). Traffic is on the new revision: to roll back, set ORIGIN_AUTH=off in $ENV_NAME.env and release"
    fi
  else
    gc "${args[@]}"
    # JWT_ISSUER and the OAuth redirect URIs must be the URL the service actually got.
    if [ "$DRY_RUN" -eq 0 ] && [ -z "$API_PUBLIC_URL" ]; then
      now="$(service_url || true)"
      if [ -n "$now" ] && [ "$now" != "$url" ]; then
        local issuer="JWT_ISSUER=$now|"
        # A pinned issuer stays as set; only the redirect URIs follow the service URL.
        [ -z "$JWT_ISSUER" ] || issuer=""
        say "service URL is $now (not $url): updating ${issuer:+JWT_ISSUER and }the redirect URIs"
        gc run services update "$API_SERVICE" --region="$REGION" \
          --update-env-vars="^|^${issuer}AMAZON_OAUTH_REDIRECT_URI=$now/api/v1/marketplaces/amazon/callback|FLIPKART_OAUTH_REDIRECT_URI=$now/api/v1/marketplaces/flipkart/callback"
      fi
    fi
  fi
}

# TAG: the tagged revision smoked with the Worker's origin secret (ADR-0025). The value is read
# from Secret Manager into a local, sent only as the curl header and never printed (the smoke shows
# `<redacted>`). The first of two space-separated values (a rotation) is the current one.
origin_smoke() {
  local origin url
  url="$(tag_url "$1")" || return 1
  origin="$(gq secrets versions access latest --secret="$ORIGIN_SECRET")" || {
    say "could not read $ORIGIN_SECRET"
    return 1
  }
  origin="${origin%% *}"
  [ -n "$origin" ] || { say "$ORIGIN_SECRET is empty"; return 1; }
  if ! smoke "$url" "$ORIGIN_HEADER_NAME: $origin"; then
    origin=""
    return 1
  fi
  origin=""
}

# The Knative YAML for `gcloud run worker-pools replace`, used when this SDK cannot load
# `worker-pools deploy` (gcloud 587's bundled Python lacks grpc). Secret refs only, no values.
worker_yaml() {
  local image="$1" url="$2" file="$3" key value name
  {
    printf 'apiVersion: run.googleapis.com/v1\nkind: WorkerPool\nmetadata:\n'
    printf '  name: %s\n  labels:\n    cloud.googleapis.com/location: %s\n' "$WORKER_POOL" "$REGION"
    printf '    app: aimos\n    env: %s\n' "$APP_ENV"
    printf '  annotations:\n    run.googleapis.com/scalingMode: manual\n'
    printf '    run.googleapis.com/manualInstanceCount: "%s"\n' "$WORKER_INSTANCES"
    printf 'spec:\n  template:\n    metadata:\n      annotations:\n'
    printf '        run.googleapis.com/cloudsql-instances: %s\n' "$CONN"
    printf '    spec:\n      serviceAccountName: %s\n      containers:\n' "$(sa_email "$SA_WORKER")"
    printf '        - image: %s\n          resources:\n            limits:\n' "$image"
    printf '              cpu: "%s"\n              memory: %s\n          env:\n' "$WORKER_CPU" "$WORKER_MEMORY"
    while IFS=$'\t' read -r key value; do
      printf '            - name: %s\n              value: %s\n' "$key" "$(yaml_quote "$value")"
    done <<EOF
$(app_env worker "$url")
EOF
    for name in ${WORKER_BOUND-$WORKER_SECRETS}; do
      printf '            - name: %s\n              valueFrom:\n                secretKeyRef:\n' "$name"
      printf '                  name: %s\n                  key: latest\n' "$name"
    done
  } >"$file"
}

deploy_worker() {
  local image="$1" url="$2"
  if [ "$WORKER_ENABLED" != "true" ]; then
    say "worker pool skipped (WORKER_ENABLED=$WORKER_ENABLED in $ENV_NAME.env)"
    return 0
  fi
  WORKER_BOUND="$(bound_secrets "$WORKER_SECRETS")"
  if ! gcloud run worker-pools deploy --help >/dev/null 2>&1; then
    say "this gcloud cannot load 'run worker-pools deploy'; using 'run worker-pools replace'"
    worker_yaml "$image" "$url" "$WORK/worker-pool.yaml"
    if [ "$DRY_RUN" -eq 1 ]; then
      say "worker pool spec $WORK/worker-pool.yaml:"
      sed 's/^/    /' "$WORK/worker-pool.yaml"
    fi
    gc run worker-pools replace "$WORK/worker-pool.yaml"
    return 0
  fi
  env_file worker "$url" "$WORK/worker-env.yaml"
  gc run worker-pools deploy "$WORKER_POOL" --image="$image" --region="$REGION" \
    --service-account="$(sa_email "$SA_WORKER")" --cpu="$WORKER_CPU" --memory="$WORKER_MEMORY" \
    --instances="$WORKER_INSTANCES" --set-cloudsql-instances="$CONN" \
    --env-vars-file="$WORK/worker-env.yaml" --set-secrets="$(secret_refs "$WORKER_BOUND")" \
    --labels="$LABELS"
}

# ADR-0018 and ADR-0021: the api reads both keys at run time. A key that `setup` never created (a
# release that added a key, deployed without `setup`) would fail every MFA enrolment or token seal
# after traffic moved, so the deploy refuses first.
kms_guard() {
  local key
  if [ "$DRY_RUN" -eq 1 ]; then
    say "kms guard: skipped (dry run)"
    return 0
  fi
  for key in "$KMS_KEY" "$KMS_MFA_KEY"; do
    gq kms keys describe "$key" --keyring="$KMS_KEYRING" --location="$REGION" \
      --format='value(name)' >/dev/null ||
      die "KMS key $key is missing or unreadable in $PROJECT: run scripts/deploy/gcp/deploy.sh $ENV_NAME setup first"
  done
  say "kms guard: OK ($KMS_KEY, $KMS_MFA_KEY)"
}

# IMAGE URL: the daily maintenance job on this release's image, and its Cloud Scheduler trigger
# (DPP 1.7, 2.1). The job runs `python -m app.workers.maintenance` as SA_MAINT (Cloud SQL client and
# its five secrets only) under the shell role, so it needs no worker. SA_SCHED may only run this
# one job (roles/run.invoker on the job). The run is idempotent: a retry or a second run deletes
# nothing twice. `setup` enables the Cloud Scheduler API and creates both accounts.
deploy_maintenance() {
  local image="$1" url="$2" uri verb
  env_file shell "$url" "$WORK/maintenance-env.yaml"
  gc run jobs deploy "$MAINT_JOB" --image="$image" --region="$REGION" \
    --service-account="$(sa_email "$SA_MAINT")" --set-cloudsql-instances="$CONN" \
    --env-vars-file="$WORK/maintenance-env.yaml" --set-secrets="$(secret_refs "$MAINT_SECRETS")" \
    --args="-m,app.workers.maintenance" --tasks=1 --parallelism=1 --max-retries=1 \
    --task-timeout=1800s --cpu=1 --memory=1Gi --labels="$LABELS"
  retry gc run jobs add-iam-policy-binding "$MAINT_JOB" --region="$REGION" \
    --member="serviceAccount:$(sa_email "$SA_SCHED")" --role=roles/run.invoker --format=none
  uri="https://run.googleapis.com/v2/projects/$PROJECT/locations/$REGION/jobs/$MAINT_JOB:run"
  verb=create
  if gq scheduler jobs describe "$MAINT_JOB-daily" --location="$REGION" --format='value(name)' >/dev/null; then
    verb=update
  fi
  gc scheduler jobs "$verb" http "$MAINT_JOB-daily" --location="$REGION" \
    --schedule="$MAINT_SCHEDULE" --time-zone="$MAINT_TIME_ZONE" --uri="$uri" --http-method=POST \
    --oauth-service-account-email="$(sa_email "$SA_SCHED")"
}

# The release ships the maintenance job and its trigger after traffic has moved, so a project whose
# `setup` predates them (no aimos-maint or aimos-sched account, Cloud Scheduler off) would fail
# half-released. Checked before the build, next to kms_guard.
setup_guard() {
  local name enabled
  if [ "$DRY_RUN" -eq 1 ]; then
    say "setup guard: skipped (dry run)"
    return 0
  fi
  for name in "$SA_MAINT" "$SA_SCHED"; do
    gq iam service-accounts describe "$(sa_email "$name")" --format='value(email)' >/dev/null ||
      die "service account $name is missing or unreadable in $PROJECT: run scripts/deploy/gcp/deploy.sh $ENV_NAME setup first"
  done
  enabled="$(gq services list --enabled --filter=config.name=cloudscheduler.googleapis.com \
    --format='value(config.name)' || true)"
  [ "$enabled" = "cloudscheduler.googleapis.com" ] ||
    die "cloudscheduler.googleapis.com is not enabled in $PROJECT: run scripts/deploy/gcp/deploy.sh $ENV_NAME setup first"
  say "setup guard: OK ($SA_MAINT, $SA_SCHED, Cloud Scheduler)"
}

# ADR-0020: with Google sign-in switched on, its client secret must have a value before the api
# is deployed (Cloud Run refuses a secret reference with no version, mid-release).
google_guard() {
  if [ "$GOOGLE_OAUTH_ENABLED" != "true" ]; then
    say "google guard: sign-in with Google is off"
    return 0
  fi
  if [ "$DRY_RUN" -eq 1 ]; then
    say "google guard: skipped (dry run)"
    return 0
  fi
  secret_has_version GOOGLE_OAUTH_CLIENT_SECRET ||
    die "secret GOOGLE_OAUTH_CLIENT_SECRET has no value in $PROJECT: run scripts/deploy/gcp/deploy.sh $ENV_NAME setup first"
  say "google guard: OK (GOOGLE_OAUTH_CLIENT_SECRET)"
}

# ADR-0019 amendment: with EMAIL_ENABLED=true the api (and the worker, with a recipient) mounts
# RESEND_API_KEY, and Cloud Run refuses a secret reference with no version mid-release, so the
# deploy refuses first.
email_guard() {
  if [ "$EMAIL_ENABLED" != "true" ]; then
    say "email guard: the sign-up mails are off"
    return 0
  fi
  if [ "$DRY_RUN" -eq 1 ]; then
    say "email guard: skipped (dry run)"
    return 0
  fi
  secret_has_version RESEND_API_KEY ||
    die "secret RESEND_API_KEY has no value in $PROJECT: run scripts/deploy/gcp/deploy.sh $ENV_NAME setup first"
  say "email guard: OK (RESEND_API_KEY)"
}

# ADR-0025: with EDGE_PROVIDER=cloudflare the api mounts EDGE_ORIGIN_SECRET, and Cloud Run refuses
# a secret reference with no version mid-release, so the deploy refuses first.
origin_guard() {
  cloudflare || return 0
  if [ "$DRY_RUN" -eq 1 ]; then
    say "origin guard: skipped (dry run)"
    return 0
  fi
  secret_has_version "$ORIGIN_SECRET" ||
    die "secret $ORIGIN_SECRET has no value in $PROJECT: run scripts/deploy/gcp/deploy.sh $ENV_NAME setup first"
  say "origin guard: OK ($ORIGIN_SECRET, ORIGIN_AUTH=$ORIGIN_AUTH)"
}

# With AMAZON_APP_ID set, the api and the worker mount AMAZON_CLIENT_SECRET, and Cloud Run refuses
# a secret reference with no version mid-release, so the deploy refuses first.
amazon_guard() {
  if [ -z "$AMAZON_APP_ID" ]; then
    say "amazon guard: the Amazon app is off (AMAZON_APP_ID blank)"
    return 0
  fi
  if [ "$DRY_RUN" -eq 1 ]; then
    say "amazon guard: skipped (dry run)"
    return 0
  fi
  secret_has_version AMAZON_CLIENT_SECRET ||
    die "secret AMAZON_CLIENT_SECRET has no value in $PROJECT: run scripts/deploy/gcp/deploy.sh $ENV_NAME setup first"
  say "amazon guard: OK (AMAZON_CLIENT_SECRET)"
}

# ADR-0024: with the worker on, the worker mounts its gateway's keys (MODEL_KEYS) and refuses to
# boot without them. A project whose `setup` predates a key (a gateway switch) would fail at the
# worker, after the api moved, so the deploy refuses first.
model_key_guard() {
  local name
  if [ "$WORKER_ENABLED" != "true" ]; then
    say "model key guard: not needed (WORKER_ENABLED=$WORKER_ENABLED, LLM_GATEWAY=$LLM_GATEWAY)"
    return 0
  fi
  if [ "$DRY_RUN" -eq 1 ]; then
    say "model key guard: skipped (dry run)"
    return 0
  fi
  for name in $MODEL_KEYS; do
    secret_has_version "$name" ||
      die "secret $name has no value in $PROJECT: run scripts/deploy/gcp/deploy.sh $ENV_NAME setup first"
  done
  say "model key guard: OK ($MODEL_KEYS)"
}

cmd_deploy() {
  check_filled
  check_ingress
  local image url
  url="$(api_url)"
  live_guard "$url"
  kms_guard
  setup_guard
  google_guard
  email_guard
  origin_guard
  amazon_guard
  model_key_guard
  image="$(image_ref)"
  deploy_api "$image" "$url"
  [ "$DRY_RUN" -eq 1 ] || [ -n "$API_PUBLIC_URL" ] || url="$(service_url)"
  deploy_worker "$image" "$url"
  deploy_maintenance "$image" "$url"
  cmd_smoke
}

# ---- smoke ----
# HEADER ARGS...: curl with the optional extra header (no possibly empty array under set -u).
smoke_curl() {
  local header="$1"
  shift
  if [ -n "$header" ]; then
    curl -sS --max-time 30 -H "$header" "$@"
  else
    curl -sS --max-time 30 "$@"
  fi
}

# URL [HEADER]: /healthz 200, then /readyz 200 with postgres ok (retried: staging scales to zero).
smoke() {
  local url="$1" header="${2:-}" code body n=0 live="/healthz" want="200" host shown
  host="${url#*://}"
  host="${host%%/*}"
  # A *.run.app front end answers /healthz itself with a 404 that never reaches the container,
  # and the edge's Armor path rule denies it, so there liveness is an API route that must answer
  # 401 without a token.
  case "$url" in *.run.app) live="/api/v1/auth/me" want="401" ;; esac
  # ADR-0025: under enforce, run.app without the Worker's secret must be refused by the guard.
  case "$url" in
    *.run.app) [ -n "$header" ] || ! origin_enforced || want="403" ;;
  esac
  if [ -n "$EDGE_DOMAIN" ] && [ "$host" = "$EDGE_DOMAIN" ]; then
    live="/api/v1/auth/me" want="401"
  fi
  if [ -n "$header" ]; then
    # The candidate route value is a credential for the unsmoked revision: never printed.
    shown="${header%%:*}: <redacted>"
    show curl -sS -o /dev/null -w '%{http_code}' -H "$shown" "$url$live"
    show curl -sS -H "$shown" "$url/readyz"
  else
    show curl -sS -o /dev/null -w '%{http_code}' "$url$live"
    show curl -sS "$url/readyz"
  fi
  [ "$DRY_RUN" -eq 0 ] || return 0
  until code="$(smoke_curl "$header" -o /dev/null -w '%{http_code}' "$url$live")" && [ "$code" = "$want" ]; do
    n=$((n + 1))
    [ "$n" -lt "$SMOKE_TRIES" ] || { say "smoke: $live answered '$code', want $want"; return 1; }
    sleep "$SMOKE_SLEEP"
  done
  n=0
  until body="$(smoke_curl "$header" "$url/readyz")" && case "$body" in *'"postgres":"ok"'*) true ;; *) false ;; esac; do
    n=$((n + 1))
    [ "$n" -lt "$SMOKE_TRIES" ] || { say "smoke: /readyz answered '$body'"; return 1; }
    sleep "$SMOKE_SLEEP"
  done
  say "smoke OK: $url ($live $want, /readyz postgres ok)"
}

cmd_smoke() {
  local url
  if [ -n "$API_PUBLIC_URL" ]; then
    url="$API_PUBLIC_URL"
  elif ! url="$(service_url)"; then
    [ "$DRY_RUN" -eq 1 ] || die "no service $API_SERVICE in $PROJECT"
    url="https://$API_SERVICE-<PROJECT_NUMBER>.$REGION.run.app"
  fi
  smoke "$url" || die "smoke failed for $url"
}

cmd_release() {
  check_ingress
  live_guard "$(api_url)"
  kms_guard
  setup_guard
  google_guard
  email_guard
  origin_guard
  amazon_guard
  model_key_guard
  cmd_build
  cmd_migrate
  cmd_deploy
}

# ---- tenant (the staff CLI, app/cli.py, in a one-off job) ----
# An email -> its initial-password secret id (Secret Manager ids: letters, digits, - and _). The
# folded address is readable but not unique (a.b@x and a_b@x fold alike), so a hash of the exact
# lowercased address ends the id: two users never share an initial password.
password_secret() {
  local folded digest
  folded="$(printf '%s' "$1" | tr '[:upper:]' '[:lower:]')"
  digest="$(printf '%s' "$folded" | openssl dgst -sha256 -r | cut -c1-12)"
  printf 'INITIAL_PASSWORD_%s_%s' "$(printf '%s' "$folded" | tr -c 'a-z0-9' '_' | cut -c1-200)" "$digest"
}

# EMAIL: a generated initial password that meets the DPP 1.4.1 rules (DPP-1): 8 groups of an
# upper-case letter, a lower-case letter and a digit joined by '-' (31 characters, about 100 bits).
# No letter run is longer than 2, so it never holds a 3-letter name token; the whole email local
# part (digits and '-' count too, e.g. "ab1") is also a personal token, so a value that holds it
# is drawn again. The value goes straight into Secret Manager and is never printed.
gen_password() {
  python3 -c '
import secrets, string as s, sys, unicodedata
local = unicodedata.normalize("NFKC", sys.argv[1].rpartition("@")[0]).casefold()
while True:
    value = "-".join(secrets.choice(s.ascii_uppercase) + secrets.choice(s.ascii_lowercase) + secrets.choice(s.digits) for _ in range(8))
    if len(local) < 3 or local not in value.casefold():
        break
print(value, end="")
' "$1"
}

# EMAIL FRESH: the user's initial-password secret; FRESH=1 adds a new version even if one exists.
ensure_password() {
  local secret
  secret="$(password_secret "$1")"
  ensure_secret "$secret"
  if [ "$2" -eq 1 ] || ! secret_has_version "$secret"; then
    pipe_note "gen_password | gcloud secrets versions add $secret --data-file=- --project=$PROJECT"
    if [ "$DRY_RUN" -eq 0 ]; then
      gen_password "$1" |
        gcloud secrets versions add "$secret" --data-file=- --project="$PROJECT" --quiet
    fi
  fi
  grant_secret "$secret" "$SA_OPS"
}

# [--no-password] EMAIL NOTE CLI_ARGS...: run `python -m app.cli CLI_ARGS` with the user's password
# secret on stdin. The entrypoint's shell role runs `python "$@"`; stdin is the mounted secret
# file. `--no-password` (DPP-1: `user unlock`) mounts no password secret and reads no stdin.
ops_job() {
  local with_password=1 email note secret image args arg secrets
  if [ "$1" = "--no-password" ]; then
    with_password=0
    shift
  fi
  email="$1" note="$2"
  shift 2
  secret="$(password_secret "$email")"
  image="$(image_ref)"
  if [ "$with_password" -eq 1 ]; then
    # The password reaches the CLI as an in-memory stdin: a file on the secret volume can report
    # isatty(), and the CLI would then prompt twice and hit EOF on the repeat.
    args='-c|import io, runpy, sys; sys.stdin = io.StringIO(open(sys.argv[1], encoding="utf-8").read()); sys.argv = ["app.cli", *sys.argv[2:]]; runpy.run_module("app.cli", run_name="__main__", alter_sys=True)'
    args="$args|$PW_MOUNT"
    secrets="ALEMBIC_DATABASE_URL=ALEMBIC_DATABASE_URL:latest,$PW_MOUNT=$secret:latest"
  else
    args='-m|app.cli'
    secrets="ALEMBIC_DATABASE_URL=ALEMBIC_DATABASE_URL:latest"
  fi
  # gcloud refuses a repeated --args value, so `--flag value` pairs travel as `--flag=value`
  # (the same email as --owner-email and --staff-email would otherwise repeat).
  while [ $# -gt 0 ]; do
    arg="$1"
    shift
    case "$arg" in
      --*=*) ;;
      --*) if [ $# -gt 0 ] && case "$1" in --*) false ;; *) true ;; esac; then arg="$arg=$1"; shift; fi ;;
    esac
    case "$arg" in *"|"*) die "an argument may not contain '|'" ;; esac
    args="$args|$arg"
  done
  gc run jobs deploy "$OPS_JOB" --image="$image" --region="$REGION" \
    --service-account="$(sa_email "$SA_OPS")" --set-cloudsql-instances="$CONN" \
    --set-env-vars="APP_ENV=$APP_ENV,APP_ROLE=shell,LOG_FORMAT=json" \
    --set-secrets="$secrets" \
    --args="^|^$args" --tasks=1 --max-retries=0 --task-timeout=300s --cpu=1 --memory=1Gi \
    --labels="$LABELS"
  run_job "$OPS_JOB"
  if [ "$with_password" -eq 0 ]; then
    say "$note"
    return 0
  fi
  say "$note Read it once with:"
  printf '  gcloud secrets versions access latest --secret=%s --project=%s\n' "$secret" "$PROJECT"
}

flag_value() {
  # NAME ARGS...: the value after --NAME in ARGS, or empty.
  local name="$1"
  shift
  while [ $# -gt 0 ]; do
    if [ "$1" = "--$name" ] && [ $# -ge 2 ]; then
      printf '%s' "$2"
      return 0
    fi
    shift
  done
}

cmd_tenant() {
  [ ${#REST[@]} -ge 1 ] || die "usage: tenant create --name N --slug S --owner-email E --staff-email F [--trial-days D] | add-member --slug S --email E --role owner|operator|reviewer|admin --staff-email F | set-password --email E --staff-email F | make-admin --email E --staff-email F | unlock --email E --staff-email F | reset-mfa --email E --staff-email F"
  local action="${REST[0]}" email
  local -a args
  args=("${REST[@]}")
  args=("${args[@]:1}")
  [ ${#args[@]} -ge 1 ] || die "tenant $action needs its flags (see: deploy.sh $ENV_NAME tenant)"
  case "$action" in
    create)
      email="$(flag_value owner-email "${args[@]}")"
      [ -n "$email" ] || die "tenant create needs --owner-email"
      ensure_password "$email" 0
      ops_job "$email" "the owner's initial password (a NEW user only; an existing user keeps theirs)." \
        tenant create "${args[@]}"
      ;;
    add-member)
      email="$(flag_value email "${args[@]}")"
      [ -n "$email" ] || die "tenant add-member needs --email"
      ensure_password "$email" 0
      ops_job "$email" "the member's initial password (a NEW user only; an existing user keeps theirs)." \
        tenant add-member "${args[@]}"
      ;;
    set-password)
      email="$(flag_value email "${args[@]}")"
      [ -n "$email" ] || die "tenant set-password needs --email"
      ensure_password "$email" 1
      ops_job "$email" "the new password of $email (its sessions are revoked)." \
        user set-password "${args[@]}"
      ;;
    make-admin)
      # ADR-0019: flags an existing user (create a staff tenant with them as owner first, so they
      # can log in) as a platform admin who approves sign-up requests.
      email="$(flag_value email "${args[@]}")"
      [ -n "$email" ] || die "tenant make-admin needs --email"
      ensure_password "$email" 0
      ops_job "$email" "$email is now a platform admin; its password is unchanged. Its initial password, if this job made one:" \
        user make-admin "${args[@]}"
      ;;
    unlock)
      # DPP-1 (ADR-0021; docs/runbooks/MFA-STAFF.md: the identity check first): clears a locked
      # account. No password is generated or mounted.
      email="$(flag_value email "${args[@]}")"
      [ -n "$email" ] || die "tenant unlock needs --email"
      ops_job --no-password "$email" "$email is unlocked." user unlock "${args[@]}"
      ;;
    reset-mfa)
      # DPP-1: a lost authenticator, after the runbook's identity check.
      email="$(flag_value email "${args[@]}")"
      [ -n "$email" ] || die "tenant reset-mfa needs --email"
      ensure_password "$email" 1
      ops_job "$email" "the new must-change password of $email (its factor and recovery codes are deleted and its sessions revoked)." \
        user reset-mfa "${args[@]}"
      ;;
    *) die "unknown tenant action '$action' (create | add-member | set-password | make-admin | unlock | reset-mfa)" ;;
  esac
}

# ---- templates (DW2: Amazon product type definitions) ----
# `templates refresh --product-type T --staff-email E --reason R` and `templates promote-definition
# --product-type T --version V [--digest D] --staff-email E --reason R` run `python -m app.cli
# templates ...` in PTD_JOB. That job gets the Amazon app's public settings, the LWA client secret
# and the platform refresh token (a self-authorization of the Kuinn app, added by the owner), and
# the migrator URL the CLI writes with, under its own identity SA_PTD. Only while AMAZON_APP_ID is set.
cmd_templates() {
  [ ${#REST[@]} -ge 1 ] || die "usage: templates refresh --product-type T --staff-email E --reason R [--via-tenant SLUG] | promote-definition --product-type T --version V [--digest D] --staff-email E --reason R | align --product-type T [--version V [--digest D]] | check [--product-type T [--version V [--digest D]]] | diff --product-type T"
  local action="${REST[0]}" image args arg secrets env name missing=0 via=""
  case "$action" in
    refresh | promote-definition) ;;
    align | check | diff) templates_read; return ;;
    *) die "unknown templates action '$action' (refresh | promote-definition | align | check | diff)" ;;
  esac
  [ -n "$AMAZON_APP_ID" ] || die "templates needs the Amazon app: set AMAZON_APP_ID in $ENV_NAME.env"
  via="$(via_tenant_slug ${REST[@]+"${REST[@]}"})" || exit 1
  if [ -n "$via" ]; then
    [ "$action" = "refresh" ] || die "templates: --via-tenant works with refresh only"
    templates_via_tenant "$via"
    return
  fi
  gq iam service-accounts describe "$(sa_email "$SA_PTD")" --format='value(email)' >/dev/null ||
    gc iam service-accounts create "$SA_PTD" --display-name="aimos PTD refresh job"
  retry gc projects add-iam-policy-binding "$PROJECT" --member="serviceAccount:$(sa_email "$SA_PTD")" \
    --role=roles/cloudsql.client --condition=None --format=none
  grant_secret ALEMBIC_DATABASE_URL "$SA_PTD"
  for name in AMAZON_CLIENT_SECRET "$PTD_TOKEN_SECRET"; do
    ensure_secret "$name"
    if [ "$DRY_RUN" -eq 0 ] && ! secret_has_version "$name"; then
      missing=1
      say "secret $name has no value. Add it in your own terminal (the value is never echoed):"
      printf "  bash -c 'read -rsp \"%s: \" v; echo; printf %%s \"\$v\" | gcloud secrets versions add %s --data-file=- --project=%s'\n" \
        "$name" "$name" "$PROJECT"
    fi
    grant_secret "$name" "$SA_PTD"
  done
  [ "$missing" -eq 0 ] || die "templates stops here: add the secret above, then rerun"
  image="$(image_ref)"
  args="-m|app.cli|templates|$action"
  # gcloud refuses a repeated --args value, so `--flag value` pairs travel as `--flag=value`.
  local -a rest
  rest=("${REST[@]}")
  rest=("${rest[@]:1}")
  set -- ${rest[@]+"${rest[@]}"}
  while [ $# -gt 0 ]; do
    arg="$1"
    shift
    case "$arg" in
      --*=*) ;;
      --*) if [ $# -gt 0 ] && case "$1" in --*) false ;; *) true ;; esac; then arg="$arg=$1"; shift; fi ;;
    esac
    case "$arg" in *"|"*) die "an argument may not contain '|'" ;; esac
    args="$args|$arg"
  done
  env="APP_ENV=$APP_ENV|APP_ROLE=shell|LOG_FORMAT=json"
  env="$env|AMAZON_APP_ID=$AMAZON_APP_ID|AMAZON_CLIENT_ID=$AMAZON_CLIENT_ID"
  env="$env|AMAZON_AUTHORIZE_URL=$AMAZON_AUTHORIZE_URL|AMAZON_USE_SANDBOX=$AMAZON_USE_SANDBOX"
  env="$env|AMAZON_SPAPI_ENDPOINT=$AMAZON_SPAPI_ENDPOINT"
  env="$env|AMAZON_OAUTH_REDIRECT_URI=$(api_url)/api/v1/marketplaces/amazon/callback"
  secrets="ALEMBIC_DATABASE_URL=ALEMBIC_DATABASE_URL:latest"
  secrets="$secrets,AMAZON_CLIENT_SECRET=AMAZON_CLIENT_SECRET:latest"
  secrets="$secrets,$PTD_TOKEN_SECRET=$PTD_TOKEN_SECRET:latest"
  gc run jobs deploy "$PTD_JOB" --image="$image" --region="$REGION" \
    --service-account="$(sa_email "$SA_PTD")" --set-cloudsql-instances="$CONN" \
    --set-env-vars="^|^$env" --set-secrets="$secrets" \
    --args="^|^$args" --tasks=1 --max-retries=0 --task-timeout=300s --cpu=1 --memory=1Gi \
    --labels="$LABELS"
  run_job "$PTD_JOB"
  say "templates $action done: the job log names the product type, version and digest prefix only"
}

# `templates align | check | diff` (W3C-31): the CLI's read-only reports on the stored definitions,
# in `read_job`.
# They send nothing to Amazon, so AMAZON_APP_ID is not needed. The templates compared are the ones
# in the image (--sha). Drift and "could not compare" are non-zero exits of the CLI, so the job
# then ends as failed; its log says which.
templates_read() {
  local action="${REST[0]}" args flag value
  local usage_line="usage: templates align --product-type T [--requirements R] [--version V [--digest D]] | check [--product-type T [--version V [--digest D]]] [--requirements R] [--list-browse-nodes] | diff --product-type T [--requirements R]"
  args="-m|app.cli|templates|$action"
  set -- "${REST[@]}"
  shift
  while [ $# -gt 0 ]; do
    case "$1" in
      --list-browse-nodes)
        [ "$action" = check ] || die "templates $action: unknown flag $1 ($usage_line)"
        args="$args|$1"; shift; continue ;;
      --*=*) flag="${1%%=*}" value="${1#*=}"; shift ;;
      --*) [ $# -ge 2 ] || die "$usage_line"; flag="$1" value="$2"; shift 2 ;;
      *) die "$usage_line" ;;
    esac
    case "$value" in *"|"* | "") die "templates $action: $flag needs a value without '|'" ;; esac
    case "$action$flag" in
      *--product-type | *--requirements | align--version | align--digest | check--version | check--digest)
        args="$args|$flag=$value" ;;
      *) die "templates $action: unknown flag $flag ($usage_line)" ;;
    esac
  done
  case "$action$args" in
    check* | *"|--product-type="*) ;;
    *) die "templates $action needs --product-type ($usage_line)" ;;
  esac
  read_job "$args" "templates $action: the report is in the job log; drift or nothing to compare ends the job as failed"
}

# ARGS NOTE: run the read-only CLI command ARGS (`|`-separated) in PTD_READ_JOB and print NOTE. Every
# read-only report uses this one job and identity: SA_PTD_READ reads DATABASE_URL and nothing else,
# and the CLI takes the read-only role itself (`platform_scope`).
read_job() {
  local args="$1" note="$2" image
  image="$(image_ref)"
  gq iam service-accounts describe "$(sa_email "$SA_PTD_READ")" --format='value(email)' >/dev/null ||
    gc iam service-accounts create "$SA_PTD_READ" --display-name="aimos PTD read-only job"
  retry gc projects add-iam-policy-binding "$PROJECT" --member="serviceAccount:$(sa_email "$SA_PTD_READ")" \
    --role=roles/cloudsql.client --condition=None --format=none
  grant_secret DATABASE_URL "$SA_PTD_READ"
  gc run jobs deploy "$PTD_READ_JOB" --image="$image" --region="$REGION" \
    --service-account="$(sa_email "$SA_PTD_READ")" --set-cloudsql-instances="$CONN" \
    --set-env-vars="APP_ENV=$APP_ENV,APP_ROLE=shell,LOG_FORMAT=json" \
    --set-secrets="$(secret_refs "DATABASE_URL")" \
    --args="^|^$args" --tasks=1 --max-retries=0 --task-timeout=300s --cpu=1 --memory=1Gi \
    --labels="$LABELS"
  say "$note"
  run_job "$PTD_READ_JOB"
  job_logs_hint "$PTD_READ_JOB"
}

# LABEL ALLOWED USAGE ARGS...: ARGS as `|--flag=value...`, or dies. ALLOWED is ` --a --b `; a flag may
# come once. `--since` and `--days` take 1..365, `--from` and `--to` a YYYY-MM-DD date.
read_flags() {
  local label="$1" allowed="$2" usage_line="$3" out="" flag value
  shift 3
  while [ $# -gt 0 ]; do
    case "$1" in
      --*=*) flag="${1%%=*}" value="${1#*=}"; shift ;;
      --*) [ $# -ge 2 ] || die "$label: $1 needs a value ($usage_line)"; flag="$1" value="$2"; shift 2 ;;
      *) die "$label: unexpected argument ($usage_line)" ;;
    esac
    case "$allowed" in *" $flag "*) ;; *) die "$label: unknown flag $flag ($usage_line)" ;; esac
    case "$out|" in *"|$flag="*) die "$label: $flag is given twice" ;; esac
    case "$flag" in
      --since | --days)
        case "$value" in
          [1-9] | [1-9][0-9] | [12][0-9][0-9] | 3[0-5][0-9] | 36[0-5]) ;;
          *) die "$label: $flag must be 1..365" ;;
        esac ;;
      *)
        case "$value" in
          [0-9][0-9][0-9][0-9]-[01][0-9]-[0-3][0-9]) ;;
          *) die "$label: $flag must be a YYYY-MM-DD date" ;;
        esac ;;
    esac
    out="$out|$flag=$value"
  done
  printf '%s' "$out"
}

# `categories requests` (W3C-39): the words sellers typed for a missing category, all brands summed.
cmd_categories() {
  local usage_line="usage: categories requests [--since DAYS]" flags
  [ "${REST[0]-}" = requests ] || die "$usage_line"
  flags="$(read_flags "categories requests" " --since " "$usage_line" "${REST[@]:1}")" || exit 1
  read_job "-m|app.cli|categories|requests$flags" "categories requests: the list is in the job log"
}

# `ops v2-reads | fix-checks | cost-report | failed-jobs | unknown-codes`: the staff CLI's read-only
# reports over every brand.
cmd_ops() {
  local action="${REST[0]-}" flags allowed
  local usage_line="usage: ops v2-reads [--days N] | fix-checks [--days N] | cost-report --from YYYY-MM-DD --to YYYY-MM-DD | failed-jobs [--days N] | unknown-codes"
  case "$action" in
    v2-reads | fix-checks | failed-jobs) allowed=" --days " ;;
    unknown-codes) allowed="" ;;
    cost-report) allowed=" --from --to " ;;
    *) die "$usage_line" ;;
  esac
  flags="$(read_flags "ops $action" "$allowed" "$usage_line" "${REST[@]:1}")" || exit 1
  if [ "$action" = cost-report ]; then
    case "$flags" in *"|--from="*"|--to="* | *"|--to="*"|--from="*) ;; *) die "ops cost-report needs --from and --to ($usage_line)" ;; esac
  fi
  read_job "-m|app.cli|ops|$action$flags" "ops $action: the report is in the job log"
}

# ARGS...: the value of `--via-tenant` (either form), or nothing; dies on an empty or repeated one.
via_tenant_slug() {
  local found="" seen=0
  while [ $# -gt 0 ]; do
    case "$1" in
      --via-tenant=*) found="${1#*=}"; seen=$((seen + 1)) ;;
      --via-tenant) found="${2-}"; seen=$((seen + 1)); [ $# -lt 2 ] || shift ;;
    esac
    shift
  done
  [ "$seen" -le 1 ] || die "templates: pass --via-tenant once"
  [ "$seen" -eq 0 ] || [ -n "$found" ] || die "templates: --via-tenant needs a tenant slug"
  printf '%s' "$found"
}

# SLUG: `templates refresh ... --via-tenant SLUG` (ADR-0033). The fetch uses tenant SLUG's stored
# Amazon connection, so the job is PTD_TENANT_JOB under its own identity SA_PTD_TENANT with what
# reading that connection needs (DATABASE_URL, decrypt on the token key, the LWA client secret),
# plus the migrator URL the store and the platform-admin check use. The platform refresh token is
# never mounted, granted or required here, and SA_PTD (which reads it) gets none of these. SLUG must be on AMAZON_PTD_TENANT_SLUGS; the CLI and the worker check it again.
templates_via_tenant() {
  local slug="$1" image url args arg envf="$WORK/ptd-tenant-env.yaml"
  case ",$AMAZON_PTD_TENANT_SLUGS," in
    *",$slug,"*) ;;
    *) die "templates: tenant $slug is not on AMAZON_PTD_TENANT_SLUGS (in $ENV_NAME.env)" ;;
  esac
  gq iam service-accounts describe "$(sa_email "$SA_PTD_TENANT")" --format='value(email)' >/dev/null ||
    gc iam service-accounts create "$SA_PTD_TENANT" --display-name="aimos PTD via-tenant job"
  retry gc projects add-iam-policy-binding "$PROJECT" --member="serviceAccount:$(sa_email "$SA_PTD_TENANT")" \
    --role=roles/cloudsql.client --condition=None --format=none
  # decrypt only (ADR-0018 gives the api encrypt and the worker both): the stored token is read,
  # never sealed again, because the account row is not changed
  retry gc kms keys add-iam-policy-binding "$KMS_KEY" --keyring="$KMS_KEYRING" --location="$REGION" \
    --member="serviceAccount:$(sa_email "$SA_PTD_TENANT")" --role=roles/cloudkms.cryptoKeyDecrypter --format=none
  for arg in ALEMBIC_DATABASE_URL DATABASE_URL AMAZON_CLIENT_SECRET; do
    grant_secret "$arg" "$SA_PTD_TENANT"
  done
  image="$(image_ref)"
  url="$(api_url)"
  args="-m|app.cli|templates|refresh"
  # gcloud refuses a repeated --args value, so `--flag value` pairs travel as `--flag=value`.
  local -a rest
  rest=("${REST[@]}")
  rest=("${rest[@]:1}")
  set -- ${rest[@]+"${rest[@]}"}
  while [ $# -gt 0 ]; do
    arg="$1"
    shift
    case "$arg" in
      --*=*) ;;
      --*) if [ $# -gt 0 ] && case "$1" in --*) false ;; *) true ;; esac; then arg="$arg=$1"; shift; fi ;;
    esac
    case "$arg" in *"|"*) die "an argument may not contain '|'" ;; esac
    args="$args|$arg"
  done
  env_file shell "$url" "$envf"
  {
    printf 'AMAZON_APP_ID: %s\n' "$(yaml_quote "$AMAZON_APP_ID")"
    printf 'AMAZON_CLIENT_ID: %s\n' "$(yaml_quote "$AMAZON_CLIENT_ID")"
    printf 'AMAZON_AUTHORIZE_URL: %s\n' "$(yaml_quote "$AMAZON_AUTHORIZE_URL")"
    printf 'AMAZON_PTD_TENANT_SLUGS: %s\n' "$(yaml_quote "$AMAZON_PTD_TENANT_SLUGS")"
  } >>"$envf"
  if [ "$DRY_RUN" -eq 1 ]; then
    say "ptd-tenant env file $envf:"
    sed 's/^/    /' "$envf"
  fi
  gc run jobs deploy "$PTD_TENANT_JOB" --image="$image" --region="$REGION" \
    --service-account="$(sa_email "$SA_PTD_TENANT")" --set-cloudsql-instances="$CONN" \
    --env-vars-file="$envf" \
    --set-secrets="$(secret_refs "DATABASE_URL ALEMBIC_DATABASE_URL AMAZON_CLIENT_SECRET")" \
    --args="^|^$args" --tasks=1 --max-retries=0 --task-timeout=300s --cpu=1 --memory=1Gi \
    --labels="$LABELS"
  run_job "$PTD_TENANT_JOB"
  say "templates refresh via tenant $slug done: the job log names the product type, version and digest prefix only"
}

# ---- amazon-check (the read-only Amazon connection check) ----
# `amazon-check (--slug S | --seller-id ID) --staff-email E [--ean EAN] [--asin ASIN]` runs
# `python -m app.cli ops amazon-check` (it resolves the slug, or the one tenant whose connected
# Amazon account has the seller id, prints the slug, then execs `python -m app.workers.amazon_check`) in
# AMZCHECK_JOB as the worker identity (SA_WORKER: Cloud SQL client, the token
# key's decrypt, DATABASE_URL and AMAZON_CLIENT_SECRET), under the shell role. It sends GET only to
# SP-API (plus the one LWA token refresh), writes one audit row naming the staff email, and prints
# a PASS / WARN / FAIL table with no token in it. Only while AMAZON_APP_ID is set.
cmd_amazon_check() {
  local usage_line="usage: amazon-check (--slug S | --seller-id ID) --staff-email E [--ean EAN] [--asin ASIN]"
  local image url args="-m|app.cli|ops|amazon-check" slug="" seller="" staff="" flag value
  set -- ${REST[@]+"${REST[@]}"}
  [ $# -ge 1 ] || die "$usage_line"
  while [ $# -gt 0 ]; do
    case "$1" in
      --*=*) flag="${1%%=*}" value="${1#*=}"; shift ;;
      --*) [ $# -ge 2 ] || die "$usage_line"; flag="$1" value="$2"; shift 2 ;;
      *) die "$usage_line" ;;
    esac
    case "$value" in *"|"* | "") die "amazon-check: $flag needs a value without '|'" ;; esac
    case "$flag" in
      --slug) slug="$value"; args="$args|--tenant-slug=$value" ;;
      --seller-id) seller="$value"; args="$args|--seller-id=$value" ;;
      --staff-email) staff="$value"; args="$args|--staff-email=$value" ;;
      --ean | --asin) args="$args|$flag=$value" ;;
      *) die "amazon-check: unknown flag $flag ($usage_line)" ;;
    esac
  done
  [ -n "$staff" ] || die "$usage_line"
  { [ -n "$slug" ] && [ -z "$seller" ]; } || { [ -z "$slug" ] && [ -n "$seller" ]; } \
    || die "amazon-check: pass exactly one of --slug and --seller-id ($usage_line)"
  [ -n "$AMAZON_APP_ID" ] || die "amazon-check needs the Amazon app: set AMAZON_APP_ID in $ENV_NAME.env"
  image="$(image_ref)"
  url="$(api_url)"
  env_file shell "$url" "$WORK/amazon-check-env.yaml"
  # the Amazon app's public ids and consent page (app_env adds them for the api and worker only)
  {
    printf 'AMAZON_APP_ID: %s\n' "$(yaml_quote "$AMAZON_APP_ID")"
    printf 'AMAZON_CLIENT_ID: %s\n' "$(yaml_quote "$AMAZON_CLIENT_ID")"
    printf 'AMAZON_AUTHORIZE_URL: %s\n' "$(yaml_quote "$AMAZON_AUTHORIZE_URL")"
  } >>"$WORK/amazon-check-env.yaml"
  if [ "$DRY_RUN" -eq 1 ]; then
    say "amazon-check env file $WORK/amazon-check-env.yaml:"
    sed 's/^/    /' "$WORK/amazon-check-env.yaml"
  fi
  gc run jobs deploy "$AMZCHECK_JOB" --image="$image" --region="$REGION" \
    --service-account="$(sa_email "$SA_WORKER")" --set-cloudsql-instances="$CONN" \
    --env-vars-file="$WORK/amazon-check-env.yaml" \
    --set-secrets="$(secret_refs "DATABASE_URL AMAZON_CLIENT_SECRET")" \
    --args="^|^$args" --tasks=1 --max-retries=0 --task-timeout=300s --cpu=1 --memory=512Mi \
    --labels="$LABELS"
  run_job "$AMZCHECK_JOB"
  say "amazon-check passed (no step failed). The table is in the job log:"
  job_logs_hint "$AMZCHECK_JOB"
}

# ---- amazon-preview (the owner's one-off Amazon dry run) ----
# `amazon-preview --slug S --listing-id L --staff-email E [--precheck]` runs `python -m app.cli ops
# amazon-preview` (it resolves the slug, then execs `python -m app.workers.amazon_preview`) in
# AMZPREVIEW_JOB as the worker identity, under the shell role, with the secrets amazon-check uses
# (DATABASE_URL, AMAZON_CLIENT_SECRET). Only this job's env turns the dry run on:
# AMAZON_PUBLISH_ENABLED=true (the SP-API client refuses a VALIDATION_PREVIEW PUT otherwise),
# AMAZON_VALIDATION_PREVIEW_ENABLED=true, AMAZON_CATALOG_PRECHECK_ENABLED (true only with
# --precheck) and AMAZON_PREVIEW_ONEOFF=1, which the worker entrypoint requires and every other
# role refuses to boot with. The env file, the api and the worker are untouched. The job is
# executed once and waited for, its log printed, then deleted, whatever the outcome; a failed
# run or a STOP (exit 5: a SKU exists on Amazon, or a reply looked applied) fails the command.
amazon_preview_cleanup() {
  say "amazon-preview: interrupted; deleting $AMZPREVIEW_JOB"
  gc run jobs delete "$AMZPREVIEW_JOB" --region="$REGION" ||
    say "amazon-preview: could not delete $AMZPREVIEW_JOB; delete it by hand (docs/runbooks/AMAZON-PREVIEW-ONEOFF.md)"
  AMZPREVIEW_ARMED=0
}

cmd_amazon_preview() {
  local usage_line="usage: amazon-preview --slug S --listing-id L --staff-email E [--precheck]"
  local image url args="-m|app.cli|ops|amazon-preview" slug="" listing="" staff="" precheck=false
  local flag value status=0 started envf="$WORK/amazon-preview-env.yaml"
  set -- ${REST[@]+"${REST[@]}"}
  [ $# -ge 1 ] || die "$usage_line"
  while [ $# -gt 0 ]; do
    case "$1" in
      --precheck) precheck=true; shift; continue ;;
      --*=*) flag="${1%%=*}" value="${1#*=}"; shift ;;
      --*) [ $# -ge 2 ] || die "$usage_line"; flag="$1" value="$2"; shift 2 ;;
      *) die "$usage_line" ;;
    esac
    case "$value" in *"|"* | "") die "amazon-preview: $flag needs a value without '|'" ;; esac
    case "$flag" in
      --slug) slug="$value"; args="$args|--tenant-slug=$value" ;;
      --listing-id)
        printf '%s' "$value" | grep -Eq '^[0-9a-fA-F]{8}-([0-9a-fA-F]{4}-){3}[0-9a-fA-F]{12}$' \
          || die "amazon-preview: --listing-id must be a listing UUID"
        listing="$value"; args="$args|--listing-id=$value" ;;
      --staff-email) staff="$value"; args="$args|--staff-email=$value" ;;
      *) die "amazon-preview: unknown flag $flag ($usage_line)" ;;
    esac
  done
  { [ -n "$slug" ] && [ -n "$listing" ] && [ -n "$staff" ]; } || die "$usage_line"
  [ "$precheck" = false ] || args="$args|--precheck"
  [ -n "$AMAZON_APP_ID" ] || die "amazon-preview needs the Amazon app: set AMAZON_APP_ID in $ENV_NAME.env"
  image="$(image_ref)"
  url="$(api_url)"
  env_file shell "$url" "$envf"
  # this job's switches replace the env file's publish value (prod.env keeps false)
  grep -v '^AMAZON_PUBLISH_ENABLED:' "$envf" >"$envf.tmp"
  mv "$envf.tmp" "$envf"
  {
    printf 'AMAZON_APP_ID: %s\n' "$(yaml_quote "$AMAZON_APP_ID")"
    printf 'AMAZON_CLIENT_ID: %s\n' "$(yaml_quote "$AMAZON_CLIENT_ID")"
    printf 'AMAZON_AUTHORIZE_URL: %s\n' "$(yaml_quote "$AMAZON_AUTHORIZE_URL")"
    printf 'AMAZON_PUBLISH_ENABLED: "true"\nAMAZON_VALIDATION_PREVIEW_ENABLED: "true"\n'
    printf 'AMAZON_CATALOG_PRECHECK_ENABLED: "%s"\nAMAZON_PREVIEW_ONEOFF: "1"\n' "$precheck"
  } >>"$envf"
  if [ "$DRY_RUN" -eq 1 ]; then
    say "amazon-preview env file $envf:"
    sed 's/^/    /' "$envf"
  fi
  AMZPREVIEW_ARMED=1 # from here, any exit (die, error, Ctrl-C) deletes the job
  gc run jobs deploy "$AMZPREVIEW_JOB" --image="$image" --region="$REGION" \
    --service-account="$(sa_email "$SA_WORKER")" --set-cloudsql-instances="$CONN" \
    --env-vars-file="$envf" \
    --set-secrets="$(secret_refs "DATABASE_URL AMAZON_CLIENT_SECRET")" \
    --args="^|^$args" --tasks=1 --max-retries=0 --task-timeout=300s --cpu=1 --memory=512Mi \
    --labels="$LABELS"
  # once, waited for; `run_job` dies on a failed execution, so it runs in a subshell and the
  # job is deleted whatever happened. The log read starts at this run, so an earlier run's lines
  # (another listing's verdict or STOP) are never printed as this one's.
  started="$(date -u +%Y-%m-%dT%H:%M:%SZ)"
  ( run_job "$AMZPREVIEW_JOB" ) || status=$?
  [ "$DRY_RUN" -eq 1 ] || sleep 15 # the job's log lines reach Cloud Logging a little later
  say "amazon-preview log:"
  gq logging read "resource.type=\"cloud_run_job\" AND resource.labels.job_name=\"$AMZPREVIEW_JOB\" AND timestamp>=\"$started\"" \
    --freshness=1h --limit=300 --order=asc --format='value(textPayload)' || job_logs_hint "$AMZPREVIEW_JOB"
  gc run jobs delete "$AMZPREVIEW_JOB" --region="$REGION"
  AMZPREVIEW_ARMED=0
  [ "$status" -eq 0 ] || die "amazon-preview: the job failed or printed STOP (see the log above); the job was deleted"
  say "amazon-preview done (every SKU still 404 on Amazon); the job was deleted"
}

# ---- images recheck (photo rules 2.1.0) ----
# `images recheck (--tenant ID | --slug S | --seller-id ID) --staff-email E` runs `python -m app.cli
# images recheck` in IMGRECHECK_JOB as the worker identity (SA_WORKER), under the shell role, with
# DATABASE_URL only: the CLI resolves the slug, or the one tenant whose connected Amazon account
# has the seller id (masked in its output), queues `image_compliance` for the live photos the old
# rules judged, at most the free per-brand job cap, and writes one audit row naming the staff
# email. Its log line ends `queued=N remaining=M`; rerun until `remaining=0`. Nothing is approved,
# sent or published.
cmd_images() {
  local usage_line="usage: images recheck (--tenant ID | --slug S | --seller-id ID) --staff-email E"
  local image url args="-m|app.cli|images|recheck" found=0 staff="" flag value
  set -- ${REST[@]+"${REST[@]}"}
  [ $# -ge 1 ] || die "$usage_line"
  [ "$1" = "recheck" ] || die "unknown images action '$1' (recheck)"
  shift
  [ $# -ge 1 ] || die "$usage_line"
  while [ $# -gt 0 ]; do
    case "$1" in
      --*=*) flag="${1%%=*}" value="${1#*=}"; shift ;;
      --*) [ $# -ge 2 ] || die "$usage_line"; flag="$1" value="$2"; shift 2 ;;
      *) die "$usage_line" ;;
    esac
    case "$value" in *"|"* | "") die "images recheck: $flag needs a value without '|'" ;; esac
    case "$flag" in
      --tenant) found=$((found + 1)); args="$args|--tenant=$value" ;;
      --slug) found=$((found + 1)); args="$args|--tenant-slug=$value" ;;
      --seller-id) found=$((found + 1)); args="$args|--seller-id=$value" ;;
      --staff-email) staff="$value"; args="$args|--staff-email=$value" ;;
      *) die "images recheck: unknown flag $flag ($usage_line)" ;;
    esac
  done
  [ -n "$staff" ] || die "$usage_line"
  [ "$found" -eq 1 ] || die "images recheck: pass exactly one of --tenant, --slug and --seller-id ($usage_line)"
  image="$(image_ref)"
  url="$(api_url)"
  env_file shell "$url" "$WORK/images-recheck-env.yaml"
  gc run jobs deploy "$IMGRECHECK_JOB" --image="$image" --region="$REGION" \
    --service-account="$(sa_email "$SA_WORKER")" --set-cloudsql-instances="$CONN" \
    --env-vars-file="$WORK/images-recheck-env.yaml" \
    --set-secrets="$(secret_refs "DATABASE_URL")" \
    --args="^|^$args" --tasks=1 --max-retries=0 --task-timeout=300s --cpu=1 --memory=512Mi \
    --labels="$LABELS"
  run_job "$IMGRECHECK_JOB"
  say "images recheck done. Its last log line ends queued=N remaining=M; rerun until remaining=0:"
  job_logs_hint "$IMGRECHECK_JOB"
}

# ---- checks load (V2 M1-04: a new checks_version without a deploy) ----
# `checks load --file PATH` loads a checks file (the seed format, apps/api/app/db/seed_data/
# evaluation_checks.json, with a new `checks_version` for the pairs that change) into the running
# database with the image already deployed: no build, no migrate. The file is copied to
# gs://CHECKS_BUCKET/checks-<sha256 16>.json (content-addressed, so a rerun of the same file is
# the same object), and CHECKS_JOB runs `python -m app.cli checks load --file=<mount>/<object>`
# under the shell role as the ops identity, with ALEMBIC_DATABASE_URL only and the bucket mounted
# read-only (Cloud Storage FUSE). The bucket is described first and made on the first run; the ops
# identity's objectViewer on it is re-applied on every run (idempotent). Prod needs --sha, so the
# job runs the image prod runs, never HEAD's. The CLI validates the whole file before it
# connects; a stored version with other content refuses the file and writes nothing; the same file
# again is a no-op; the migrate job's seed load never demotes a higher version.
cmd_checks() {
  local usage_line="usage: checks load --file PATH"
  local file="" flag value image digest object
  set -- ${REST[@]+"${REST[@]}"}
  [ $# -ge 1 ] || die "$usage_line"
  [ "$1" = "load" ] || die "unknown checks action '$1' (load)"
  shift
  [ $# -ge 1 ] || die "$usage_line"
  while [ $# -gt 0 ]; do
    case "$1" in
      --*=*) flag="${1%%=*}" value="${1#*=}"; shift ;;
      --*) [ $# -ge 2 ] || die "$usage_line"; flag="$1" value="$2"; shift 2 ;;
      *) die "$usage_line" ;;
    esac
    [ -n "$value" ] || die "checks load: $flag needs a value"
    case "$flag" in
      --file) [ -z "$file" ] || die "checks load: pass --file once"; file="$value" ;;
      *) die "checks load: unknown flag $flag ($usage_line)" ;;
    esac
  done
  [ -n "$file" ] || die "$usage_line"
  # prod loads with the code prod runs: HEAD's image may not exist yet, or be newer than prod's schema
  [ "$ENV_NAME" != "prod" ] || [ -n "$SHA" ] ||
    die "checks load: prod needs --sha <the sha prod runs> (HEAD's image is not what prod runs)"
  { [ -f "$file" ] && [ -r "$file" ]; } || die "checks load: no such file: $file"
  python3 -c 'import json, sys; json.load(open(sys.argv[1], encoding="utf-8"))' "$file" 2>/dev/null ||
    die "checks load: $file is not a JSON file"
  digest="$(openssl dgst -sha256 -r <"$file" | cut -c1-16)"
  object="checks-$digest.json"
  image="$(image_ref)"
  say "checks load: image $image (sha $(git_sha)), object $object"
  ensure_bucket "$CHECKS_BUCKET"
  retry gc storage buckets add-iam-policy-binding "gs://$CHECKS_BUCKET" \
    --member="serviceAccount:$(sa_email "$SA_OPS")" --role=roles/storage.objectViewer --format=none
  gc storage cp "$file" "gs://$CHECKS_BUCKET/$object"
  # the volume flags replace, never stack: a redeploy of the job clears the last run's mount first
  gc run jobs deploy "$CHECKS_JOB" --image="$image" --region="$REGION" \
    --service-account="$(sa_email "$SA_OPS")" --set-cloudsql-instances="$CONN" \
    --set-env-vars="APP_ENV=$APP_ENV,APP_ROLE=shell,LOG_FORMAT=json" \
    --set-secrets="$(secret_refs "$OPS_SECRETS")" \
    --clear-volumes --clear-volume-mounts \
    --add-volume="name=checks,type=cloud-storage,bucket=$CHECKS_BUCKET,readonly=true" \
    --add-volume-mount="volume=checks,mount-path=$CHECKS_MOUNT" \
    --args="^|^-m|app.cli|checks|load|--file=$CHECKS_MOUNT/$object" \
    --tasks=1 --max-retries=0 --task-timeout=300s --cpu=1 --memory=512Mi --labels="$LABELS"
  say "checks load: if the first run fails at the checks volume mount, the new objectViewer grant is still propagating; rerun the same command (same object, the load is idempotent)"
  run_job "$CHECKS_JOB"
  say "checks load done ($object). Its log line reads checks load: ok (N inserted, M unchanged, P promoted):"
  job_logs_hint "$CHECKS_JOB"
}

# ---- Sentry alert rules (ops readiness) ----
# The issue alert rules of sentry_rules.py, applied with the Sentry API (DEPLOY-GCP.md "Sentry
# alert rules"). The token (scopes alerts:read, alerts:write) lives in the SENTRY_ALERTS_TOKEN
# secret, which no deployed process reads: it goes from `gcloud secrets versions access` straight
# into the helper's stdin, never argv, a file or the output. --dry-run prints the rules and
# contacts neither Google Cloud nor Sentry.
SENTRY_TOKEN_SECRET="SENTRY_ALERTS_TOKEN"
cmd_sentry_alerts() {
  [ ${#REST[@]} -eq 0 ] || usage
  local name missing="" value
  for name in SENTRY_ORG SENTRY_PROJECT SENTRY_API_URL; do
    eval "value=\"\${$name-}\""
    [ -n "$value" ] || missing="$missing $name"
  done
  [ -z "$missing" ] ||
    die "sentry-alerts: set$missing in scripts/deploy/gcp/$ENV_NAME.env (DEPLOY-GCP.md \"Sentry alert rules\")"
  local args=(--org "$SENTRY_ORG" --project "$SENTRY_PROJECT" --api-url "$SENTRY_API_URL" --environment "$APP_ENV")
  if [ -n "${SENTRY_SLACK_WORKSPACE-}" ] || [ -n "${SENTRY_SLACK_CHANNEL-}" ]; then
    args+=(--slack-workspace "${SENTRY_SLACK_WORKSPACE-}" --slack-channel "${SENTRY_SLACK_CHANNEL-}")
  fi
  # The helper checks every value and prints the rules; it contacts nothing in this mode.
  py "$HERE/sentry_rules.py" "${args[@]}" --dry-run || die "sentry-alerts: bad Sentry settings in scripts/deploy/gcp/$ENV_NAME.env"
  ensure_secret "$SENTRY_TOKEN_SECRET"
  pipe_note "gcloud secrets versions access latest --secret=$SENTRY_TOKEN_SECRET --project=$PROJECT | sentry_rules.py ${args[*]} --token-stdin"
  [ "$DRY_RUN" -eq 0 ] || return 0
  if ! secret_has_version "$SENTRY_TOKEN_SECRET"; then
    say "secret $SENTRY_TOKEN_SECRET has no value. Make a Sentry token with alerts:read and alerts:write, then add it in your own terminal (the value is never echoed):"
    printf "  bash -c 'read -rsp \"%s: \" v; echo; printf %%s \"\$v\" | gcloud secrets versions add %s --data-file=- --project=%s'\n" \
      "$SENTRY_TOKEN_SECRET" "$SENTRY_TOKEN_SECRET" "$PROJECT"
    die "sentry-alerts: stopped until $SENTRY_TOKEN_SECRET has a value"
  fi
  gcloud secrets versions access latest --secret="$SENTRY_TOKEN_SECRET" --project="$PROJECT" --quiet |
    py "$HERE/sentry_rules.py" "${args[@]}" --token-stdin ||
    die "sentry-alerts: stopped (the reading of $SENTRY_TOKEN_SECRET or the Sentry API failed, above); no rule after the failed one was changed"
  say "sentry-alerts: the kuinn rules are in place"
}

# ---- edge (DPP-2) ----
# The API edge (ADR-0022; docs/runbooks/EDGE-CUTOVER.md): a global external Application Load
# Balancer for EDGE_DOMAIN with a Google-managed certificate and an SSL policy MODERN / TLS 1.2,
# two serverless NEGs to the api service (the service, and its `candidate` tag), and the Cloud
# Armor policy whose rules come from armor-rules.yaml. Prod only: staging has no EDGE_DOMAIN.
EDGE_LOCKED="internal-and-cloud-load-balancing"
CANDIDATE_HEADER_NAME="x-aimos-candidate"
EDGE_POLICY="kuinn-api-waf"
EDGE_IP="aimos-api-edge-ip"
EDGE_NEG="aimos-api-edge-neg"
EDGE_CANDIDATE_NEG="aimos-api-edge-candidate-neg"
EDGE_BE="aimos-api-edge-be"
EDGE_CANDIDATE_BE="aimos-api-edge-candidate-be"
EDGE_MAP="aimos-api-edge-map"
EDGE_SSL="aimos-api-edge-ssl"
EDGE_CERT="aimos-api-edge-cert"
EDGE_PROXY="aimos-api-edge-proxy"
EDGE_RULE="aimos-api-edge-https"
EDGE_RULES="$HERE/armor-rules.yaml"
EDGE_UPTIME="aimos-edge-readyz"
EDGE_CHANNEL="aimos-edge-alerts"
EDGE_SINK="edge-security"
EDGE_LOG_BUCKET="security-logs"
APP_SECURITY_SINK="app-security"
EDGE_DENY_ALERT="${EDGE_DENY_ALERT:-50}"
EDGE_429_ALERT=100
EDGE_5XX_RATIO=0.05

# The helper armor_rules.py needs PyYAML: the repo's locked environment, or DEPLOY_PYTHON.
py() {
  if [ -n "${DEPLOY_PYTHON:-}" ]; then
    "$DEPLOY_PYTHON" "$@"
  else
    uv run --frozen --project "$ROOT" python "$@"
  fi
}

check_ingress() {
  case "$INGRESS" in
    all) ;;
    "$EDGE_LOCKED")
      [ -n "$EDGE_DOMAIN" ] ||
        die "INGRESS=$EDGE_LOCKED needs EDGE_DOMAIN (scripts/deploy/gcp/$ENV_NAME.env)"
      [ "$API_PUBLIC_URL" = "https://$EDGE_DOMAIN" ] ||
        die "locked ingress needs API_PUBLIC_URL=https://$EDGE_DOMAIN; run.app is refused"
      ;;
    *) die "INGRESS must be all or $EDGE_LOCKED, not '$INGRESS' (scripts/deploy/gcp/$ENV_NAME.env)" ;;
  esac
}

# The live api service as JSON; empty only when it does not exist (and on a dry run). Any other
# describe failure (auth, permission, network, quota) stops: the live-state guard and the lock's
# tag inventory must not read an unreadable service as "no service".
service_json() {
  local out
  show gcloud run services describe "$API_SERVICE" --region="$REGION" --format=json --project="$PROJECT" >&2
  [ "$DRY_RUN" -eq 0 ] || return 0
  if out="$(gcloud run services describe "$API_SERVICE" --region="$REGION" --format=json \
    --project="$PROJECT" --quiet 2>"$WORK/describe.err")"; then
    printf '%s' "$out"
    return 0
  fi
  if grep -qiE 'NOT_FOUND|Cannot find service' "$WORK/describe.err"; then
    return 0
  fi
  sed 's/^/    /' "$WORK/describe.err" >&2
  die "cannot read the live service $API_SERVICE (the error above is not NOT_FOUND); stopping"
}

# The candidate route's header value, read back from the live URL map: the 32-hex-digit random
# value `edge setup` wrote. Dies when the map is unreadable or predates the random value.
candidate_value() {
  local json value
  if [ "$DRY_RUN" -eq 1 ]; then
    printf '<candidate-value>'
    return 0
  fi
  json="$(gq compute url-maps describe "$EDGE_MAP" --global --format=json)" ||
    die "cannot read the URL map $EDGE_MAP for the candidate route; run edge setup"
  value="$(printf '%s' "$json" | python3 -c '
import json, sys
doc = json.load(sys.stdin)
for matcher in doc.get("pathMatchers") or []:
    for route in matcher.get("routeRules") or []:
        for rule in route.get("matchRules") or []:
            for header in rule.get("headerMatches") or []:
                if header.get("headerName") == sys.argv[1] and header.get("exactMatch"):
                    print(header["exactMatch"])
                    sys.exit(0)' "$CANDIDATE_HEADER_NAME")" || value=""
  case "$value" in
    "" | *[!0-9a-f]*) value="" ;;
  esac
  [ "${#value}" -eq 32 ] ||
    die "the URL map $EDGE_MAP has no random candidate route value; rerun scripts/deploy/gcp/deploy.sh $ENV_NAME edge setup"
  printf '%s' "$value"
}

# Remove the `candidate` tag (best effort, reported): its revision is either about to take all
# traffic or failed its smoke, and neither must stay reachable through the candidate backend.
candidate_close() {
  CANDIDATE_ARMED=0
  gc run services update-traffic "$API_SERVICE" --region="$REGION" --remove-tags=candidate ||
    say "WARNING: the candidate tag is still set; remove it: gcloud run services update-traffic $API_SERVICE --region=$REGION --remove-tags=candidate --project=$PROJECT"
}

# URL: refuse a deploy that would reopen run.app around the WAF or change the live JWT issuer.
live_guard() {
  local want="${JWT_ISSUER:-$1}" json live live_ingress live_issuer
  json="$(service_json)" || exit 1
  if [ -z "$json" ]; then
    say "live-state guard: skipped (no live service to compare$([ "$DRY_RUN" -eq 0 ] || printf '; dry run'))"
    return 0
  fi
  live="$(printf '%s' "$json" | python3 -c '
import json, sys
doc = json.load(sys.stdin)
ingress = doc.get("metadata", {}).get("annotations", {}).get("run.googleapis.com/ingress", "")
issuer = ""
for container in doc.get("spec", {}).get("template", {}).get("spec", {}).get("containers", []):
    for item in container.get("env") or []:
        if item.get("name") == "JWT_ISSUER":
            issuer = item.get("value", "")
print(ingress + "\t" + issuer)')"
  live_ingress="${live%%	*}"
  live_issuer="${live#*	}"
  if [ "$live_ingress" = "$EDGE_LOCKED" ] && [ "$INGRESS" = "all" ] && [ "${DEPLOY_ALLOW_UNLOCK:-}" != "1" ]; then
    die "live ingress is locked; run edge unlock-ingress first, or this deploy reopens run.app around the WAF (DEPLOY_ALLOW_UNLOCK=1 overrides)"
  fi
  # Locking belongs to edge lock-ingress: it checks the SPA moved, probes run.app and every tag URL
  # and unlocks again on failure. A plain deploy must not lock a live service around those checks.
  if [ "$INGRESS" = "$EDGE_LOCKED" ] && [ "${live_ingress:-all}" != "$EDGE_LOCKED" ] && [ "${DEPLOY_ALLOW_LOCK:-}" != "1" ]; then
    die "live ingress is ${live_ingress:-all} but INGRESS=$EDGE_LOCKED: run edge lock-ingress first, or this deploy locks run.app without its checks (DEPLOY_ALLOW_LOCK=1 overrides)"
  fi
  if [ -n "$live_issuer" ] && [ "$live_issuer" != "$want" ] && [ "${DEPLOY_ALLOW_ISSUER_CHANGE:-}" != "1" ]; then
    die "this deploy changes JWT_ISSUER from $live_issuer to $want and signs every user out: pin JWT_ISSUER=$live_issuer in scripts/deploy/gcp/$ENV_NAME.env (DEPLOY_ALLOW_ISSUER_CHANGE=1 overrides)"
  fi
  say "live-state guard: OK (ingress ${live_ingress:-unknown}, issuer unchanged)"
}

# NAME NEG: a logged EXTERNAL_MANAGED backend service with the NEG and the Armor policy.
edge_backend() {
  local name="$1" neg="$2" groups
  gq compute backend-services describe "$name" --global --format='value(name)' >/dev/null ||
    gc compute backend-services create "$name" --global --load-balancing-scheme=EXTERNAL_MANAGED \
      --enable-logging --logging-sample-rate=1
  groups="$(gq compute backend-services describe "$name" --global --format='value(backends[].group)' || true)"
  if ! printf '%s\n' "$groups" | tr ';' '\n' | grep -q "/networkEndpointGroups/$neg\$"; then
    gc compute backend-services add-backend "$name" --global --network-endpoint-group="$neg" \
      --network-endpoint-group-region="$REGION"
  fi
  gc compute backend-services update "$name" --global --security-policy="$EDGE_POLICY" \
    --enable-logging --logging-sample-rate=1
}

# FILE VALUE: the URL map. Route rules live only inside a path matcher a host rule points to. Only
# the header `x-aimos-candidate: VALUE` goes to the candidate backend, everything else to the main
# one. VALUE is random and never printed (ADR-0022): a deploy reads it back from the URL map.
edge_url_map() {
  local be="projects/$PROJECT/global/backendServices"
  cat >"$1" <<YAML
name: $EDGE_MAP
defaultService: $be/$EDGE_BE
hostRules:
- hosts: ['*']
  pathMatcher: edge
pathMatchers:
- name: edge
  defaultService: $be/$EDGE_BE
  routeRules:
  - priority: 1
    matchRules:
    - prefixMatch: /
      headerMatches:
      - headerName: $CANDIDATE_HEADER_NAME
        exactMatch: '$2'
    service: $be/$EDGE_CANDIDATE_BE
YAML
  say "url map $1 (candidate value redacted):"
  sed -e "s/'$2'/'<redacted>'/" -e 's/^/    /' "$1"
}

edge_setup() {
  local neg ip value
  # shellcheck disable=SC2086
  gc services enable $EDGE_APIS
  gq compute addresses describe "$EDGE_IP" --global --format='value(address)' >/dev/null ||
    gc compute addresses create "$EDGE_IP" --global --ip-version=IPV4 --network-tier=PREMIUM
  gq compute network-endpoint-groups describe "$EDGE_NEG" --region="$REGION" --format='value(name)' >/dev/null ||
    gc compute network-endpoint-groups create "$EDGE_NEG" --region="$REGION" \
      --network-endpoint-type=serverless --cloud-run-service="$API_SERVICE"
  gq compute network-endpoint-groups describe "$EDGE_CANDIDATE_NEG" --region="$REGION" --format='value(name)' >/dev/null ||
    gc compute network-endpoint-groups create "$EDGE_CANDIDATE_NEG" --region="$REGION" \
      --network-endpoint-type=serverless --cloud-run-service="$API_SERVICE" --cloud-run-tag=candidate
  gq compute security-policies describe "$EDGE_POLICY" --format='value(name)' >/dev/null ||
    gc compute security-policies create "$EDGE_POLICY" --type=CLOUD_ARMOR \
      --description="API edge WAF (armor-rules.yaml)"
  gc compute security-policies update "$EDGE_POLICY" --json-parsing=STANDARD --log-level=NORMAL \
    --enable-layer7-ddos-defense
  for neg in "$EDGE_BE:$EDGE_NEG" "$EDGE_CANDIDATE_BE:$EDGE_CANDIDATE_NEG"; do
    edge_backend "${neg%%:*}" "${neg#*:}"
  done
  # A fresh random candidate route value on every run (rerun edge setup to rotate it).
  value="$(od -An -tx1 -N16 /dev/urandom | tr -d ' \n')"
  [ "${#value}" -eq 32 ] || die "cannot read 16 random bytes for the candidate route"
  edge_url_map "$WORK/url-map.yaml" "$value"
  gc compute url-maps import "$EDGE_MAP" --global --source="$WORK/url-map.yaml"
  if gq compute ssl-policies describe "$EDGE_SSL" --global --format='value(name)' >/dev/null; then
    gc compute ssl-policies update "$EDGE_SSL" --global --profile=MODERN --min-tls-version=1.2
  else
    gc compute ssl-policies create "$EDGE_SSL" --global --profile=MODERN --min-tls-version=1.2
  fi
  gq compute ssl-certificates describe "$EDGE_CERT" --global --format='value(name)' >/dev/null ||
    gc compute ssl-certificates create "$EDGE_CERT" --global --domains="$EDGE_DOMAIN"
  if gq compute target-https-proxies describe "$EDGE_PROXY" --global --format='value(name)' >/dev/null; then
    gc compute target-https-proxies update "$EDGE_PROXY" --global --ssl-policy="$EDGE_SSL"
  else
    gc compute target-https-proxies create "$EDGE_PROXY" --global --url-map="$EDGE_MAP" \
      --ssl-certificates="$EDGE_CERT" --ssl-policy="$EDGE_SSL"
  fi
  gq compute forwarding-rules describe "$EDGE_RULE" --global --format='value(name)' >/dev/null ||
    gc compute forwarding-rules create "$EDGE_RULE" --global --load-balancing-scheme=EXTERNAL_MANAGED \
      --network-tier=PREMIUM --address="$EDGE_IP" --target-https-proxy="$EDGE_PROXY" --ports=443
  ip="$(gq compute addresses describe "$EDGE_IP" --global --format='value(address)' || true)"
  say "point an A record for $EDGE_DOMAIN at ${ip:-<IP>}; the name carries only that A record, and any"
  say "CAA record on the apex must allow pki.goog or letsencrypt.org (Google-managed certificate)."
  say "next: scripts/deploy/gcp/deploy.sh $ENV_NAME edge rules (every rule in preview)"
}

# MODE (rules | enforce): converge kuinn-api-waf to armor-rules.yaml rule by rule, then check it.
edge_rules() {
  local mode="$1" rc=0 line
  py "$HERE/armor_rules.py" check "$EDGE_RULES" --enforce "$EDGE_ENFORCE" ||
    die "rules: armor-rules.yaml or EDGE_ENFORCE='$EDGE_ENFORCE' is invalid (see above)"
  if [ "$mode" = "enforce" ]; then
    py "$HERE/armor_rules.py" summary "$EDGE_RULES" --enforce "$EDGE_ENFORCE"
  fi
  if gq compute security-policies export "$EDGE_POLICY" --file-name="$WORK/live.json" \
    --file-format=json >/dev/null; then
    py "$HERE/armor_rules.py" plan "$EDGE_RULES" --enforce "$EDGE_ENFORCE" \
      --live "$WORK/live.json" --out "$WORK/argv.txt" || rc=$?
  elif [ "$DRY_RUN" -eq 1 ]; then
    say "rules: dry run, planned from an empty policy"
    py "$HERE/armor_rules.py" plan "$EDGE_RULES" --enforce "$EDGE_ENFORCE" \
      --out "$WORK/argv.txt" || rc=$?
  else
    die "rules: cannot export $EDGE_POLICY; run scripts/deploy/gcp/deploy.sh $ENV_NAME edge setup first"
  fi
  if [ "$rc" -eq 3 ]; then
    say "rules: $EDGE_POLICY already matches armor-rules.yaml"
    return 0
  fi
  [ "$rc" -eq 0 ] || die "rules: the plan failed (exit $rc)"
  while IFS= read -r line <&3; do
    # One shell-quoted argv per line, written by armor_rules.py (shlex.join).
    eval "set -- $line"
    gc "$@" || die "rules: partial apply at priority $5; rerun edge rules to converge"
  done 3<"$WORK/argv.txt"
  if [ "$DRY_RUN" -eq 1 ]; then
    say "rules: dry run, nothing was changed"
    return 0
  fi
  gq compute security-policies export "$EDGE_POLICY" --file-name="$WORK/after.json" \
    --file-format=json >/dev/null || die "rules: cannot export $EDGE_POLICY after the apply"
  py "$HERE/armor_rules.py" verify "$EDGE_RULES" --enforce "$EDGE_ENFORCE" --live "$WORK/after.json" ||
    die "rules: $EDGE_POLICY does not match armor-rules.yaml after the apply (priorities above); rerun edge $mode"
  say "rules: $EDGE_POLICY matches armor-rules.yaml (enforced: ${EDGE_ENFORCE:-none})"
}

# The prod SPA origins (ALLOWED_ORIGINS), one per line.
spa_origins() { printf '%s\n' "$ALLOWED_ORIGINS" | tr ',' '\n' | sed 's/^ *//; s/ *$//' | grep -v '^$' || true; }

# ORIGIN: the edge /readyz answers that origin with postgres ok and its CORS grant; a grace
# rewrite on the origin that still answers JSON answers postgres ok too. Sets LOCK_FAIL.
spa_readyz() {
  local origin="$1" body
  show curl -sS -D "$WORK/edge-h" -H "Origin: $origin" "https://$EDGE_DOMAIN/readyz"
  show curl -sS -D "$WORK/spa-h" "$origin/readyz"
  [ "$DRY_RUN" -eq 0 ] || return 0
  : >"$WORK/edge-h"
  body="$(curl -sS --max-time 30 -D "$WORK/edge-h" -H "Origin: $origin" "https://$EDGE_DOMAIN/readyz" || true)"
  case "$body" in
    *'"postgres":"ok"'*) ;;
    *) LOCK_FAIL="$origin: https://$EDGE_DOMAIN/readyz did not answer postgres ok"; return 1 ;;
  esac
  if ! tr -d '\r' <"$WORK/edge-h" | grep -qixF "access-control-allow-origin: $origin"; then
    LOCK_FAIL="$origin: https://$EDGE_DOMAIN/readyz sent no Access-Control-Allow-Origin for it"
    return 1
  fi
  : >"$WORK/spa-h"
  body="$(curl -sS --max-time 30 -D "$WORK/spa-h" "$origin/readyz" || true)"
  if tr -d '\r' <"$WORK/spa-h" | grep -qi '^content-type: *application/json'; then
    case "$body" in
      *'"postgres":"ok"'*) ;;
      *) LOCK_FAIL="$origin: the grace rewrite $origin/readyz did not answer postgres ok"; return 1 ;;
    esac
  fi
}

# Every SPA origin serves a bundle built for the edge and a CSP that allows it. Sets LOCK_FAIL.
spa_moved() {
  local origin page bundle csp code
  for origin in $(spa_origins); do
    show curl -sS -D "$WORK/spa-h" "$origin/"
    if [ "$DRY_RUN" -eq 0 ]; then
      : >"$WORK/spa-h"
      page="$(curl -sS --max-time 30 -D "$WORK/spa-h" "$origin/" || true)"
      bundle="$(printf '%s' "$page" | grep -o '/assets/[A-Za-z0-9._-]*\.js' | head -n 1 || true)"
      [ -n "$bundle" ] || { LOCK_FAIL="$origin: no /assets/*.js bundle in $origin/"; return 1; }
      csp="$(tr -d '\r' <"$WORK/spa-h" | grep -i '^content-security-policy:' | head -n 1 |
        sed 's/^[^:]*://' | tr ';' '\n' | grep -i '^ *connect-src ' || true)"
      case " $csp " in
        *" https://$EDGE_DOMAIN "* | *" https://$EDGE_DOMAIN/ "*) ;;
        *) LOCK_FAIL="$origin: the Content-Security-Policy connect-src lacks https://$EDGE_DOMAIN"; return 1 ;;
      esac
      code="$(curl -sS --max-time 30 "$origin$bundle" || true)"
      case "$code" in
        *"https://$EDGE_DOMAIN"*) ;;
        *) LOCK_FAIL="$origin: the bundle $bundle does not call https://$EDGE_DOMAIN (VITE_API_ORIGIN)"; return 1 ;;
      esac
    fi
    spa_readyz "$origin" || return 1
  done
}

# URL...: each answers /api/v1/auth/me with the front end's ingress refusal, 403 or 404. A 401
# (the API), a network failure (000), an empty URL or anything else is not proof: LOCK_FAIL.
refused_direct() {
  local url code n
  for url in "$@"; do
    [ -n "$url" ] || { LOCK_FAIL="the service has no run.app URL to probe"; return 1; }
    n=0
    while :; do
      code="$(curl -sS --max-time 30 -o /dev/null -w '%{http_code}' "$url/api/v1/auth/me" || true)"
      case "$code" in 403 | 404) break ;; esac
      n=$((n + 1))
      if [ "$n" -ge "$SMOKE_TRIES" ]; then
        if [ "$code" = "401" ]; then
          LOCK_FAIL="$url still answers the API directly"
        else
          LOCK_FAIL="$url answered '${code:-nothing}', not the ingress refusal (403/404)"
        fi
        return 1
      fi
      sleep "$SMOKE_SLEEP"
    done
  done
}

edge_lock() {
  local json inventory stale="" urls="" direct tag url origin
  [ "$INGRESS" = "$EDGE_LOCKED" ] ||
    die "set INGRESS=$EDGE_LOCKED in scripts/deploy/gcp/$ENV_NAME.env first, or the next deploy unlocks it"
  check_ingress
  smoke "https://$EDGE_DOMAIN" || die "lock refused: the load balancer smoke failed for https://$EDGE_DOMAIN"
  LOCK_FAIL=""
  spa_moved || die "lock refused: $LOCK_FAIL"
  json="$(service_json)" || exit 1
  if [ -n "$json" ]; then
    inventory="$(printf '%s' "$json" | python3 -c '
import json, sys
doc = json.load(sys.stdin)
print("url\t" + doc.get("status", {}).get("url", ""))
for item in doc.get("status", {}).get("traffic", []):
    if item.get("tag"):
        print(item["tag"] + "\t" + item.get("url", ""))')"
    direct="$(printf '%s\n' "$inventory" | sed -n 's/^url	//p')"
    while IFS='	' read -r tag url; do
      case "$tag" in
        url | "") ;;
        sha-*) stale="${stale:+$stale,}$tag" ;;
        *) urls="$urls $url" ;;
      esac
    done <<EOF
$inventory
EOF
  elif [ "$DRY_RUN" -eq 0 ]; then
    die "lock refused: no service $API_SERVICE in $PROJECT"
  fi
  [ -z "$stale" ] || gc run services update-traffic "$API_SERVICE" --region="$REGION" --remove-tags="$stale"
  gc run services update "$API_SERVICE" --region="$REGION" --ingress="$EDGE_LOCKED"
  if [ "$DRY_RUN" -eq 1 ]; then
    say "lock: dry run; a real run then probes run.app and every tag URL and rechecks /readyz"
    return 0
  fi
  # shellcheck disable=SC2086
  if refused_direct "$direct" $urls; then
    for origin in $(spa_origins); do
      spa_readyz "$origin" || break
    done
  fi
  if [ -n "$LOCK_FAIL" ]; then
    gc run services update "$API_SERVICE" --region="$REGION" --ingress=all
    die "lock rolled back: $LOCK_FAIL; INGRESS is still locked in scripts/deploy/gcp/$ENV_NAME.env, set it back to all"
  fi
  say "lock: $API_SERVICE takes traffic only through the load balancer; run.app and tag URLs are refused"
}

edge_unlock() {
  gc run services update "$API_SERVICE" --region="$REGION" --ingress=all
  say "unlocked: set INGRESS=all in scripts/deploy/gcp/$ENV_NAME.env too"
}

# DISPLAY_NAME: the alert policy's resource name, or empty.
policy_name() {
  gq monitoring policies list --filter="displayName=\"$1\"" --format='value(name)' || true
}

# Process env, not env-file keys: the ops alert thresholds (fractions, a percent, a count).
SQL_CPU_ALERT="${SQL_CPU_ALERT:-0.8}"
SQL_DISK_ALERT="${SQL_DISK_ALERT:-0.85}"
SQL_CONN_ALERT_PCT="${SQL_CONN_ALERT_PCT:-80}"
API_5XX_ALERT="${API_5XX_ALERT:-10}"

# FILE: the policy's display name.
policy_display_name() {
  python3 -c 'import json,sys; print(json.load(open(sys.argv[1]))["displayName"])' "$1"
}

# FILE: describe before create. The file is first stamped with userLabels.kuinn_spec, a short hash
# of everything else in it (conditions, thresholds, channels). No policy of that display name:
# create it. One already there: update it in place when its stamp differs from FILE's (a threshold,
# a filter or a channel changed, or a policy made before the stamp), else leave it.
apply_policy() {
  local file="$1" existing have want
  want="$(python3 - "$file" <<'EOF'
import hashlib, json, sys
path = sys.argv[1]
with open(path, encoding="utf-8") as handle:
    doc = json.load(handle)
doc.pop("userLabels", None)
key = dict(doc, notificationChannels=sorted(doc["notificationChannels"]))
stamp = hashlib.sha256(json.dumps(key, sort_keys=True).encode()).hexdigest()[:16]
doc["userLabels"] = {"kuinn_spec": stamp}
with open(path, "w", encoding="utf-8") as handle:
    json.dump(doc, handle, indent=2)
    handle.write("\n")
print(stamp)
EOF
)"
  say "policy $file:"
  sed 's/^/    /' "$file"
  existing="$(policy_name "$(policy_display_name "$file")" | head -n 1)"
  if [ -z "$existing" ]; then
    gc monitoring policies create --policy-from-file="$file"
    return 0
  fi
  have="$(gq monitoring policies describe "$existing" --format='value(userLabels.kuinn_spec)' || true)"
  [ "$have" = "$want" ] || gc monitoring policies update "$existing" --policy-from-file="$file"
}

# monitoring.googleapis.com, enabled once when absent (`setup` enables it only on the load
# balancer path, so the Cloudflare edge never pulls in compute and its default VPC).
ensure_monitoring_api() {
  local on
  on="$(gq services list --enabled --filter='config.name=monitoring.googleapis.com' --format='value(config.name)' || true)"
  [ -n "$on" ] || gc services enable monitoring.googleapis.com
}

# The Slack channel named ALERT_SLACK_CHANNEL, found (never created: Slack needs Google's app
# authorised in the console). Prints its resource name, or nothing when ALERT_SLACK_CHANNEL is
# blank. Dies when it is set but no single Slack channel has that name.
slack_channel() {
  local found count
  [ -n "$ALERT_SLACK_CHANNEL" ] || return 0
  found="$(gq beta monitoring channels list --filter="displayName=\"$ALERT_SLACK_CHANNEL\" AND type=\"slack\"" --format='value(name)' || true)"
  if [ "$DRY_RUN" -eq 1 ]; then
    printf 'projects/%s/notificationChannels/<slack-channel-id>' "$PROJECT"
    return 0
  fi
  count="$(printf '%s' "$found" | grep -c . || true)"
  [ "$count" -ne 0 ] || die "alerts: no Slack channel named '$ALERT_SLACK_CHANNEL' in $PROJECT; make it once in the console (docs/runbooks/DEPLOY-GCP.md \"Alerts and Slack\"), or blank ALERT_SLACK_CHANNEL for email only"
  [ "$count" -eq 1 ] || die "alerts: want exactly one Slack channel named '$ALERT_SLACK_CHANNEL', found $count"
  printf '%s' "$found"
}

# V1 hardening #1 and ops readiness: the alerts that do not depend on the edge provider, to
# ALERT_EMAIL by a Cloud Monitoring email channel (plus the Slack channel ALERT_SLACK_CHANNEL
# names, when set): the uptime check of https://$EDGE_DOMAIN/readyz, the worker heartbeat (no
# `periodic.alerts_checked` line for 15 min: the worker is down or hung, and with it every app
# alert), worker restarts (more than 2 `worker.started` lines in 30 min: a crash loop), job lag
# (the worker's own `alert.queue_latency` line, so it reaches email even with no Slack), scan spend
# near its cap (`alert.scan_budget`), a missed monitor pass (`alert.monitor_pass_missed`), a keyword
# set the database refused (`keyword_set.write_failed`: that listing's next scan is paid again), every
# other alert kind (`alert.<kind>`), a send the marketplace refused (`publish.resolved`) and a step
# that waits for our team (`resolution.tasks_opened`), the last ones read from the worker and the
# api, any
# ERROR line of the daily maintenance job (a failed step or an incomplete DPP purge), Cloud SQL
# CPU, disk and connections, and the api's 5xx count. Runs for EDGE_PROVIDER=cloudflare too
# (`edge alerts`); the load balancer path adds its own after. Sets CHANNELS (comma separated) for
# the caller.
ops_alerts() {
  local channel slack uptime count file name existing current metric
  case "$ALERT_EMAIL" in
    "") die "alerts: set ALERT_EMAIL in scripts/deploy/gcp/$ENV_NAME.env (one address)" ;;
    *[,\ ]* | *@*@*) die "alerts: ALERT_EMAIL must be one address, not '$ALERT_EMAIL'" ;;
    ?*@?*.?*) ;;
    *) die "alerts: ALERT_EMAIL must be an address (x@y.z), not '$ALERT_EMAIL'" ;;
  esac
  case "$ALERT_SLACK_CHANNEL" in
    *[!A-Za-z0-9._\ -]*) die "alerts: ALERT_SLACK_CHANNEL must be a channel display name (letters, digits, space . _ -), not '$ALERT_SLACK_CHANNEL'" ;;
  esac
  case "$SQL_CPU_ALERT$SQL_DISK_ALERT" in
    *[!0-9.]*) die "alerts: SQL_CPU_ALERT and SQL_DISK_ALERT must be fractions like 0.8" ;;
  esac
  case "$SQL_CONN_ALERT_PCT$API_5XX_ALERT" in
    *[!0-9]*) die "alerts: SQL_CONN_ALERT_PCT and API_5XX_ALERT must be whole numbers" ;;
  esac
  if [ "$DRY_RUN" -eq 0 ] && ! gcloud beta monitoring channels create --help >/dev/null 2>&1; then
    die "alerts: this gcloud has no beta monitoring commands; run: gcloud components install beta"
  fi
  # Found before anything is created, so a missing Slack channel changes nothing.
  slack="$(slack_channel)" || exit 1
  ensure_monitoring_api
  # The email channel (no GA create command).
  channel="$(gq beta monitoring channels list --filter="displayName=\"$EDGE_CHANNEL\"" --format='value(name)' || true)"
  if [ -z "$channel" ]; then
    gc beta monitoring channels create --type=email --channel-labels=email_address="$ALERT_EMAIL" \
      --display-name="$EDGE_CHANNEL"
    channel="$(gq beta monitoring channels list --filter="displayName=\"$EDGE_CHANNEL\"" --format='value(name)' || true)"
  else
    # The channel exists: make it send to today's ALERT_EMAIL, not the address it was made with.
    channel="$(printf '%s\n' "$channel" | head -n 1)"
    current="$(gq beta monitoring channels describe "$channel" --format='value(labels.email_address)' || true)"
    if [ "$current" != "$ALERT_EMAIL" ]; then
      gc beta monitoring channels update "$channel" --update-channel-labels=email_address="$ALERT_EMAIL"
    fi
  fi
  [ -n "$channel" ] || [ "$DRY_RUN" -eq 0 ] || channel="projects/$PROJECT/notificationChannels/<channel-id>"
  [ -n "$channel" ] || die "alerts: cannot find the $EDGE_CHANNEL channel after creating it"
  channel="$(printf '%s\n' "$channel" | head -n 1)"
  CHANNELS="$channel${slack:+,$slack}"
  # The uptime check first: its alert policy filters on the id Google assigns, not the name.
  uptime="$(gq monitoring uptime list-configs --filter="displayName=$EDGE_UPTIME" --format='value(name.basename())' || true)"
  if [ -z "$uptime" ]; then
    gc monitoring uptime create "$EDGE_UPTIME" --resource-type=uptime-url \
      --resource-labels="host=$EDGE_DOMAIN,project_id=$PROJECT" --path=/readyz --protocol=https --period=5
    uptime="$(gq monitoring uptime list-configs --filter="displayName=$EDGE_UPTIME" --format='value(name.basename())' || true)"
  fi
  if [ "$DRY_RUN" -eq 1 ]; then
    uptime="<uptime-check-id>"
  else
    count="$(printf '%s' "$uptime" | grep -c . || true)"
    [ "$count" -eq 1 ] || die "alerts: want exactly one uptime check named $EDGE_UPTIME, found $count"
  fi
  # Logs-based metrics on the worker's own JSON lines (app/core/logging.py: `message`).
  local pool="resource.type=\"cloud_run_worker_pool\" AND resource.labels.worker_pool_name=\"$WORKER_POOL\""
  for metric in \
    "worker_alerts_checked|$pool AND jsonPayload.message=\"periodic.alerts_checked\"" \
    "worker_started|$pool AND jsonPayload.message=\"worker.started\""; do
    gq logging metrics describe "${metric%%|*}" --format='value(name)' >/dev/null ||
      gc logging metrics create "${metric%%|*}" --description="worker health (V1 hardening #1)" --log-filter="${metric#*|}"
  done
  CHANNELS="$CHANNELS" UPTIME="$uptime" JOB="$MAINT_JOB" POOL="$pool" OUT="$WORK" \
    DB="$PROJECT:$SQL_INSTANCE" API="$API_SERVICE" MAXCONN="${SQL_MAX_CONNECTIONS:-100}" \
    CPU="$SQL_CPU_ALERT" DISK="$SQL_DISK_ALERT" CONNPCT="$SQL_CONN_ALERT_PCT" R5XX="$API_5XX_ALERT" python3 -c '
import json, os
e = os.environ
def user_metric(name):
    return "metric.type=\"logging.googleapis.com/user/%s\"" % name
sql = "resource.type=\"cloudsql_database\" AND resource.labels.database_id=\"%s\"" % e["DB"]
def sql_threshold(name, metric, value, duration, reducer="REDUCE_MEAN"):
    return {"displayName": name, "conditionThreshold": {
        "filter": "metric.type=\"cloudsql.googleapis.com/database/%s\" AND %s" % (metric, sql),
        "comparison": "COMPARISON_GT", "thresholdValue": value, "duration": duration,
        "aggregations": [{"alignmentPeriod": "60s", "perSeriesAligner": "ALIGN_MEAN",
                          "crossSeriesReducer": reducer}]}}
app = "((%s) OR (resource.type=\"cloud_run_revision\" AND resource.labels.service_name=\"%s\"))" % (e["POOL"], e["API"])
connections = round(int(e["MAXCONN"]) * int(e["CONNPCT"]) / 100)
policies = {
  "uptime": ("aimos-edge uptime failing", {"displayName": "/readyz failing from 2+ regions for 5 min",
    "conditionThreshold": {
      "filter": "metric.type=\"monitoring.googleapis.com/uptime_check/check_passed\" AND resource.type=\"uptime_url\" AND metric.labels.check_id=\"%s\"" % e["UPTIME"],
      "comparison": "COMPARISON_GT", "thresholdValue": 1, "duration": "300s",
      "aggregations": [{"alignmentPeriod": "300s", "perSeriesAligner": "ALIGN_NEXT_OLDER",
                        "crossSeriesReducer": "REDUCE_COUNT_FALSE", "groupByFields": ["resource.label.*"]}]}}),
  "heartbeat": ("aimos-worker heartbeat missing", {"displayName": "no periodic.alerts_checked for 15 min",
    "conditionAbsent": {"filter": user_metric("worker_alerts_checked"), "duration": "900s",
      "aggregations": [{"alignmentPeriod": "300s", "perSeriesAligner": "ALIGN_SUM",
                        "crossSeriesReducer": "REDUCE_SUM"}]}}),
  "restarts": ("aimos-worker restarting", {"displayName": "more than 2 worker starts in 30 min",
    "conditionThreshold": {"filter": user_metric("worker_started"), "comparison": "COMPARISON_GT",
      "thresholdValue": 2, "duration": "0s",
      "aggregations": [{"alignmentPeriod": "1800s", "perSeriesAligner": "ALIGN_SUM",
                        "crossSeriesReducer": "REDUCE_SUM"}]}}),
  "joblag": ("aimos-worker job lag", {"displayName": "the worker raised alert.queue_latency (a queue is behind)",
    "conditionMatchedLog": {"filter": "%s AND jsonPayload.message=\"alert.queue_latency\"" % e["POOL"]}}),
  "scanbudget": ("aimos-worker scan budget", {"displayName": "the worker raised alert.scan_budget (scan spend near its cap)",
    "conditionMatchedLog": {"filter": "%s AND jsonPayload.message=\"alert.scan_budget\"" % e["POOL"]}}),
  "monitorpass": ("aimos-worker monitor pass missed", {"displayName": "the worker raised alert.monitor_pass_missed (no pass in 26 h)",
    "conditionMatchedLog": {"filter": "%s AND jsonPayload.message=\"alert.monitor_pass_missed\"" % e["POOL"]}}),
  "keywordset": ("aimos-worker keyword set refused", {"displayName": "the database refused a keyword set (that listing pays for its next scan again)",
    "conditionMatchedLog": {"filter": "%s AND jsonPayload.message=\"keyword_set.write_failed\"" % e["POOL"]}}),
  "sendrefused": ("aimos-app send refused", {"displayName": "a marketplace refused a listing at the send, or part of it, or the send ended in an error",
    "conditionMatchedLog": {"filter": "%s AND jsonPayload.message=\"publish.resolved\" AND jsonPayload.outcome=(\"rejected\" OR \"partially_accepted\" OR \"error\") AND jsonPayload.job_status!=\"retry\"" % app}}),
  "staffstep": ("aimos-app staff step opened", {"displayName": "a refusal Kuinn cannot settle by itself",
    "conditionMatchedLog": {"filter": "%s AND jsonPayload.message=\"resolution.tasks_opened\" AND jsonPayload.new_lanes:\"staff\"" % app}}),
  "jobfailed": ("aimos-app job failed", {"displayName": "a job failed for good (alert.job_dead_lettered)",
    "conditionMatchedLog": {"filter": "%s AND jsonPayload.message=\"alert.job_dead_lettered\"" % app}}),
  "joberrors": ("aimos-app job error rate", {"displayName": "many jobs of one kind fail (alert.job_error_rate)",
    "conditionMatchedLog": {"filter": "%s AND jsonPayload.message=\"alert.job_error_rate\"" % app}}),
  "connection": ("aimos-app marketplace connection failed", {"displayName": "a seller account could not be renewed (alert.token_refresh_failed)",
    "conditionMatchedLog": {"filter": "%s AND jsonPayload.message=\"alert.token_refresh_failed\"" % app}}),
  "airefused": ("aimos-app ai paused", {"displayName": "the AI provider refused us (alert.llm_provider_refused)",
    "conditionMatchedLog": {"filter": "%s AND jsonPayload.message=\"alert.llm_provider_refused\"" % app}}),
  "aicredit": ("aimos-app ai credit", {"displayName": "the AI credit is running out (alert.llm_credit)",
    "conditionMatchedLog": {"filter": "%s AND jsonPayload.message=\"alert.llm_credit\"" % app}}),
  "aibudget": ("aimos-app ai budget", {"displayName": "the AI spend is near a daily cap (alert.llm_budget)",
    "conditionMatchedLog": {"filter": "%s AND jsonPayload.message=\"alert.llm_budget\"" % app}}),
  "emailfailed": ("aimos-app email not sent", {"displayName": "a sign-up mail was not sent (alert.email_failed)",
    "conditionMatchedLog": {"filter": "%s AND jsonPayload.message=\"alert.email_failed\"" % app}}),
  "maintenance": ("aimos-maintenance errors", {"displayName": "an ERROR line in the daily maintenance job",
    "conditionMatchedLog": {"filter": "resource.type=\"cloud_run_job\" AND resource.labels.job_name=\"%s\" AND severity>=ERROR" % e["JOB"]}}),
  "sqlcpu": ("aimos-db cpu high", sql_threshold("Cloud SQL CPU over %s for 10 min" % e["CPU"],
             "cpu/utilization", float(e["CPU"]), "600s")),
  "sqldisk": ("aimos-db disk filling", sql_threshold("Cloud SQL disk over %s for 10 min" % e["DISK"],
              "disk/utilization", float(e["DISK"]), "600s")),
  "sqlconn": ("aimos-db connections high", sql_threshold(
              "over %d Postgres connections (%s%% of %s) for 5 min" % (connections, e["CONNPCT"], e["MAXCONN"]),
              "postgresql/num_backends", connections, "300s", "REDUCE_SUM")),
  "api5xx": ("aimos-api 5xx", {"displayName": "api 5xx over %s in 5 min" % e["R5XX"],
    "conditionThreshold": {
      "filter": "metric.type=\"run.googleapis.com/request_count\" AND resource.type=\"cloud_run_revision\" AND resource.labels.service_name=\"%s\" AND metric.labels.response_code_class=\"5xx\"" % e["API"],
      "comparison": "COMPARISON_GT", "thresholdValue": float(e["R5XX"]), "duration": "0s",
      "aggregations": [{"alignmentPeriod": "300s", "perSeriesAligner": "ALIGN_SUM",
                        "crossSeriesReducer": "REDUCE_SUM"}]}}),
}
for key, (name, condition) in policies.items():
    doc = {"displayName": name, "combiner": "OR", "enabled": True, "conditions": [condition],
           "notificationChannels": e["CHANNELS"].split(",")}
    if "conditionMatchedLog" in condition:
        doc["alertStrategy"] = {"notificationRateLimit": {"period": "3600s"}}
    with open(os.path.join(e["OUT"], "policy-%s.json" % key), "w") as handle:
        json.dump(doc, handle, indent=2)
        handle.write("\n")'
  for name in $OPS_POLICIES; do
    apply_policy "$WORK/policy-$name.json"
  done
}
OPS_POLICIES="uptime heartbeat restarts joblag scanbudget monitorpass keywordset sendrefused staffstep jobfailed joberrors connection airefused aicredit aibudget emailfailed maintenance sqlcpu sqldisk sqlconn api5xx"

edge_alerts() {
  local file name existing metric
  ops_alerts
  # Logs-based metrics.
  for metric in \
    "edge_armor_deny|resource.type=\"http_load_balancer\" AND jsonPayload.enforcedSecurityPolicy.outcome=\"DENY\"" \
    "edge_rate_429|resource.type=\"http_load_balancer\" AND httpRequest.status=429"; do
    gq logging metrics describe "${metric%%|*}" --format='value(name)' >/dev/null ||
      gc logging metrics create "${metric%%|*}" --description="API edge (DPP-2)" --log-filter="${metric#*|}"
  done
  CHANNELS="$CHANNELS" DENY="$EDGE_DENY_ALERT" R429="$EDGE_429_ALERT" \
    RATIO="$EDGE_5XX_RATIO" RULE="$EDGE_RULE" OUT="$WORK" python3 -c '
import json, os
e = os.environ
def threshold(name, flt, value, denominator=None):
    cond = {"filter": flt, "comparison": "COMPARISON_GT", "thresholdValue": value, "duration": "0s",
            "aggregations": [{"alignmentPeriod": "300s", "perSeriesAligner": "ALIGN_SUM",
                              "crossSeriesReducer": "REDUCE_SUM"}]}
    if denominator:
        cond["denominatorFilter"] = denominator
        cond["denominatorAggregations"] = cond["aggregations"]
    return {"displayName": name, "conditionThreshold": cond}
lb = "metric.type=\"loadbalancing.googleapis.com/https/request_count\" AND resource.type=\"https_lb_rule\" AND resource.labels.forwarding_rule_name=\"%s\"" % e["RULE"]
policies = {
  "deny": ("aimos-edge armor deny spike", threshold("Armor denies over %s in 5 min" % e["DENY"],
           "metric.type=\"logging.googleapis.com/user/edge_armor_deny\"", float(e["DENY"]))),
  "429": ("aimos-edge 429 spike", threshold("429s over %s in 5 min" % e["R429"],
          "metric.type=\"logging.googleapis.com/user/edge_rate_429\"", float(e["R429"]))),
  "5xx": ("aimos-edge lb 5xx", threshold("5xx over %s of requests in 5 min" % e["RATIO"],
          lb + " AND metric.labels.response_code_class=500", float(e["RATIO"]), lb)),
  "ddos": ("aimos-edge adaptive protection", {"displayName": "Adaptive Protection attack alert",
    "conditionMatchedLog": {"filter": "resource.type=\"network_security_policy\" AND logName:\"networksecurity.googleapis.com%2Fdos_attack\""}}),
}
for key, (name, condition) in policies.items():
    doc = {"displayName": name, "combiner": "OR", "enabled": True, "conditions": [condition],
           "notificationChannels": e["CHANNELS"].split(",")}
    if "conditionMatchedLog" in condition:
        doc["alertStrategy"] = {"notificationRateLimit": {"period": "300s"}}
    with open(os.path.join(e["OUT"], "policy-%s.json" % key), "w") as handle:
        json.dump(doc, handle, indent=2)
        handle.write("\n")'
  for name in deny 429 5xx ddos; do
    file="$WORK/policy-$name.json"
    apply_policy "$file"
  done
  # The 400-day security bucket and its sink. OAuth callback URLs carry code/state: never sunk.
  ensure_security_bucket
  local filter dest
  filter='(resource.type="http_load_balancer" AND (jsonPayload.enforcedSecurityPolicy.outcome="DENY" OR jsonPayload.previewSecurityPolicy.outcome="DENY" OR (httpRequest.requestUrl=~"/api/v1/(auth|signup)" AND httpRequest.status>=400)) AND NOT httpRequest.requestUrl:"/callback") OR (resource.type="network_security_policy" AND logName:"networksecurity.googleapis.com%2Fdos_attack")'
  dest="logging.googleapis.com/projects/$PROJECT/locations/global/buckets/$EDGE_LOG_BUCKET"
  if gq logging sinks describe "$EDGE_SINK" --format='value(name)' >/dev/null; then
    gc logging sinks update "$EDGE_SINK" "$dest" --log-filter="$filter"
  else
    gc logging sinks create "$EDGE_SINK" "$dest" --log-filter="$filter"
  fi
  existing="$(gq logging sinks describe _Default --format='value(exclusions[].name)' || true)"
  case ";$existing;" in
    *";edge-callback-urls;"*) ;;
    *) gc logging sinks update _Default \
      --add-exclusion='name=edge-callback-urls,filter=resource.type="http_load_balancer" AND httpRequest.requestUrl:"/callback"' ;;
  esac
  say "alerts: metrics, channels, uptime check, 25 policies, $EDGE_LOG_BUCKET (400 days) and its sink are in place"
}

edge_status() {
  local export left code
  gq compute addresses describe "$EDGE_IP" --global --format='value(address)' || true
  gq compute ssl-certificates describe "$EDGE_CERT" --global \
    --format='value(managed.status,managed.domainStatus)' || true
  gq run services describe "$API_SERVICE" --region="$REGION" \
    --format='value(metadata.annotations."run.googleapis.com/ingress")' || true
  gq compute security-policies describe "$EDGE_POLICY" \
    --format='table(rules[].priority,rules[].preview,rules[].action)' || true
  if export="$(gq compute security-policies export "$EDGE_POLICY" --file-name=/dev/stdout --file-format=yaml)"; then
    say "policy export (DPP 1.1.3 evidence):"
    printf '%s\n' "$export" | sed 's/^/    /'
    left="$(printf '%s\n' "$export" | grep -c '^ *preview: true' || true)"
    say "preview rules left: $left"
  else
    say "preview rules left: unknown (no export)"
  fi
  show curl -sS -o /dev/null -w '%{http_code}' "https://$EDGE_DOMAIN/api/v1/auth/me"
  if [ "$DRY_RUN" -eq 1 ]; then
    say "edge serving: unknown (dry run)"
    return 0
  fi
  code="$(curl -sS --max-time 30 -o /dev/null -w '%{http_code}' "https://$EDGE_DOMAIN/api/v1/auth/me" || true)"
  if [ "$code" = "401" ]; then
    say "edge serving: yes (a 401 from https://$EDGE_DOMAIN with a valid certificate)"
  else
    say "edge serving: no ('$code')"
  fi
}

# ADR-0025: the Cloudflare edge, read only. The ingress, the edge answer (401 and a cf-ray
# header) and, under enforce, run.app refused (403).
edge_status_cloudflare() {
  local code run_url want="401" dump="$WORK/edge-headers"
  gq run services describe "$API_SERVICE" --region="$REGION" \
    --format='value(metadata.annotations."run.googleapis.com/ingress")' || true
  show curl -sS -o /dev/null -D "<headers>" -w '%{http_code}' "https://$EDGE_DOMAIN/api/v1/auth/me"
  [ "$ORIGIN_AUTH" != "enforce" ] || want="403"
  if [ "$DRY_RUN" -eq 1 ]; then
    say "edge serving: unknown (dry run)"
    return 0
  fi
  : >"$dump"
  code="$(curl -sS --max-time 30 -o /dev/null -D "$dump" -w '%{http_code}' "https://$EDGE_DOMAIN/api/v1/auth/me" || true)"
  if [ "$code" = "401" ] && grep -qi '^cf-ray:' "$dump"; then
    say "edge serving: yes (a 401 from https://$EDGE_DOMAIN through Cloudflare)"
  else
    say "edge serving: no ('$code'$(grep -qi '^cf-ray:' "$dump" || printf ', no cf-ray header'))"
  fi
  if run_url="$(service_url)" && [ -n "$run_url" ]; then
    show curl -sS -o /dev/null -w '%{http_code}' "$run_url/api/v1/auth/me"
    code="$(curl -sS --max-time 30 -o /dev/null -w '%{http_code}' "$run_url/api/v1/auth/me" || true)"
    if [ "$code" = "$want" ]; then
      say "run.app direct: $code as expected (ORIGIN_AUTH=$ORIGIN_AUTH)"
    else
      say "run.app direct: '$code', want $want (ORIGIN_AUTH=$ORIGIN_AUTH)"
    fi
  else
    say "run.app direct: unknown (no service URL)"
  fi
}

cmd_edge() {
  [ ${#REST[@]} -ge 1 ] || usage
  local sub="${REST[0]}"
  [ -n "$EDGE_DOMAIN" ] || die "edge needs EDGE_DOMAIN (scripts/deploy/gcp/$ENV_NAME.env); staging has no domain"
  if cloudflare; then
    case "$sub" in
      setup | rules | enforce | lock-ingress | unlock-ingress)
        die "edge $sub: EDGE_PROVIDER=cloudflare: see docs/runbooks/EDGE-CLOUDFLARE.md" ;;
      # V1 hardening #1: the provider-independent alerts (uptime, worker, maintenance)
      alerts) ops_alerts; say "alerts: channels, uptime check and 11 policies are in place" ;;
      cors) check_filled; bucket_cors ;;
      status) edge_status_cloudflare ;;
      *) usage ;;
    esac
    return 0
  fi
  case "$sub" in
    setup) edge_setup ;;
    rules) edge_rules rules ;;
    enforce) edge_rules enforce ;;
    lock-ingress) edge_lock ;;
    unlock-ingress) edge_unlock ;;
    alerts) edge_alerts ;;
    cors) check_filled; bucket_cors ;;
    status) edge_status ;;
    *) usage ;;
  esac
}

# ---- restore drill (launch gate 6; INCIDENTS.md "Restore the database") ----
# The latest successful backup of SQL_INSTANCE (or, with --pitr, a point in time) goes into a new
# throwaway instance <SQL_INSTANCE>-drill-<UTC ddHHMMSS>, labelled purpose=restore-drill. Then,
# through cloud-sql-proxy on 127.0.0.1, read only: the alembic revision is one this repo knows (as
# migrator in a read-only session), row counts of the core tables as app_ro (at least one tenant),
# and a smoke (row level security still on, sealed Amazon tokens still carry their key version,
# the newest job run). Every phase is timed against the 15-minute gate. The drill instance is
# deleted at the end and on any failure (--keep leaves it and prints the delete command). Nothing
# here creates, patches, restores into or deletes SQL_INSTANCE: every mutating command names the
# drill instance, and drill_guard refuses any other name. The passwords go from Secret Manager
# into a 0600 pgpass file in the work dir, never argv or the output.
DRILL_PORT="${DRILL_PORT:-6544}"
DRILL_WAIT_TRIES="${DRILL_WAIT_TRIES:-30}"
DRILL_WAIT_SLEEP="${DRILL_WAIT_SLEEP:-2}"
DRILL_GATE_S=900
DRILL=""
DRILL_KEEP=0
DRILL_PROXY_PID=""
# The tables counted (all readable by app_ro across tenants, migrations 0001 onwards).
DRILL_TABLES="tenants users tenant_memberships products listings listing_versions job_runs agent_runs marketplace_accounts images audit_log"

# NAME: dies unless NAME is this drill's own instance (never SQL_INSTANCE).
drill_guard() {
  [ -n "$1" ] && [ "$1" = "$DRILL" ] && [ "$1" != "$SQL_INSTANCE" ] ||
    die "restore-drill: refusing to touch instance '$1' (only the drill instance '$DRILL')"
  case "$1" in
    "$SQL_INSTANCE"-drill-[0-9][0-9][0-9][0-9][0-9][0-9][0-9][0-9]) ;;
    *) die "restore-drill: refusing to touch instance '$1' (not a drill name)" ;;
  esac
}

drill_cleanup() {
  [ -z "$DRILL_PROXY_PID" ] || kill "$DRILL_PROXY_PID" 2>/dev/null
  DRILL_PROXY_PID=""
  if [ "$DRILL_KEEP" -eq 1 ]; then
    say "restore-drill: kept $DRILL (--keep). Delete it when done:"
    printf '  gcloud sql instances delete %s --project=%s\n' "$DRILL" "$PROJECT"
  else
    drill_guard "$DRILL"
    gc sql instances delete "$DRILL" || say "restore-drill: could not delete $DRILL; delete it by hand: gcloud sql instances delete $DRILL --project=$PROJECT"
  fi
  DRILL_ARMED=0
}

# SECONDS_SINCE START LABEL
drill_mark() {
  local now
  now="$(date +%s)"
  say "restore-drill: $2 at $((now - $1)) s"
}

# SQL: one query through the proxy, as app_ro (or migrator with DRILL_AS=migrator), tuples only.
drill_sql() {
  local user="${DRILL_AS:-app_ro}"
  show psql "host=127.0.0.1 port=$DRILL_PORT dbname=$DB_NAME user=$user sslmode=disable" -At -c "$1" >&2
  [ "$DRY_RUN" -eq 0 ] || return 0
  PGPASSFILE="$WORK/drill.pgpass" PGOPTIONS="-c default_transaction_read_only=on" PGCONNECT_TIMEOUT=10 \
    psql "host=127.0.0.1 port=$DRILL_PORT dbname=$DB_NAME user=$user sslmode=disable" -At -X -v ON_ERROR_STOP=1 -c "$1"
}

# The revisions under apps/api/alembic/versions, one per line.
repo_revisions() {
  python3 - "$ROOT/apps/api/alembic/versions" <<'EOF'
import pathlib, re, sys
for path in sorted(pathlib.Path(sys.argv[1]).glob("*.py")):
    m = re.search(r'^revision(?:: str)? = "([^"]+)"', path.read_text(encoding="utf-8"), re.M)
    if m:
        print(m.group(1))
EOF
}

cmd_restore_drill() {
  local pitr="" i=0 arg info="" version="" tier="" disk="" backup="" started restored checked now total
  while [ "$i" -lt "${#REST[@]}" ]; do
    arg="${REST[$i]}"
    case "$arg" in
      --pitr) i=$((i + 1)); [ "$i" -lt "${#REST[@]}" ] || usage; pitr="${REST[$i]}" ;;
      --keep) DRILL_KEEP=1 ;;
      *) usage ;;
    esac
    i=$((i + 1))
  done
  if [ -n "$pitr" ]; then
    printf '%s' "$pitr" | grep -Eq '^[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}Z$' ||
      die "restore-drill: --pitr must be a UTC time like 2026-11-09T10:00:00Z, not '$pitr'"
  fi
  [ -d "$ROOT/apps/api/alembic/versions" ] || die "restore-drill: run it from a full checkout (no apps/api/alembic/versions)"
  if [ "$DRY_RUN" -eq 0 ]; then
    for arg in cloud-sql-proxy psql; do
      command -v "$arg" >/dev/null 2>&1 ||
        die "restore-drill: needs $arg on PATH (cloud-sql-proxy v2: https://cloud.google.com/sql/docs/postgres/sql-proxy; psql: brew install libpq)"
    done
  fi
  DRILL="$SQL_INSTANCE-drill-$(date -u +%d%H%M%S)"
  drill_guard "$DRILL"
  say "restore-drill: source $SQL_INSTANCE (read only), throwaway $DRILL"
  # The source, read only: its version, tier and disk, so the restore target is at least as big.
  if info="$(gq sql instances describe "$SQL_INSTANCE" --format='value(databaseVersion,settings.tier,settings.dataDiskSizeGb)')"; then
    read -r version tier disk <<EOF
$info
EOF
  elif [ "$DRY_RUN" -eq 1 ]; then
    version="POSTGRES_17" tier="$SQL_TIER" disk="$SQL_STORAGE_GB"
  else
    die "restore-drill: cannot read the source instance $SQL_INSTANCE"
  fi
  [ -n "$version" ] && [ -n "$tier" ] && [ -n "$disk" ] || die "restore-drill: incomplete answer for $SQL_INSTANCE ('$info')"
  if [ -z "$pitr" ]; then
    backup="$(gq sql backups list --instance="$SQL_INSTANCE" --filter='status=SUCCESSFUL' \
      --sort-by=~windowStartTime --limit=1 --format='value(id)' || true)"
    [ -n "$backup" ] || [ "$DRY_RUN" -eq 0 ] || backup="<latest-backup-id>"
    [ -n "$backup" ] || die "restore-drill: $SQL_INSTANCE has no successful backup"
    say "restore-drill: backup $backup"
  fi
  # A name in use is never adopted: the cleanup would delete someone else's instance.
  ! gq sql instances describe "$DRILL" --format='value(name)' >/dev/null ||
    die "restore-drill: an instance named $DRILL already exists; run again in a second"
  started="$(date +%s)"
  DRILL_ARMED=1
  if [ -z "$pitr" ]; then
    gc sql instances create "$DRILL" --database-version="$version" --edition=ENTERPRISE \
      --tier="$tier" --region="$REGION" --availability-type=zonal --storage-type=SSD \
      --storage-size="${disk}GB" --no-backup --no-deletion-protection --assign-ip \
      --connector-enforcement=REQUIRED --ssl-mode=ENCRYPTED_ONLY \
      --labels="$LABELS,purpose=restore-drill"
    drill_mark "$started" "drill instance ready"
  else
    # A clone copies the source's settings. Deletion protection comes off first, on its own, so the
    # cleanup can always delete the clone. Then backups and point-in-time recovery (Cloud SQL refuses
    # backups off while PITR is on); a refusal there only costs a backup, so it does not stop the drill.
    gc sql instances clone "$SQL_INSTANCE" "$DRILL" --point-in-time="$pitr"
    drill_guard "$DRILL"
    gc sql instances patch "$DRILL" --no-deletion-protection --update-labels="purpose=restore-drill"
    drill_guard "$DRILL"
    gc sql instances patch "$DRILL" --no-enable-point-in-time-recovery --no-backup ||
      say "restore-drill: could not turn off backups on $DRILL; it is deleted at the end anyway"
  fi
  # Belt and braces before the restore overwrites an instance: it must carry the drill label.
  if [ "$DRY_RUN" -eq 0 ]; then
    [ "$(gq sql instances describe "$DRILL" --format='value(settings.userLabels.purpose)' || true)" = "restore-drill" ] ||
      die "restore-drill: $DRILL has no purpose=restore-drill label; stopped before any restore"
  fi
  if [ -z "$pitr" ]; then
    drill_guard "$DRILL"
    gc sql backups restore "$backup" --restore-instance="$DRILL" --backup-instance="$SQL_INSTANCE"
  fi
  restored="$(date +%s)"
  drill_mark "$started" "restored"
  # The checks, through the proxy, with the role passwords in a 0600 pgpass file.
  pipe_note "gcloud secrets versions access latest --secret=APP_RO_PASSWORD (and MIGRATOR_PASSWORD) --project=$PROJECT | <0600 pgpass file for 127.0.0.1:$DRILL_PORT>"
  show cloud-sql-proxy --gcloud-auth --port "$DRILL_PORT" "$PROJECT:$REGION:$DRILL"
  if [ "$DRY_RUN" -eq 0 ]; then
    : >"$WORK/drill.pgpass"
    chmod 0600 "$WORK/drill.pgpass"
    for arg in app_ro:APP_RO_PASSWORD migrator:MIGRATOR_PASSWORD; do
      gcloud secrets versions access latest --secret="${arg#*:}" --project="$PROJECT" --quiet |
        python3 -c 'import sys
v = sys.stdin.read().replace("\\", "\\\\").replace(":", "\\:")
sys.stdout.write("127.0.0.1:%s:%s:%s:%s\n" % (sys.argv[1], sys.argv[2], sys.argv[3], v))' \
          "$DRILL_PORT" "$DB_NAME" "${arg%%:*}" >>"$WORK/drill.pgpass" ||
        die "restore-drill: cannot read ${arg#*:}"
    done
    cloud-sql-proxy --gcloud-auth --port "$DRILL_PORT" "$PROJECT:$REGION:$DRILL" >"$WORK/drill-proxy.log" 2>&1 &
    DRILL_PROXY_PID=$!
    i=0
    until drill_sql "SELECT 1" >/dev/null 2>&1; do
      i=$((i + 1))
      if [ "$i" -ge "$DRILL_WAIT_TRIES" ]; then
        tail -n 5 "$WORK/drill-proxy.log" | sed 's/^/    /' >&2
        die "restore-drill: no connection to $DRILL through cloud-sql-proxy (its log is above)"
      fi
      sleep "$DRILL_WAIT_SLEEP"
    done
  fi
  drill_checks
  checked="$(date +%s)"
  drill_mark "$started" "checked"
  drill_cleanup
  now="$(date +%s)"
  total=$((checked - started))
  say "restore-drill: restore $((restored - started)) s, checks $((checked - restored)) s, delete $((now - checked)) s"
  if [ "$DRY_RUN" -eq 1 ]; then
    say "restore-drill: dry run; a real run times every phase against the ${DRILL_GATE_S} s gate"
  elif [ "$total" -le "$DRILL_GATE_S" ]; then
    say "restore-drill: launch gate 6 met: restored and checked in $total s (gate ${DRILL_GATE_S} s)"
  else
    say "restore-drill: launch gate 6 NOT met: restored and checked in $total s (gate ${DRILL_GATE_S} s)"
  fi
}

# The read-only checks of the restored database; dies on the first failed one.
drill_checks() {
  local revision table count rls tokens newest
  revision="$(DRILL_AS=migrator drill_sql "SELECT version_num FROM alembic_version")" ||
    die "restore-drill: cannot read alembic_version on $DRILL"
  if [ "$DRY_RUN" -eq 0 ]; then
    repo_revisions | grep -qx -- "$revision" ||
      die "restore-drill: the restored revision '$revision' is not in apps/api/alembic/versions"
    say "restore-drill: alembic revision $revision (known to this checkout)"
  fi
  for table in $DRILL_TABLES; do
    count="$(drill_sql "SELECT count(*) FROM $table")" || die "restore-drill: cannot count $table"
    [ "$DRY_RUN" -eq 1 ] || say "restore-drill: rows $table=$count"
    if [ "$table" = "tenants" ] && [ "$DRY_RUN" -eq 0 ] && [ "${count:-0}" -lt 1 ]; then
      die "restore-drill: the restored database has no tenant"
    fi
  done
  rls="$(drill_sql "SELECT count(*) FROM pg_class WHERE relnamespace = 'public'::regnamespace AND relrowsecurity AND relforcerowsecurity")" ||
    die "restore-drill: cannot read the row level security flags"
  tokens="$(drill_sql "SELECT count(*) FILTER (WHERE kms_key_version IS NULL) FROM marketplace_accounts WHERE status = 'active'")" ||
    die "restore-drill: cannot read marketplace_accounts"
  newest="$(drill_sql "SELECT coalesce(max(created_at)::text, 'none') FROM job_runs")" ||
    die "restore-drill: cannot read job_runs"
  [ "$DRY_RUN" -eq 0 ] || return 0
  [ "${rls:-0}" -ge 1 ] || die "restore-drill: no table has forced row level security after the restore"
  [ "${tokens:-1}" -eq 0 ] || die "restore-drill: $tokens active Amazon accounts lost their KMS key version"
  say "restore-drill: smoke ok (forced RLS on $rls tables, every active account sealed, newest job run $newest)"
}

# ---- status ----
cmd_status() {
  local url job
  url="$(service_url || true)"
  say "service $API_SERVICE: ${url:-not deployed}"
  gq run services describe "$API_SERVICE" --region="$REGION" \
    --format='value(status.latestReadyRevisionName,status.latestCreatedRevisionName)' || true
  gq run revisions list --service="$API_SERVICE" --region="$REGION" --limit=5 \
    --format='table(metadata.name,status.conditions[0].status,metadata.creationTimestamp)' || true
  gq run worker-pools describe "$WORKER_POOL" --region="$REGION" --format='value(name)' || true
  for job in "$DB_INIT_JOB" "$MIGRATE_JOB" "$OPS_JOB" "$MAINT_JOB" "$PTD_JOB" "$CHECKS_JOB"; do
    gq run jobs executions list --job="$job" --region="$REGION" --limit=3 \
      --format='table(metadata.name,status.succeededCount,status.failedCount,status.completionTime)' || true
  done
  say "secrets (names only):"
  gq secrets list --format='value(name.basename())' || true
}

case "$CMD" in
  preflight) cmd_preflight ;;
  setup) cmd_setup ;;
  build) cmd_preflight; cmd_build ;;
  db-init) cmd_db_init ;;
  migrate) cmd_migrate ;;
  deploy) cmd_deploy ;;
  release) cmd_preflight; cmd_release ;;
  smoke) cmd_smoke ;;
  restore-drill) cmd_restore_drill ;;
  tenant) cmd_tenant ;;
  templates) cmd_templates ;;
  categories) cmd_categories ;;
  ops) cmd_ops ;;
  amazon-check) cmd_amazon_check ;;
  amazon-preview) cmd_amazon_preview ;;
  images) cmd_images ;;
  checks) cmd_checks ;;
  sentry-alerts) cmd_sentry_alerts ;;
  status) cmd_status ;;
  edge) cmd_edge ;;
  *) usage ;;
esac
