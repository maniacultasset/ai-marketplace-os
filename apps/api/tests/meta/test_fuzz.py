"""S26 T15 (AC 4): `make fuzz`, the live Schemathesis run (scripts/fuzz/run.sh)."""

from __future__ import annotations

import re
from pathlib import Path
from typing import TYPE_CHECKING

from tests.api_requests import V2_STUB_OPS

if TYPE_CHECKING:
    from fastapi import FastAPI
    from schemathesis.config import OperationConfig

SCRIPT = "scripts/fuzz/run.sh"


def _text(repo_root: Path) -> str:
    return (repo_root / SCRIPT).read_text(encoding="utf-8")


def test_fuzz_script_all_checks_stateful_seed_printed(repo_root: Path) -> None:
    text = _text(repo_root)
    assert "set -euo pipefail" in text
    assert "--checks all" in text
    # only the two schema-precision checks are excluded (unsupported_method runs since S26 fix
    # round 1); a 5xx always fails the run
    excluded = re.search(r"--exclude-checks (\S+)", text)
    assert excluded is not None
    assert set(excluded.group(1).split(",")) == {
        "positive_data_acceptance",
        "negative_data_rejection",
    }
    assert "not_a_server_error" not in excluded.group(1)
    assert "--phases examples,coverage,fuzzing,stateful" in text
    assert '--seed "$seed"' in text and '--max-examples "$max_examples"' in text
    assert 'echo "fuzz: seed=$seed' in text
    assert "uv run --frozen schemathesis --config-file scripts/fuzz/schemathesis.toml" in text
    assert 'run "$base_url/openapi.json"' in text
    assert 'exit "$status"' in text and "|| status=1" in text


def test_fuzz_script_local_urls_only(repo_root: Path) -> None:
    text = _text(repo_root)
    assert "http://127.0.0.1:*|http://localhost:*) ;;" in text
    assert "exit 2" in text
    assert "scripts/e2e/lib/fresh_stack.sh up --profile acceptance" in text
    assert "fresh_stack.sh down" in text and "trap cleanup EXIT" in text
    for url in re.findall(r"https?://[^\s\"'$*|]+", text):
        assert url.startswith(("http://127.0.0.1", "http://localhost")), url


def test_fuzz_script_raised_limits_only_in_process_env(repo_root: Path) -> None:
    """The raised limits reach only the fresh stack's API process (FRESH_ENV_FILE); no
    committed default changes."""
    text = _text(repo_root)
    assert 'FRESH_ENV_FILE="$limits"' in text
    for key in (
        "RATE_LIMIT_PER_TENANT_PER_MIN",
        "RATE_LIMIT_PER_IP_PER_MIN",
        "AUTH_LOGIN_RATE_LIMIT_PER_MIN",
    ):
        assert f"{key}=100000" in text
        assert f"export {key}" not in text
    # S26b: Flipkart on in that process env only, as `make dev` runs it (S22 C2)
    assert "FLIPKART_ENABLED=true" in text and "export FLIPKART_ENABLED" not in text
    example = (repo_root / ".env.example").read_text(encoding="utf-8")
    assert "RATE_LIMIT_PER_TENANT_PER_MIN=120" in example
    assert "RATE_LIMIT_PER_IP_PER_MIN=60" in example
    assert "AUTH_LOGIN_RATE_LIMIT_PER_MIN=5" in example
    from app.core.config import Settings

    fields = Settings.model_fields
    assert fields["rate_limit_per_tenant_per_min"].default == 120
    assert fields["rate_limit_per_ip_per_min"].default == 60
    assert fields["auth_login_rate_limit_per_min"].default == 5


def test_fuzz_script_runs_every_role(repo_root: Path) -> None:
    text = _text(repo_root)
    roles = re.search(r'^ROLES="([^"]+)"', text, re.MULTILINE)
    assert roles is not None
    order = roles.group(1).split()
    assert sorted(order) == ["admin", "operator", "owner", "reviewer"]
    assert order.index("admin") > order.index("reviewer") and order[-1] == "owner"
    assert 'if [ "$code" = 401 ]; then token="$(login "$role")"; fi' in text
    # --role narrows the run to one known role (the nightly's per-role jobs); nothing else
    assert '--role) only="$2"; shift 2 ;;' in text
    assert '*" $only "*) ROLES="$only" ;;' in text


def test_makefile_fuzz_target(repo_root: Path) -> None:
    makefile = (repo_root / "Makefile").read_text(encoding="utf-8")
    assert (
        ".PHONY: fuzz\nfuzz:\n\tscripts/fuzz/run.sh --max-examples $(FUZZ_MAX_EXAMPLES)" in makefile
    )
    assert "FUZZ_MAX_EXAMPLES ?= 50" in makefile
    assert "$(if $(FUZZ_ROLE),--role $(FUZZ_ROLE))" in makefile
    workflows = "\n".join(
        p.read_text(encoding="utf-8") for p in (repo_root / ".github/workflows").glob("*.yml")
    )
    assert "make fuzz" not in workflows  # not a required check


MFA_ROUTES = (
    "/auth/login/mfa",
    "/auth/login/mfa/enroll",
    "/auth/login/mfa/confirm",
    "/auth/password/expired",
    "/auth/mfa/totp/enroll",
    "/auth/mfa/totp/confirm",
    "/auth/mfa/recovery-codes",
    "/auth/mfa/step-up",
)


# V2 switch -> the operations that answer 501 while it is off. The fixes switch and the new
# categories switch have none: a fix request answers 409 while the fixes are off.
V2_SWITCH_OPS: dict[str, frozenset[str]] = {
    "LISTING_HEALTH_ENABLED": frozenset(
        {
            "listing_health_scans_create",
            "listing_health_scans_list",
            "listing_health_scans_get",
            "listing_health_scans_fix",
            "listing_health_snapshots_list",
            "listing_health_fixes_create",
            "listing_health_fixes_rollback",
            "listing_health_fixes_get",
            "listing_health_fixes_list",
            "listing_health_fix_history",
            "listing_health_listing_fix_history",
            "listing_health_listings_refresh_snapshot",
            "imports_sheet_read",
            "imports_draft",
            "listings_generate_batch",
            "batches_get",
            "batches_failed_items",
            "batches_failed_items_csv",
            "batches_retry_failed",
        }
    ),
    "CATALOG_IMPORT_ENABLED": frozenset({"listing_health_catalog_imports_create"}),
    "MONITORING_ENABLED": frozenset(
        {
            "monitoring_alerts_list",
            "monitoring_alerts_get",
            "monitoring_alerts_acknowledge",
            "monitoring_listing_timeline",
            "monitoring_listing_sent",
            "monitoring_listing_sent_resend",  # V2 week 2 T66
            "monitoring_listing_sent_keep",
            "monitoring_listings_list",  # V2 week 2 T48
        }
    ),
    "LISTING_HEALTH_ADOPT_ENABLED": frozenset({"listing_health_snapshots_adopt"}),
    "KEYWORDS_ENABLED": frozenset({"keywords_listing_get", "keywords_listing_apply"}),
    "NEW_CATEGORIES_ENABLED": frozenset(),
    "CATEGORY_REQUESTS_ENABLED": frozenset({"catalog_category_requests_create"}),
    "AI_SPEND_VIEW_ENABLED": frozenset({"analytics_ai_spend"}),
    "LISTING_HEALTH_FIXES_ENABLED": frozenset(),
    "COMPETITORS_ENABLED": frozenset(
        {
            "competitors_listing_get",
            "competitors_listing_refresh",
            "competitors_product_get",  # V2 week 2 T15
            "competitors_product_refresh",
        }
    ),
    "PROFIT_ENABLED": frozenset({"profit_calculate", "profit_fee_tables_list"}),
}
# These act only while LISTING_HEALTH_ENABLED is on too (the AND rule, V2-RELEASE.md S4).
NEEDS_LISTING_HEALTH = frozenset(
    {
        "CATALOG_IMPORT_ENABLED",
        "MONITORING_ENABLED",
        "LISTING_HEALTH_ADOPT_ENABLED",
        "KEYWORDS_ENABLED",
        "LISTING_HEALTH_FIXES_ENABLED",
        "COMPETITORS_ENABLED",
    }
)
# The other operations that declare a 501 (Google sign-in, Flipkart, the publish kill switch, sheet
# photo links and the V1 switches). The config accepts a 501 on none of them.
V1_501_OPS = frozenset(
    {
        "auth_google_complete",
        "auth_google_link",
        "signup_google",
        "invites_accept",
        "tenants_create",
        "listings_preview",
        "listings_retry_fields",
        "marketplaces_connect",
        "marketplaces_callback",
        "marketplaces_connect_confirm",
        "inbox_groups_answer",
        "products_photo_links_retry",
        "imports_photo_links_retry",
    }
)


def _switch(text: str, name: str) -> str:
    (value,) = re.findall(rf"^{name}=(.*)$", text, re.MULTILINE)
    return str(value).strip()


def _limits(repo_root: Path) -> str:
    return _text(repo_root).split("<<'LIMITS'")[1].split("LIMITS")[0]


def _v2_values(text: str) -> dict[str, str]:
    """switch -> `off`, `pilot` or `on`, read through the Settings validator (so `on` and `true`
    are the same). Every V2 switch must be written in `text` exactly once."""
    from app.core.config import V2SwitchValue
    from app.core.flags import V2_SWITCHES
    from pydantic import TypeAdapter

    adapter: TypeAdapter[str] = TypeAdapter(V2SwitchValue)
    return {name: adapter.validate_python(_switch(text, name)) for name in V2_SWITCHES}


def _prod_env(repo_root: Path) -> str:
    return (repo_root / "scripts/deploy/gcp/prod.env").read_text(encoding="utf-8")


def _drift(fuzz: dict[str, str], prod: dict[str, str], accepted: set[str]) -> list[str]:
    """Where the fuzz stack no longer mirrors prod. A switch that is on in prod, for every brand
    or for a pilot, is `on` in the fuzz stack; one that is off is `off`. A 501 is accepted on
    exactly the operations of the off ones and the stubs (501 whatever their switch says)."""
    problems: list[str] = []
    documented = set(V2_STUB_OPS)
    health_off = prod["LISTING_HEALTH_ENABLED"] == "off"
    for name, live in prod.items():
        want = "off" if live == "off" else "on"
        if fuzz.get(name) != want:
            problems.append(f"{name}: prod has {live}, run.sh LIMITS must have {want}")
        if live == "off" or (health_off and name in NEEDS_LISTING_HEALTH):
            documented |= V2_SWITCH_OPS[name]
    problems += [f"{op}: live in prod, its 501 is accepted" for op in accepted - documented]
    problems += [f"{op}: off in prod, its 501 is not accepted" for op in documented - accepted]
    return sorted(problems)


def _accepted_501s(repo_root: Path, app: FastAPI) -> tuple[set[str], set[str]]:
    """The operations the config accepts a 501 on: (the MFA entry's, the V2 entry's). Matched per
    operation (method, path and operation id) against the served OpenAPI, the same filters
    Schemathesis applies, so a new method on a listed path is seen here."""
    import schemathesis
    from app.api.v1.surface import OPS
    from schemathesis.config import SchemathesisConfig

    config = SchemathesisConfig.from_path(str(repo_root / "scripts/fuzz/schemathesis.toml"))
    mfa, v2 = config.projects.default.operations.operations
    for entry in (mfa, v2):
        assert entry.checks.not_a_server_error.expected_statuses == ["2xx", "3xx", "4xx", "501"]
    schema = schemathesis.openapi.from_dict(app.openapi())
    operations = [result.ok() for result in schema.get_all_operations()]  # type: ignore[union-attr]
    assert set(OPS) <= {schema.get_operation_id(op) for op in operations}

    def matched(entry: OperationConfig) -> set[str]:
        return {
            str(schema.get_operation_id(op))
            for op in operations
            if entry._filter_set.applies_to(op)
        }

    return matched(mfa), matched(v2)


def test_fuzz_config_accepts_only_the_documented_501s(repo_root: Path, v1_app: FastAPI) -> None:
    """A 501 is accepted on two sets of operations only, and never a 500. The V2 entry: the
    operations of the V2 switches that are off in prod, and the stubs. The MFA entry (G4, 10 Nov
    nightly): the eight MFA routes, an exception, since prod enforces MFA and the fuzz stack does
    not (`run.sh` signs in with a password alone). `test_api_surface_property.py` runs those
    eight with MFA on, where a 501 fails."""
    from app.api.v1.surface import OPS

    mfa, v2 = _accepted_501s(repo_root, v1_app)
    assert mfa == {op_id for op_id, op in OPS.items() if op.path in MFA_ROUTES}
    assert {OPS[op_id].path for op_id in mfa} == set(MFA_ROUTES)
    assert (
        _switch(_prod_env(repo_root), "MFA_ENFORCEMENT") == "all"
    ), "prod's MFA changed: correct the MFA notes in scripts/fuzz/run.sh and schemathesis.toml"
    assert "MFA_ENFORCEMENT" not in _limits(
        repo_root
    ), "the fuzz stack sets MFA now: with it on, remove the MFA entry from schemathesis.toml"
    fuzz, prod = _v2_values(_limits(repo_root)), _v2_values(_prod_env(repo_root))
    assert _drift(fuzz, prod, v2) == [], (
        "the fuzz stack mirrors prod (scripts/deploy/gcp/prod.env): update scripts/fuzz/run.sh and"
        " scripts/fuzz/schemathesis.toml together"
    )


def test_every_operation_that_declares_a_501_is_sorted_once(v1_app: FastAPI) -> None:
    """A new operation behind a switch must be put under it here, or `_drift` could not see it.
    The stubs are read from the served routes, so a built one leaves V2_STUB_OPS."""
    from app.api.v1.surface import OPS, is_stub
    from app.core.flags import V2_SWITCHES
    from tests.endpoint_cases import v1_routes

    assert set(V2_SWITCH_OPS) == set(V2_SWITCHES)
    mfa = {op_id for op_id, op in OPS.items() if op.path in MFA_ROUTES}
    groups = [mfa, V2_STUB_OPS, V1_501_OPS, *V2_SWITCH_OPS.values()]
    listed = sorted(op_id for group in groups for op_id in group)
    assert listed == sorted(op_id for op_id, op in OPS.items() if 501 in op.extra_codes)
    stubs = {r.context.operation_id for r in v1_routes(v1_app) if is_stub(r.endpoint)}
    assert stubs == V2_STUB_OPS


def test_drift_guard_must_fail(repo_root: Path, v1_app: FastAPI) -> None:
    """Every single difference between the fuzz stack and prod is reported: a switch flipped on
    either side, an accepted 501 on a live operation and an off one that is not accepted."""
    _, v2 = _accepted_501s(repo_root, v1_app)
    fuzz, prod = _v2_values(_limits(repo_root)), _v2_values(_prod_env(repo_root))
    health_off = _drift(fuzz, {**prod, "LISTING_HEALTH_ENABLED": "off"}, v2)
    assert "monitoring_alerts_list: off in prod, its 501 is not accepted" in health_off
    for name, live in prod.items():
        flipped = "on" if live == "off" else "off"
        assert _drift(fuzz, {**prod, name: flipped}, v2), name
        assert _drift({**fuzz, name: flipped}, prod, v2), name
        if live == "off":
            assert _drift(fuzz, {**prod, name: "pilot"}, v2), name
        else:
            assert _drift({**fuzz, name: "pilot"}, prod, v2), name
            for op_id in V2_SWITCH_OPS[name]:
                assert _drift(fuzz, prod, v2 | {op_id}), op_id
    for op_id in v2:
        assert _drift(fuzz, prod, v2 - {op_id}), op_id


def test_fuzz_script_switches_only_in_process_env(repo_root: Path) -> None:
    """The V2 switches and sheet photo links are set in the API's process env only; the committed
    defaults stay off. Sheet photo links run as in prod, where they are on."""
    from pydantic import TypeAdapter

    text = _text(repo_root)
    example = (repo_root / ".env.example").read_text(encoding="utf-8")
    for name in V2_SWITCH_OPS:
        assert f"export {name}" not in text
        assert f"\n{name}=off\n" in example, name
    name = "SHEET_PHOTOS_ENABLED"
    adapter = TypeAdapter(bool)
    fuzz = adapter.validate_python(_switch(_limits(repo_root), name))
    assert fuzz is adapter.validate_python(_switch(_prod_env(repo_root), name)) is True
    assert f"export {name}" not in text
    assert f"\n{name}=false\n" in example


def test_fuzz_script_google_on_against_the_stack_fake(repo_root: Path) -> None:
    """G4: Google sign-in on in the API's process env only, against this stack's fake Google
    (fresh_stack.sh fills @FAKE_URL@ and @BASE_URL@); the committed default stays off."""
    text = _text(repo_root)
    for line in (
        "GOOGLE_OAUTH_ENABLED=true",
        "GOOGLE_AUTHORIZE_URL=@FAKE_URL@/google/authorize",
        "GOOGLE_TOKEN_URL=@FAKE_URL@/google/token",
        "GOOGLE_JWKS_URL=@FAKE_URL@/google/certs",
        "GOOGLE_ISSUER=@FAKE_URL@/google",
        "DASHBOARD_BASE_URL=@BASE_URL@",
        "AUTH_GOOGLE_RATE_LIMIT_PER_MIN=100000",
    ):
        assert f"\n{line}\n" in text, line
    assert "MFA_ENFORCEMENT" not in _limits(repo_root)
    stack = (repo_root / "scripts/e2e/lib/fresh_stack.sh").read_text(encoding="utf-8")
    assert '-e "s#@FAKE_URL@#$fake#g" -e "s#@BASE_URL@#$base#g"' in stack
    # the fake gets the same lines, so its Google client and redirect URI match the API's
    assert 'start fake "${proc_env[@]}" uv run --frozen python' in stack
    assert "\nGOOGLE_OAUTH_ENABLED=false\n" in (repo_root / ".env.example").read_text(
        encoding="utf-8"
    )
