"""W4-R1: docs/runbooks/V2-RELEASE.md names the switch sets test_gcp_deploy.py really has, and
tells a flip to edit a week set, never V2_PROD_ON by itself. W4-R05: S2, S4, H01 and the S5 pilot
check match the code. W4-R4: S2 runs to the branch head, and S11 (R-W3), S12 (R-W4) and the GA
table hold the W3 and W4 switches, migrations and hazards."""

from __future__ import annotations

import re
from pathlib import Path
from typing import get_args

import pytest

DOC = "docs/runbooks/V2-RELEASE.md"
DEPLOY_TEST = "apps/api/tests/meta/test_gcp_deploy.py"


def _section(text: str, prefix: str) -> str:
    start = text.index(f"## {prefix}")
    end = text.find("\n## ", start + 1)
    return text[start : end if end != -1 else None]


def test_every_week_set_in_v2_prod_on_is_named_in_the_flip_step(repo_root: Path) -> None:
    deploy = (repo_root / DEPLOY_TEST).read_text(encoding="utf-8")
    union = re.search(r"^V2_PROD_ON: frozenset\[str\] = \((.*?)^\)", deploy, re.S | re.M)
    assert union, "V2_PROD_ON is no longer a union of sets"
    weeks = set(re.findall(r"\bV2_PROD_WEEK\d+\b", union.group(1)))
    assert weeks, "V2_PROD_ON joins no week set"
    flip = _section((repo_root / DOC).read_text(encoding="utf-8"), "S5 ")
    for name in weeks:
        assert f"`{name}`" in flip, name
    assert "`V2_PROD_WEEK4`" in flip


def test_runbook_names_only_switch_sets_that_exist(repo_root: Path) -> None:
    deploy = (repo_root / DEPLOY_TEST).read_text(encoding="utf-8")
    defined = set(re.findall(r"^(V2_PROD_\w+)\s*:", deploy, re.M))
    cited = set(re.findall(r"`(V2_PROD_\w+)`", (repo_root / DOC).read_text(encoding="utf-8")))
    # A new V2_PROD_WEEK4 is the step's own instruction until Week 4 adds it.
    assert cited - defined <= {"V2_PROD_WEEK4"}, cited - defined


def test_r_w3_row_records_the_release(repo_root: Path) -> None:
    text = (repo_root / DOC).read_text(encoding="utf-8")
    row = next(line for line in text.splitlines() if line.startswith("| R-W3 |"))
    assert "Not released" not in row
    assert "#267" in row and "`e2fd5147`" in row
    assert "`docs/v2/RELEASE-W3.md`" in row


def test_r_w4_row_records_the_release(repo_root: Path) -> None:
    text = (repo_root / DOC).read_text(encoding="utf-8")
    row = next(line for line in text.splitlines() if line.startswith("| R-W4 |"))
    assert "Not released" not in row
    assert "#270" in row and "`48231a0f`" in row
    assert "`docs/v2/RELEASE-W4.md`" in row


@pytest.mark.parametrize("week", [1, 2, 3, 4])
def test_release_records_exist_and_hold_no_id(repo_root: Path, week: int) -> None:
    record = (repo_root / f"docs/v2/RELEASE-W{week}.md").read_text(encoding="utf-8")
    assert not re.search(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}", record)


# ---- W4-R2: S10 hazards ----

HAZARDS = ("H01", "H02", "H03", "H04", "H05", "H06", "H07", "H08", "H09")


def _hazard(text: str, hazard_id: str) -> str:
    start = text.index(f"### {hazard_id} ")
    end = text.find("\n### ", start + 1)
    return text[start : end if end != -1 else None]


def test_each_hazard_names_its_check_and_rollback_step(repo_root: Path) -> None:
    s10 = _section((repo_root / DOC).read_text(encoding="utf-8"), "S10 ")
    for hazard_id in HAZARDS:
        body = _hazard(s10, hazard_id)
        assert "**Check.**" in body, hazard_id
        assert "**Rollback step.**" in body, hazard_id
        # a query, a test, or a read-only Cloud Run read a person runs
        assert any(m in body for m in ("SELECT ", "`test_", "gcloud run ")), hazard_id


def test_hazards_cite_only_tests_and_files_that_exist(repo_root: Path) -> None:
    s10 = _section((repo_root / DOC).read_text(encoding="utf-8"), "S10 ")
    tests = repo_root / "apps/api/tests"
    names = set(re.findall(r"`(test_\w+)`", s10))
    assert names
    defined = {
        m
        for path in tests.rglob("test_*.py")
        for m in re.findall(r"^(?:async )?def (test_\w+)", path.read_text(encoding="utf-8"), re.M)
    }
    assert names <= defined, names - defined
    for rel in re.findall(r"`(tests/[\w/]+\.py)`", s10):
        assert (repo_root / "apps/api" / rel).is_file(), rel
    for rel in re.findall(r"`((?:docs|apps|scripts)/[\w./-]+\.(?:md|py|sh))`", s10):
        assert (repo_root / rel).is_file(), rel


def test_h01_names_only_real_kinds_and_ops(repo_root: Path) -> None:
    h01 = _hazard(_section((repo_root / DOC).read_text(encoding="utf-8"), "S10 "), "H01")
    enums = (repo_root / "packages/schemas/src/mkos_schemas/enums.py").read_text(encoding="utf-8")
    kinds = re.search(r"class JobKind\(StrEnum\):(.*?)(?:\n\n|\Z)", enums, re.S)
    assert kinds
    known = set(re.findall(r'= "(\w+)"', kinds.group(1)))
    for kind in ("health_scan", "monitor_pass"):
        assert kind in known and f"`{kind}`" in h01, kind
    ops = re.findall(
        r'_OP: Final = "(\w+)"',
        (repo_root / "apps/api/app/workers/import_jobs.py").read_text(encoding="utf-8"),
    )
    assert ops
    for op in ops:
        assert f"op `{op}`" in h01, op


def test_hazards_hold_no_tenant_id(repo_root: Path) -> None:
    s10 = _section((repo_root / DOC).read_text(encoding="utf-8"), "S10 ")
    assert "GROUP BY tenant_id" not in s10
    assert not re.search(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}", s10)


DEPLOY_SH = "scripts/deploy/gcp/deploy.sh"


def test_h03_sends_secrets_by_set_secrets_not_the_env_file(repo_root: Path) -> None:
    h03 = _hazard(_section((repo_root / DOC).read_text(encoding="utf-8"), "S10 "), "H03")
    deploy = (repo_root / DEPLOY_SH).read_text(encoding="utf-8")
    line = re.search(r'^USER_SECRETS="([^"]*)"', deploy, re.M)
    assert line
    secrets = set(line.group(1).split())
    named = set(re.findall(r"`([A-Z][A-Z0-9_]+)`", h03))
    assert "`--set-secrets`" in h03 and "--set-secrets" in deploy
    # every secret H03 names is mounted as a secret, so the env-file sentence must not carry it
    for name in named & secrets:
        env_part = h03[h03.index("`--env-vars-file`") : h03.index("`--set-secrets`")]
        assert name not in env_part, name


def test_h04_says_the_adopt_guard_the_right_way_round(repo_root: Path) -> None:
    h04 = _hazard(_section((repo_root / DOC).read_text(encoding="utf-8"), "S10 "), "H04")
    deploy = (repo_root / DEPLOY_SH).read_text(encoding="utf-8")
    # deploy.sh dies unless ADOPT_ROLLBACK_SHA is one of ADOPT_INERT_RELEASES
    assert '[ "$adopt_ok" = true ] ||' in deploy
    flat = " ".join(h04.split())
    assert "`ADOPT_ROLLBACK_SHA` is not listed in `ADOPT_INERT_RELEASES`" in flat
    assert "only while `ADOPT_ROLLBACK_SHA` is listed" not in flat


# ---- W4-R2b: H06-H09, the alerts inventory (M01) and the watch queries (M05) ----

PROD_ENV = "scripts/deploy/gcp/prod.env"
APP = "apps/api/app"


def _s10(repo_root: Path) -> str:
    return _section((repo_root / DOC).read_text(encoding="utf-8"), "S10 ")


def _env(repo_root: Path, name: str) -> str:
    line = re.search(rf"^{name}=(.*)$", (repo_root / PROD_ENV).read_text(encoding="utf-8"), re.M)
    assert line, name
    return line.group(1).strip()


def _read(repo_root: Path, rel: str) -> str:
    return (repo_root / rel).read_text(encoding="utf-8")


def _flat(text: str) -> str:
    return " ".join(text.split())


def test_h06_states_the_gate_and_the_strict_contract(repo_root: Path) -> None:
    h06 = _flat(_hazard(_s10(repo_root), "H06"))
    gate = re.search(r"^V2_ENGINE_GATE_PASSED = (True|False)$", _read(repo_root, DEPLOY_TEST), re.M)
    assert gate
    assert f"`V2_ENGINE_GATE_PASSED` is {gate.group(1)}" in h06
    health = _read(repo_root, "packages/schemas/src/mkos_schemas/health.py")
    base = re.search(r"class _HealthModel\(WireModel\):(.*?)\n\n\n", health, re.S)
    assert base and 'extra="forbid"' in base.group(1)
    assert 'extra="forbid"' in h06
    assert "--no-deps" in _read(repo_root, "apps/api/Dockerfile") and "`--no-deps`" in h06
    # the rollback floor H06 names is the #262 release, as prod.env records it
    floor = _env(repo_root, "MONITORING_ROLLBACK_SHA")
    assert floor == _env(repo_root, "ADOPT_ROLLBACK_SHA")
    assert f"{floor[:12]} (#262" in _read(repo_root, PROD_ENV) and "are #262" in h06


def test_h07_allow_list_and_publish_switch_match_the_code(repo_root: Path) -> None:
    h07 = _flat(_hazard(_s10(repo_root), "H07"))
    constants = _read(repo_root, f"{APP}/adapters/amazon/constants.py")
    block = re.search(r"^POST_READ_ROUTES:.*?^\)", constants, re.S | re.M)
    assert block
    ops = set(re.findall(r'\("(\w+)", "POST"', block.group(0)))
    assert ops == {"report_create"}, ops
    assert "allow-list stays `report_create` alone" in h07
    assert f"`AMAZON_PUBLISH_ENABLED` is `{_env(repo_root, 'AMAZON_PUBLISH_ENABLED')}`" in h07
    assert f"`COMPETITORS_ENABLED`, which is `{_env(repo_root, 'COMPETITORS_ENABLED')}`" in h07


def test_h08_numbers_match_the_code(repo_root: Path) -> None:
    h08 = _flat(_hazard(_s10(repo_root), "H08"))
    settings = _read(repo_root, f"{APP}/workers/settings.py")
    policy = _read(repo_root, f"{APP}/workers/policy.py")
    competitors = _read(repo_root, f"{APP}/services/market_data/competitors.py")
    constants = _read(repo_root, f"{APP}/adapters/amazon/constants.py")
    assert "SCAN_CONCURRENCY: Final = 1\n" in settings and "`SCAN_CONCURRENCY` is 1" in h08
    assert "DEFAULT_CONCURRENCY: Final = 4\n" in settings and "(4 slots" in h08
    assert f"`WORKER_INSTANCES={_env(repo_root, 'WORKER_INSTANCES')}`" in h08
    assert _env(repo_root, "WORKER_INSTANCES") == "1"
    assert '_row(JobKind.HEALTH_SCAN, "scan", 300,' in policy and "up to 300 s" in h08
    assert '_row(JobKind.MONITOR_PASS, "scan", 900,' in policy and "up to 900 s" in h08
    assert 'SCAN_LOCK_PREFIX: Final = "scan:"' in policy and "`scan:<tenant>`" in h08
    assert '"report_create": Rate(1, 60)' in constants and "1 call per 60 s" in h08
    assert "COMPETITOR_REFRESH_COOLDOWN_S: Final = 6 * 3600" in competitors and "6 h" in h08
    assert "COMPETITOR_REFRESH_FAIL_COOLDOWN_S: Final = 15 * 60" in competitors
    assert "15 min after a failure" in h08
    assert "MARKET_JOBS_LIVE_PER_TENANT: Final = 3" in competitors
    assert "3 live refreshes per brand" in h08


def test_h09_keyword_switch_and_insert_only_rule_as_committed(repo_root: Path) -> None:
    h09 = _flat(_hazard(_s10(repo_root), "H09"))
    assert f"`KEYWORDS_ENABLED` is `{_env(repo_root, 'KEYWORDS_ENABLED')}` in prod" in h09
    model = _read(repo_root, f"{APP}/db/models/market.py")
    assert "Insert-only: app_rw holds no UPDATE or DELETE." in model
    assert "app_rw holds no UPDATE or DELETE" in h09
    # the competitor refresh reads the newest set only while KEYWORDS_ENABLED is on for the brand
    worker = _read(repo_root, f"{APP}/workers/market_data.py")
    assert "uow.keyword_sets.latest(" in worker and 'v2_feature_on("KEYWORDS_ENABLED"' in worker
    assert "follows the same switch" in h09 and "`health_scan.keywords_missing`" in h09
    # the web goes first: the backend deploy turns the screen on for every brand at once
    s1 = _flat(_section(_read(repo_root, DOC), "S1 "))
    assert "the release that turns keywords on: the web goes first" in s1
    assert "`feat/keywords-live` is live in prod (S1" in h09
    # on the image before, the switch does not bring the listing's own search back
    assert "keeps the category-name search in Competitors" in h09


def _sub(text: str, title: str) -> str:
    start = text.index(f"### {title}")
    end = text.find("\n### ", start + 1)
    return text[start : end if end != -1 else None]


def test_m01_lists_every_policy_and_alert_kind(repo_root: Path) -> None:
    m01 = _flat(_sub(_s10(repo_root), "Alerts in place"))
    ops = re.search(r"^ops_alerts\(\) \{(.*?)^\}", _read(repo_root, DEPLOY_SH), re.S | re.M)
    assert ops
    policies = re.findall(r'^  "\w+": \("(aimos-[^"]+)"', ops.group(1), re.M)
    assert len(policies) == 21, policies
    for name in policies:
        assert f"`{name}" in m01, name
    alerts = _read(repo_root, f"{APP}/core/alerts.py")
    kinds = re.search(r"^AlertKind = Literal\[(.*?)^\]", alerts, re.S | re.M)
    assert kinds
    for kind in re.findall(r'"(\w+)"', kinds.group(1)):
        assert f"`{kind}`" in m01, kind
    rollup = _read(repo_root, f"{APP}/workers/rollup.py")
    queues = re.search(r"^QUEUES: Final\[tuple\[str, \.\.\.\]\] = (\(.*\))$", rollup, re.M)
    assert queues and f"`QUEUES` is `{queues.group(1)}`" in m01
    periodic = _read(repo_root, f"{APP}/workers/periodic.py")
    assert "QUEUE_LATENCY_S: Final = 600\n" in periodic and "600 s" in m01
    assert "BUDGET_THRESHOLDS: Final = (80, 100)\n" in periodic and "80 % and 100 %" in m01
    # the doc says ALERT_EMAIL is blank; once a person fills it, this row must change
    assert _env(repo_root, "ALERT_EMAIL") == ""
    assert "it is blank in `prod.env`" in m01 and "unverified" in m01
    # the command is `edge alerts`: the top level has no `alerts` subcommand
    assert "alerts) ops_alerts;" in _read(repo_root, DEPLOY_SH)
    assert "`deploy.sh prod edge alerts`" in m01 and "`deploy.sh prod alerts`" not in m01


def _log_events(repo_root: Path) -> set[str]:
    events: set[str] = set()
    for path in (repo_root / APP).rglob("*.py"):
        text = path.read_text(encoding="utf-8")
        events |= set(re.findall(r'log\.\w+\(\s*"([a-z_]+\.[a-z_.]+)"', text))
    return events


def test_watch_queries_name_only_real_log_events(repo_root: Path) -> None:
    text = _read(repo_root, DOC)
    named = set(re.findall(r'jsonPayload\.message="([^"]+)"', _sub(_s10(repo_root), "Watch")))
    assert len(named) >= 10, named
    events = _log_events(repo_root)
    assert named <= events, named - events
    # a prefix filter must match a real family of lines
    alerts = _read(repo_root, f"{APP}/core/alerts.py")
    prefixes = re.findall(r'jsonPayload\.message=~"\^([a-z_]+)\\\\\.', text)
    assert "alert" in prefixes, prefixes
    for prefix in prefixes:
        assert prefix == "auth" or prefix == "alert", prefix
    assert 'log.warning(f"alert.{kind}"' in alerts
    # N09: every job.finished line carries `last_line` (kind, listing, reason), as the doc says
    wrapper = _read(repo_root, f"{APP}/workers/wrapper.py")
    calls = re.findall(r'log\.info\("job\.finished",.*$', wrapper, re.M)
    assert len(calls) == 2
    for call in calls:
        assert "**facts" in call, call
    assert "`job.finished` carries the job id, the status, the kind, the listing" in text
    assert "`job.finished` carries the job id and status but not the kind" not in text


def test_watch_queries_use_the_deployed_names_and_no_tenant_id(repo_root: Path) -> None:
    watch = _sub(_s10(repo_root), "Watch")
    api, pool = _env(repo_root, "API_SERVICE"), _env(repo_root, "WORKER_POOL")
    assert f'resource.labels.service_name="{api}"' in watch
    assert f'resource.labels.worker_pool_name="{pool}"' in watch
    assert "jsonPayload.tenant_id" not in watch and "GROUP BY tenant_id" not in watch


# ---- W4-R05 (W4-R3), extended in W4-R4 to the W3 and W4 names ----

VERSIONS = "apps/api/alembic/versions"
S2_HEAD = "0054_v2_product_research"
"""The head of this branch. S2 names the chain from here down to the V1 base: 0054 sits on 0051, and
0051 on `0052_v2_fix_not_applied`, re-parented at the merge because 0052 shipped first."""
S2_BASE = "0040_sheet_photo_links"
"""The last V1 revision: the `down_revision` of the first S2 row."""
S2_LATER: frozenset[str] = frozenset()
"""004x and 005x files above the S2 head. None now."""
S11_SWITCHES = frozenset(
    {
        "NEW_CATEGORIES_ENABLED",
        "CATEGORY_REQUESTS_ENABLED",
        "AI_SPEND_VIEW_ENABLED",
        "COMPETITORS_ENABLED",
    }
)
"""The R-W3 switches: their rows are in S11."""
S12_SWITCHES = frozenset({"PROFIT_ENABLED"})
"""The R-W4 switch: its row is in S12."""
S4_LATER = S11_SWITCHES | S12_SWITCHES
"""The Week 3 and Week 4 switches. S4 has a row for every other V2 switch."""
V1_KINDS = frozenset(
    {
        "listing_generate",
        "listing_publish",
        "listing_status_sync",
        "bulk_import",
        "image_compliance",
        "brand_embed",
    }
)
V1_RUN_REASONS = frozenset(
    {"generate", "regenerate", "section_regenerate", "answers_applied", "resolution"}
)


def _revisions(repo_root: Path) -> dict[str, tuple[str, str]]:
    """file stem -> (revision, down_revision) for every migration file."""
    found: dict[str, tuple[str, str]] = {}
    for path in (repo_root / VERSIONS).glob("[0-9][0-9][0-9][0-9]_*.py"):
        text = path.read_text(encoding="utf-8")
        rev = re.search(r'^revision: str = "([^"]+)"', text, re.M)
        down = re.search(r'^down_revision: [^=]+= "([^"]+)"', text, re.M)
        if rev and down:
            found[path.stem] = (rev.group(1), down.group(1))
    return found


def _s2_rows(repo_root: Path) -> list[tuple[str, str]]:
    s2 = _section(_read(repo_root, DOC), "S2 ")
    return re.findall(r"^\| \d+ \| `(\w+)` \| `(\w+)` \|", s2, re.M)


def test_s2_is_the_real_chain_down_from_the_head(repo_root: Path) -> None:
    by_rev = dict(_revisions(repo_root).values())
    chain: list[tuple[str, str]] = []
    rev = S2_HEAD
    while rev != S2_BASE:
        assert rev in by_rev, rev
        chain.append((rev, by_rev[rev]))
        rev = by_rev[rev]
    assert _s2_rows(repo_root) == chain[::-1]


def test_s2_names_every_004x_and_005x_file_up_to_the_head(repo_root: Path) -> None:
    named = {rev for rev, _ in _s2_rows(repo_root)}
    for stem, (rev, _) in _revisions(repo_root).items():
        if re.match(r"00(?:4[1-9]|5\d)_", stem):
            assert rev in named or rev in S2_LATER, rev
    assert not named & S2_LATER


def _switch_rows(repo_root: Path, prefix: str) -> dict[str, str]:
    """switch -> the first backticked word of its `prod.env` column, in the section's switch
    table (the text before the section's first `###` subsection)."""
    body = _section(_read(repo_root, DOC), prefix)
    body = body.split("\n### ", 1)[0]
    rows = re.findall(r"^\| `([A-Z_]+)`[^|]* \| [^|]+ \| `(\w+)`", body, re.M)
    return dict(rows)


def _s4_rows(repo_root: Path) -> dict[str, str]:
    return _switch_rows(repo_root, "S4 ")


def test_s4_has_a_row_for_every_week2_switch_with_the_committed_value(repo_root: Path) -> None:
    from app.core.flags import V2_SWITCHES

    assert set(V2_SWITCHES) >= S4_LATER
    rows = _s4_rows(repo_root)
    week2 = [name for name in V2_SWITCHES if name not in S4_LATER]
    assert week2
    for name in week2:
        assert name in rows, name
        assert rows[name] == _env(repo_root, name), name
    assert not set(rows) & S4_LATER
    # the prune is not a V2 switch, but its row states the committed value too
    prune = "LISTING_HEALTH_PRUNE_ENABLED"
    assert rows[prune] == _env(repo_root, prune)


def test_h01_names_every_v2_kind_and_the_fix_mode(repo_root: Path) -> None:
    from app.workers.payloads import RunReason
    from mkos_schemas.enums import JobKind

    h01 = _hazard(_s10(repo_root), "H01")
    v2_kinds = {kind.value for kind in JobKind} - V1_KINDS
    assert v2_kinds
    for kind in v2_kinds:
        assert f"`{kind}`" in h01, kind
    v2_modes = set(get_args(RunReason)) - V1_RUN_REASONS
    assert v2_modes
    for mode in v2_modes:
        assert f"mode `{mode}`" in h01, mode
    assert "not written yet" not in h01


def test_s5_names_the_pilot_tenants_check(repo_root: Path) -> None:
    from app import cli

    s5 = _flat(_section(_read(repo_root, DOC), "S5 "))
    assert "`python -m app.cli v2 pilot-tenants`" in s5
    assert "`V2_PILOT_TENANT_IDS`" in s5 and "`PROD_PILOT_TENANT_IDS`" in s5
    args = cli.build_parser().parse_args(["v2", "pilot-tenants"])
    assert (args.group, args.command) == ("v2", "pilot-tenants")


# ---- W4-R08 (W4-R3): the DEPLOY-GCP link and the ENV rows ----

DEPLOY_DOC = "docs/runbooks/DEPLOY-GCP.md"
ENV_DOC = "docs/canon/ENV.md"


def _env_row(repo_root: Path, name: str) -> str:
    row = re.search(rf"^\| `{name}` \|.*$", _read(repo_root, ENV_DOC), re.M)
    assert row, name
    return row.group(0)


def test_deploy_gcp_links_the_v2_runbook(repo_root: Path) -> None:
    deploy = _read(repo_root, DEPLOY_DOC)
    intro = deploy[: deploy.index("\n## ")]
    assert f"`{DOC}`" in intro
    rollback = deploy[deploy.index("## Roll back a bad revision") :]
    rollback = rollback[: rollback.index("\n## ", 1)]
    assert f"`{DOC}`" in rollback


def test_every_v2_switch_has_an_env_row_with_the_committed_prod_value(repo_root: Path) -> None:
    from app.core.flags import V2_SWITCHES

    for name in V2_SWITCHES:
        row = _env_row(repo_root, name)
        assert f"`{DOC}`" in row, name
        said = set(re.findall(r"\b[Pp]rod(?: and staging)?: `(\w+)`", row))
        assert said == {_env(repo_root, name)}, (name, said)


def test_the_pilot_list_row_matches_prod_and_names_the_check(repo_root: Path) -> None:
    row = _env_row(repo_root, "V2_PILOT_TENANT_IDS")
    assert "`python -m app.cli v2 pilot-tenants`" in row and f"`{DOC}`" in row
    if _env(repo_root, "V2_PILOT_TENANT_IDS") == "":
        assert "Prod: empty" in row


def test_env_names_the_rollback_floors_outside_the_register(repo_root: Path) -> None:
    env = _read(repo_root, ENV_DOC)
    note = env[env.index("**V2 rollback floors") :]
    note = note[: note.index("\n\n")]
    assert f"`{DOC}`" in note
    for name in ("MONITORING_ROLLBACK_SHA", "ADOPT_ROLLBACK_SHA"):
        _env(repo_root, name)  # committed in prod.env
        assert f"`{name}`" in note, name
        # not a Settings field, so never a register row (tests/unit/test_env_example.py)
        assert not re.search(rf"^\| `{name}` \|", env, re.M), name


def test_runbook_sections_are_s1_to_s12_in_order(repo_root: Path) -> None:
    found = re.findall(r"^## (S\d+) ", _read(repo_root, DOC), re.M)
    assert found == [f"S{n}" for n in range(1, 13)]


# ---- W4-V07: the S8 final gate list ----


def test_s8_lists_every_gate_with_a_real_command_and_its_last_proof(repo_root: Path) -> None:
    s8 = _section(_read(repo_root, DOC), "S8 ")
    rows = re.findall(r"^\| (G\d+) [^|]+ \| ([^|]+) \| ([^|]+) \|$", s8, re.M)
    assert [gate for gate, _, _ in rows] == [f"G{n}" for n in range(1, 12)]
    targets = set(re.findall(r"^([a-z0-9-]+):", _read(repo_root, "Makefile"), re.M))
    for gate, command, proof in rows:
        made = re.findall(r"`make ([a-z0-9-]+)", command)
        assert made or "`test_" in command, gate
        assert set(made) <= targets, (gate, made)
        # a commit it was last proven on, or the plain words that it was not
        assert re.search(r"`[0-9a-f]{8}`", proof) or "Not run" in proof, gate


# ---- W4-R4: S11 R-W3, S12 R-W4 and the GA table (W4-R09, R10, R11) ----

REGISTRY = f"{APP}/core/data/category_registry.json"
SQL_DIR = "apps/api/alembic/sql"
PILOT_WORD = "pilot"


def _s11(repo_root: Path) -> str:
    return _section(_read(repo_root, DOC), "S11 ")


def _s12(repo_root: Path) -> str:
    return _section(_read(repo_root, DOC), "S12 ")


def test_s4_s11_and_s12_together_hold_every_v2_switch_once(repo_root: Path) -> None:
    from app.core.flags import V2_SWITCHES

    s4, s11, s12 = (_switch_rows(repo_root, p) for p in ("S4 ", "S11 ", "S12 "))
    assert set(s11) == S11_SWITCHES, set(s11)
    assert set(s12) == S12_SWITCHES, set(s12)
    assert not set(s4) & set(s11) and not set(s4) & set(s12) and not set(s11) & set(s12)
    assert set(V2_SWITCHES) <= set(s4) | set(s11) | set(s12)
    for rows in (s11, s12):
        for name, said in rows.items():
            assert said == _env(repo_root, name), (name, said)


@pytest.mark.parametrize("prefix", ["S11 ", "S12 "])
def test_release_sections_cite_only_tests_and_files_that_exist(
    repo_root: Path, prefix: str
) -> None:
    body = _section(_read(repo_root, DOC), prefix)
    tests = repo_root / "apps/api/tests"
    defined = {
        m
        for path in tests.rglob("test_*.py")
        for m in re.findall(r"^(?:async )?def (test_\w+)", path.read_text(encoding="utf-8"), re.M)
    }
    names = set(re.findall(r"`(test_\w+)`", body))
    assert names and names <= defined, names - defined
    for rel in re.findall(r"`(tests/[\w/]+\.py)`", body):
        assert (repo_root / "apps/api" / rel).is_file(), rel
    for rel in re.findall(r"`((?:docs|apps|scripts|packages)/[\w./-]+\.(?:md|py|sh|json))`", body):
        assert (repo_root / rel).is_file(), rel
    assert "GROUP BY tenant_id" not in body
    assert not re.search(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}", body)


@pytest.mark.parametrize(
    ("prefix", "revision", "table"),
    [
        ("S11 ", "0048_v2_category_registry", "category_requests"),
        ("S11 ", "0050_v2_competitor_snapshots", "comparables"),
        ("S12 ", "0051_v2_fee_tables", "fee_tables"),
    ],
)
def test_release_sections_name_each_migration_and_its_downgrade_refusal(
    repo_root: Path, prefix: str, revision: str, table: str
) -> None:
    body = _flat(_section(_read(repo_root, DOC), prefix))
    assert f"`{revision}`" in body and f"`{table}`" in body, revision
    assert "GRD01" in _read(repo_root, f"{VERSIONS}/{revision}.py"), revision
    assert "GRD01" in body, prefix


def test_s11_says_what_each_purge_does_with_the_w3_and_w4_tables(repo_root: Path) -> None:
    s11 = _flat(_s11(repo_root))
    account = _read(repo_root, f"{SQL_DIR}/0050/03_account_purge.up.sql")
    assert "DELETE FROM public.comparables" in account
    assert "the account purge deletes `comparables`" in s11.lower()
    assert "`category_requests` is not in the account purge" in s11
    # 0050 keeps the gaps columns out
    table = _read(repo_root, f"{SQL_DIR}/0050/01_comparables.up.sql")
    sql = "\n".join(line.split("--", 1)[0] for line in table.splitlines())
    assert "gap" not in sql.lower()
    assert "gaps columns" in s11


def test_s12_says_fee_tables_keeps_its_tenant_and_membership_fks(repo_root: Path) -> None:
    s12 = _flat(_s12(repo_root))
    fks = _read(repo_root, f"{SQL_DIR}/0051/04_fks.up.sql")
    assert "REFERENCES public.tenants (id) ON DELETE CASCADE" in fks
    assert "REFERENCES public.tenant_memberships (tenant_id, user_id);" in fks
    assert "no account or listing FK (only its tenant and membership FKs)" in s12
    assert "it has no FK and" not in s12


def test_s11_product_type_check_names_the_registry_amazon_types(repo_root: Path) -> None:
    import json

    s11 = _flat(_s11(repo_root))
    assert (
        "`SELECT DISTINCT product_type FROM category_templates WHERE marketplace='amazon'`" in s11
    )
    registry = json.loads(_read(repo_root, REGISTRY))
    types = sorted(registry["product_types"]["amazon"])
    assert f"must return only {', '.join(types)}" in s11, types
    assert "No result is recorded in the repo" in s11


def test_s11_area_hazards_match_the_code(repo_root: Path) -> None:
    s11 = _flat(_s11(repo_root))
    availability = _read(repo_root, f"{APP}/services/category_availability.py")
    assert "ENFORCE_SUPPORT_LEVEL: Final = False\n" in availability
    assert "`ENFORCE_SUPPORT_LEVEL` is a constant pinned `False`" in s11
    retention = _read(repo_root, f"{APP}/repositories/retention.py")
    assert "JOB_DAYS: Final = 90\n" in retention and "fewer than 90 days" in s11
    spend = _read(repo_root, f"{APP}/core/spend_view.py")
    assert "MAX_SPEND_DAYS: Final = 31\n" in spend and "at most 31 days" in s11
    policy_test = _read(repo_root, "apps/api/tests/unit/test_job_policy.py")
    assert '"fee_estimate"])' in policy_test and "`fee_estimate`" in s11
    flags = _read(repo_root, f"{APP}/core/flags.py")
    assert '"<Name> is not supported in Kuinn yet"' in flags
    assert '"<Name> is not supported in Kuinn yet"' in s11
    assert "Q4" in s11


def test_s12_profit_rules_match_the_code(repo_root: Path) -> None:
    s12 = _flat(_s12(repo_root))
    profit = _read(repo_root, f"{APP}/api/v1/routers/profit.py")
    update = profit[profit.index("@stub") :]
    assert update.split("\n", 2)[1].startswith("async def profit_fee_tables_update(")
    assert "the update is a 501 stub" in s12.lower()
    assert "never 0" in s12 and "`fees_not_set`" in s12
    assert "`fee_estimates`" in s12
    # no money value: no rupee or percent figure in the section
    assert not re.search(r"(?:₹|Rs\.?|INR)\s*\d|\d+(?:\.\d+)?\s*%", s12)
    assert "`0052_v2_fix_not_applied`" in s12
    # R-W4 moved no engine pin, and the 0051 proof is recorded with its result
    assert "`PIPELINE_REF` stayed v0.11.0 (`d63f8388`)" in s12
    proof = s12[s12.index("Expand-only proof of 0051 (S9).**") :].split(" - **", 1)[0]
    assert "Not run yet" not in proof and "0 real" in proof


def _ga(repo_root: Path) -> str:
    return _sub(_s12(repo_root), "GA per switch")


def test_ga_table_states_every_switch_with_its_committed_value(repo_root: Path) -> None:
    from app.core.flags import V2_SWITCHES

    ga = _ga(repo_root)
    rows = dict(re.findall(r"^\| `([A-Z_]+)` \| `(\w+)`", ga, re.M))
    assert set(rows) == set(V2_SWITCHES), set(V2_SWITCHES) ^ set(rows)
    for name, said in rows.items():
        assert said == _env(repo_root, name), (name, said)
    flat = _flat(ga)
    assert "Q28" in flat
    if PILOT_WORD not in rows.values() and _env(repo_root, "V2_PILOT_TENANT_IDS") == "":
        assert "No switch is `pilot` today" in flat


# ---- V2 week 2, T40: the daily look and a code rollback ----


def test_s6_clears_the_slots_of_the_daily_look_with_the_owners_yes(repo_root: Path) -> None:
    """An older image would read these listings as normal ones, and could send one again. The
    statement itself runs in `tests/integration/test_status_sync_watch.py`."""
    s6 = _flat(_section((repo_root / DOC).read_text(encoding="utf-8"), "S6 "))
    assert (
        "UPDATE listings SET next_sync_at = NULL WHERE next_sync_at IS NOT NULL "
        "AND live_confirmed_at IS NOT NULL AND (status = 'blocked' "
        "OR (status = 'failed' AND status_reason IS DISTINCT FROM 'publish_partial'));"
    ) in s6
    assert "needs the owner's yes" in s6


def test_s6_turns_off_the_price_rows_before_an_older_image(repo_root: Path) -> None:
    """T45: an older image reads the two rows without the rules that keep them on the price."""
    s6 = _flat(_section((repo_root / DOC).read_text(encoding="utf-8"), "S6 "))
    step = s6.split("6. ", 1)[1]
    for group in ("INVALID_PRICE", "MISSING_PRICE"):
        assert f"`{group}`" in step
    assert "`enabled: false`" in step and "errors load" in step
    assert "needs the owner's yes" in step
