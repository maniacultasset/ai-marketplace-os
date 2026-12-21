#!/usr/bin/env bash
# W4-P4 PROFIT-14 the profit check, tier A, HTTP only (v2-6; test tenant acme only, never a real
# brand). Nothing is created or stored: the check reads only, and the fee-table update is a stub.
# - with PROFIT off for acme, the three profit routes (calculate, the fee-table list and the
#   update) are 501 `NOT_IMPLEMENTED` (then a SKIP and exit 0; the default stack);
# - no token is 401;
# - the fee-table list reads every pair `not_set`, version 0, no rules, with an etag, and the
#   seeded amazon kurta set pair is in it (Kuinn seeds no fee or rate, Q37);
# - the check for that pair answers `fee_source` `none` with `fees_not_set` and every fee and
#   fee-dependent amount null, never 0 (Q47); a price above the MRP adds `price_above_mrp`;
#   one of acme's listings, when it has one, answers the same;
# - an unknown pair and a float price are 422; the operator's update is 403 and the owner's is
#   501 (a stub until PROFIT-B5);
# - a tenant outside the pilot (bharat) gets 501 on the check and the list, and so does the
#   flag-off API (FLAG_OFF_URL, when it keeps PROFIT off for acme).
# The request amounts are test inputs only (0 costs and rates, a round test price), never fees.
#
# Needs a stack with PROFIT_ENABLED=pilot and acme only in V2_PILOT_TENANT_IDS (FRESH_ENV_FILE),
# for the pilot legs. PROFIT is its own switch (Q46): Listing Health is not needed. With PROFIT
# on for bharat too, the bharat leg is skipped.
#
# Usage: [FLAG_OFF_URL=<flag-off API>] scripts/e2e/profit.sh [base_url]
# No worker and no fake marketplace. Local only: the base URL must be on 127.0.0.1 or localhost,
# else exit 2 before any request. On failure it prints the step name and the HTTP status, never a
# body.
set -euo pipefail
cd "$(dirname "$0")/../.."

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
category="ethnic_wear_kurta_sets" # the seeded category with a current Amazon template
bound=60
# test inputs, not fees or rates: 499.50 rupees, every cost and rate 0
inputs='"price_paise": 49950, "cost_paise": 0, "gst_bps": 0, "shipping_paise": 0, "packaging_paise": 0, "return_bps": 0, "ad_bps": 0'
pair="\"marketplace\": \"amazon\", \"category\": \"$category\""
# the rules shape only, for the stub update (never stored: the update answers 501)
rules='{"rules": {"referral": [{"up_to_paise": null, "bps": 0}], "closing": [{"up_to_paise": null, "paise": 0}], "fixed_paise": 0, "gst_on_fees_bps": 0}}'

work="$(mktemp -d)"
trap 'rm -rf "$work"' EXIT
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

# call METHOD PATH [TOKEN] [IF_MATCH] [JSON] [API]: the status goes in $status, the body in $body.
call() {
  local method="$1" path="$2" token="${3:-}" match="${4:-}" data="${5:-}" root="${6:-$api}"
  local args=(-s -o "$body" -w '%{http_code}' --max-time "$bound" -X "$method"
    -H 'Accept: application/json')
  if [ -n "$token" ]; then args+=(-H "Authorization: Bearer $token"); fi
  if [ -n "$match" ]; then args+=(-H "If-Match: \"$match\""); fi
  if [ -n "$data" ]; then args+=(-H 'Content-Type: application/json' --data-binary "$data"); fi
  status="$(curl "${args[@]}" "$root$path")" || status="000"
}

# _eval EXPR: evaluate a Python expression over the parsed body `b`; prints the result, exits
# non-zero when it is false or does not evaluate.
_eval() {
  python3 - "$body" "$1" <<'PY'
import json, sys
try:
    with open(sys.argv[1], encoding="utf-8") as fh:
        b = json.load(fh)
    scope = {"__builtins__": {}, "b": b, "len": len, "str": str, "all": all, "any": any,
             "isinstance": isinstance, "int": int}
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

login() {
  call POST /auth/login "" "" "{\"email\": \"$1\", \"password\": \"$password\"}"
  expect 200
  json 'b["access_token"]'
}

# not_implemented: the last answer is 501 NOT_IMPLEMENTED.
not_implemented() {
  expect 501
  check "want NOT_IMPLEMENTED" 'b["error"]["type"] == "NOT_IMPLEMENTED"'
}

# unknown_answer: the last answer is the tier A unknown (fee_source none, fees_not_set, every
# fee and fee-dependent amount null, never 0).
unknown_answer() {
  expect 200
  check "want fee_source none" 'b["fee_source"] == "none" and b["fee_table_version"] is None'
  check "want the fees_not_set warning" '"fees_not_set" in b["warnings"]'
  check "a fee or amount is set without fees" 'all(b[k] is None for k in ("fees", "payout_paise", "profit_paise", "margin_bps", "break_even_paise", "target_price_paise"))'
}

step health
status="$(curl -s -o /dev/null -w '%{http_code}' --max-time "$bound" "$base/readyz")" || status="000"
expect 200

step login_acme_owner
owner="$(login owner@acme.test)"

step switches_on_for_acme
call GET /tenants/me "$owner"
expect 200
if [ "$(json 'str(b["capabilities"]["profit_enabled"])')" != "True" ]; then
  # off is still a check: all three routes answer 501, then the rest is a SKIP
  nobody="$(python3 -c 'import uuid; print(uuid.uuid4())')"
  call POST /profit/calculate "$owner" "" "{$pair, $inputs}"
  not_implemented
  call GET /profit/fee-tables "$owner"
  not_implemented
  call PATCH "/profit/fee-tables/$nobody" "$owner" "$nobody" "$rules"
  not_implemented
  echo "e2e: SKIP profit (PROFIT is off for acme; all three 501s checked)"
  exit 0
fi

step no_token_401
call GET /profit/fee-tables
expect 401

step list_all_not_set
call GET /profit/fee-tables "$owner"
expect 200
check "want at least one fee table" 'len(b["data"]) >= 1'
check "a fee table is set: Kuinn seeds none" 'all(t["source"] == "not_set" and t["version"] == 0 and t["rules"] is None and t["etag"] for t in b["data"])'
check "no amazon kurta set pair" 'any(t["marketplace"] == "amazon" and t["category"] == "'"$category"'" for t in b["data"])'
table="$(json '[t for t in b["data"] if t["marketplace"] == "amazon" and t["category"] == "'"$category"'"][0]["id"]')"
etag="$(json '[t for t in b["data"] if t["marketplace"] == "amazon" and t["category"] == "'"$category"'"][0]["etag"]')"

step calculate_pair_fees_not_set
call POST /profit/calculate "$owner" "" "{$pair, $inputs}"
unknown_answer
check "price_above_mrp without an MRP" '"price_above_mrp" not in b["warnings"]'

step calculate_price_above_mrp
call POST /profit/calculate "$owner" "" "{$pair, $inputs, \"mrp_paise\": 100}"
unknown_answer
check "want price_above_mrp" '"price_above_mrp" in b["warnings"]'

step calculate_listing_fees_not_set
call GET "/listings?limit=1" "$owner"
expect 200
listing="$(json 'b["data"][0]["id"] if b["data"] else None')"
if [ -z "$listing" ]; then
  echo "e2e: SKIP calculate_listing_fees_not_set (acme has no listing)"
else
  call POST /profit/calculate "$owner" "" "{\"listing_id\": \"$listing\", $inputs}"
  unknown_answer
fi

step calculate_unknown_pair_422
call POST /profit/calculate "$owner" "" "{\"marketplace\": \"amazon\", \"category\": \"ktest_no_such_$run\", $inputs}"
expect 422
check "want VALIDATION_FAILED" 'b["error"]["type"] == "VALIDATION_FAILED"'

step calculate_float_422
call POST /profit/calculate "$owner" "" "{$pair, ${inputs/49950/499.5}}"
expect 422
check "want VALIDATION_FAILED" 'b["error"]["type"] == "VALIDATION_FAILED"'

step update_operator_403
operator="$(login operator@acme.test)"
call PATCH "/profit/fee-tables/$table" "$operator" "$etag" "$rules"
expect 403
check "want PERMISSION_DENIED" 'b["error"]["type"] == "PERMISSION_DENIED"'

step update_stub_501
call PATCH "/profit/fee-tables/$table" "$owner" "$etag" "$rules"
not_implemented

step list_still_not_set
call GET /profit/fee-tables "$owner"
expect 200
check "a fee table changed" 'all(t["source"] == "not_set" for t in b["data"])'

step bharat_not_in_pilot_501
bharat="$(login owner@bharat.test)"
call GET /tenants/me "$bharat"
expect 200
if [ "$(json 'str(b["capabilities"]["profit_enabled"])')" = "True" ]; then
  echo "e2e: SKIP bharat_not_in_pilot_501 (PROFIT is on for bharat)"
else
  call POST /profit/calculate "$bharat" "" "{$pair, $inputs}"
  not_implemented
  call GET /profit/fee-tables "$bharat"
  not_implemented
fi

step flag_off_501
if [ -z "$off" ]; then
  echo "e2e: SKIP flag_off_501 (no FLAG_OFF_URL)"
else
  call GET /tenants/me "$owner" "" "" "$off/api/v1"
  expect 200
  if [ "$(json 'str(b["capabilities"]["profit_enabled"])')" = "True" ]; then
    echo "e2e: SKIP flag_off_501 (the flag-off API keeps PROFIT on)"
  else
    call POST /profit/calculate "$owner" "" "{$pair, $inputs}" "$off/api/v1"
    not_implemented
    call GET /profit/fee-tables "$owner" "" "" "$off/api/v1"
    not_implemented
    call PATCH "/profit/fee-tables/$table" "$owner" "$etag" "$rules" "$off/api/v1"
    not_implemented
  fi
fi

echo "e2e: profit OK (fee table $table)"
