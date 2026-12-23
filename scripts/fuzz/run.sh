#!/usr/bin/env bash
# Live Schemathesis over the whole served OpenAPI (S26 T15; AC 4): `make fuzz`.
#
#   scripts/fuzz/run.sh [--max-examples N] [--seed S] [--role R]
#
# --role runs one of the four roles only (the nightly runs one job per role, each on its own
# stack, so a run stays inside its time limit); without it every role runs in turn.
#
# Brings up a fresh stack (scripts/e2e/lib/fresh_stack.sh, profile acceptance) with raised rate
# limits in the API's process env only (PLAN D6: the committed defaults never change) and Flipkart
# on, as `make dev` runs it (S22 C2; with the flag off every Flipkart route is a by-design 501,
# which `not_a_server_error` would count; the flag-off 501 is the acceptance run's leg) and Google
# sign-in on against the stack's fake Google, as `make dev` runs it (ADR-0020; DASHBOARD_BASE_URL
# is the API itself, so the callback's 303 lands on a loopback 404 instead of a closed port).
# The V2 switches and sheet photo links (SHEET_PHOTOS_ENABLED) run as prod runs them
# (scripts/deploy/gcp/prod.env; the tables in docs/runbooks/V2-RELEASE.md): a route that is live in
# prod is fuzzed, one that is off there answers its by-design 501. Every V2 switch is written out,
# off ones too, and tests/meta/test_fuzz.py fails when one no longer agrees with prod. MFA does
# not follow prod: prod enforces it, this stack keeps the committed default (off), because the seed
# users sign in below with a password alone. scripts/fuzz/schemathesis.toml accepts a 501 only
# where it is documented: the eight MFA routes (G4, 10 Nov nightly), the routes of the V2 switches
# that are off in prod, and the fee-table update, which is not built yet. Seeds the
# local demo tenants, logs in one user per role over HTTP and runs `schemathesis run` once per
# token: every check but the two below, every phase (stateful included), the given seed.
# Excluded (S26 DEVIATIONS): `positive_data_acceptance` (the API's validators are stricter than
# the OpenAPI can say: control characters, cross-field rules, cursor tokens; a contract change is
# out of S26's scope) and `negative_data_rejection` (unknown query parameters are ignored, by
# design, and the request models strip surrounding whitespace before the length check). Every
# 5xx (`not_a_server_error`), `unsupported_method` and every other check fails the run.
# Operator and reviewer go first; admin and owner last, because a stateful PATCH /members or
# tenant change can demote or revoke a token; a token that answers 401 is logged in again.
# Prints the seed; exits non-zero on any failure. Loopback only. Not a required check.
set -euo pipefail
cd "$(dirname "$0")/../.."

max_examples=50
seed="${FUZZ_SEED:-$RANDOM$RANDOM}"
only=""
while [ $# -gt 0 ]; do
  case "$1" in
    --max-examples) max_examples="$2"; shift 2 ;;
    --seed) seed="$2"; shift 2 ;;
    --role) only="$2"; shift 2 ;;
    *) echo "usage: run.sh [--max-examples N] [--seed S] [--role R]" >&2; exit 2 ;;
  esac
done
ROLES="operator reviewer admin owner"
if [ -n "$only" ]; then
  case " $ROLES " in
    *" $only "*) ROLES="$only" ;;
    *) echo "fuzz: unknown role '$only' (one of: $ROLES)" >&2; exit 2 ;;
  esac
fi
PASSWORD="devpassword123"  # the local-only demo seed password (app/db/seed_ops.py)

limits="$(mktemp)"
cat >"$limits" <<'LIMITS'
RATE_LIMIT_PER_TENANT_PER_MIN=100000
RATE_LIMIT_PER_IP_PER_MIN=100000
AUTH_LOGIN_RATE_LIMIT_PER_MIN=100000
FLIPKART_ENABLED=true
LISTING_HEALTH_ENABLED=on
CATALOG_IMPORT_ENABLED=on
MONITORING_ENABLED=on
LISTING_HEALTH_ADOPT_ENABLED=on
KEYWORDS_ENABLED=off
NEW_CATEGORIES_ENABLED=off
CATEGORY_REQUESTS_ENABLED=on
AI_SPEND_VIEW_ENABLED=on
LISTING_HEALTH_FIXES_ENABLED=on
COMPETITORS_ENABLED=off
PROFIT_ENABLED=off
SHEET_PHOTOS_ENABLED=true
AUTH_GOOGLE_RATE_LIMIT_PER_MIN=100000
DASHBOARD_BASE_URL=@BASE_URL@
GOOGLE_OAUTH_ENABLED=true
GOOGLE_OAUTH_CLIENT_ID=fake-google-client.apps.googleusercontent.com
GOOGLE_OAUTH_CLIENT_SECRET=fake-google-client-secret-local-only
GOOGLE_AUTHORIZE_URL=@FAKE_URL@/google/authorize
GOOGLE_TOKEN_URL=@FAKE_URL@/google/token
GOOGLE_JWKS_URL=@FAKE_URL@/google/certs
GOOGLE_ISSUER=@FAKE_URL@/google
LIMITS
stack=""
cleanup() {
  rm -f "$limits"
  if [ -n "$stack" ]; then scripts/e2e/lib/fresh_stack.sh down "$stack" || true; fi
}
trap cleanup EXIT

stack="$(FRESH_ENV_FILE="$limits" scripts/e2e/lib/fresh_stack.sh up --profile acceptance | sed -n 's/^STACK_DIR=//p' | tail -1)"
[ -n "$stack" ] || { echo "fuzz: the fresh stack did not come up" >&2; exit 1; }
set -a
# shellcheck disable=SC1091
. "$stack/env"
set +a
case "$base_url" in
  http://127.0.0.1:*|http://localhost:*) ;;
  *) echo "fuzz: refusing a non-local base URL $base_url" >&2; exit 2 ;;
esac
APP_ROLE=migrate uv run --frozen python -m app.cli seed --profile demo >&2

login() {
  curl -sf -X POST "$base_url/api/v1/auth/login" -H 'Content-Type: application/json' \
    -d "{\"email\": \"$1@acme.test\", \"password\": \"$PASSWORD\"}" |
    python3 -c 'import json, sys; print(json.load(sys.stdin)["access_token"])'
}

echo "fuzz: seed=$seed max_examples=$max_examples roles=$ROLES base=$base_url"
status=0
for role in $ROLES; do
  token="$(login "$role")"
  code="$(curl -s -o /dev/null -w '%{http_code}' -H "Authorization: Bearer $token" "$base_url/api/v1/auth/me")"
  if [ "$code" = 401 ]; then token="$(login "$role")"; fi
  echo "fuzz: role=$role"
  uv run --frozen schemathesis --config-file scripts/fuzz/schemathesis.toml \
    run "$base_url/openapi.json" \
    --checks all \
    --exclude-checks positive_data_acceptance,negative_data_rejection \
    --phases examples,coverage,fuzzing,stateful \
    --seed "$seed" \
    --max-examples "$max_examples" \
    --header "Authorization: Bearer $token" \
    --include-path-regex '^/api/v1/' \
    --request-timeout 30 \
    --no-color || status=1
done
echo "fuzz: seed=$seed status=$status"
exit "$status"
