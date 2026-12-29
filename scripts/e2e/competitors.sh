#!/usr/bin/env bash
# W3CA-32 the competitor view, HTTP only against the local fake marketplace (v2-6; test tenant
# acme only, never a real brand). An acme owner connects Amazon on the fake (its own seller); an
# operator makes two products with a test SKU (`KTEST-` prefix), drafts them on the stub
# pipeline, a second member (the reviewer) approves them, the operator publishes both and syncs
# them, so each has its ASIN. The fake then answers the catalog item of each ASIN, 12 kurtas of
# the same product type for the search terms the product's facts give, and a price for each. Then:
# - with the switch off for acme, both routes are 501 `NOT_IMPLEMENTED` (then a SKIP and exit 0);
# - no token is 401; the reviewer's refresh is 403 (refresh needs product:import);
# - before any refresh the read has `comparables: null`;
# - the first listing's refresh is 202 with a job, a replay of its key answers the same job, the
#   job succeeds, and the read has at most 10 comparables, none of them the own ASIN, `pricing:
#   ok` and a price position (min <= median <= max, the own place);
# - a second refresh of it (a new key) is 429 `RATE_LIMITED` with `Retry-After` (the 6 h
#   cooldown, Q13);
# - a third product with no listing (V2 week 2 T15): its refresh is 202, the job succeeds, the read
#   has 1 to 10 comparables with its saved price placed;
# - the fake refuses every pricing read (403) and the second listing's refresh stores `pricing:
#   role_missing`, `pricing_role_missing` and no price position;
# - a tenant outside the pilot (bharat) gets 501.
# The account is revoked and the run's SKUs removed from the fake at the end.
#
# Needs a stack with COMPETITORS_ENABLED=pilot and LISTING_HEALTH_ENABLED=pilot with acme only in
# V2_PILOT_TENANT_IDS (FRESH_ENV_FILE sets them for the API and the worker), the Amazon
# `catalog_search` and `read_offer` capabilities usable (`capabilities load`, which the prod migrate
# job runs and a fresh stack does not), and the stub pipeline: `make v2-competitors` sets up all of it. With Listing
# Health off for acme it prints a SKIP and exits 0; with competitors on for bharat too, the 501
# leg is skipped.
#
# Usage: FAKE_URL=<fake> WORKER_START=<cmd> WORKER_STOP=<cmd> scripts/e2e/competitors.sh [base_url]
# No other worker may run against the stack. Local only: the base URL and the fake must be on
# 127.0.0.1 or localhost, else exit 2 before any request. Every wait gives up after 60 s. On
# failure it prints the step name and the HTTP status, never a body.
set -euo pipefail
cd "$(dirname "$0")/../.."
# shellcheck source=scripts/e2e/lib/product_facts.sh
. scripts/e2e/lib/product_facts.sh
# shellcheck source=scripts/e2e/lib/photo_views.sh
. scripts/e2e/lib/photo_views.sh

usage() {
  echo "usage: FAKE_URL=<fake> WORKER_START=<cmd> WORKER_STOP=<cmd> $0 [base_url]" >&2
  exit 2
}
[ -n "${FAKE_URL:-}" ] && [ -n "${WORKER_START:-}" ] && [ -n "${WORKER_STOP:-}" ] || usage

worktree_exports="$(scripts/ci/worktree_env.sh exports .worktree.env)" || exit 1
eval "$worktree_exports"
base="${1:-http://127.0.0.1:${API_HOST_PORT:-8000}}"
python3 scripts/ci/local_url.py "$base" || exit 2
base="${base%/}"
fake="${FAKE_URL%/}"
python3 scripts/ci/local_url.py "$fake" || exit 2
api="$base/api/v1"
password="devpassword123" # the demo seed's local-only password (A§5)
run="$(date +%s)$RANDOM"
prefix="KTEST-COMP-$run" # the test SKU prefix (ADR-0028): never a live SKU
seller="E2ECOMP$run"
category="ethnic_wear_kurta_sets" # the seeded category with a current, mapped Amazon template
market="A21TJRUUN4KGV"
bound=60

work="$(mktemp -d)"
worker_running=0
account=""
cleanup() {
  curl -s -o /dev/null --max-time 10 -X POST -H 'Content-Type: application/json' \
    --data-binary "{\"prefix\": \"$prefix\", \"market\": true}" "$fake/__control/reset" || true
  if [ "$worker_running" -eq 1 ]; then bash -c "$WORKER_STOP" || true; fi
  rm -rf "$work"
}
trap cleanup EXIT
body="$work/body.json"
head="$work/head.txt"
current="setup"
status=""
location=""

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

# call METHOD URL [TOKEN] [KEY] [JSON]: the status goes in $status, the body in $body, the
# headers in $head and the redirect target in $location.
call() {
  local method="$1" url="$2" token="${3:-}" key="${4:-}" data="${5:-}" out
  local args=(-s -o "$body" -D "$head" -w '%{http_code} %{redirect_url}' --max-time "$bound"
    -X "$method" -H 'Accept: application/json')
  if [ -n "$token" ]; then args+=(-H "Authorization: Bearer $token"); fi
  if [ -n "$key" ]; then args+=(-H "Idempotency-Key: $key"); fi
  if [ -n "$data" ]; then args+=(-H 'Content-Type: application/json' --data-binary "$data"); fi
  out="$(curl "${args[@]}" "$url")" || out="000 "
  status="${out%% *}"
  location="${out#* }"
}

# json EXPR: evaluate a Python expression over the parsed body `b` (`D` is Decimal, for the
# amounts as Amazon gave them); prints the result.
json() {
  python3 - "$body" "$1" <<'PY' || fail "unexpected response shape"
import json, sys
from decimal import Decimal
try:
    with open(sys.argv[1], encoding="utf-8") as fh:
        b = json.load(fh)
    scope = {"__builtins__": {}, "b": b, "len": len, "str": str, "all": all, "any": any,
             "set": set, "sorted": sorted, "D": Decimal}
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

# retry_after: the Retry-After header of the last call, or empty.
retry_after() {
  tr -d '\r' < "$head" | awk -F': ' 'tolower($1) == "retry-after" {print $2}'
}

query() {
  python3 - "$1" "$2" <<'PY'
import sys
from urllib.parse import parse_qs, urlsplit
print(parse_qs(urlsplit(sys.argv[1]).query).get(sys.argv[2], [""])[0])
PY
}

path_query() {
  python3 - "$1" <<'PY'
import sys
from urllib.parse import urlsplit
parts = urlsplit(sys.argv[1])
print(parts.path + ("?" + parts.query if parts.query else ""))
PY
}

login() {
  call POST "$api/auth/login" "" "" "{\"email\": \"$1\", \"password\": \"$password\"}"
  expect 200
  json 'b["access_token"]'
}

# connect_confirm TOKEN: connect Amazon on the fake (consent as $seller -> callback -> confirm);
# prints the account id.
connect_confirm() {
  local token="$1" url callback handle
  call POST "$api/marketplaces/connect" "$token" "" '{"marketplace": "amazon"}'
  expect 200
  url="$(json 'b["authorize_url"]')"
  case "$url" in "$fake"/*) ;; *) fail "the consent URL is not the fake's" ;; esac
  call GET "$url&seller=$seller"
  expect 302
  callback="$base$(path_query "$location")"
  call GET "$callback"
  expect 303
  handle="$(query "$location" pending)"
  [ -n "$handle" ] || fail "no pending handle"
  call POST "$api/marketplaces/connect/confirm" "$token" "" "{\"pending\": \"$handle\"}"
  expect 200
  json 'b["id"]'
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

fake_control() {
  call POST "$fake/__control" "" "" "$1"
  expect 200
}

# published SKU: a product (size chart and photos), a stub draft, the reviewer's approval, the
# operator's publish to the fake and a status sync; sets $listing_id and $asin.
published() {
  local product job version
  call POST "$api/products" "$operator" "" "{\"sku\": \"$1\", \"title\": \"E2E Competitor Kurta Set\", \"category\": \"$category\", $PRODUCT_FACTS, \"size_chart\": $PHOTO_VIEWS_CHART}"
  expect 201
  product="$(json 'b["id"]')"
  photo_views_upload "$api" "$operator" "$product" "e2e-comp-img-$1" "$work" || fail "the photo checklist is not met"
  call POST "$api/listings/generate" "$operator" "e2e-comp-gen-$1" "{\"product_id\": \"$product\", \"marketplace\": \"amazon\"}"
  expect 202
  job="$(json 'b["job_id"]')"
  listing_id="$(json 'b["listing_id"]')"
  wait_job "$operator" "$job" succeeded
  call GET "$api/listings/$listing_id" "$operator"
  expect 200
  version="$(json 'b["current_version_id"]')"
  call POST "$api/listings/approve" "$reviewer" "e2e-comp-approve-$1" \
    "{\"items\": [{\"listing_id\": \"$listing_id\", \"listing_version_id\": \"$version\", \"decision\": \"approve\"}]}"
  expect 200
  json 'b["items"][0]["http_status"] == 200' >/dev/null || fail "the reviewer's approve was refused"
  fake_control "{\"spapi_get\": {\"$1\": \"buyable\"}}"
  call POST "$api/listings/publish" "$operator" "e2e-comp-pub-$1" "{\"items\": [{\"listing_id\": \"$listing_id\", \"listing_version_id\": \"$version\"}]}"
  expect 202
  wait_job "$operator" "$(json 'b["items"][0]["job_id"]')" succeeded
  call POST "$api/listings/$listing_id/refresh-status" "$operator" "e2e-comp-sync-$1"
  expect 202
  wait_job "$operator" "$(json 'b["job_id"]')" succeeded
  call GET "$api/listings/$listing_id" "$operator"
  expect 200
  asin="$(json 'b["external_id"]')"
  [ -n "$asin" ] || fail "the synced listing has no ASIN"
}

# script_market ASIN_A ASIN_B: the catalog item of each own ASIN (product type KURTA), 12 other
# kurtas for the terms the product's own facts give (`PRODUCT_FACTS`: women, cotton, blue; the
# stub draft has no search terms of its own) and a price for every
# ASIN, as Amazon writes them.
script_market() {
  python3 - "$market" "$1" "$2" > "$work/market.json" <<'PY'
import json, sys
market, own = sys.argv[1], sys.argv[2:]
def item(asin, rank, brand):
    return {
        "summaries": [{"marketplaceId": market, "itemName": f"Cotton kurta {asin}", "brand": brand}],
        "productTypes": [{"marketplaceId": market, "productType": "KURTA"}],
        "classifications": [{"marketplaceId": market, "classifications": [
            {"classificationId": "1968255031", "displayName": "Kurtas"}]}],
        "salesRanks": [{"marketplaceId": market, "classificationRanks": [
            {"classificationId": "1968255031", "title": "Kurtas", "rank": rank}]}],
    }
others = [f"B0COMP{i:04d}" for i in range(12)]
found = [{"asin": a, **item(a, i + 1, "Other Brand")} for i, a in enumerate(others)]
print(json.dumps({
    "spapi_catalog_item": {a: item(a, 3, "Acme") for a in own},
    "spapi_catalog_keywords": {"women cotton kurta sets": found, "women blue kurta sets": found},
    "spapi_pricing": {a: {"amount": f"{400 + 25 * i}.00", "currency": "INR"}
                      for i, a in enumerate([*own, *others])},
}))
PY
  fake_control "$(cat "$work/market.json")"
}

step health
status="$(curl -s -o /dev/null -w '%{http_code}' --max-time "$bound" "$base/readyz")" || status="000"
expect 200

step fake_health
status="$(curl -s -o /dev/null -w '%{http_code}' --max-time "$bound" "$fake/healthz")" || status="000"
expect 200

step login_acme_owner
owner="$(login owner@acme.test)"

step switches_on_for_acme
call GET "$api/tenants/me" "$owner"
expect 200
if [ "$(json 'str(b["capabilities"]["listing_health_enabled"])')" != "True" ]; then
  echo "e2e: SKIP competitors (Listing Health is off for acme)"
  exit 0
fi
if [ "$(json 'str(b["capabilities"]["competitors_enabled"])')" != "True" ]; then
  # off is still a check: both routes answer 501, then the rest is a SKIP
  nobody="$(python3 -c 'import uuid; print(uuid.uuid4())')"
  call GET "$api/competitors/listings/$nobody" "$owner"
  expect 501
  json 'b["error"]["type"] == "NOT_IMPLEMENTED"' >/dev/null
  call POST "$api/competitors/listings/$nobody/refresh" "$owner" "e2e-comp-off-$run"
  expect 501
  json 'b["error"]["type"] == "NOT_IMPLEMENTED"' >/dev/null
  echo "e2e: SKIP competitors (competitors are off for acme; both 501s checked)"
  exit 0
fi

step no_token_401
call GET "$api/competitors/listings/$(python3 -c 'import uuid; print(uuid.uuid4())')"
expect 401

step cleanup_live_amazon
call GET "$api/marketplaces/accounts?limit=200" "$owner"
expect 200
for stale in $(json '" ".join(a["id"] for a in b["data"] if a["marketplace"] == "amazon" and a["status"] != "revoked")'); do
  call POST "$api/marketplaces/accounts/$stale/revoke" "$owner"
  expect 200
done

step connect_fake_amazon
account="$(connect_confirm "$owner")"

step login_acme_operator
operator="$(login operator@acme.test)"

step login_acme_reviewer
reviewer="$(login reviewer@acme.test)"

step worker_start
bash -c "$WORKER_START" || fail "the WORKER_START hook failed"
worker_running=1

step publish_two_listings
published "$prefix-A"
first="$listing_id"
first_asin="$asin"
published "$prefix-B"
second="$listing_id"
second_asin="$asin"

step script_market
script_market "$first_asin" "$second_asin"

step read_before_refresh_null
call GET "$api/competitors/listings/$first" "$operator"
expect 200
json 'b["comparables"] is None and b["cannot_measure"] == []' >/dev/null

step reviewer_refresh_403
call POST "$api/competitors/listings/$first/refresh" "$reviewer" "e2e-comp-rev-$run"
expect 403
json 'b["error"]["type"] == "PERMISSION_DENIED"' >/dev/null

step refresh_202
call POST "$api/competitors/listings/$first/refresh" "$operator" "e2e-comp-ref-$run"
expect 202
refresh_job="$(json 'b["job_id"]')"

step refresh_replay_same_job
call POST "$api/competitors/listings/$first/refresh" "$operator" "e2e-comp-ref-$run"
expect 202
[ "$(json 'b["job_id"]')" = "$refresh_job" ] || fail "the replay named another job"

step poll_refresh_succeeded
wait_job "$operator" "$refresh_job" succeeded

step read_max_10_with_position
call GET "$api/competitors/listings/$first" "$operator"
expect 200
json 'not any(r in ("marketplace_unsupported", "marketplace_access_pending") for r in b["comparables"]["cannot_measure"])' >/dev/null \
  || fail "the Amazon catalog_search or read_offer capability is not usable on this stack"
json '1 <= len(b["comparables"]["items"]) <= 10' >/dev/null || fail "want 1 to 10 comparables"
json 'all(i["asin"] != "'"$first_asin"'" for i in b["comparables"]["items"])' >/dev/null \
  || fail "the own ASIN is among the comparables"
json 'all(i["sales_rank"] >= 1 for i in [b["comparables"]["own"], *b["comparables"]["items"]])' >/dev/null \
  || fail "a sales rank of the same category is missing"
json 'b["comparables"]["pricing"] == "ok" and b["comparables"]["price_position"] is not None' >/dev/null \
  || fail "no price position"
json 'D(b["comparables"]["price_position"]["min"]["amount"]) <= D(b["comparables"]["price_position"]["median"]["amount"]) <= D(b["comparables"]["price_position"]["max"]["amount"]) and b["comparables"]["price_position"]["own"] in ("below", "within", "above")' >/dev/null \
  || fail "the price position is out of order"

step refresh_again_429
call POST "$api/competitors/listings/$first/refresh" "$operator" "e2e-comp-ref2-$run"
expect 429
json 'b["error"]["type"] == "RATE_LIMITED"' >/dev/null
wait_s="$(retry_after)"
[ -n "$wait_s" ] && [ "$wait_s" -gt 3600 ] || fail "want a Retry-After of hours (the 6 h cooldown)"

step product_no_listing_refresh
call POST "$api/products" "$operator" "" "{\"sku\": \"$prefix-C\", \"title\": \"E2E Competitor Kurta Set\", \"category\": \"$category\", $PRODUCT_FACTS}"
expect 201
product="$(json 'b["id"]')"
call POST "$api/competitors/products/$product/refresh" "$operator" "e2e-comp-prod-$run"
expect 202
wait_job "$operator" "$(json 'b["job_id"]')" succeeded
call GET "$api/competitors/products/$product" "$operator"
expect 200
json '1 <= len(b["comparables"]["items"]) <= 10 and b["comparables"]["pricing"] == "ok"' >/dev/null \
  || fail "want 1 to 10 comparables of the product"
json 'b["comparables"]["price_position"]["own_source"]["source"] == "kuinn"' >/dev/null \
  || fail "the product's saved price is not placed"

step pricing_403_role_missing
fake_control '{"spapi_market_fail": {"pricing_competitive_get": "403"}}'
call POST "$api/competitors/listings/$second/refresh" "$operator" "e2e-comp-ref3-$run"
expect 202
wait_job "$operator" "$(json 'b["job_id"]')" succeeded
call GET "$api/competitors/listings/$second" "$operator"
expect 200
json 'b["comparables"]["pricing"] == "role_missing" and "pricing_role_missing" in b["comparables"]["cannot_measure"] and b["comparables"]["price_position"] is None' >/dev/null \
  || fail "a pricing 403 did not store role_missing"

step worker_stop
bash -c "$WORKER_STOP" || fail "the WORKER_STOP hook failed"
worker_running=0

step revoke_fake_amazon
call POST "$api/marketplaces/accounts/$account/revoke" "$owner"
expect 200

step bharat_not_in_pilot_501
bharat="$(login owner@bharat.test)"
call GET "$api/tenants/me" "$bharat"
expect 200
if [ "$(json 'str(b["capabilities"]["competitors_enabled"])')" = "True" ]; then
  echo "e2e: SKIP bharat_not_in_pilot_501 (competitors are on for bharat)"
else
  call GET "$api/competitors/listings/$first" "$bharat"
  expect 501
  json 'b["error"]["type"] == "NOT_IMPLEMENTED"' >/dev/null
fi

echo "e2e: competitors OK (listings $first $second)"
