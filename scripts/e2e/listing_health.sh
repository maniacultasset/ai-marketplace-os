#!/usr/bin/env bash
# v2-3 Listing Health scans, HTTP only (scan -> report): an acme owner generates two kurta drafts
# on the stub pipeline, edits the second one's title past the template's 200-character rule (a
# seller edit skips the fix pass, so the rules engine keeps an open C03 error), then:
# - scans the first draft through `POST /listing-health/scans` (Idempotency-Key; a replay of the
#   key returns the same scan), polls `GET /listing-health/scans/{id}` until `succeeded` and checks
#   the report (a band, a coverage, a `kuinn_draft` ref, C01 `not_applicable` on a draft);
# - scans both drafts as one selection and finds the backend's C03 failure echoed on the second
#   (band `critical`, C03 a hard gate);
# - reads the first listing's history (both of its scans);
# - v2-5 (fix): asks for a fix of the first listing's latest scan (`POST .../fix`, Idempotency-Key;
#   a replay returns the same fix), polls the fix job, finds the drafted version in review, the
#   owner (who asked) may not approve it, a second seeded member (the reviewer) approves it, and
#   `GET /listing-health/fixes/{id}` reads `approved`; publish -> sync -> verified live runs on the
#   fake in `tests/integration/test_health_fix_e2e_stub.py`;
# - a tenant outside the pilot (bharat) gets 501.
#
# Needs a stack with LISTING_HEALTH_ENABLED=pilot and acme (only) in V2_PILOT_TENANT_IDS, the
# evaluation definitions loaded for amazon/ethnic_wear_kurta_sets (without them every scan ends
# `failed` CATEGORY_NOT_MAPPED) and the stub pipeline. With Listing Health off for acme it prints a
# SKIP and exits 0 (the default stack); with it on for bharat too, the 501 leg is skipped.
#
# Usage: WORKER_START=<cmd> WORKER_STOP=<cmd> scripts/e2e/listing_health.sh [base_url]
# No other worker may run against the stack (`make dev` starts none). Local only: the base URL must
# be on 127.0.0.1 or localhost, else exit 2 before any request. Every poll gives up after 60 s. On
# failure it prints the step name and the HTTP status, never a body.
set -euo pipefail
cd "$(dirname "$0")/../.."
# shellcheck source=scripts/e2e/lib/product_facts.sh
. scripts/e2e/lib/product_facts.sh

usage() {
  echo "usage: WORKER_START=<cmd> WORKER_STOP=<cmd> $0 [base_url]" >&2
  exit 2
}
[ -n "${WORKER_START:-}" ] && [ -n "${WORKER_STOP:-}" ] || usage

worktree_exports="$(scripts/ci/worktree_env.sh exports .worktree.env)" || exit 1
eval "$worktree_exports"
base="${1:-http://127.0.0.1:${API_HOST_PORT:-8000}}"
python3 scripts/ci/local_url.py "$base" || exit 2
base="${base%/}"
api="$base/api/v1"
password="devpassword123" # the demo seed's local-only password (A§5)
run="$(date +%s)-$RANDOM"
category="ethnic_wear_kurta_sets" # the seeded category with a current Amazon template
POLL_LIMIT_S=60

work="$(mktemp -d)"
worker_running=0
cleanup() {
  if [ "$worker_running" -eq 1 ]; then bash -c "$WORKER_STOP" || true; fi
  rm -rf "$work"
}
trap cleanup EXIT
body="$work/body.json"
head="$work/head.txt"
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

# call METHOD PATH [TOKEN] [KEY] [JSON] [IF_MATCH]: the status goes in $status, the body in $body.
call() {
  local method="$1" path="$2" token="${3:-}" key="${4:-}" data="${5:-}" match="${6:-}"
  local args=(-s -o "$body" -D "$head" -w '%{http_code}' -X "$method" -H 'Accept: application/json')
  if [ -n "$token" ]; then args+=(-H "Authorization: Bearer $token"); fi
  if [ -n "$key" ]; then args+=(-H "Idempotency-Key: $key"); fi
  if [ -n "$match" ]; then args+=(-H "If-Match: \"$match\""); fi
  if [ -n "$data" ]; then args+=(-H 'Content-Type: application/json' --data-binary "$data"); fi
  status="$(curl "${args[@]}" "$api$path")" || status="000"
}

login() {
  call POST /auth/login "" "" "{\"email\": \"$1\", \"password\": \"$password\"}"
  expect 200
  json 'b["access_token"]'
}

# json EXPR: evaluate a Python expression over the parsed body `b`; prints the result.
json() {
  python3 - "$body" "$1" <<'PY' || fail "unexpected response shape"
import json, sys
try:
    with open(sys.argv[1], encoding="utf-8") as fh:
        b = json.load(fh)
    scope = {"__builtins__": {}, "b": b, "len": len, "str": str, "all": all, "set": set}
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

# wait_scan TOKEN SCAN: poll the scan until `succeeded`, at most POLL_LIMIT_S seconds; the body
# then holds the scan.
wait_scan() {
  local deadline=$(( $(date +%s) + POLL_LIMIT_S )) seen
  while :; do
    call GET "/listing-health/scans/$2" "$1"
    expect 200
    seen="$(json 'b["status"]')"
    if [ "$seen" = "succeeded" ]; then return 0; fi
    case "$seen" in unavailable|failed) fail "the scan ended $seen ($(json 'b["error_code"]'))" ;; esac
    if [ "$(date +%s)" -ge "$deadline" ]; then fail "the scan did not succeed within ${POLL_LIMIT_S} s"; fi
    sleep 1
  done
}

new_product() {
  call POST /products "$1" "" "{\"sku\": \"$2\", \"title\": \"E2E Health Kurta Set\", \"category\": \"$category\", $PRODUCT_FACTS}"
  expect 201
  json 'b["id"]'
}

# generate PRODUCT KEY: start a generation on the stub; sets $job_id and $listing_id.
generate() {
  call POST /listings/generate "$owner" "$2" "{\"product_id\": \"$1\", \"marketplace\": \"amazon\"}"
  expect 202
  job_id="$(json 'b["job_id"]')"
  listing_id="$(json 'b["listing_id"]')"
}

step health
status="$(curl -s -o /dev/null -w '%{http_code}' "$base/readyz")" || status="000"
expect 200

step login_acme_owner
owner="$(login owner@acme.test)"

step listing_health_on_for_acme
call GET /tenants/me "$owner"
expect 200
if [ "$(json 'str(b["capabilities"]["listing_health_enabled"])')" != "True" ]; then
  echo "e2e: SKIP listing_health (Listing Health is off for acme)"
  exit 0
fi

step create_products_201
first_product="$(new_product "$owner" "E2E-HEALTH-A-$run")"
second_product="$(new_product "$owner" "E2E-HEALTH-B-$run")"

step worker_start
bash -c "$WORKER_START" || fail "the WORKER_START hook failed"
worker_running=1

step generate_two_drafts
generate "$first_product" "e2e-health-gen-a-$run"
first="$listing_id"
wait_job "$owner" "$job_id" succeeded
generate "$second_product" "e2e-health-gen-b-$run"
second="$listing_id"
wait_job "$owner" "$job_id" succeeded

step edit_title_past_the_rule
call GET "/listings/$second" "$owner"
expect 200
version="$(json 'b["current_version_id"]')"
long_title="Cotton Kurta Set$(printf ' with hand block print%.0s' $(seq 1 12))"
call PATCH "/listings/$second/content" "$owner" "" "{\"content\": {\"title\": \"$long_title\", \"bullets\": [\"Soft cotton fabric\"], \"description\": \"A cotton kurta set with a straight fit.\"}}" "$version"
expect 200

step scan_one_draft_202
scan_body="{\"targets\": [{\"listing_id\": \"$first\"}]}"
call POST /listing-health/scans "$owner" "e2e-health-one-$run" "$scan_body"
expect 202
json 'len(b["data"]) == 1 and b["data"][0]["status"] == "queued"' >/dev/null
json 'b["data"][0]["listing_version_id"] is not None and b["data"][0]["snapshot_id"] is None' >/dev/null
one="$(json 'b["data"][0]["id"]')"

step replay_same_scan
call POST /listing-health/scans "$owner" "e2e-health-one-$run" "$scan_body"
expect 202
json 'b["data"][0]["id"] == "'"$one"'"' >/dev/null

step poll_scan_succeeded
wait_scan "$owner" "$one"

step report_band_and_coverage
json 'b["report"] is not None and b["band"] in ("healthy", "needs_work", "at_risk", "critical")' >/dev/null
json 'b["coverage"] is not None and b["report"]["listing_ref"]["source"] == "kuinn_draft"' >/dev/null
json '"agent_runs" not in b["report"]' >/dev/null
json '[c["result"] for d in b["report"]["dimensions"] for c in d["checks"] if c["id"] == "C01"] == ["not_applicable"]' >/dev/null

step scan_selection_202
call POST /listing-health/scans "$owner" "e2e-health-two-$run" "{\"targets\": [{\"listing_id\": \"$first\"}, {\"listing_id\": \"$second\"}]}"
expect 202
json 'len(b["data"]) == 2 and b["data"][0]["reason"] == "bulk"' >/dev/null
again="$(json 'b["data"][0]["id"]')"
broken="$(json 'b["data"][1]["id"]')"

step poll_selection_succeeded
wait_scan "$owner" "$again"
wait_scan "$owner" "$broken"

step c03_echoed
json 'b["band"] == "critical" and "C03" in b["hard_gates"]' >/dev/null
json '[c["status"] for d in b["report"]["dimensions"] for c in d["checks"] if c["id"] == "C03"] == ["fail"]' >/dev/null

step history_lists_both_scans
call GET "/listing-health/scans?listing_id=$first" "$owner"
expect 200
json 'set([d["id"] for d in b["data"]]) == set(["'"$one"'", "'"$again"'"])' >/dev/null

step fix_scan_202
fix_body='{"issue_keys": null}'
call POST "/listing-health/scans/$again/fix" "$owner" "e2e-health-fix-$run" "$fix_body"
expect 202
json 'b["fix"] is not None and b["fix"]["state"] == "proposed" and b["fix"]["job_id"] is not None' >/dev/null
fix_id="$(json 'b["fix"]["id"]')"
fix_job="$(json 'b["fix"]["job_id"]')"

step fix_replay_same
call POST "/listing-health/scans/$again/fix" "$owner" "e2e-health-fix-$run" "$fix_body"
expect 202
json 'b["fix"]["id"] == "'"$fix_id"'"' >/dev/null

step poll_fix_job_succeeded
wait_job "$owner" "$fix_job" succeeded

step fix_version_in_review
call GET "/listing-health/fixes/$fix_id" "$owner"
expect 200
json 'b["state"] == "proposed" and b["after_version_id"] is not None and len(b["changed_paths"]) > 0' >/dev/null
fixed_version="$(json 'b["after_version_id"]')"
call GET "/listings/$first" "$owner"
expect 200
json 'b["status"] == "needs_review" and b["current_version_id"] == "'"$fixed_version"'"' >/dev/null
approve_body="{\"items\": [{\"listing_id\": \"$first\", \"listing_version_id\": \"$fixed_version\", \"decision\": \"approve\"}]}"

step requester_approves_refused
call POST /listings/approve "$owner" "e2e-health-own-$run" "$approve_body"
expect 200
json 'b["items"][0]["error"]["error_code"] == "MAKER_CHECKER_VIOLATION"' >/dev/null

step reviewer_approves_fix_200
reviewer="$(login reviewer@acme.test)"
call POST /listings/approve "$reviewer" "e2e-health-rev-$run" "$approve_body"
expect 200
json 'b["items"][0]["http_status"] == 200' >/dev/null
call GET "/listing-health/fixes/$fix_id" "$owner"
expect 200
json 'b["state"] == "approved" and b["approved_at"] is not None' >/dev/null

step worker_stop
bash -c "$WORKER_STOP" || fail "the WORKER_STOP hook failed"
worker_running=0

step bharat_not_in_pilot_501
bharat="$(login owner@bharat.test)"
call GET /tenants/me "$bharat"
expect 200
if [ "$(json 'str(b["capabilities"]["listing_health_enabled"])')" = "True" ]; then
  echo "e2e: SKIP bharat_not_in_pilot_501 (Listing Health is on for bharat)"
else
  call POST /listing-health/scans "$bharat" "e2e-health-bharat-$run" "$scan_body"
  expect 501
fi

echo "e2e: listing_health OK (listings $first $second)"
