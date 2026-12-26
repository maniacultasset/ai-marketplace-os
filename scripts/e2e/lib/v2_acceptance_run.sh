#!/usr/bin/env bash
# `make v2-acceptance` (W4-V1; v2-8 AC14, T21): the V2 acceptance run on a fresh stack.
#
#   scripts/e2e/lib/v2_acceptance_run.sh               # make v2-acceptance
#   scripts/e2e/lib/v2_acceptance_run.sh competitors   # make v2-competitors
#   scripts/e2e/lib/v2_acceptance_run.sh keywords      # make v2-keywords
#
# `competitors` is the same stack with competitors on for acme too and the capability matrix loaded
# (`capabilities load`, as the prod migrate job does; the competitor reads need two of its cells).
# Step 4 is then scripts/e2e/competitors.sh, and its SKIP is a failure: every leg must run.
# `keywords` runs scripts/e2e/keywords.sh alone on the same stack (keywords are on for acme in every
# run; no matrix), and its SKIP is a failure too.
#
# 1. Writes the V2 switch set (scripts/e2e/lib/v2_switches.sh) as a FRESH_ENV_FILE: each V2_ON
#    switch `pilot` and each V2_OFF switch `off`, with acme (the demo seed's tenant) alone in
#    V2_PILOT_TENANT_IDS, and request limits no run can reach (many scripts share one address and
#    one brand). Committed defaults never change: the lines reach this stack's API and worker only.
# 2. Brings up scripts/e2e/lib/fresh_stack.sh profile e2e (its own compose project and ports,
#    `make seed` done, no worker: the scripts' hooks own every worker) and loads the
#    listing-health checks (`checks load`, as migrator).
# 3. Starts the stack's own fake marketplace and a flag-off API (scripts/ci/flag_off_api.sh, the
#    same database, every V2 switch off) on the stack's ports.
# 4. Runs scripts/e2e/v2_acceptance.sh with the stack's base URL, the fake's URL, the worker hooks,
#    MONITOR_ONCE (one run of the daily monitor schedule, `app.workers.oneshot
#    schedule_monitor_pass`, with the stack's env) and FLAG_OFF_URL. The limiter reset before each
#    leg reaches this stack's postgres (FRESH_STACK_WORKTREE_ENV, as e2e_fresh.sh does).
# Everything it started is stopped and the stack removed afterwards, on success and failure.
set -euo pipefail
cd "$(dirname "$0")/../../.."
# shellcheck source=scripts/e2e/lib/v2_switches.sh
. scripts/e2e/lib/v2_switches.sh

KEYS="COMPOSE_PROJECT_NAME PG_HOST_PORT MINIO_API_HOST_PORT MINIO_CONSOLE_HOST_PORT API_HOST_PORT FAKE_MARKETPLACE_HOST_PORT FLAG_OFF_API_HOST_PORT"

run_name="${1:-v2_acceptance}"
[ $# -le 1 ] || { echo "usage: v2_acceptance_run.sh [competitors|keywords]" >&2; exit 2; }
case "$run_name" in
  v2_acceptance) [ $# -eq 0 ] || { echo "usage: v2_acceptance_run.sh [competitors|keywords]" >&2; exit 2; } ;;
  competitors | keywords)
    case " $V2_ON " in
      *" ${run_name}_enabled "*) ;; # on in the acceptance run too
      *) V2_ON="$V2_ON ${run_name}_enabled" ;;
    esac
    V2_OFF="${V2_OFF/${run_name}_enabled/}"
    ;;
  *) echo "usage: v2_acceptance_run.sh [competitors|keywords]" >&2; exit 2 ;;
esac

stack=""
switches=""
fake_port=""
off_port=""
# shellcheck disable=SC2329  # run by the EXIT trap below
cleanup() {
  if [ -n "$off_port" ]; then scripts/ci/flag_off_api.sh stop "$off_port" || true; fi
  if [ -n "$fake_port" ]; then scripts/ci/fake_marketplace.sh stop "$fake_port" || true; fi
  if [ -n "$stack" ]; then scripts/e2e/lib/fresh_stack.sh down "$stack" || true; fi
  if [ -n "$switches" ]; then rm -f "$switches"; fi
}
trap cleanup EXIT

acme="$(uv run --frozen python -c "from app.db.seed_ops import seed_tenant_id; print(seed_tenant_id('acme'))")"
case "$acme" in
  ????????-????-????-????-????????????) ;;
  *) echo "v2-acceptance: no acme tenant id" >&2; exit 1 ;;
esac
switches="$(mktemp "${TMPDIR:-/tmp}/mkos-v2-switches.XXXXXX")"
{
  for name in $V2_ON; do echo "$(printf '%s' "$name" | tr '[:lower:]' '[:upper:]')=pilot"; done
  for name in $V2_OFF; do echo "$(printf '%s' "$name" | tr '[:lower:]' '[:upper:]')=off"; done
  echo "V2_PILOT_TENANT_IDS=$acme"
  echo "RATE_LIMIT_PER_TENANT_PER_MIN=100000"
  echo "RATE_LIMIT_PER_IP_PER_MIN=100000"
} >"$switches"

stack="$(FRESH_ENV_FILE="$switches" scripts/e2e/lib/fresh_stack.sh up --profile e2e | sed -n 's/^STACK_DIR=//p' | tail -1)"
[ -n "$stack" ] || { echo "v2-acceptance: the fresh stack did not come up" >&2; exit 1; }
set -a
# shellcheck disable=SC1091
. "$stack/env"
set +a
[ "$PROFILE" = e2e ] || { echo "v2-acceptance: the stack's profile is $PROFILE" >&2; exit 2; }
case "$COMPOSE_PROJECT_NAME" in
  mkos-fresh-*) ;;
  *) echo "v2-acceptance: refusing project $COMPOSE_PROJECT_NAME" >&2; exit 2 ;;
esac

: >"$stack/worktree.env"
for key in $KEYS; do echo "$key=${!key}" >>"$stack/worktree.env"; done
export FRESH_STACK_WORKTREE_ENV="$stack/worktree.env"

bash -c "$MKOS_CLI checks load" || { echo "v2-acceptance: checks load failed" >&2; exit 1; }
if [ "$run_name" = competitors ]; then
  bash -c "$MKOS_CLI capabilities load" || { echo "v2-acceptance: capabilities load failed" >&2; exit 1; }
fi

fake_port="$FAKE_MARKETPLACE_HOST_PORT"
scripts/ci/fake_marketplace.sh start "$fake_port"
# the flag-off API: the stack's database and env, every V2 switch off, no pilot tenant
off_env=(env V2_PILOT_TENANT_IDS=)
for name in $V2_ON $V2_OFF; do off_env+=("$(printf '%s' "$name" | tr '[:lower:]' '[:upper:]')=off"); done
off_port="$FLAG_OFF_API_HOST_PORT"
"${off_env[@]}" scripts/ci/flag_off_api.sh start "$off_port"

export FAKE_URL WORKER_START WORKER_STOP
export MONITOR_ONCE="set -a; . '$stack/process.env'; set +a; APP_ROLE=worker APP_NAME=marketplace-os-worker OTEL_SERVICE_NAME=marketplace-os-worker uv run --frozen python -m app.workers.oneshot schedule_monitor_pass"
export FLAG_OFF_URL="http://127.0.0.1:$off_port"
started="$(date +%s)"
status=0
# shellcheck disable=SC2154  # base_url comes from the sourced $stack/env
if [ "$run_name" != v2_acceptance ]; then
  "scripts/e2e/$run_name.sh" "$base_url" | tee "$stack/$run_name.log" || status=$?
  if grep -q "e2e: SKIP" "$stack/$run_name.log"; then
    echo "v2-acceptance: $run_name.sh skipped a leg" >&2
    status=1
  fi
else
  scripts/e2e/v2_acceptance.sh "$base_url" || status=$?
fi
echo "v2-acceptance: elapsed $(($(date +%s) - started)) s, status=$status"
exit "$status"
