"""S26 T22 (AC 10): every v1 flow has an HTTP-only e2e script (scripts/e2e/*.sh), the scripts'
only database reads are allowlisted read-only `db_*` steps, they stay inside the limiter budget,
and `make e2e-fresh` runs them on a fresh stack. The flow map lives here (no data file)."""

from __future__ import annotations

import json
import re
import subprocess
from pathlib import Path

E2E = "scripts/e2e"
# flow -> the scripts that carry it
FLOWS: dict[str, tuple[str, ...]] = {
    "auth": ("auth_session.sh",),
    "switch": ("auth_session.sh",),
    "members": ("members.sh",),
    "products": ("walking_skeleton.sh",),
    "import": ("import_flow.sh",),
    "brand": ("brand_onboarding.sh",),
    "images": ("image_pipeline.sh",),
    "generate": ("generate.sh",),
    "edit": ("listing_edit.sh",),
    "review": ("review_approve.sh",),
    "connect": ("marketplace_connect.sh", "flipkart_connect_preview.sh"),
    "preview": ("marketplace_preview.sh",),
    "publish": ("publish_flow.sh", "publish_recovery.sh"),
    "analytics": ("analytics.sh",),
    "rules": ("rules.sh",),
    "jobs": ("jobs.sh",),
    "google": ("google_signin.sh",),  # ADR-0020
    "trusted_devices": ("trusted_devices.sh",),  # ADR-0023
    "seller_intake": ("seller_intake.sh",),  # SI1
    "auto_fix": ("auto_fix.sh",),  # SI4 A19
    "photo_facts": ("photo_facts.sh",),  # SI3
    "team": ("team_access.sh",),  # SI5 (ADR-0029)
    "brief_gaps": ("brief_gaps.sh",),  # SI13: category, barcode, brand and unknown codes
    # v2-3: scan -> report; v2-5: fix -> approve -> publish -> sync -> verified live
    "listing_health": ("listing_health.sh",),
    # W3 SPEND-14: the brand's AI spend view (drafting, scans, KTEST SKU, 501 off)
    "ai_spend": ("ai_spend.sh",),
    # W3C-45: the Week 3 categories flow (picker cells, gated rows, category requests, 501 off)
    "categories": ("categories.sh",),
    # W3CA-32: the competitor view (refresh, poll, read with position, 429, role_missing, 501 off)
    "competitors": ("competitors.sh",),
    # KW-BE-E2E: the keyword set of a scan, two terms applied, a second member approves, 501 off
    "keywords": ("keywords.sh",),
    # W4-P4 PROFIT-14: the profit check, tier A (not_set tables, fees_not_set, 3x 501 off)
    "profit": ("profit.sh",),
}
# the steps that may read the database (`psql` through the compose postgres), each with its reason;
# every one is read-only (no write SQL), names as built
DB_ALLOWLIST: dict[tuple[str, str], str] = {
    ("walking_skeleton.sh", "db_row_under_acme"): "S12: the product row sits under acme's tenant",
    ("admin.sh", "db_read_seeded_secrets_then_grep"): "S14b: reads hashes/ciphertext, greps pages",
    ("marketplace_connect.sh", "db_ciphertext_no_canary"): "S15: token_enc holds no canary bytes",
    ("marketplace_connect.sh", "db_one_reconnect_task"): "S15: one open reconnect task",
    ("marketplace_connect.sh", "reconnect"): "S15: the reconnect task is applied (read-only)",
    ("marketplace_connect.sh", "db_revoked_shredded"): "S15: a revoked account holds no token",
    ("brand_onboarding.sh", "db_profile_chunks_present"): "S16: the profile's chunks are active",
    ("brand_onboarding.sh", "db_doc_chunks_inactive"): "S16: a deleted document's chunks",
    ("generate.sh", "db_version_and_runs"): "S18: one version, rules runs, agent runs",
    ("generate.sh", "db_failed_runs"): "S18: a failed generation has no version",
    ("regenerate.sh", "db_maker_is_reviewer"): "S18: the regeneration's maker",
    ("marketplace_preview.sh", "db_error_map_count_same"): "S20: the preview writes no error map",
}
# not a flow script: the onboarding clone harness (its own stack), the acceptance run (its own
# meta test, test_brd_walkthrough.py) and the V2 acceptance run (W4-V1: it runs the V2 flow
# scripts and its own legs; test_v2_acceptance_script.py); `make e2e` skips all three
NOT_FLOWS = frozenset({"onboarding.sh", "acceptance.sh", "v2_acceptance.sh"})
DB_CALL = re.compile(r"psql|docker compose exec|docker exec")
WRITE_SQL = re.compile(
    r"\b(INSERT\s+INTO|UPDATE\s+\w+\s+SET|DELETE\s+FROM|TRUNCATE|DROP\s|ALTER\s|CREATE\s|GRANT\s)",
    re.IGNORECASE,
)
LOGIN_BUDGET = 5
REQUESTS_PER_MIN_BUDGET = 100
POLL_REQUESTS_PER_MIN = 60  # one poller at most, 1 s apart


def _scripts(repo_root: Path) -> dict[str, str]:
    return {
        p.name: p.read_text(encoding="utf-8")
        for p in sorted((repo_root / E2E).glob("*.sh"))
        if p.name not in NOT_FLOWS
    }


def _split(text: str) -> tuple[str, dict[str, str]]:
    """(the text before the first step: helpers and setup, {step: its text})."""
    parts = re.split(r"^step (\w+)$", text, flags=re.MULTILINE)
    steps: dict[str, str] = {}
    for i in range(1, len(parts) - 1, 2):
        steps[parts[i]] = steps.get(parts[i], "") + parts[i + 1]
    return parts[0], steps


def _functions(prefix: str) -> dict[str, str]:
    """name -> body of each `name() {` ... `}` helper defined before the first step."""
    found: dict[str, str] = {}
    for match in re.finditer(r"^(\w+)\(\) \{\n(.*?)^\}$", prefix, re.MULTILINE | re.DOTALL):
        found[match.group(1)] = match.group(2)
    return found


def _code(text: str) -> str:
    return "\n".join(line for line in text.splitlines() if not line.lstrip().startswith("#"))


def test_every_flow_has_e2e_script(repo_root: Path) -> None:
    scripts = _scripts(repo_root)
    for flow, names in FLOWS.items():
        for name in names:
            assert name in scripts, f"{flow}: {name} missing"
            assert "set -euo pipefail" in scripts[name], name
    # the new S26 scripts cover their flows' named steps
    _, auth = _split(scripts["auth_session.sh"])
    for step in (
        "login_200",
        "me_200",
        "refresh_rotates_200",
        "refresh_reuse_401",
        "logout_204",
        "refresh_after_logout_401",
        "switch_tenant_200",
        "me_after_switch",
        "old_access_still_first_tenant",
        "old_refresh_rotates_own_family",
    ):
        assert step in auth, step
    _, members = _split(scripts["members.sh"])
    for step in (
        "list_members_200",
        "patch_operator_to_reviewer_200",
        "member_patch_403",
        "deactivate_200",
        "deactivated_refresh_401",
        "deactivated_login_401",
        "reactivate_200",
        "reactivated_login_200",
        "admin_patch_owner_403",
        "restore_operator_role_200",
    ):
        assert step in members, step
    _, google = _split(scripts["google_signin.sh"])
    for step in (
        "new_user_needs_details",
        "new_user_signup_202",
        "pending_again",
        "admin_approves",
        "google_sign_in",
        "link_required",
        "linked_sign_in",
        "cancelled",
        "not_authoritative",
        "foreign_binding",
    ):
        assert step in google, step
    _, trusted = _split(scripts["trusted_devices.sh"])
    for step in (
        "login_with_token_off",
        "list_empty_200",
        "remove_unknown_404",
        "sign_out_all_204",
        "other_session_ended_401",
        "this_session_kept_200",
    ):
        assert step in trusted, step
    _, team = _split(scripts["team_access.sh"])
    for step in (
        "owner_invites_201",
        "accept_password_200",
        "accept_replay_404",
        "reset_link_off_403",
        "extend_trial_200",
        "activate_200",
        "owner_login_again_200",
    ):
        assert step in team, step
    _, health = _split(scripts["listing_health.sh"])
    for step in (
        "scan_one_draft_202",
        "replay_same_scan",
        "poll_scan_succeeded",
        "report_band_and_coverage",
        "scan_selection_202",
        "c03_echoed",
        "history_lists_both_scans",
        "fix_scan_202",
        "fix_replay_same",
        "poll_fix_job_succeeded",
        "poll_fix_validated",
        "fix_version_in_review",
        "fix_history_200",
        "requester_approves_refused",
        "reviewer_approves_fix_200",
        "connect_fake_amazon",
        "first_product_photos",
        "fix_publish_202",
        "poll_fix_published",
        "fix_sync_202",
        "poll_fix_verified_live",
        "revoke_fake_amazon",
        "bharat_not_in_pilot_501",
    ):
        assert step in health, step
    _, spend = _split(scripts["ai_spend.sh"])
    for step in (
        "range_reaching_the_purge_422",
        "create_ktest_product_201",
        "generate_draft",
        "scan_draft",
        "read_spend_200",
        "creation_feature_line",
        "health_scan_feature_line",
        "scans_used_above_zero",
        "brand_excludes_scans",
        "ktest_sku_line",
        "bharat_not_in_pilot_501",
        "flag_off_501",
    ):
        assert step in spend, step
    _, competitors = _split(scripts["competitors.sh"])
    for step in (
        "switches_on_for_acme",
        "no_token_401",
        "publish_two_listings",
        "read_before_refresh_null",
        "reviewer_refresh_403",
        "refresh_202",
        "refresh_replay_same_job",
        "poll_refresh_succeeded",
        "read_max_10_with_position",
        "refresh_again_429",
        "product_no_listing_refresh",
        "pricing_403_role_missing",
        "bharat_not_in_pilot_501",
    ):
        assert step in competitors, step
    _, keywords = _split(scripts["keywords.sh"])
    for step in (
        "switches_on_for_acme",
        "no_token_401",
        "read_before_scan_null",
        "scan_draft",
        "read_the_set",
        "apply_two_terms_200",
        "apply_replay_same_version",
        "new_version_waits_for_approval",
        "older_version_409",
        "who_applied_may_not_approve",
        "reviewer_approves_200",
        "bharat_not_in_pilot_501",
    ):
        assert step in keywords, step
    _, profit = _split(scripts["profit.sh"])
    for step in (
        "switches_on_for_acme",
        "no_token_401",
        "list_all_not_set",
        "calculate_pair_fees_not_set",
        "calculate_price_above_mrp",
        "calculate_listing_fees_not_set",
        "calculate_unknown_pair_422",
        "calculate_float_422",
        "update_operator_403",
        "update_stub_501",
        "list_still_not_set",
        "bharat_not_in_pilot_501",
        "flag_off_501",
    ):
        assert step in profit, step
    _, jobs = _split(scripts["jobs.sh"])
    for step in ("poll_queued", "cancel_200", "cancel_again_409", "bharat_get_404"):
        assert step in jobs, step


def test_ai_spend_legs_test_what_they_name(repo_root: Path) -> None:
    """W3 SPEND-14: the purge leg sends a `to` within 31 days of its `from` (alone, `to` is today
    and the 31-day rule answers first, at `to`); with the view off for acme the script still
    checks the 501 before its SKIP; and `brand_excludes_scans` is a SKIP when no scan run is
    recorded (scan spend 0 proves nothing about the split)."""
    prefix, spend = _split(_scripts(repo_root)["ai_spend.sh"])
    purge = spend["range_reaching_the_purge_422"]
    assert re.search(r"from=\$purged&to=\$purged_to\b", purge), purge
    days = re.search(r"^purged_to=.*timedelta\(days=(\d+)\)", prefix, re.MULTILINE)
    assert days and 90 - int(days.group(1)) + 1 <= 31, "purged_to must keep the range at 31 days"
    off = spend["switches_on_for_acme"].split('"listing_health_enabled"')[0]
    assert "call GET /analytics/ai-spend" in off and "expect 501" in off, off
    assert "NOT_IMPLEMENTED" in off, off
    assert "skip_unless_scan_runs" in spend["brand_excludes_scans"]


def test_competitors_legs_test_what_they_name(repo_root: Path) -> None:
    """W3CA-32: test SKUs only (`KTEST-` prefix, acme), both 501s checked before the off SKIP,
    and the 429 leg reads the Retry-After header."""
    prefix, steps = _split(_scripts(repo_root)["competitors.sh"])
    assert 'prefix="KTEST-COMP-$run"' in prefix
    off = steps["switches_on_for_acme"].split('"competitors_enabled"')[1]
    assert off.count("expect 501") == 2 and "NOT_IMPLEMENTED" in off, off
    assert (
        "retry_after" in steps["refresh_again_429"] and "expect 429" in steps["refresh_again_429"]
    )
    assert "role_missing" in steps["pricing_403_role_missing"]


def test_profit_legs_test_what_they_name(repo_root: Path) -> None:
    """W4-P4 PROFIT-14: off checks all three routes' 501 before the SKIP, gated on
    `profit_enabled` alone (Q46, never Listing Health); pilot reads every table `not_set` and
    the check `fees_not_set` with every amount null (never 0); unlisted (bharat) is 501. The
    request amounts are test inputs: every cost and rate 0."""
    prefix, steps = _split(_scripts(repo_root)["profit.sh"])
    code = _code(prefix)
    assert "listing_health" not in _code(_scripts(repo_root)["profit.sh"])
    off = steps["switches_on_for_acme"].split('"profit_enabled"')[1]
    assert off.count("not_implemented") == 3, off
    for route in ("POST /profit/calculate", "GET /profit/fee-tables", 'PATCH "/profit/fee-tables/'):
        assert f"call {route}" in off, route
    assert off.index("exit 0") > off.rindex("not_implemented")
    helper = _functions(prefix)["not_implemented"]
    assert "expect 501" in helper and "NOT_IMPLEMENTED" in helper
    assert (
        '"not_set"' in steps["list_all_not_set"] and '"version"] == 0' in steps["list_all_not_set"]
    )
    unknown = _functions(prefix)["unknown_answer"]
    assert '"fees_not_set"' in unknown and "is None for k in" in unknown
    for field in ("fees", "payout_paise", "profit_paise", "margin_bps"):
        assert f'"{field}"' in unknown, field
    for step in ("calculate_pair_fees_not_set", "calculate_price_above_mrp"):
        assert "unknown_answer" in steps[step], step
    bharat = steps["bharat_not_in_pilot_501"]
    assert bharat.count("not_implemented") == 2 and "owner@bharat.test" in bharat
    inputs = re.search(r"^inputs='(.*)'$", code, re.MULTILINE)
    assert inputs, "the test inputs line"
    amounts = dict(re.findall(r'"(\w+)": (\d+)', inputs.group(1)))
    assert amounts.pop("price_paise") == "49950" and set(amounts.values()) == {"0"}, amounts


def test_categories_legs_test_what_they_name(repo_root: Path) -> None:
    """W3C-45: the gated categories come from the registry by `switch`, never a named slug; with
    requests off for acme the script still checks the 501 before the request legs SKIP; and the
    two legs no HTTP path reaches (the pinned-off publish guard, the pack version) are a named
    SKIP, never a pass."""
    text = _scripts(repo_root)["categories.sh"]
    prefix, steps = _split(text)
    assert '== "new_categories_enabled"' in prefix and "category_registry.json" in prefix
    for slug in ("shirts", "tops", "kurtis"):
        assert not re.search(rf"\b{slug}\b", _code(text)), slug
    off = steps["request_off_501"]
    assert "call POST /catalog/category-requests" in off and "expect 501" in off, off
    assert "NOT_IMPLEMENTED" in off, off
    for step in ("request_201_when_pilot", "request_replay_same_201", "request_replaces_words"):
        assert "skip_unless_requests" in steps[step], step
    for step in ("publish_guard_refusal", "pack_version_recorded"):
        assert steps[step].strip().startswith('echo "e2e: SKIP'), step
        assert "call " not in steps[step], step


def _run_helpers(
    text: str, call: str, tmp: Path, env: dict[str, str] | None = None
) -> subprocess.CompletedProcess[str]:
    """Run CALL in bash with the script's helpers (the functions before its first step) defined,
    from TMP (so a glob in a slug cannot match a repo file); no request is sent."""
    prefix, _ = _split(text)
    helpers = "".join(f"{name}() {{\n{body}}}\n" for name, body in _functions(prefix).items())
    source = f'set -euo pipefail\ncurrent=probe\nstatus=""\n{helpers}{call}\n'
    return subprocess.run(
        ["bash", "-c", source],
        cwd=tmp,
        env={"PATH": "/usr/bin:/bin:/usr/local/bin:/opt/homebrew/bin", **(env or {})},
        capture_output=True,
        text=True,
        check=False,
        timeout=60,
    )


def _picker(*items: dict[str, object]) -> dict[str, object]:
    return {"items": list(items)}


def _launch(slug: str, cells: list[tuple[str, str, bool]]) -> dict[str, object]:
    return {
        "category": slug,
        "enabled": True,
        "availability": "draft",
        "marketplaces": [
            {"marketplace": m, "support_level": s, "publishable": p} for m, s, p in cells
        ],
    }


LAUNCH_CELLS = [("amazon", "api_validated", False), ("flipkart", "unsupported", False)]


def test_categories_launch_cells_need_each_slug_and_its_exact_cells(
    repo_root: Path, tmp_path: Path
) -> None:
    """W3C-45 review: `launch_cells_unchanged` fails when T-shirts or the kurta set is missing from
    the picker, or when a cell is missing, extra or moved (a subset test passed on an empty
    `marketplaces`); lamps, when listed, is `not_available` and never publishable."""
    text = _scripts(repo_root)["categories.sh"]
    _, steps = _split(text)
    leg = steps["launch_cells_unchanged"]
    for slug in ("tshirts", "ethnic_wear_kurta_sets"):
        assert slug in leg and "launch_cell " in leg, leg
    assert "lamps_cell " in leg, leg
    good_t = _launch("tshirts", LAUNCH_CELLS)
    good_k = _launch("ethnic_wear_kurta_sets", LAUNCH_CELLS)
    lamps = {
        "category": "home_decor_lamps",
        "enabled": False,
        "availability": "not_available",
        "marketplaces": [
            {"marketplace": "amazon", "support_level": "unsupported", "publishable": False}
        ],
    }
    cases: list[tuple[str, dict[str, object], bool]] = [
        ("both cells", _picker(good_t, good_k, lamps), True),
        ("no lamps", _picker(good_t, good_k), True),
        ("tshirts missing", _picker(good_k), False),
        ("amazon cell missing", _picker(_launch("tshirts", LAUNCH_CELLS[1:]), good_k), False),
        ("no cells", _picker(_launch("tshirts", []), good_k), False),
        (
            "extra cell",
            _picker(_launch("tshirts", [*LAUNCH_CELLS, ("myntra", "unsupported", False)]), good_k),
            False,
        ),
        (
            "publishable",
            _picker(
                _launch("tshirts", [("amazon", "api_validated", True), LAUNCH_CELLS[1]]), good_k
            ),
            False,
        ),
        ("listed twice", _picker(good_t, good_t, good_k), False),
        (
            "lamps publishable",
            _picker(
                good_t,
                good_k,
                {
                    **lamps,
                    "marketplaces": [
                        {
                            "marketplace": "amazon",
                            "support_level": "live_tested",
                            "publishable": True,
                        }
                    ],
                },
            ),
            False,
        ),
    ]
    for name, picker, ok in cases:
        (tmp_path / "picker.json").write_text(json.dumps(picker), encoding="utf-8")
        done = _run_helpers(
            text,
            'for s in tshirts ethnic_wear_kurta_sets; do launch_cell picker.json "$s"; done\n'
            "lamps_cell picker.json",
            tmp_path,
        )
        assert (done.returncode == 0) is ok, (name, done.stderr)
        if not ok:
            assert "e2e: FAILED at step probe" in done.stderr, (name, done.stderr)


def test_categories_gated_slugs_are_trimmed_and_checked(repo_root: Path, tmp_path: Path) -> None:
    """W3C-45 review: GATED_SLUGS with leading or extra spaces still gives the first slug (no
    recategorise to ""); blank falls back to the registry; anything but slugs exits 2."""
    text = _scripts(repo_root)["categories.sh"]
    registry = tmp_path / "registry.json"
    registry.write_text(
        json.dumps(
            {
                "categories": [
                    {"slug": "tshirts"},
                    {"slug": "row_a", "switch": "new_categories_enabled"},
                    {"slug": "row_b", "switch": "category_lamps_enabled"},
                ]
            }
        ),
        encoding="utf-8",
    )
    (tmp_path / "abc").write_text("", encoding="utf-8")  # a glob `a*` would match it
    call = f'registry="{registry}"\ngated_slugs'
    for raw, want in (
        (" row_x", "row_x"),
        ("  row_x \t row_y  ", "row_x row_y"),
        ("row_x", "row_x"),
        ("   ", "row_a"),
        (None, "row_a"),
    ):
        env = {} if raw is None else {"GATED_SLUGS": raw}
        done = _run_helpers(text, call, tmp_path, env)
        assert done.returncode == 0 and done.stdout == f"{want}\n", (raw, done)
    for bad in ("Shirts", "a*", "row-x", "x", "row_x ;rm"):
        done = _run_helpers(text, call, tmp_path, {"GATED_SLUGS": bad})
        assert done.returncode == 2 and not done.stdout, (bad, done)
    _, steps = _split(text)
    for step in ("gated_recategorize_422_when_off", "gated_recategorize_200_when_on"):
        assert '[ -n "$first" ]' in steps[step], step


def test_categories_failure_messages_print(repo_root: Path, tmp_path: Path) -> None:
    """W3C-45 review: a leg's own failure message prints (`json` failing first used to exit with
    "unexpected response shape" alone); no leg pipes `json` into `|| fail`."""
    text = _scripts(repo_root)["categories.sh"]
    joined = _code(text).replace("\\\n", " ")
    assert not re.search(r"(?:^|\s)json '[^\n]*\|\|\s*fail", joined, re.M), "use check MESSAGE EXPR"
    (tmp_path / "b.json").write_text('{"a": 1}', encoding="utf-8")
    done = _run_helpers(text, "check 'a is not two' 'b[\"a\"] == 2' b.json", tmp_path)
    assert done.returncode == 1 and "a is not two" in done.stderr, done
    done = _run_helpers(text, "check 'never' 'b[\"a\"] == 1' b.json", tmp_path)
    assert done.returncode == 0 and not done.stdout, done


def test_generate_flow_covers_failed_terminal(repo_root: Path) -> None:
    """S18's `stub:failed` legs, names as built (`job_result_no_version` is the planned
    `get_listing_no_current_version`)."""
    _, steps = _split(_scripts(repo_root)["generate.sh"])
    for step in (
        "generate_stub_failed_202",
        "poll_job_failed",
        "status_failed_generation_failed",
        "job_result_no_version",
    ):
        assert step in steps, step
    assert "stub:failed" in steps["generate_stub_failed_202"]


def test_e2e_scripts_http_only(repo_root: Path) -> None:
    """Every database call is in an allowlisted step, or in a helper only those steps call; no
    allowlisted read writes; no script truncates (the limiter reset is `make e2e`'s pre-step)."""
    for name, text in _scripts(repo_root).items():
        assert "TRUNCATE" not in text, name
        prefix, steps = _split(_code(text))
        helpers = {n: b for n, b in _functions(prefix).items() if DB_CALL.search(b)}
        outside = re.sub(r"^(\w+)\(\) \{\n.*?^\}$", "", prefix, flags=re.M | re.S)
        assert not DB_CALL.search(outside), f"{name}: a database call outside a helper or step"
        for helper, body in helpers.items():
            assert not WRITE_SQL.search(body), f"{name}: {helper} writes"
        for step, body in steps.items():
            reads = bool(DB_CALL.search(body)) or any(re.search(rf"\b{h}\b", body) for h in helpers)
            if reads:
                assert (name, step) in DB_ALLOWLIST, f"{name}: step {step} reads the database"
                assert not WRITE_SQL.search(body), f"{name}: {step} writes"


def test_e2e_allowlist_entries_exist(repo_root: Path) -> None:
    scripts = _scripts(repo_root)
    for (name, step), reason in DB_ALLOWLIST.items():
        assert reason, (name, step)
        assert name in scripts, name
        assert re.search(rf"^step {step}$", scripts[name], re.MULTILINE), (name, step)
        prefix, steps = _split(_code(scripts[name]))
        helpers = [n for n, b in _functions(prefix).items() if DB_CALL.search(b)]
        assert DB_CALL.search(steps[step]) or any(
            re.search(rf"\b{h}\b", steps[step]) for h in helpers
        ), f"{name}: {step} is allowlisted but reads nothing"


def test_e2e_scripts_within_rate_budget(repo_root: Path) -> None:
    """Static: at most 5 login call sites per email, every poll at least 1 s apart, and the call
    sites plus one 1 s poller stay within 100 requests a minute (the tenant limit is 120)."""
    for name, text in _scripts(repo_root).items():
        code = _code(text)
        logins: dict[str, int] = {}
        for match in re.finditer(r"\blogin \"?([^\s\"]+)", code):
            if match.group(1) in ("{", "EMAIL"):
                continue
            logins[match.group(1)] = logins.get(match.group(1), 0) + 1
        assert all(n <= LOGIN_BUDGET for n in logins.values()), (name, logins)
        for value in re.findall(r"\bsleep\s+(\S+)", code):
            assert float(value) >= 1, (name, value)
        calls = len(re.findall(r"^\s*(?:call|upload|multipart)\b|curl ", code, re.MULTILINE))
        polls = POLL_REQUESTS_PER_MIN if re.search(r"\bsleep\s+1\b", code) else 0
        assert calls + polls <= REQUESTS_PER_MIN_BUDGET, (name, calls, polls)


def test_make_e2e_resets_limits_before_each_script(repo_root: Path) -> None:
    makefile = (repo_root / "Makefile").read_text(encoding="utf-8")
    loop = makefile[makefile.index("for script in $(E2E_DIR)/*.sh; do") :]
    loop = loop[: loop.index("done")]
    reset = loop.index('$(RESET_LIMITS) "$$base" || exit $$?;')
    run = loop.index('"$$script" "$$base" || exit $$?;')
    assert reset < run
    assert "RESET_LIMITS ?= scripts/ci/reset_rate_limits.sh" in makefile
    reset_script = (repo_root / "scripts/ci/reset_rate_limits.sh").read_text(encoding="utf-8")
    assert 'python3 scripts/ci/local_url.py "$base" || exit 2' in reset_script  # local only


def test_e2e_scripts_local_urls_only(repo_root: Path) -> None:
    for name, text in _scripts(repo_root).items():
        assert re.search(r'python3 scripts/ci/local_url\.py "\$base" \|\| exit 2', text), name
        for url in re.findall(r"https?://[^\s\"'$*|)\\]+", _code(text)):
            assert url.startswith(
                ("http://127.0.0.1", "http://localhost", "https://cdn.example.com")
            ), (name, url)


def test_new_scripts_never_touch_seed_users_by_cli(repo_root: Path) -> None:
    """auth_session.sh and members.sh make run-unique tenants and users; the seed stays as is."""
    scripts = _scripts(repo_root)
    for name in ("auth_session.sh", "members.sh"):
        text = scripts[name]
        prefix, _ = _split(text)
        assert 'run="$(date +%s)$RANDOM"' in prefix
        cli = "\n".join(line for line in text.splitlines() if line.startswith("cli "))
        assert "@acme.test" not in cli and "@bharat.test" not in cli, name
        assert '--slug "$' in cli, name


def test_make_e2e_fresh_uses_e2e_profile_and_overrides(repo_root: Path) -> None:
    makefile = (repo_root / "Makefile").read_text(encoding="utf-8")
    assert ".PHONY: e2e-fresh\ne2e-fresh:\n\tscripts/e2e/lib/e2e_fresh.sh" in makefile
    text = (repo_root / "scripts/e2e/lib/e2e_fresh.sh").read_text(encoding="utf-8")
    assert "set -euo pipefail" in text
    assert "scripts/e2e/lib/fresh_stack.sh up --profile e2e" in text
    assert "fresh_stack.sh down" in text and "trap cleanup EXIT" in text
    assert 'PASSES="${E2E_FRESH_PASSES:-2}"' in text
    for key in (
        "COMPOSE_PROJECT_NAME",
        "PG_HOST_PORT",
        "MINIO_API_HOST_PORT",
        "MINIO_CONSOLE_HOST_PORT",
        "API_HOST_PORT",
        "FAKE_MARKETPLACE_HOST_PORT",
        "FLAG_OFF_API_HOST_PORT",
    ):
        assert key in text.split('KEYS="', 1)[1].split('"', 1)[0], key
    hooks = text.split('HOOKS="', 1)[1].split('"', 1)[0].split()
    assert hooks == ["WORKER_START", "WORKER_STOP", "TEMPLATES_LOAD", "ERRORS_LOAD", "MKOS_CLI"]
    assert 'overrides+=("E2E_$hook=${value//\\$/\\$\\$}")' in text
    assert 'make --no-print-directory "${overrides[@]}" e2e' in text
    assert 'export FRESH_STACK_WORKTREE_ENV="$stack/worktree.env"' in text
    assert "mkos-fresh-*) ;;" in text
    assert "WORKER_START=" not in text.replace("E2E_$hook", "")  # no worker of its own
    worktree = (repo_root / "scripts/ci/worktree_env.sh").read_text(encoding="utf-8")
    assert 'exports) exports_file "${FRESH_STACK_WORKTREE_ENV:-${2:-.worktree.env}}" ;;' in worktree
    for name in ("Makefile",):
        assert "FRESH_STACK_WORKTREE_ENV" not in (repo_root / name).read_text(encoding="utf-8")
    workflows = "\n".join(
        p.read_text(encoding="utf-8")
        for p in (repo_root / ".github/workflows").glob("*.yml")
        if p.name != "nightly.yml"
    )
    assert "e2e-fresh" not in workflows  # not a required check


def test_fresh_stack_down_refuses_a_foreign_dir(repo_root: Path, tmp_path: Path) -> None:
    """S26b: `down` removes only a directory `up` made, whose project is a fresh one."""
    import subprocess

    script = str(repo_root / "scripts/e2e/lib/fresh_stack.sh")
    other = tmp_path / "keep-me"
    other.mkdir()
    (other / "file").write_text("x", encoding="utf-8")
    result = subprocess.run(
        [script, "down", str(other)], capture_output=True, text=True, timeout=60, check=False
    )
    assert result.returncode == 2 and (other / "file").is_file()
    fake = tmp_path / "mkos-fresh.abc123"
    fake.mkdir()
    (fake / "env").write_text("COMPOSE_PROJECT_NAME=mkos-s26b\n", encoding="utf-8")
    result = subprocess.run(
        [script, "down", str(fake)], capture_output=True, text=True, timeout=60, check=False
    )
    assert result.returncode == 2 and (fake / "env").is_file()
