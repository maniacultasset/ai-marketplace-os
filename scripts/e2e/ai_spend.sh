#!/usr/bin/env bash
# W3 SPEND-14 the brand's AI spend view, HTTP only (`GET /analytics/ai-spend`): an acme owner
# creates one product with a test SKU (`KTEST-` prefix), drafts it on the pipeline and scans the
# draft through Listing Health, then reads the spend view and checks decision 18(a):
# - `by_feature` has a `creation` line and, with scan runs, a `health_scan` line;
# - with scan runs, `scans.used_usd` is above 0 (the scan's own day against the scan cap);
# - `brand` excludes scans: with no job running, `brand.spent_usd` is today's drafting spend and
#   `scans.used_usd` today's scan spend (`days`, last line), and `total` is `brand` + `scans`;
# - the run's KTEST SKU has its own `by_sku` line;
# - no token is 401, a 31-day range starting 90 days back is 422 at `from` (the job purge);
# - a tenant outside the pilot (bharat) gets 501 `NOT_IMPLEMENTED`, and so does the flag-off API
#   (FLAG_OFF_URL, when it keeps the view off for acme).
#
# AI_SPEND_SCAN_RUNS (default `required`): `none` is for a stack whose pipeline records no model
# run for a scan (the in-repo stub's `evaluate_listing` returns no `agent_runs`); the
# `health_scan` line, `scans.used_usd > 0` and `brand` excludes scans legs then print a SKIP. Any
# other value exits 2 before any request.
#
# Needs a stack with AI_SPEND_VIEW_ENABLED and LISTING_HEALTH_ENABLED on for acme (pilot with acme
# only in V2_PILOT_TENANT_IDS, so the bharat leg runs) and the evaluation definitions loaded for
# amazon/ethnic_wear_kurta_sets. With the view off for acme it checks the 501, then prints a SKIP
# and exits 0 (the default stack); with Listing Health off it prints a SKIP and exits 0; with the
# view on for bharat too, the bharat leg is skipped.
#
# Usage: [AI_SPEND_SCAN_RUNS=required|none] [FLAG_OFF_URL=<flag-off API>] WORKER_START=<cmd>
#   WORKER_STOP=<cmd> scripts/e2e/ai_spend.sh [base_url]
# No other worker may run against the stack (`make dev` starts none). Local only: the base URL must
# be on 127.0.0.1 or localhost, else exit 2 before any request. One login per email per run; every
# poll gives up after 60 s. On failure it prints the step name and the HTTP status, never a body.
set -euo pipefail
cd "$(dirname "$0")/../.."
# shellcheck source=scripts/e2e/lib/product_facts.sh
. scripts/e2e/lib/product_facts.sh
# shellcheck source=scripts/e2e/lib/photo_views.sh
. scripts/e2e/lib/photo_views.sh

usage() {
  echo "usage: WORKER_START=<cmd> WORKER_STOP=<cmd> $0 [base_url]" >&2
  exit 2
}
[ -n "${WORKER_START:-}" ] && [ -n "${WORKER_STOP:-}" ] || usage
scan_runs="${AI_SPEND_SCAN_RUNS:-required}"
case "$scan_runs" in
required | none) ;;
*) echo "AI_SPEND_SCAN_RUNS must be required or none" >&2; exit 2 ;;
esac

worktree_exports="$(scripts/ci/worktree_env.sh exports .worktree.env)" || exit 1
eval "$worktree_exports"
base="${1:-http://127.0.0.1:${API_HOST_PORT:-8000}}"
python3 scripts/ci/local_url.py "$base" || exit 2
base="${base%/}"
api="$base/api/v1"
off="${FLAG_OFF_URL:-}"
off="${off%/}"
if [ -n "$off" ]; then python3 scripts/ci/local_url.py "$off" || exit 2; fi
password="devpassword123" # the demo seed's local-only password (A§5)
run="$(date +%s)$RANDOM"
sku="KTEST-SPEND-$run" # the test SKU prefix (ADR-0028): never a live SKU
category="ethnic_wear_kurta_sets" # the seeded category with a current Amazon template
POLL_LIMIT_S=60
purged="$(python3 -c 'import datetime as d; print(d.datetime.now(d.timezone.utc).date() - d.timedelta(days=90))')"
# the purge leg's `to`: 31 days with `purged`, so the 31-day rule passes and the purge rule answers
purged_to="$(python3 -c 'import datetime as d; print(d.datetime.now(d.timezone.utc).date() - d.timedelta(days=60))')"

work="$(mktemp -d)"
worker_running=0
cleanup() {
  if [ "$worker_running" -eq 1 ]; then bash -c "$WORKER_STOP" || true; fi
  rm -rf "$work"
}
trap cleanup EXIT
body="$work/body.json"
current="setup"
status=""

step() {
  current="$1"
  echo "e2e: step $current"
}

fail() {
  echo "e2e: FAILED at step $current (HTTP status ${status:-none}): $1" >&2
  exit 1
}

expect() {
  if [ "$status" != "$1" ]; then fail "want HTTP $1"; fi
}

# call METHOD PATH [TOKEN] [KEY] [JSON] [API]: the status goes in $status, the body in $body.
call() {
  local method="$1" path="$2" token="${3:-}" key="${4:-}" data="${5:-}" root="${6:-$api}"
  local args=(-s -o "$body" -w '%{http_code}' -X "$method" -H 'Accept: application/json')
  if [ -n "$token" ]; then args+=(-H "Authorization: Bearer $token"); fi
  if [ -n "$key" ]; then args+=(-H "Idempotency-Key: $key"); fi
  if [ -n "$data" ]; then args+=(-H 'Content-Type: application/json' --data-binary "$data"); fi
  status="$(curl "${args[@]}" "$root$path")" || status="000"
}

# json EXPR: evaluate a Python expression over the parsed body `b` (`D` is Decimal, for money);
# prints the result.
json() {
  python3 - "$body" "$1" <<'PY' || fail "unexpected response shape"
import json, sys
from decimal import Decimal
try:
    with open(sys.argv[1], encoding="utf-8") as fh:
        b = json.load(fh)
    scope = {"__builtins__": {}, "b": b, "len": len, "str": str, "all": all, "any": any,
             "set": set, "D": Decimal}
    out = eval(sys.argv[2], scope)  # noqa: S307 - the script's own fixed expressions
except Exception:  # no traceback: it could quote the response
    raise SystemExit(1) from None
if isinstance(out, bool):
    if not out:
        raise SystemExit(1)
    print("true")
elif out is None:
    print("")
else:
    print(out)
PY
}

login() {
  call POST /auth/login "" "" "{\"email\": \"$1\", \"password\": \"$password\"}"
  expect 200
  json 'b["access_token"]'
}

# wait_job TOKEN JOB STATUS: poll the job envelope until STATUS, at most POLL_LIMIT_S seconds.
wait_job() {
  local deadline=$(( $(date +%s) + POLL_LIMIT_S )) seen
  while :; do
    call GET "/jobs/$2" "$1"
    expect 200
    seen="$(json 'b["status"]')"
    if [ "$seen" = "$3" ]; then return 0; fi
    case "$seen" in succeeded|partial|failed|cancelled|dead_letter) fail "the job ended $seen, want $3" ;; esac
    if [ "$(date +%s)" -ge "$deadline" ]; then fail "the job did not reach $3 within ${POLL_LIMIT_S} s"; fi
    sleep 1
  done
}

# wait_scan TOKEN SCAN: poll the scan until `succeeded`, at most POLL_LIMIT_S seconds.
wait_scan() {
  local deadline=$(( $(date +%s) + POLL_LIMIT_S )) seen
  while :; do
    call GET "/listing-health/scans/$2" "$1"
    expect 200
    seen="$(json 'b["status"]')"
    if [ "$seen" = "succeeded" ]; then return 0; fi
    case "$seen" in unavailable|failed) fail "the scan ended $seen" ;; esac
    if [ "$(date +%s)" -ge "$deadline" ]; then fail "the scan did not succeed within ${POLL_LIMIT_S} s"; fi
    sleep 1
  done
}

# skip_unless_scan_runs: true (and a SKIP line) when the pipeline records no run for a scan.
skip_unless_scan_runs() {
  if [ "$scan_runs" = required ]; then return 1; fi
  echo "e2e: SKIP $current (AI_SPEND_SCAN_RUNS=$scan_runs)"
}

step health
status="$(curl -s -o /dev/null -w '%{http_code}' "$base/readyz")" || status="000"
expect 200

step login_acme_owner
owner="$(login owner@acme.test)"

step switches_on_for_acme
call GET /tenants/me "$owner"
expect 200
if [ "$(json 'str(b["capabilities"]["ai_spend_view_enabled"])')" != "True" ]; then
  # off is still a check: the view answers 501, then the rest is a SKIP
  call GET /analytics/ai-spend "$owner"
  expect 501
  json 'b["error"]["type"] == "NOT_IMPLEMENTED"' >/dev/null
  echo "e2e: SKIP ai_spend (the AI spend view is off for acme; its 501 checked)"
  exit 0
fi
if [ "$(json 'str(b["capabilities"]["listing_health_enabled"])')" != "True" ]; then
  echo "e2e: SKIP ai_spend (Listing Health is off for acme)"
  exit 0
fi

step no_token_401
call GET /analytics/ai-spend
expect 401
json 'b["error"]["type"] == "UNAUTHENTICATED"' >/dev/null

step range_reaching_the_purge_422
call GET "/analytics/ai-spend?from=$purged&to=$purged_to" "$owner"
expect 422
json 'b["error"]["type"] == "VALIDATION_FAILED"' >/dev/null
json 'any(d["loc"] == ["query", "from"] for d in b["error"]["details"])' >/dev/null

step create_ktest_product_201
call POST /products "$owner" "" "{\"sku\": \"$sku\", \"title\": \"E2E Spend Kurta Set\", \"category\": \"$category\", $PRODUCT_FACTS, \"size_chart\": $PHOTO_VIEWS_CHART}"
expect 201
product="$(json 'b["id"]')"

step worker_start
bash -c "$WORKER_START" || fail "the WORKER_START hook failed"
worker_running=1

step photo_views_ready
photo_views_upload "$api" "$owner" "$product" "e2e-spend-img-$run" "$work" \
  || fail "the photo checklist is not met"

step generate_draft
call POST /listings/generate "$owner" "e2e-spend-gen-$run" "{\"product_id\": \"$product\", \"marketplace\": \"amazon\"}"
expect 202
job="$(json 'b["job_id"]')"
listing="$(json 'b["listing_id"]')"
wait_job "$owner" "$job" succeeded

step scan_draft
call POST /listing-health/scans "$owner" "e2e-spend-scan-$run" "{\"targets\": [{\"listing_id\": \"$listing\"}]}"
expect 202
scan="$(json 'b["data"][0]["id"]')"
wait_scan "$owner" "$scan"

step worker_stop
bash -c "$WORKER_STOP" || fail "the WORKER_STOP hook failed"
worker_running=0

step read_spend_200
call GET /analytics/ai-spend "$owner"
expect 200
cp "$body" "$work/spend.json"
json 'len(b["days"]) == 7 and b["days"][-1]["day"] == b["day"] and b["to"] == b["day"]' >/dev/null

step creation_feature_line
json 'any(f["feature"] == "creation" and f["calls"] >= 1 for f in b["by_feature"])' >/dev/null

step health_scan_feature_line
if ! skip_unless_scan_runs; then
  json 'any(f["feature"] == "health_scan" and f["calls"] >= 1 for f in b["by_feature"])' >/dev/null
fi

step scans_used_above_zero
if ! skip_unless_scan_runs; then
  json 'D(b["scans"]["used_usd"]) > 0 and b["scans"]["spent_usd"] is None' >/dev/null
fi

step brand_excludes_scans
# with no scan run recorded, scan spend is 0 and these lines cannot tell the split apart: a SKIP.
# No job is running (the worker is stopped and every job of the run ended), so no hold is open.
if ! skip_unless_scan_runs; then
  json 'D(b["brand"]["spent_usd"]) == D(b["days"][-1]["drafting_spent_usd"])' >/dev/null \
    || fail "brand is not today's drafting spend"
  json 'D(b["scans"]["used_usd"]) == D(b["days"][-1]["scan_spent_usd"])' >/dev/null \
    || fail "scans is not today's scan spend"
  json 'D(b["total"]["used_usd"]) == D(b["brand"]["used_usd"]) + D(b["scans"]["used_usd"])' >/dev/null \
    || fail "total is not brand + scans"
fi

step ktest_sku_line
json 'any(r["sku"] == "'"$sku"'" and r["calls"] >= 1 for r in b["by_sku"]["rows"])' >/dev/null \
  || fail "the run's KTEST SKU has no line"

step bharat_not_in_pilot_501
bharat="$(login owner@bharat.test)"
call GET /tenants/me "$bharat"
expect 200
if [ "$(json 'str(b["capabilities"]["ai_spend_view_enabled"])')" = "True" ]; then
  echo "e2e: SKIP bharat_not_in_pilot_501 (the AI spend view is on for bharat)"
else
  call GET /analytics/ai-spend "$bharat"
  expect 501
  json 'b["error"]["type"] == "NOT_IMPLEMENTED"' >/dev/null
fi

step flag_off_501
if [ -z "$off" ]; then
  echo "e2e: SKIP flag_off_501 (no FLAG_OFF_URL)"
else
  call GET /tenants/me "$owner" "" "" "$off/api/v1"
  expect 200
  if [ "$(json 'str(b["capabilities"]["ai_spend_view_enabled"])')" = "True" ]; then
    echo "e2e: SKIP flag_off_501 (the flag-off API keeps the AI spend view on)"
  else
    call GET /analytics/ai-spend "$owner" "" "" "$off/api/v1"
    expect 501
    json 'b["error"]["type"] == "NOT_IMPLEMENTED"' >/dev/null
  fi
fi

echo "e2e: ai_spend OK (listing $listing, sku $sku)"
