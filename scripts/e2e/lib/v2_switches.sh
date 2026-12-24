# shellcheck shell=bash
# W4-V1: the V2 switch set of the V2 acceptance run, one list for the runner
# (scripts/e2e/lib/v2_acceptance_run.sh) and the script (scripts/e2e/v2_acceptance.sh).
# Each name is a `/tenants/me` capability and, upper-cased, the switch's env name.
# - V2_ON: `pilot` for acme only (V2_PILOT_TENANT_IDS), so bharat keeps every switch off;
# - V2_OFF: `off` for everyone. Competitors stay off in this run, which checks their 501s;
#   `make v2-competitors` runs their own script with the switch on. Keywords are on here, as in
#   prod; `make v2-keywords` runs their script alone.
# tests/meta/test_v2_acceptance_script.py pins that the two lists hold every V2 switch once.
# shellcheck disable=SC2034 # read by the files that source this one
V2_ON="listing_health_enabled catalog_import_enabled monitoring_enabled listing_health_adopt_enabled listing_health_fixes_enabled keywords_enabled new_categories_enabled category_requests_enabled ai_spend_view_enabled profit_enabled"
# shellcheck disable=SC2034
V2_OFF="competitors_enabled"
