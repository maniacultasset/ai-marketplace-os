"""W4-V1 (v2-8 AC14, T21): the V2 acceptance run, checked without a stack.

`scripts/e2e/v2_acceptance.sh` drives the Weeks 1-4 seller flows over HTTP; `make v2-acceptance`
runs it on a fresh stack (`scripts/e2e/lib/v2_acceptance_run.sh`). Its real run needs Docker and
is the W4-V07 batch. These checks pin, statically:

- the switch set (`scripts/e2e/lib/v2_switches.sh`) holds every V2 switch exactly once, each a
  `/tenants/me` capability, and the runner turns V2_ON `pilot` for acme only, V2_OFF `off`, and
  every switch `off` on the flag-off API;
- the legs run in the named order, each ends `ok`, and the first one fails on a wrong capability
  set (so a later SKIP is never a silent pass);
- each flow script it runs exists and prints the line the leg waits for;
- the spend leg asserts decision 18(a) (scans = today's scan spend, brand without scans, total =
  brand + scans) and never `> 0` (the stub's scans cost 0);
- the all-off leg calls one route per switch that has one on the flag-off API;
- every URL is the stack's own (base, fake, flag-off), refused before any request otherwise;
- `make v2-acceptance` calls the runner and `make e2e` skips the script.
"""

from __future__ import annotations

import os
import re
import shutil
import subprocess
from pathlib import Path

import pytest
from app.api.v1.schemas.tenants import TenantCapabilitiesOut
from app.core.flags import V2_SWITCHES
from app.workers import oneshot

SCRIPT = "scripts/e2e/v2_acceptance.sh"
RUNNER = "scripts/e2e/lib/v2_acceptance_run.sh"
SWITCHES = "scripts/e2e/lib/v2_switches.sh"
LEGS = (
    "switches_as_expected",
    "listing_health",
    "monitor_listing_published",
    "catalog_import",
    "snapshots_list",
    "scan_selected_snapshots",
    "bring_into_kuinn",
    "monitor_pass",
    "alert_acknowledge",
    "keywords",
    "ai_spend",
    "spend_split",
    "categories",
    "competitors_off_501",
    "profit_fees_not_set",
    "every_switch_off_501",
)
# the flow scripts the legs run, and the line each must print (a prefix of the line)
FLOWS = {
    "listing_health": ("scripts/e2e/listing_health.sh", "e2e: listing_health OK"),
    "keywords": ("scripts/e2e/keywords.sh", "e2e: keywords OK"),
    "ai_spend": ("scripts/e2e/ai_spend.sh", "e2e: ai_spend OK"),
    "categories": ("scripts/e2e/categories.sh", "e2e: categories OK"),
    "competitors_off_501": (
        "scripts/e2e/competitors.sh",
        "e2e: SKIP competitors (competitors are off for acme; both 501s checked)",
    ),
    "profit_fees_not_set": ("scripts/e2e/profit.sh", "e2e: profit OK"),
}
# the route the all-off leg calls for each switch; NEW_CATEGORIES has no 501 route (the picker
# lists its rows `enabled: false`; categories.sh checks that)
OFF_ROUTES = {
    "listing_health_enabled": "/listing-health/scans",
    "catalog_import_enabled": "/listing-health/catalog-imports",
    "listing_health_adopt_enabled": "/adopt",
    "listing_health_fixes_enabled": "/listing-health/fixes",
    "monitoring_enabled": "/monitoring/alerts",
    "keywords_enabled": "/keywords/listings/",
    "ai_spend_view_enabled": "/analytics/ai-spend",
    "category_requests_enabled": "/catalog/category-requests",
    "competitors_enabled": "/competitors/listings/",
    "profit_enabled": "/profit/fee-tables",
    "new_categories_enabled": None,
}


def _text(repo_root: Path, rel: str) -> str:
    return (repo_root / rel).read_text(encoding="utf-8")


def _code(text: str) -> str:
    return "\n".join(line for line in text.splitlines() if not line.lstrip().startswith("#"))


def _lists(repo_root: Path) -> tuple[list[str], list[str]]:
    text = _text(repo_root, SWITCHES)
    found = dict(re.findall(r'^(V2_ON|V2_OFF)="([^"]*)"$', text, re.MULTILINE))
    return found["V2_ON"].split(), found["V2_OFF"].split()


def _legs(text: str) -> dict[str, str]:
    """leg name -> its text, up to the next leg."""
    parts = re.split(r"^leg (\w+)$", text, flags=re.MULTILINE)
    return {parts[i]: parts[i + 1] for i in range(1, len(parts) - 1, 2)}


def test_scripts_parse(repo_root: Path) -> None:
    for rel in (SCRIPT, RUNNER, SWITCHES):
        result = subprocess.run(
            ["bash", "-n", str(repo_root / rel)], capture_output=True, text=True, check=False
        )
        assert result.returncode == 0, (rel, result.stderr)
    for rel in (SCRIPT, RUNNER):
        text = _text(repo_root, rel)
        assert text.startswith("#!/usr/bin/env bash\n") and "set -euo pipefail" in text, rel
        assert (repo_root / rel).stat().st_mode & 0o111, f"{rel} is not executable"


@pytest.mark.skipif(shutil.which("shellcheck") is None, reason="shellcheck is not installed")
def test_shellcheck_clean(repo_root: Path) -> None:
    result = subprocess.run(
        ["shellcheck", "-x", SCRIPT, RUNNER, SWITCHES],
        cwd=repo_root,
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, result.stdout


def test_switch_lists_hold_every_v2_switch_once(repo_root: Path) -> None:
    on, off = _lists(repo_root)
    names = on + off
    assert len(names) == len(set(names)), names
    assert set(names) == {s.lower() for s in V2_SWITCHES}
    assert set(names) <= set(TenantCapabilitiesOut.model_fields)
    # competitors run in their own script (make v2-competitors); keywords are on, as in prod
    assert set(off) == {"competitors_enabled"}


def test_runner_sets_the_switches_and_the_flag_off_api(repo_root: Path) -> None:
    text = _text(repo_root, RUNNER)
    code = _code(text)
    assert ". scripts/e2e/lib/v2_switches.sh" in code
    assert 'for name in $V2_ON; do echo "$(printf' in code and '=pilot"; done' in code
    assert 'for name in $V2_OFF; do echo "$(printf' in code and '=off"; done' in code
    assert 'echo "V2_PILOT_TENANT_IDS=$acme"' in code
    assert "seed_tenant_id('acme')" in code
    assert 'FRESH_ENV_FILE="$switches" scripts/e2e/lib/fresh_stack.sh up --profile e2e' in code
    assert '[ "$PROFILE" = e2e ]' in code
    assert 'bash -c "$MKOS_CLI checks load"' in code
    assert 'scripts/ci/fake_marketplace.sh start "$fake_port"' in code
    # the flag-off API: every switch off, no pilot tenant
    assert "off_env=(env V2_PILOT_TENANT_IDS=)" in code
    assert "for name in $V2_ON $V2_OFF; do off_env+=(" in code and '=off")' in code
    assert '"${off_env[@]}" scripts/ci/flag_off_api.sh start "$off_port"' in code
    assert "trap cleanup EXIT" in code and 'fresh_stack.sh down "$stack"' in code
    assert 'export FRESH_STACK_WORKTREE_ENV="$stack/worktree.env"' in code
    assert 'scripts/e2e/v2_acceptance.sh "$base_url"' in code
    # one address and one brand make every request: the stack's own limits are out of the way
    assert 'echo "RATE_LIMIT_PER_TENANT_PER_MIN=100000"' in code
    assert 'echo "RATE_LIMIT_PER_IP_PER_MIN=100000"' in code
    # the monitor hook runs a task the one-shot runner accepts
    hook = re.search(r'^export MONITOR_ONCE="(.*)"$', code, re.MULTILINE)
    assert hook and "python -m app.workers.oneshot schedule_monitor_pass" in hook.group(1)
    assert "schedule_monitor_pass" in oneshot.TASKS


def test_the_flow_runs_turn_their_switch_on_and_never_pass_on_a_skip(repo_root: Path) -> None:
    code = _code(_text(repo_root, RUNNER))
    assert "  competitors | keywords)\n" in code
    assert 'V2_ON="$V2_ON ${run_name}_enabled"' in code
    assert '*" ${run_name}_enabled "*) ;;' in code  # never named twice (keywords are in V2_ON)
    assert 'V2_OFF="${V2_OFF/${run_name}_enabled/}"' in code
    assert 'bash -c "$MKOS_CLI capabilities load"' in code
    assert '"scripts/e2e/$run_name.sh" "$base_url" | tee' in code
    assert 'grep -q "e2e: SKIP"' in code
    makefile = _text(repo_root, "Makefile")
    for flow in ("competitors", "keywords"):
        assert f"\nv2-{flow}:\n\tscripts/e2e/lib/v2_acceptance_run.sh {flow}\n" in makefile
        assert (repo_root / f"scripts/e2e/{flow}.sh").stat().st_mode & 0o111, flow
    for args in (["other"], ["v2_acceptance"], ["competitors", "x"], ["keywords", "x"]):
        result = subprocess.run(
            [str(repo_root / RUNNER), *args], capture_output=True, text=True, check=False
        )
        assert result.returncode == 2 and "usage:" in result.stderr, args


def test_legs_run_in_order_and_each_ends_ok(repo_root: Path) -> None:
    code = _code(_text(repo_root, SCRIPT))
    legs = _legs(code)
    assert tuple(re.findall(r"^leg (\w+)$", code, re.MULTILINE)) == LEGS
    for name, body in legs.items():
        last = body.rstrip().splitlines()
        assert "ok" in [line.strip() for line in last], name
    first = legs["switches_as_expected"]
    assert 'capabilities_are "$V2_ON" "$V2_OFF"' in first
    assert first.count('capabilities_are "" "$V2_ON $V2_OFF"') == 2  # bharat and the flag-off API
    assert '"$off/api/v1/tenants/me"' in first


def test_flow_legs_run_their_scripts_and_wait_for_their_line(repo_root: Path) -> None:
    legs = _legs(_code(_text(repo_root, SCRIPT)))
    for leg, (script, want) in FLOWS.items():
        body = legs[leg]
        assert "run_flow " in body and script in body and f'"{want}"' in body, leg
        flow = _text(repo_root, script)
        lines = re.findall(r'^\s*echo "(.*)"$', flow, re.MULTILINE)
        assert any(line.startswith(want) for line in lines), (script, want)
    assert "HEALTH_FIX_MODE=stub" in legs["listing_health"]
    assert "AI_SPEND_SCAN_RUNS=none" in legs["ai_spend"]
    # competitors must take the off path: its SKIP is the line waited for, and no other is allowed
    assert 'run_flow competitors "" ' in legs["competitors_off_501"]
    assert 'run_flow profit "" ' in legs["profit_fees_not_set"]
    # no skip is allowed: bharat is outside the pilot, so its 501 step must run
    assert 'run_flow keywords "" ' in legs["keywords"]


def test_run_flow_resets_and_refuses_unnamed_skips(repo_root: Path) -> None:
    code = _code(_text(repo_root, SCRIPT))
    helper = re.search(r"^run_flow\(\) \{\n(.*?)^\}$", code, re.MULTILINE | re.DOTALL)
    assert helper, "run_flow"
    body = helper.group(1)
    assert body.index("reset_limits") < body.index('"$script" "$base"')
    assert "grep '^e2e: SKIP '" in body and 'grep -vE "$allowed"' in body
    assert 'fail "$script skipped a leg this run needs' in body


def test_run_flow_allows_the_skips_a_script_always_prints(repo_root: Path) -> None:
    """A flow script's SKIP line outside any condition is printed on every run, so its leg must
    allow it: a reworded reason in categories.sh once failed the run after a green CI."""
    text = _text(repo_root, SCRIPT)
    flows = re.findall(
        r"^run_flow \w+ (?:'([^']*)'|\"\") .*?(scripts/e2e/\w+\.sh)", text, re.M | re.S
    )
    assert len(flows) == text.count("\nrun_flow "), flows
    checked = 0
    for allowed, script in flows:
        for line in re.findall(r'^echo "(e2e: SKIP [^"]*)"', _text(repo_root, script), re.M):
            assert allowed and re.search(allowed, line), f"{script}: {line}"
            checked += 1
    assert checked >= 2, checked


def test_week2_legs_check_what_they_name(repo_root: Path) -> None:
    legs = _legs(_code(_text(repo_root, SCRIPT)))
    published = legs["monitor_listing_published"]
    # a bool check: a bare value would pass on a null or empty ASIN
    assert 'b["external_id"] is not None and b["external_id"] != ""' in published
    imp = legs["catalog_import"]
    assert '"discoverable"' in imp and '"spapi_catalog_listings"' in imp
    assert imp.count('call POST "$api/listing-health/catalog-imports"') == 2  # and its replay
    assert "wait_job" in imp and "succeeded" in imp
    # the adopted row needs text to bring in: adopt refuses a read with no bullets (422)
    assert '"bullets": [' in imp and '"description": ' in imp
    snaps = legs["snapshots_list"]
    assert '"in_kuinn"] is False' in snaps and '"catalog_import"' in snaps
    scan = legs["scan_selected_snapshots"]
    assert '{\\"snapshot_id\\": \\"$snap_a\\"}, {\\"snapshot_id\\": \\"$snap_b\\"}' in scan
    adopt = legs["bring_into_kuinn"]
    assert "expect 201" in adopt and "expect 200" in adopt and '"created"] is False' in adopt
    assert 'call GET "$api/listings/$adopted"' in adopt and '"B0V2CATA01"' in adopt
    monitor = legs["monitor_pass"]
    assert 'bash -c "$MONITOR_ONCE"' in monitor
    assert '"LISTING_NOT_BUYABLE"' in monitor and '"monitor"' in monitor and "sleep 1" in monitor
    ack = legs["alert_acknowledge"]
    assert ack.count("/acknowledge") == 2 and '"acknowledged"' in ack
    assert '"buyable_lost"' in ack and '"price_change"' in ack


def test_spend_leg_asserts_decision_18a_and_never_above_zero(repo_root: Path) -> None:
    spend = _legs(_code(_text(repo_root, SCRIPT)))["spend_split"]
    assert 'D(b["scans"]["used_usd"]) == D(b["days"][-1]["scan_spent_usd"])' in spend
    assert 'D(b["brand"]["spent_usd"]) == D(b["days"][-1]["drafting_spent_usd"])' in spend
    assert 'D(b["total"]["used_usd"]) == D(b["brand"]["used_usd"]) + D(b["scans"]["used_usd"])' in (
        spend
    )
    assert "> 0" not in spend and ">0" not in spend


def test_every_switch_off_leg_covers_each_switch(repo_root: Path) -> None:
    on, off = _lists(repo_root)
    assert set(OFF_ROUTES) == set(on + off)
    body = _legs(_code(_text(repo_root, SCRIPT)))["every_switch_off_501"]
    calls = re.findall(r'^call \w+ "\$oapi(\S*?)"', body, re.MULTILINE)
    for switch, route in OFF_ROUTES.items():
        if route is not None:
            assert any(route in c for c in calls), switch
    # each call is followed by the 501 check
    assert body.count("\ncall ") == body.count("\nnot_implemented")


def test_only_the_stacks_own_urls(repo_root: Path) -> None:
    text = _text(repo_root, SCRIPT)
    code = _code(text)
    for name in ("base", "fake", "off"):
        assert f'python3 scripts/ci/local_url.py "${name}" || exit 2' in code, name
    assert re.findall(r"https?://[^\s\"'$]+", code) == ["http://127.0.0.1:"]
    roots = ("$api", "$fake", "$oapi", "$off", "$url", "$callback", "$base")
    for match in re.finditer(r'^\s*call \w+ "([^"]+)"', code, re.MULTILINE):
        assert match.group(1).startswith(roots), match.group(1)
    joined = code.replace("\\\n", " ")  # one line per command
    curls = [line.split("curl ", 1)[1] for line in joined.splitlines() if "curl " in line]
    assert len(curls) >= 6, curls
    for after in curls:
        target = re.findall(r'"(\$[a-z]+(?:/[^"]*)?)"', after.split("||")[0])[-1]
        assert target.startswith(roots), after
    # test data only: a KTEST prefix and acme's demo members; never a real brand
    assert 'prefix="KTEST-V2-$run"' in code
    assert set(re.findall(r"login (\S+)\)", code)) == {
        "owner@acme.test",
        "operator@acme.test",
        "reviewer@acme.test",
        "owner@bharat.test",
    }


def test_refusals_before_any_request(repo_root: Path) -> None:
    hooks = {
        "FAKE_URL": "http://127.0.0.1:1",
        "WORKER_START": "true",
        "WORKER_STOP": "true",
        "MONITOR_ONCE": "true",
        "FLAG_OFF_URL": "http://127.0.0.1:2",
    }
    cases = [
        ({}, "http://127.0.0.1:3"),  # no hooks: usage
        ({**hooks, "MONITOR_ONCE": ""}, "http://127.0.0.1:3"),
        (hooks, "http://example.com"),
        ({**hooks, "FAKE_URL": "http://example.com"}, "http://127.0.0.1:3"),
        ({**hooks, "FLAG_OFF_URL": "http://example.com"}, "http://127.0.0.1:3"),
    ]
    base_env = {k: v for k, v in os.environ.items() if k not in hooks}
    for env, base in cases:
        result = subprocess.run(
            [str(repo_root / SCRIPT), base],
            cwd=repo_root,
            capture_output=True,
            text=True,
            env={**base_env, **env},
            timeout=60,
            check=False,
        )
        assert result.returncode == 2, (env, base, result.stdout, result.stderr)
        assert "v2: leg" not in result.stdout, (env, base)


def test_make_targets(repo_root: Path) -> None:
    makefile = _text(repo_root, "Makefile")
    assert (
        ".PHONY: v2-acceptance\nv2-acceptance:\n\tscripts/e2e/lib/v2_acceptance_run.sh" in makefile
    )
    assert '[ "$$(basename "$$script")" != v2_acceptance.sh ] || continue;' in makefile
