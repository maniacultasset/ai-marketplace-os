#!/usr/bin/env bash
# KW-BE-E2E the keyword flow, HTTP only on the stub pipeline (v2-6; test tenant acme only, never a
# real brand). An acme operator makes one product with a test SKU (`KTEST-` prefix) and drafts it;
# no marketplace account is connected and nothing is published. Then:
# - with the switch off for acme, both routes are 501 `NOT_IMPLEMENTED` (then a SKIP and exit 0);
# - no token is 401; before any scan the read has `keyword_set: null`;
# - the owner scans the draft and the read has its clusters, not `stale`, with no search volumes;
# - the owner applies two terms and one wrong one: the two are added to the listing's search
#   terms as one new version, the wrong one is skipped `low_relevance`; a replay of the key names
#   the same version;
# - the listing holds both terms and waits for approval; the set now reads `stale`, and an apply
#   on the older version is 409 `STALE_VERSION`;
# - the owner, who applied them, may not approve (`MAKER_CHECKER_VIOLATION`, though the operator
#   drafted the listing); a second member (the reviewer) approves the new version;
# - a tenant outside the pilot (bharat) gets 501.
#
# Needs a stack with KEYWORDS_ENABLED=pilot and LISTING_HEALTH_ENABLED=pilot with acme only in
# V2_PILOT_TENANT_IDS (for the API and the worker), the listing-health checks loaded and the stub
# pipeline: `make v2-keywords` sets up all of it. With Listing Health off for acme it prints a SKIP
# and exits 0; with keywords on for bharat too, the 501 leg is skipped.
#
# Usage: WORKER_START=<cmd> WORKER_STOP=<cmd> scripts/e2e/keywords.sh [base_url]
# No other worker may run against the stack. Local only: the base URL must be on 127.0.0.1 or
# localhost, else exit 2 before any request. Every wait gives up after 60 s. On failure it prints
# the step name and the HTTP status, never a body.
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

worktree_exports="$(scripts/ci/worktree_env.sh exports .worktree.env)" || exit 1
eval "$worktree_exports"
base="${1:-http://127.0.0.1:${API_HOST_PORT:-8000}}"
python3 scripts/ci/local_url.py "$base" || exit 2
base="${base%/}"
api="$base/api/v1"
password="devpassword123" # the demo seed's local-only password (A§5)
run="$(date +%s)$RANDOM"
sku="KTEST-KW-$run" # the test SKU prefix (ADR-0028): never a live SKU
category="ethnic_wear_kurta_sets" # the seeded category with a current Amazon template
bound=60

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

# call METHOD URL [TOKEN] [KEY] [JSON]: the status goes in $status, the body in $body.
call() {
  local method="$1" url="$2" token="${3:-}" key="${4:-}" data="${5:-}"
  local args=(-s -o "$body" -w '%{http_code}' --max-time "$bound" -X "$method"
    -H 'Accept: application/json')
  if [ -n "$token" ]; then args+=(-H "Authorization: Bearer $token"); fi
  if [ -n "$key" ]; then args+=(-H "Idempotency-Key: $key"); fi
  if [ -n "$data" ]; then args+=(-H 'Content-Type: application/json' --data-binary "$data"); fi
  status="$(curl "${args[@]}" "$url")" || status="000"
}

# json EXPR: evaluate a Python expression over the parsed body `b`; prints the result.
json() {
  python3 - "$body" "$1" <<'PY' || fail "unexpected response shape"
import json, sys
try:
    with open(sys.argv[1], encoding="utf-8") as fh:
        b = json.load(fh)
    scope = {"__builtins__": {}, "b": b, "len": len, "str": str, "all": all, "any": any, "set": set}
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
  call POST "$api/auth/login" "" "" "{\"email\": \"$1\", \"password\": \"$password\"}"
  expect 200
  json 'b["access_token"]'
}

# wait_job TOKEN JOB STATUS: poll the job envelope until STATUS, at most $bound seconds.
wait_job() {
  local deadline=$(( $(date +%s) + bound )) seen
  while :; do
    call GET "$api/jobs/$2" "$1"
    expect 200
    seen="$(json 'b["status"]')"
    if [ "$seen" = "$3" ]; then return 0; fi
    case "$seen" in succeeded|partial|failed|cancelled|dead_letter) fail "the job ended $seen, want $3" ;; esac
    if [ "$(date +%s)" -ge "$deadline" ]; then fail "the job did not reach $3 within ${bound} s"; fi
    sleep 1
  done
}

# wait_scan TOKEN SCAN: poll the scan until `succeeded`, at most $bound seconds.
wait_scan() {
  local deadline=$(( $(date +%s) + bound )) seen
  while :; do
    call GET "$api/listing-health/scans/$2" "$1"
    expect 200
    seen="$(json 'b["status"]')"
    if [ "$seen" = succeeded ]; then return 0; fi
    case "$seen" in unavailable|failed) fail "the scan ended $seen ($(json 'b["error_code"]'))" ;; esac
    if [ "$(date +%s)" -ge "$deadline" ]; then fail "the scan did not succeed within ${bound} s"; fi
    sleep 1
  done
}

not_implemented() {
  expect 501
  json 'b["error"]["type"] == "NOT_IMPLEMENTED"' >/dev/null || fail "want NOT_IMPLEMENTED"
}

# apply TOKEN KEY VERSION TERMS_JSON: apply terms of the set $set_id on that version.
apply() {
  call POST "$api/keywords/listings/$listing/apply" "$1" "$2" \
    "{\"keyword_set_id\": \"$set_id\", \"based_on_version_id\": \"$3\", \"terms\": $4}"
}

step health
status="$(curl -s -o /dev/null -w '%{http_code}' --max-time "$bound" "$base/readyz")" || status="000"
expect 200

step login_acme_owner
owner="$(login owner@acme.test)"

step switches_on_for_acme
nobody="$(python3 -c 'import uuid; print(uuid.uuid4())')"
call GET "$api/tenants/me" "$owner"
expect 200
if [ "$(json 'str(b["capabilities"]["listing_health_enabled"])')" != "True" ]; then
  echo "e2e: SKIP keywords (Listing Health is off for acme)"
  exit 0
fi
if [ "$(json 'str(b["capabilities"]["keywords_enabled"])')" != "True" ]; then
  # off is still a check: both routes answer 501, then the rest is a SKIP
  call GET "$api/keywords/listings/$nobody" "$owner"
  not_implemented
  call POST "$api/keywords/listings/$nobody/apply" "$owner" "e2e-kw-off-$run" \
    "{\"keyword_set_id\": \"$nobody\", \"based_on_version_id\": \"$nobody\", \"terms\": [\"kurta\"]}"
  not_implemented
  echo "e2e: SKIP keywords (keywords are off for acme; both 501s checked)"
  exit 0
fi

step no_token_401
call GET "$api/keywords/listings/$nobody"
expect 401

step login_acme_operator
operator="$(login operator@acme.test)"

step login_acme_reviewer
reviewer="$(login reviewer@acme.test)"

step worker_start
bash -c "$WORKER_START" || fail "the WORKER_START hook failed"
worker_running=1

step create_ktest_product_201
call POST "$api/products" "$operator" "" "{\"sku\": \"$sku\", \"title\": \"E2E Keyword Kurta Set\", \"category\": \"$category\", $PRODUCT_FACTS, \"size_chart\": $PHOTO_VIEWS_CHART}"
expect 201
product="$(json 'b["id"]')"
photo_views_upload "$api" "$operator" "$product" "e2e-kw-img-$run" "$work" || fail "the photo checklist is not met"

step generate_draft
call POST "$api/listings/generate" "$operator" "e2e-kw-gen-$run" "{\"product_id\": \"$product\", \"marketplace\": \"amazon\"}"
expect 202
listing="$(json 'b["listing_id"]')"
wait_job "$operator" "$(json 'b["job_id"]')" succeeded
call GET "$api/listings/$listing" "$operator"
expect 200
drafted="$(json 'b["current_version_id"]')"

step read_before_scan_null
call GET "$api/keywords/listings/$listing" "$operator"
expect 200
json 'b["keyword_set"] is None' >/dev/null || fail "a set before any scan"

step scan_draft
call POST "$api/listing-health/scans" "$owner" "e2e-kw-scan-$run" "{\"targets\": [{\"listing_id\": \"$listing\"}]}"
expect 202
scan="$(json 'b["data"][0]["id"]')"
wait_scan "$owner" "$scan"

step read_the_set
call GET "$api/keywords/listings/$listing" "$operator"
expect 200
json 'b["keyword_set"] is not None and b["keyword_set"]["scan_id"] == "'"$scan"'" and b["keyword_set"]["stale"] is False' >/dev/null \
  || fail "the scan left no current keyword set"
json 'all(t["source"] and t.get("volume") is None and t.get("trend") is None for c in b["keyword_set"]["clusters"] for t in c["terms"])' >/dev/null \
  || fail "a term has no source, or an invented search volume"
set_id="$(json 'b["keyword_set"]["id"]')"
first_term="$(json '[t["term"] for c in b["keyword_set"]["clusters"] if c["kind"] == "primary" for t in c["terms"]][0]')"
second_term="$(json '[t["term"] for c in b["keyword_set"]["clusters"] if c["kind"] == "primary" for t in c["terms"]][1]')"
wrong_term="$(json '[t["term"] for c in b["keyword_set"]["clusters"] if c["kind"] == "wrong_intent" for t in c["terms"]][0]')"

step apply_two_terms_200
terms="[\"$first_term\", \"$second_term\", \"$wrong_term\"]"
apply "$owner" "e2e-kw-apply-$run" "$drafted" "$terms"
expect 200
json 'b["added"] == ["'"$first_term"'", "'"$second_term"'"]' >/dev/null || fail "want both terms added"
json 'b["skipped"] == [{"term": "'"$wrong_term"'", "reason": "low_relevance"}]' >/dev/null \
  || fail "the wrong term was not skipped"
version="$(json 'b["version_id"]')"
[ "$version" != "$drafted" ] || fail "the apply made no new version"

step apply_replay_same_version
apply "$owner" "e2e-kw-apply-$run" "$drafted" "$terms"
expect 200
[ "$(json 'b["version_id"]')" = "$version" ] || fail "the replay named another version"

step new_version_waits_for_approval
call GET "$api/listings/$listing" "$operator"
expect 200
json 'b["current_version_id"] == "'"$version"'" and b["approved_version_id"] is None' >/dev/null \
  || fail "the new version is not the current, unapproved one"
json '"'"$first_term"'" in b["content"]["keywords"]["search_terms"] and "'"$second_term"'" in b["content"]["keywords"]["search_terms"]' >/dev/null \
  || fail "the listing does not hold both terms"

step older_version_409
call GET "$api/keywords/listings/$listing" "$operator"
expect 200
json 'b["keyword_set"]["stale"] is True' >/dev/null || fail "the set is not stale after the edit"
apply "$owner" "e2e-kw-stale-$run" "$drafted" "[\"$first_term\"]"
expect 409
json 'b["error"]["type"] == "STALE_VERSION"' >/dev/null || fail "want STALE_VERSION"

step who_applied_may_not_approve
approve="{\"items\": [{\"listing_id\": \"$listing\", \"listing_version_id\": \"$version\", \"decision\": \"approve\"}]}"
call POST "$api/listings/approve" "$owner" "e2e-kw-own-$run" "$approve"
expect 200
json 'b["items"][0]["error"]["error_code"] == "MAKER_CHECKER_VIOLATION"' >/dev/null \
  || fail "want MAKER_CHECKER_VIOLATION"

step reviewer_approves_200
call POST "$api/listings/approve" "$reviewer" "e2e-kw-rev-$run" "$approve"
expect 200
json 'b["items"][0]["http_status"] == 200' >/dev/null || fail "the reviewer's approve was refused"
call GET "$api/listings/$listing" "$owner"
expect 200
json 'b["approved_version_id"] == "'"$version"'"' >/dev/null || fail "the approved version is another one"

step worker_stop
bash -c "$WORKER_STOP" || fail "the WORKER_STOP hook failed"
worker_running=0

step bharat_not_in_pilot_501
bharat="$(login owner@bharat.test)"
call GET "$api/tenants/me" "$bharat"
expect 200
if [ "$(json 'str(b["capabilities"]["keywords_enabled"])')" = "True" ]; then
  echo "e2e: SKIP bharat_not_in_pilot_501 (keywords are on for bharat)"
else
  call GET "$api/keywords/listings/$listing" "$bharat"
  not_implemented
fi

echo "e2e: keywords OK (listing $listing)"
