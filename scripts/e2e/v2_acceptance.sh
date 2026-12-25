#!/usr/bin/env bash
# W4-V1 (v2-8 AC14, T21): the V2 acceptance run, Weeks 1-4 seller flows, HTTP only, on the stub
# pipeline and the local fake marketplace, test tenant acme only (never a real brand).
# `make v2-acceptance` runs it on a fresh stack (scripts/e2e/lib/v2_acceptance_run.sh); `make e2e`
# skips it. The legs, in order (each prints `ok <leg>`):
#
#   switches_as_expected     /tenants/me: acme has every V2_ON capability and no V2_OFF one
#                            (scripts/e2e/lib/v2_switches.sh), bharat has none, and so has acme on
#                            the flag-off API. A wrong set fails here, so a later SKIP is never
#                            a silent pass
#   listing_health           scripts/e2e/listing_health.sh: scan one, scan selected, report,
#                            history, Fix with Kuinn on the stub engine, a second member approves,
#                            publish to the fake, verified live
#   monitor_listing_published  a KTEST kurta drafted, approved by the reviewer, published to the
#                            fake and synced: its first snapshot is BUYABLE at 499.00
#   catalog_import           a fake live edit (the live listing loses BUYABLE, price 549.00), then
#                            the catalog import reads the account (the live SKU and two listings
#                            Kuinn did not make): 202, a replay of the key names the same job, the
#                            job succeeds
#   snapshots_list           the two imported SKUs read `in_kuinn: false`, the live SKU names its
#                            Kuinn listing
#   scan_selected_snapshots  one scan of both imported snapshots; each report is read
#   bring_into_kuinn         adopt the first imported snapshot (its row carries bullets and a
#                            description: adopt refuses a read without them, 422 at
#                            `content.bullets`): 201 `created`, the same SKU again
#                            (a new key) is 200 with the same ids, the new Kuinn listing reads back
#   monitor_pass             MONITOR_ONCE queues the daily pass; the live listing gets one open
#                            LISTING_NOT_BUYABLE monitor alert
#   alert_acknowledge        acknowledge 200 (lifecycle `acknowledged`), a repeat changes nothing;
#                            the timeline holds `buyable_lost` and `price_change`
#   keywords                 scripts/e2e/keywords.sh: no set before a scan, the scan's set, two terms
#                            added as one new version that a second member approves, 501 for bharat
#   ai_spend                 scripts/e2e/ai_spend.sh (AI_SPEND_SCAN_RUNS=none: the stub records
#                            no scan run)
#   spend_split              decision 18(a): scans.used = today's health_scan_spend, brand is the
#                            drafting day only (scans excluded), total = brand + scans. Never
#                            `scans > 0`: the stub's scans cost 0
#   categories               scripts/e2e/categories.sh: the picker, the category request
#   competitors_off_501      scripts/e2e/competitors.sh with competitors off: both routes 501
#   profit_fees_not_set      scripts/e2e/profit.sh: profit tier A, every table `not_set`, the
#                            check `fees_not_set` with every amount null (never 0)
#   every_switch_off_501     the flag-off API (every V2 switch off): one route per switch is 501.
#                            New categories has no 501 route (its rows are listed off);
#                            categories.sh checks that once the registry has a gated row
#
# Each flow script must end with its own OK line (competitors: its off SKIP line); a SKIP outside
# the few named per flow fails the leg. The limiter is reset (RESET_LIMITS) before each flow, as
# `make e2e` does before each script.
#
# Needs: the stack from scripts/e2e/lib/v2_acceptance_run.sh (the e2e profile: `make seed`, the
# listing-health checks loaded, the V2_ON switches pilot with acme only in V2_PILOT_TENANT_IDS,
# V2_OFF off), its fake marketplace (FAKE_URL), the worker hooks, MONITOR_ONCE (one run of the
# daily monitor schedule) and FLAG_OFF_URL (an API on the same database with every V2 switch off).
#
# Usage: FAKE_URL=<fake> WORKER_START=<cmd> WORKER_STOP=<cmd> MONITOR_ONCE=<cmd>
#   FLAG_OFF_URL=<flag-off API> [RESET_LIMITS=<cmd>] scripts/e2e/v2_acceptance.sh [base_url]
# No other worker may run against the stack. Local only: every URL must be on 127.0.0.1 or
# localhost, else exit 2 before any request. Every wait gives up after 60 s (120 s for the catalog
# import). On failure it prints the leg, the step and the HTTP status, never a body.
set -euo pipefail
cd "$(dirname "$0")/../.."
# shellcheck source=scripts/e2e/lib/product_facts.sh
. scripts/e2e/lib/product_facts.sh
# shellcheck source=scripts/e2e/lib/photo_views.sh
. scripts/e2e/lib/photo_views.sh
# shellcheck source=scripts/e2e/lib/v2_switches.sh
. scripts/e2e/lib/v2_switches.sh

usage() {
  echo "usage: FAKE_URL=<fake> WORKER_START=<cmd> WORKER_STOP=<cmd> MONITOR_ONCE=<cmd> FLAG_OFF_URL=<url> $0 [base_url]" >&2
  exit 2
}
[ -n "${FAKE_URL:-}" ] && [ -n "${WORKER_START:-}" ] && [ -n "${WORKER_STOP:-}" ] \
  && [ -n "${MONITOR_ONCE:-}" ] && [ -n "${FLAG_OFF_URL:-}" ] || usage

worktree_exports="$(scripts/ci/worktree_env.sh exports .worktree.env)" || exit 1
eval "$worktree_exports"
base="${1:-http://127.0.0.1:${API_HOST_PORT:-8000}}"
python3 scripts/ci/local_url.py "$base" || exit 2
base="${base%/}"
fake="${FAKE_URL%/}"
python3 scripts/ci/local_url.py "$fake" || exit 2
off="${FLAG_OFF_URL%/}"
python3 scripts/ci/local_url.py "$off" || exit 2
api="$base/api/v1"
reset_limits="${RESET_LIMITS:-scripts/ci/reset_rate_limits.sh}"
password="devpassword123" # the demo seed's local-only password (A§5)
run="$(date +%s)$RANDOM"
prefix="KTEST-V2-$run" # the test SKU prefix (ADR-0028): never a live SKU
seller="E2EV2$run"
live_sku="$prefix-LIVE"
cat_a="$prefix-CAT-A"
cat_b="$prefix-CAT-B"
category="ethnic_wear_kurta_sets" # the seeded category with a current, mapped Amazon template
bound=60
import_bound=120

work="$(mktemp -d)"
worker_running=0
account=""
owner=""
cleanup() {
  curl -s -o /dev/null --max-time 10 -X POST -H 'Content-Type: application/json' \
    --data-binary "{\"prefix\": \"$prefix\"}" "$fake/__control/reset" || true
  curl -s -o /dev/null --max-time 10 -X POST -H 'Content-Type: application/json' \
    --data-binary '{"spapi_catalog_listings": {"rows": []}}' "$fake/__control" || true
  if [ "$worker_running" -eq 1 ]; then bash -c "$WORKER_STOP" || true; fi
  if [ -n "$account" ] && [ -n "$owner" ]; then
    curl -s -o /dev/null --max-time 10 -X POST -H "Authorization: Bearer $owner" \
      "$api/marketplaces/accounts/$account/revoke" || true
  fi
  rm -rf "$work"
}
trap cleanup EXIT
body="$work/body.json"
current="setup"
leg_name="setup"
status=""
location=""

# leg NAME: a new leg; ok: the leg passed.
leg() {
  leg_name="$1"
  current="$1"
  echo "v2: leg $leg_name"
}

ok() {
  echo "ok $leg_name"
}

step() {
  current="$1"
  echo "v2: step $leg_name/$current"
}

fail() {
  echo "v2: FAILED at leg $leg_name, step $current (HTTP status ${status:-none}): $1" >&2
  exit 1
}

expect() {
  if [ "$status" != "$1" ]; then fail "want HTTP $1"; fi
}

# call METHOD URL [TOKEN] [KEY] [JSON]: the status goes in $status, the body in $body and the
# redirect target in $location.
call() {
  local method="$1" url="$2" token="${3:-}" key="${4:-}" data="${5:-}" out
  local args=(-s -o "$body" -w '%{http_code} %{redirect_url}' --max-time "$bound" -X "$method"
    -H 'Accept: application/json')
  if [ -n "$token" ]; then args+=(-H "Authorization: Bearer $token"); fi
  if [ -n "$key" ]; then args+=(-H "Idempotency-Key: $key"); fi
  if [ -n "$data" ]; then args+=(-H 'Content-Type: application/json' --data-binary "$data"); fi
  out="$(curl "${args[@]}" "$url")" || out="000 "
  status="${out%% *}"
  location="${out#* }"
}

# _eval EXPR: evaluate a Python expression over the parsed body `b` (`D` is Decimal, for money
# strings); prints the result, exits non-zero when it is false or does not evaluate.
_eval() {
  python3 - "$body" "$1" <<'PY'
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

# json EXPR: as _eval, failing the step on a false or bad expression.
json() {
  _eval "$1" || fail "unexpected response shape"
}

# check MESSAGE EXPR: fail the step with MESSAGE unless EXPR is true over the last body.
check() {
  _eval "$2" >/dev/null || fail "$1"
}

not_implemented() {
  expect 501
  check "want NOT_IMPLEMENTED" 'b["error"]["type"] == "NOT_IMPLEMENTED"'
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

# capabilities_are ON OFF: the last /tenants/me body has each name in ON true and in OFF false.
capabilities_are() {
  local name
  for name in $1; do
    check "$name is not on" 'b["capabilities"]["'"$name"'"] is True'
  done
  for name in $2; do
    check "$name is not off" 'b["capabilities"]["'"$name"'"] is False'
  done
}

# wait_job TOKEN JOB STATUS [BOUND]: poll the job envelope until STATUS.
wait_job() {
  local deadline=$(($(date +%s) + ${4:-$bound})) seen
  while :; do
    call GET "$api/jobs/$2" "$1"
    expect 200
    seen="$(json 'b["status"]')"
    if [ "$seen" = "$3" ]; then return 0; fi
    case "$seen" in succeeded | partial | failed | cancelled | dead_letter) fail "the job ended $seen, want $3" ;; esac
    if [ "$(date +%s)" -ge "$deadline" ]; then fail "the job did not reach $3 in time"; fi
    sleep 1
  done
}

# wait_scan TOKEN SCAN: poll the scan until `succeeded`.
wait_scan() {
  local deadline=$(($(date +%s) + bound)) seen
  while :; do
    call GET "$api/listing-health/scans/$2" "$1"
    expect 200
    seen="$(json 'b["status"]')"
    if [ "$seen" = "succeeded" ]; then return 0; fi
    case "$seen" in unavailable | failed) fail "the scan ended $seen" ;; esac
    if [ "$(date +%s)" -ge "$deadline" ]; then fail "the scan did not succeed within ${bound} s"; fi
    sleep 1
  done
}

fake_control() {
  call POST "$fake/__control" "" "" "$1"
  expect 200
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

# run_flow NAME ALLOWED_SKIPS WANT SCRIPT [VAR=VALUE...]: reset the limiter, run a flow script
# against this stack (its own worker hooks) and keep its output. It must exit 0 and print a line
# that starts with WANT; any other SKIP line that does not match the ERE ALLOWED_SKIPS ("" allows
# none) fails the leg.
run_flow() {
  local name="$1" allowed="$2" want="$3" script="$4" log="$work/$1.log" extra
  shift 4
  bash -c "$reset_limits \"\$1\"" _ "$base" >/dev/null || fail "the limiter reset failed"
  current="run_$name"
  if ! env "$@" "$script" "$base" >"$log" 2>&1; then
    cat "$log"
    fail "$script failed"
  fi
  cat "$log"
  awk -v want="$want" 'index($0, want) == 1 { found = 1 } END { exit !found }' "$log" \
    || fail "$script did not print: $want"
  extra="$(grep '^e2e: SKIP ' "$log" | grep -vxF "$want" || true)"
  if [ -n "$allowed" ]; then extra="$(printf '%s\n' "$extra" | grep -vE "$allowed" || true)"; fi
  if [ -n "$extra" ]; then fail "$script skipped a leg this run needs: $extra"; fi
}

# own_listing_published SKU: a product (size chart and photos), a stub draft, the reviewer's
# approval, the operator's publish to the fake and a status sync; sets $listing_id.
own_listing_published() {
  local product job version
  call POST "$api/products" "$operator" "" "{\"sku\": \"$1\", \"title\": \"E2E V2 Kurta Set\", \"category\": \"$category\", $PRODUCT_FACTS, \"size_chart\": $PHOTO_VIEWS_CHART}"
  expect 201
  product="$(json 'b["id"]')"
  photo_views_upload "$api" "$operator" "$product" "e2e-v2-img-$1" "$work" || fail "the photo checklist is not met"
  call POST "$api/listings/generate" "$operator" "e2e-v2-gen-$1" "{\"product_id\": \"$product\", \"marketplace\": \"amazon\"}"
  expect 202
  job="$(json 'b["job_id"]')"
  listing_id="$(json 'b["listing_id"]')"
  wait_job "$operator" "$job" succeeded
  call GET "$api/listings/$listing_id" "$operator"
  expect 200
  version="$(json 'b["current_version_id"]')"
  call POST "$api/listings/approve" "$reviewer" "e2e-v2-approve-$1" \
    "{\"items\": [{\"listing_id\": \"$listing_id\", \"listing_version_id\": \"$version\", \"decision\": \"approve\"}]}"
  expect 200
  check "the reviewer's approve was refused" 'b["items"][0]["http_status"] == 200'
  call POST "$api/listings/publish" "$operator" "e2e-v2-pub-$1" "{\"items\": [{\"listing_id\": \"$listing_id\", \"listing_version_id\": \"$version\"}]}"
  expect 202
  wait_job "$operator" "$(json 'b["items"][0]["job_id"]')" succeeded
  call POST "$api/listings/$listing_id/refresh-status" "$operator" "e2e-v2-sync-$1"
  expect 202
  wait_job "$operator" "$(json 'b["job_id"]')" succeeded
}

# snapshot_of SKU: the id of the SKU's snapshot in the last snapshots page (empty when none).
snapshot_of() {
  json '([s["id"] for s in b["data"] if s["seller_sku"] == "'"$1"'"] or [None])[0]'
}

# ---- switches_as_expected ----
leg switches_as_expected
step health
status="$(curl -s -o /dev/null -w '%{http_code}' --max-time "$bound" "$base/readyz")" || status="000"
expect 200
step fake_health
status="$(curl -s -o /dev/null -w '%{http_code}' --max-time "$bound" "$fake/healthz")" || status="000"
expect 200
step flag_off_health
status="$(curl -s -o /dev/null -w '%{http_code}' --max-time "$bound" "$off/readyz")" || status="000"
expect 200
bash -c "$reset_limits \"\$1\"" _ "$base" >/dev/null || fail "the limiter reset failed"
step acme_capabilities
owner="$(login owner@acme.test)"
call GET "$api/tenants/me" "$owner"
expect 200
capabilities_are "$V2_ON" "$V2_OFF"
step bharat_capabilities
bharat="$(login owner@bharat.test)"
call GET "$api/tenants/me" "$bharat"
expect 200
capabilities_are "" "$V2_ON $V2_OFF"
step flag_off_capabilities
call GET "$off/api/v1/tenants/me" "$owner"
expect 200
capabilities_are "" "$V2_ON $V2_OFF"
ok

# ---- listing_health (Week 1-2: scan one, scan selected, report, fix, approve, verify) ----
leg listing_health
run_flow listing_health '\(HEALTH_FIX_MODE=stub\)$' "e2e: listing_health OK" \
  scripts/e2e/listing_health.sh HEALTH_FIX_MODE=stub
ok

# ---- Week 2: a live listing, the catalog import, snapshots, adopt, the monitor ----
leg monitor_listing_published
bash -c "$reset_limits \"\$1\"" _ "$base" >/dev/null || fail "the limiter reset failed"
step login_members
owner="$(login owner@acme.test)"
operator="$(login operator@acme.test)"
reviewer="$(login reviewer@acme.test)"
step cleanup_live_amazon
call GET "$api/marketplaces/accounts?limit=200" "$owner"
expect 200
for stale in $(json '" ".join(a["id"] for a in b["data"] if a["marketplace"] == "amazon" and a["status"] != "revoked")'); do
  call POST "$api/marketplaces/accounts/$stale/revoke" "$owner"
  expect 200
done
step connect_fake_amazon
account="$(connect_confirm "$owner")"
step worker_start
bash -c "$WORKER_START" || fail "the WORKER_START hook failed"
worker_running=1
step publish_and_sync
fake_control "{\"spapi_get\": {\"$live_sku\": \"buyable\"}, \"spapi_offer\": {\"$live_sku\": \"499.00\"}}"
own_listing_published "$live_sku"
live="$listing_id"
call GET "$api/listings/$live" "$operator"
expect 200
check "the synced listing has no ASIN" 'b["external_id"] is not None and b["external_id"] != ""'
ok

leg catalog_import
step fake_live_edit
# the live listing loses BUYABLE and its price moves; two more listings Kuinn did not make
fake_control "$(python3 - "$live_sku" "$cat_a" "$cat_b" <<'PY'
import json, sys
live, a, b = sys.argv[1:]
print(json.dumps({
    "spapi_get": {live: "discoverable"},
    "spapi_offer": {live: "549.00"},
    "spapi_catalog_listings": {"rows": [
        {"sku": live, "status": "Active", "item_name": "E2E V2 Kurta Set", "price": "549.00"},
        {"sku": a, "asin": "B0V2CATA01", "status": "Active",
         "item_name": "Navy Cotton T-shirt for Men", "price": "399.00",
         "bullets": ["Soft 100% cotton, regular fit", "Machine wash cold"],
         "description": "A navy round-neck cotton T-shirt for everyday wear."},
        {"sku": b, "asin": "B0V2CATB01", "status": "Active",
         "item_name": "Grey Cotton T-shirt for Men", "price": "449.00"},
    ]},
}))
PY
)"
step import_202
call POST "$api/listing-health/catalog-imports" "$owner" "e2e-v2-import-$run" "{\"marketplace_account_id\": \"$account\"}"
expect 202
import_job="$(json 'b["job_id"]')"
step import_replay_same_job
call POST "$api/listing-health/catalog-imports" "$owner" "e2e-v2-import-$run" "{\"marketplace_account_id\": \"$account\"}"
expect 202
[ "$(json 'b["job_id"]')" = "$import_job" ] || fail "the replay named another job"
step import_succeeded
wait_job "$owner" "$import_job" succeeded "$import_bound"
ok

leg snapshots_list
call GET "$api/listing-health/snapshots?marketplace_account_id=$account&limit=200" "$owner"
expect 200
snap_a="$(snapshot_of "$cat_a")"
snap_b="$(snapshot_of "$cat_b")"
[ -n "$snap_a" ] && [ -n "$snap_b" ] || fail "an imported SKU has no snapshot"
check "an imported SKU reads in Kuinn" 'all(s["in_kuinn"] is False and s["listing_id"] is None and s["origin"] == "catalog_import" for s in b["data"] if s["seller_sku"] in ("'"$cat_a"'", "'"$cat_b"'"))'
check "the live SKU does not name its listing" 'any(s["seller_sku"] == "'"$live_sku"'" and s["in_kuinn"] is True and s["listing_id"] == "'"$live"'" for s in b["data"])'
ok

leg scan_selected_snapshots
call POST "$api/listing-health/scans" "$owner" "e2e-v2-scan-$run" "{\"targets\": [{\"snapshot_id\": \"$snap_a\"}, {\"snapshot_id\": \"$snap_b\"}]}"
expect 202
check "want one scan per target" 'len(b["data"]) == 2'
scans="$(json '" ".join(s["id"] for s in b["data"])')"
for scan in $scans; do
  wait_scan "$owner" "$scan"
  check "the report has no band" 'b["report"] is not None and b["band"] is not None'
done
ok

leg bring_into_kuinn
step adopt_201
call POST "$api/listing-health/snapshots/$snap_a/adopt" "$operator" "e2e-v2-adopt-$run"
expect 201
check "want created" 'b["created"] is True'
adopted="$(json 'b["listing_id"]')"
adopted_product="$(json 'b["product_id"]')"
step adopt_again_200_same_ids
call POST "$api/listing-health/snapshots/$snap_a/adopt" "$operator" "e2e-v2-adopt2-$run"
expect 200
check "the second adopt made something new" 'b["created"] is False and b["listing_id"] == "'"$adopted"'" and b["product_id"] == "'"$adopted_product"'"'
step adopted_listing_read
# the snapshot row names the listing only from its next read (listing_snapshots.should_insert),
# so the Kuinn listing itself is read: the import's ASIN, on Amazon, in tshirts (SHIRT maps it)
call GET "$api/listings/$adopted" "$operator"
expect 200
check "the adopted listing is not the imported one" 'b["product_id"] == "'"$adopted_product"'" and b["marketplace"] == "amazon" and b["external_id"] == "B0V2CATA01" and b["category"] == "tshirts"'
ok

leg monitor_pass
step monitor_once
bash -c "$MONITOR_ONCE" || fail "the MONITOR_ONCE hook failed"
step wait_not_buyable_alert
deadline=$(($(date +%s) + bound))
alert=""
while [ -z "$alert" ]; do
  call GET "$api/monitoring/alerts?listing_id=$live&state=open" "$owner"
  expect 200
  alert="$(json '([a["id"] for a in b["data"] if a["error_code"] == "LISTING_NOT_BUYABLE" and a["source"] == "monitor"] or [None])[0]')"
  if [ -n "$alert" ]; then break; fi
  if [ "$(date +%s)" -ge "$deadline" ]; then fail "no LISTING_NOT_BUYABLE alert within ${bound} s"; fi
  sleep 1
done
check "the alert is not open" '[a for a in b["data"] if a["id"] == "'"$alert"'"][0]["lifecycle"] == "open"'
step worker_stop
bash -c "$WORKER_STOP" || fail "the WORKER_STOP hook failed"
worker_running=0
ok

leg alert_acknowledge
step acknowledge_200
call POST "$api/monitoring/alerts/$alert/acknowledge" "$owner"
expect 200
check "want acknowledged" 'b["lifecycle"] == "acknowledged" and b["acknowledged_at"] is not None and b["status"] == "open"'
acked_at="$(json 'b["acknowledged_at"]')"
step acknowledge_again_unchanged
call POST "$api/monitoring/alerts/$alert/acknowledge" "$owner"
expect 200
check "a repeat moved the acknowledgement" 'b["lifecycle"] == "acknowledged" and b["acknowledged_at"] == "'"$acked_at"'"'
step timeline_events
call GET "$api/monitoring/listings/$live/timeline?limit=50" "$owner"
expect 200
check "no buyable_lost event" 'any(e["kind"] == "buyable_lost" for e in b["data"])'
check "no price_change event" 'any(e["kind"] == "price_change" for e in b["data"])'
step revoke_fake_amazon
call POST "$api/marketplaces/accounts/$account/revoke" "$owner"
expect 200
account=""
ok

leg keywords
run_flow keywords "" "e2e: keywords OK" scripts/e2e/keywords.sh
ok

# ---- Week 3: AI spend, categories ----
leg ai_spend
run_flow ai_spend '\(AI_SPEND_SCAN_RUNS=none\)$' "e2e: ai_spend OK" scripts/e2e/ai_spend.sh \
  AI_SPEND_SCAN_RUNS=none "FLAG_OFF_URL=$off"
ok

leg spend_split
bash -c "$reset_limits \"\$1\"" _ "$base" >/dev/null || fail "the limiter reset failed"
owner="$(login owner@acme.test)"
# no worker runs and every job of this run ended, so no reservation is open
call GET "$api/analytics/ai-spend" "$owner"
expect 200
check "scans is not today's health_scan_spend" 'D(b["scans"]["used_usd"]) == D(b["days"][-1]["scan_spent_usd"]) and b["scans"]["spent_usd"] is None and b["scans"]["reserved_usd"] is None'
check "brand holds scan spend" 'D(b["brand"]["spent_usd"]) == D(b["days"][-1]["drafting_spent_usd"])'
check "total is not brand + scans" 'D(b["total"]["used_usd"]) == D(b["brand"]["used_usd"]) + D(b["scans"]["used_usd"])'
ok

leg categories
run_flow categories '(no registry row is gated|no gated registry row yet|ENFORCE_SUPPORT_LEVEL|pack_version_recorded|request_off_501 \(category requests are on for acme\)|gated_recategorize_422_when_off \(NEW_CATEGORIES_ENABLED is on for acme\))' \
  "e2e: categories OK" scripts/e2e/categories.sh "FLAG_OFF_URL=$off"
ok

# ---- Week 4: competitors (off), profit tier A ----
leg competitors_off_501
run_flow competitors "" "e2e: SKIP competitors (competitors are off for acme; both 501s checked)" \
  scripts/e2e/competitors.sh "FAKE_URL=$fake"
ok

leg profit_fees_not_set
run_flow profit "" "e2e: profit OK" scripts/e2e/profit.sh "FLAG_OFF_URL=$off"
ok

# ---- every switch off: one route per V2 switch on the flag-off API ----
leg every_switch_off_501
bash -c "$reset_limits \"\$1\"" _ "$base" >/dev/null || fail "the limiter reset failed"
owner="$(login owner@acme.test)"
nobody="$(python3 -c 'import uuid; print(uuid.uuid4())')"
oapi="$off/api/v1"
step listing_health_scans
call POST "$oapi/listing-health/scans" "$owner" "e2e-v2-off-scan-$run" "{\"targets\": [{\"listing_id\": \"$live\"}]}"
not_implemented
step catalog_import
call POST "$oapi/listing-health/catalog-imports" "$owner" "e2e-v2-off-import-$run" "{\"marketplace_account_id\": \"$nobody\"}"
not_implemented
step snapshots
call GET "$oapi/listing-health/snapshots" "$owner"
not_implemented
step adopt
call POST "$oapi/listing-health/snapshots/$nobody/adopt" "$owner" "e2e-v2-off-adopt-$run"
not_implemented
step fixes
call GET "$oapi/listing-health/fixes" "$owner"
not_implemented
step monitoring
call GET "$oapi/monitoring/alerts" "$owner"
not_implemented
step keywords
call GET "$oapi/keywords/listings/$live" "$owner"
not_implemented
step ai_spend
call GET "$oapi/analytics/ai-spend" "$owner"
not_implemented
step category_requests
call POST "$oapi/catalog/category-requests" "$owner" "e2e-v2-off-req-$run" '{"words": "KTEST missing category"}'
not_implemented
step competitors
call GET "$oapi/competitors/listings/$live" "$owner"
not_implemented
step profit
call GET "$oapi/profit/fee-tables" "$owner"
not_implemented
ok

echo "v2: v2_acceptance OK (live listing $live, adopted $adopted)"
