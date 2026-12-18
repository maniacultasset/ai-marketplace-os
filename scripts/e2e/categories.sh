#!/usr/bin/env bash
# W3C-45 the Week 3 categories flow, HTTP only, on the local demo tenants (acme, bharat) only:
# - the picker (`GET /catalog/categories`) keeps today's launch cells: Amazon T-shirts and kurta
#   sets read `draft` and `api_validated`, not publishable (they still publish while the W3C-21
#   guard is off), Flipkart `unsupported`; lamps, when listed, reads `not_available`;
# - a category gated by NEW_CATEGORIES_ENABLED is listed `enabled: false` (listed, never offered:
#   a missing row fails too) and a recategorise to it is 422 for a tenant the switch is off for;
#   for a tenant it is on for (pilot: acme only in V2_PILOT_TENANT_IDS) it is `enabled: true`,
#   `not_available`, and the recategorise is 200;
# - a category request ("My category isn't here", `POST /catalog/category-requests`) for a KTEST
#   product is 201; the same key and body answers the same 201; a later request for that product
#   replaces the words (one request); words with a newline are 422; no token is 401; a tenant
#   outside the pilot (bharat) gets 501 `NOT_IMPLEMENTED`, and so does the flag-off API
#   (FLAG_OFF_URL, when it keeps requests off for acme).
#
# The gated categories are the registry rows whose `switch` is `new_categories_enabled`, read from
# `apps/api/app/core/data/category_registry.json` (a file read, no request); GATED_SLUGS
# (space-separated) overrides it. With none, the gated legs print a SKIP (until W3C-26 adds rows).
# Two legs are always a SKIP with their reason, as no HTTP path reaches them: the publish guard
# below `live_tested` (`category_availability.ENFORCE_SUPPORT_LEVEL` is a constant pinned False;
# its refusal is proven by test_publish_support_guard*.py), and the pack version a scan records
# (no released pack in `category_packs.lock.json`, and `health_scans.category_pack_version` is not
# on the wire; proven by test_health_pack_version.py).
#
# Needs the demo seed with the kurta set template loaded. With category requests off for acme it
# checks the 501, then the request legs print a SKIP; with both switches off (the default stack) it
# exits 0 after the picker legs. No marketplace call, no publish, no AI call.
#
# Usage: [GATED_SLUGS="<slug> ..."] [FLAG_OFF_URL=<flag-off API>] scripts/e2e/categories.sh
#   [base_url]
# Local only: the base URL must be on 127.0.0.1 or localhost, else exit 2 before any request. One
# login per email per run. On failure it prints the step name and the HTTP status, never a body.
set -euo pipefail
cd "$(dirname "$0")/../.."
# shellcheck source=scripts/e2e/lib/product_facts.sh
. scripts/e2e/lib/product_facts.sh
# shellcheck source=scripts/e2e/lib/photo_views.sh
. scripts/e2e/lib/photo_views.sh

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
sku="KTEST-CAT-$run" # the test SKU prefix (ADR-0028): never a live SKU
category="ethnic_wear_kurta_sets" # the seeded category with a current Amazon template
registry="apps/api/app/core/data/category_registry.json"

# gated_slugs: the gated slugs, one space apart (GATED_SLUGS trimmed, else the registry rows whose
# `switch` is `new_categories_enabled`); returns 2 on anything but slugs. `read -a` splits without
# globbing, so a leading space never leaves an empty first slug.
gated_slugs() {
  local raw="${GATED_SLUGS:-}" slug out=""
  local -a words=()
  if [ -z "${raw//[[:space:]]/}" ]; then
    raw="$(python3 - "$registry" <<'PY'
import json, sys
with open(sys.argv[1], encoding="utf-8") as fh:
    rows = json.load(fh)["categories"]
print(" ".join(r["slug"] for r in rows if r.get("switch") == "new_categories_enabled"))
PY
)" || return 2
  fi
  read -r -a words <<<"$raw" || true
  for slug in ${words[@]+"${words[@]}"}; do
    case "$slug" in
    *[!a-z0-9_]* | ?) echo "GATED_SLUGS must be category slugs" >&2; return 2 ;;
    esac
    out="${out:+$out }$slug"
  done
  printf '%s\n' "$out"
}
gated="$(gated_slugs)" || exit 2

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

# call METHOD PATH [TOKEN] [KEY] [JSON] [API]: the status goes in $status, the body in $body.
call() {
  local method="$1" path="$2" token="${3:-}" key="${4:-}" data="${5:-}" root="${6:-$api}"
  local args=(-s -o "$body" -w '%{http_code}' -X "$method" -H 'Accept: application/json')
  if [ -n "$token" ]; then args+=(-H "Authorization: Bearer $token"); fi
  if [ -n "$key" ]; then args+=(-H "Idempotency-Key: $key"); fi
  if [ -n "$data" ]; then args+=(-H 'Content-Type: application/json' --data-binary "$data"); fi
  status="$(curl "${args[@]}" "$root$path")" || status="000"
}

# _eval EXPR [FILE]: evaluate a Python expression over the parsed body `b` (or FILE); prints the
# result; returns 1 when it is false or the shape is unexpected.
_eval() {
  python3 - "${2:-$body}" "$1" <<'PY'
import json, sys
try:
    with open(sys.argv[1], encoding="utf-8") as fh:
        b = json.load(fh)
    scope = {"__builtins__": {}, "b": b, "len": len, "str": str, "all": all, "any": any,
             "set": set, "next": next, "iter": iter}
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

# json EXPR [FILE]: `_eval`, failing the step on an unexpected shape.
json() {
  _eval "$@" || fail "unexpected response shape"
}

# check MESSAGE EXPR [FILE]: fail the step with MESSAGE unless EXPR is true.
check() {
  _eval "$2" "${3:-}" >/dev/null || fail "$1"
}

login() {
  call POST /auth/login "" "" "{\"email\": \"$1\", \"password\": \"$password\"}"
  expect 200
  json 'b["access_token"]'
}

# capability FILE NAME: True or False, from a saved `GET /tenants/me`.
capability() {
  json 'str(b["capabilities"]["'"$2"'"])' "$1"
}

# gated_listed FILE SLUG ENABLED MESSAGE: the saved picker lists SLUG with `enabled` ENABLED
# (True|False); an enabled one also reads `not_available` (health_scored=false rows ship with no
# pack).
gated_listed() {
  check "$4" 'any(c["category"] == "'"$2"'" and str(c["enabled"]) == "'"$3"'" and (c["enabled"] is False or c["availability"] == "not_available") for c in b["items"])' "$1"
}

# launch_cell FILE SLUG: the saved picker lists SLUG once, `draft`, with exactly today's launch
# cells (the demo seed has Amazon and Flipkart templates for both launch categories): Amazon
# `api_validated` and Flipkart `unsupported`, neither publishable. A missing slug or cell fails.
launch_cell() {
  check "$2 moved off its launch cell" 'len([c for c in b["items"] if c["category"] == "'"$2"'"]) == 1 and all(c["availability"] == "draft" and len(c["marketplaces"]) == 2 and set((m["marketplace"], m["support_level"], m["publishable"]) for m in c["marketplaces"]) == {("amazon", "api_validated", False), ("flipkart", "unsupported", False)} for c in b["items"] if c["category"] == "'"$2"'")' "$1"
}

# lamps_cell FILE: lamps, when listed (its own switch), reads `not_available`, never publishable.
lamps_cell() {
  check "lamps is not not_available" 'all(c["availability"] == "not_available" and not any(m["publishable"] for m in c["marketplaces"]) for c in b["items"] if c["category"] == "home_decor_lamps")' "$1"
}

# skip_unless_requests: true (and a SKIP line) while category requests are off for acme.
skip_unless_requests() {
  if [ "$acme_requests" = "True" ]; then return 1; fi
  echo "e2e: SKIP $current (category requests are off for acme)"
}

# same_request FILE: the body is the saved request, field for field.
same_request() {
  python3 - "$body" "$1" <<'PY2'
import json, sys
with open(sys.argv[1], encoding="utf-8") as a, open(sys.argv[2], encoding="utf-8") as b:
    raise SystemExit(0 if json.load(a) == json.load(b) else 1)
PY2
}

step health
status="$(curl -s -o /dev/null -w '%{http_code}' "$base/readyz")" || status="000"
expect 200

step login_acme_owner
owner="$(login owner@acme.test)"
call GET /tenants/me "$owner"
expect 200
cp "$body" "$work/acme_me.json"
acme_new="$(capability "$work/acme_me.json" new_categories_enabled)"
acme_requests="$(capability "$work/acme_me.json" category_requests_enabled)"

step login_bharat_owner
bharat="$(login owner@bharat.test)"
call GET /tenants/me "$bharat"
expect 200
cp "$body" "$work/bharat_me.json"
bharat_new="$(capability "$work/bharat_me.json" new_categories_enabled)"
bharat_requests="$(capability "$work/bharat_me.json" category_requests_enabled)"

step picker_200
call GET /catalog/categories "$owner"
expect 200
cp "$body" "$work/acme_picker.json"
check "the kurta set is not in the picker" 'any(c["category"] == "'"$category"'" for c in b["items"])'

step launch_cells_unchanged
for slug in tshirts ethnic_wear_kurta_sets; do
  launch_cell "$work/acme_picker.json" "$slug"
done
lamps_cell "$work/acme_picker.json"

step create_ktest_product_201
call POST /products "$owner" "" "{\"sku\": \"$sku\", \"title\": \"E2E Category Kurta Set\", \"category\": \"$category\", $PRODUCT_FACTS, \"size_chart\": $PHOTO_VIEWS_CHART}"
expect 201
product="$(json 'b["id"]')"

step gated_hidden_when_off
if [ -z "$gated" ]; then
  echo "e2e: SKIP gated_hidden_when_off (no registry row is gated by new_categories_enabled yet)"
elif [ "$bharat_new" = "False" ]; then
  call GET /catalog/categories "$bharat"
  expect 200
  cp "$body" "$work/bharat_picker.json"
  for slug in $gated; do
    gated_listed "$work/bharat_picker.json" "$slug" False \
      "$slug is not listed enabled=false for a tenant the switch is off for"
  done
elif [ "$acme_new" = "False" ]; then
  for slug in $gated; do
    gated_listed "$work/acme_picker.json" "$slug" False \
      "$slug is not listed enabled=false while the switch is off"
  done
else
  echo "e2e: SKIP gated_hidden_when_off (NEW_CATEGORIES_ENABLED is on for acme and bharat)"
fi

step gated_recategorize_422_when_off
if [ -z "$gated" ]; then
  echo "e2e: SKIP gated_recategorize_422_when_off (no gated registry row yet)"
elif [ "$acme_new" = "False" ]; then
  first="${gated%% *}"
  [ -n "$first" ] || fail "no gated slug to recategorise to"
  call POST "/products/$product/recategorize" "$owner" "" "{\"category\": \"$first\"}"
  expect 422
  json 'b["error"]["type"] == "VALIDATION_FAILED"' >/dev/null
else
  echo "e2e: SKIP gated_recategorize_422_when_off (NEW_CATEGORIES_ENABLED is on for acme)"
fi

step gated_shown_when_on
if [ -z "$gated" ]; then
  echo "e2e: SKIP gated_shown_when_on (no gated registry row yet)"
elif [ "$acme_new" = "True" ]; then
  for slug in $gated; do
    gated_listed "$work/acme_picker.json" "$slug" True \
      "$slug is not enabled and not_available for acme while the switch is on"
  done
else
  echo "e2e: SKIP gated_shown_when_on (NEW_CATEGORIES_ENABLED is off for acme)"
fi

step gated_recategorize_200_when_on
if [ -z "$gated" ]; then
  echo "e2e: SKIP gated_recategorize_200_when_on (no gated registry row yet)"
elif [ "$acme_new" = "True" ]; then
  first="${gated%% *}"
  [ -n "$first" ] || fail "no gated slug to recategorise to"
  call POST "/products/$product/recategorize" "$owner" "" "{\"category\": \"$first\"}"
  expect 200
  check "the gated category did not land" 'b["category"] == "'"$first"'"'
else
  echo "e2e: SKIP gated_recategorize_200_when_on (NEW_CATEGORIES_ENABLED is off for acme)"
fi

step request_no_token_401
call POST /catalog/category-requests "" "e2e-cat-anon-$run" '{"words": "Nehru jackets"}'
expect 401
json 'b["error"]["type"] == "UNAUTHENTICATED"' >/dev/null

step request_bharat_not_in_pilot_501
if [ "$bharat_requests" = "True" ]; then
  echo "e2e: SKIP request_bharat_not_in_pilot_501 (category requests are on for bharat)"
else
  call POST /catalog/category-requests "$bharat" "e2e-cat-bharat-$run" '{"words": "Nehru jackets"}'
  expect 501
  json 'b["error"]["type"] == "NOT_IMPLEMENTED"' >/dev/null
fi

step request_flag_off_501
if [ -z "$off" ]; then
  echo "e2e: SKIP request_flag_off_501 (no FLAG_OFF_URL)"
else
  call GET /tenants/me "$owner" "" "" "$off/api/v1"
  expect 200
  if [ "$(json 'str(b["capabilities"]["category_requests_enabled"])')" = "True" ]; then
    echo "e2e: SKIP request_flag_off_501 (the flag-off API keeps category requests on)"
  else
    call POST /catalog/category-requests "$owner" "e2e-cat-off-$run" '{"words": "Nehru jackets"}' "$off/api/v1"
    expect 501
    json 'b["error"]["type"] == "NOT_IMPLEMENTED"' >/dev/null
  fi
fi

step request_off_501
if [ "$acme_requests" = "True" ]; then
  echo "e2e: SKIP request_off_501 (category requests are on for acme)"
else
  # off is still a check: the route answers 501, then the request legs are a SKIP
  call POST /catalog/category-requests "$owner" "e2e-cat-acme-off-$run" '{"words": "Nehru jackets"}'
  expect 501
  json 'b["error"]["type"] == "NOT_IMPLEMENTED"' >/dev/null
fi

step request_201_when_pilot
if skip_unless_requests; then :; else
  request="{\"words\": \"Nehru jackets\", \"product_id\": \"$product\"}"
  call POST /catalog/category-requests "$owner" "e2e-cat-req-$run" "$request"
  expect 201
  cp "$body" "$work/request.json"
  json 'b["words"] == "Nehru jackets" and b["product_id"] == "'"$product"'"' >/dev/null
fi

step request_replay_same_201
if skip_unless_requests; then :; else
  call POST /catalog/category-requests "$owner" "e2e-cat-req-$run" "$request"
  expect 201
  same_request "$work/request.json" || fail "the replay answered another request"
fi

step request_replaces_words
if skip_unless_requests; then :; else
  call POST /catalog/category-requests "$owner" "e2e-cat-again-$run" "{\"words\": \"Bandhgala\", \"product_id\": \"$product\"}"
  expect 201
  first_id="$(json 'b["id"]' "$work/request.json")"
  check "the later request did not replace the words" \
    'b["id"] == "'"$first_id"'" and b["words"] == "Bandhgala"'
fi

step request_newline_422
if skip_unless_requests; then :; else
  call POST /catalog/category-requests "$owner" "e2e-cat-bad-$run" '{"words": "two\nlines"}'
  expect 422
  json 'b["error"]["type"] == "VALIDATION_FAILED"' >/dev/null
fi

step publish_guard_refusal
echo "e2e: SKIP publish_guard_refusal (ENFORCE_SUPPORT_LEVEL is a constant pinned False; no HTTP path turns it on)"

step pack_version_recorded
echo "e2e: SKIP pack_version_recorded (no released pack in category_packs.lock.json; the scan column is not on the wire)"

echo "e2e: categories OK (sku $sku, gated: ${gated:-none})"
