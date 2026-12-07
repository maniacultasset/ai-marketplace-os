#!/usr/bin/env bash
# The bulk draft load run on a fresh stack (v2-2 T28; AC14): `make load-bulk-draft`.
#
#   scripts/load/bulk_draft.sh [--out FILE]
#
# Brings up a fresh stack (scripts/e2e/lib/fresh_stack.sh, profile acceptance: its own compose
# project, ports, fake marketplace, API and one worker) with the committed production rate limits.
# Its one extra process env line turns the V2 switch on (LISTING_HEALTH_ENABLED=on, Week 1's one
# switch for XLSX and bulk drafting); it changes no limit. Seeds the local demo tenants (acme,
# bharat) and runs scripts/load/bulk_draft.py with the stack's base URL. The stack and the env
# file are removed on success and failure. Loopback only. Not a required check.
set -euo pipefail
cd "$(dirname "$0")/../.."

out=".e2e/load-bulk-draft.json"
while [ $# -gt 0 ]; do
  case "$1" in
    --out) out="$2"; shift 2 ;;
    *) echo "usage: bulk_draft.sh [--out FILE]" >&2; exit 2 ;;
  esac
done

stack=""
env_file="$(mktemp)"
cleanup() {
  if [ -n "$stack" ]; then scripts/e2e/lib/fresh_stack.sh down "$stack" || true; fi
  rm -f "$env_file"
}
trap cleanup EXIT

printf '%s\n' "LISTING_HEALTH_ENABLED=on" >"$env_file"
stack="$(FRESH_ENV_FILE="$env_file" scripts/e2e/lib/fresh_stack.sh up --profile acceptance |
  sed -n 's/^STACK_DIR=//p' | tail -1)"
[ -n "$stack" ] || { echo "load-bulk-draft: the fresh stack did not come up" >&2; exit 1; }
set -a
# shellcheck disable=SC1091
. "$stack/env"
set +a
case "$base_url" in
  http://127.0.0.1:*|http://localhost:*) ;;
  *) echo "load-bulk-draft: refusing a non-local base URL $base_url" >&2; exit 2 ;;
esac
APP_ROLE=migrate uv run --frozen python -m app.cli seed --profile demo >&2

started="$(date +%s)"
status=0
uv run --frozen python scripts/load/bulk_draft.py --base-url "$base_url" --out "$out" || status=$?
echo "load-bulk-draft: elapsed $(( $(date +%s) - started )) s, status=$status"
exit "$status"
