"""S26 T15 (AC 4): `make fuzz`, the live Schemathesis run (scripts/fuzz/run.sh)."""

from __future__ import annotations

import re
from pathlib import Path
from typing import TYPE_CHECKING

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


# the adopt answers its switch-off 501 (LISTING_HEALTH_ADOPT_ENABLED stays off, as in prod)
SNAPSHOT_STUB_OPS = ("listing_health_snapshots_adopt",)


def test_fuzz_config_accepts_only_the_documented_501s(repo_root: Path, v1_app: FastAPI) -> None:
    """G4 (10 Nov nightly): with MFA_ENFORCEMENT=off the eight MFA routes answer their documented
    501 NOT_IMPLEMENTED. 9 Dec nightly: with Listing Health on, the snapshot adopt still answers
    its own (v2-5 W2-B built it behind LISTING_HEALTH_ADOPT_ENABLED, off in prod and so in the
    fuzz stack; the snapshot list is built since v2-1 Week 2). The config accepts that 501 on exactly those operations, never
    on `batches_get` or any other op, and never a 500. Matched per operation (method, path and
    operation id) against the served OpenAPI, the same filters Schemathesis applies, so a new
    method on a listed path fails here instead of being accepted silently."""
    import schemathesis
    from app.api.v1.surface import OPS
    from schemathesis.config import SchemathesisConfig

    config = SchemathesisConfig.from_path(str(repo_root / "scripts/fuzz/schemathesis.toml"))
    mfa, snapshots = config.projects.default.operations.operations
    for entry in (mfa, snapshots):
        assert entry.checks.not_a_server_error.expected_statuses == ["2xx", "3xx", "4xx", "501"]
    schema = schemathesis.openapi.from_dict(v1_app.openapi())
    operations = [result.ok() for result in schema.get_all_operations()]  # type: ignore[union-attr]
    assert set(OPS) <= {schema.get_operation_id(op) for op in operations}

    def matched(entry: OperationConfig) -> set[str | None]:
        return {
            schema.get_operation_id(op) for op in operations if entry._filter_set.applies_to(op)
        }

    mfa_ops = {op_id for op_id, op in OPS.items() if op.path in MFA_ROUTES}
    assert {OPS[op_id].path for op_id in mfa_ops} == set(MFA_ROUTES)
    assert matched(mfa) == mfa_ops
    assert matched(snapshots) == set(SNAPSHOT_STUB_OPS)
    assert "batches_get" not in matched(mfa) | matched(snapshots)


def _switch(text: str, name: str) -> str:
    (value,) = re.findall(rf"^{name}=(.*)$", text, re.MULTILINE)
    return str(value).strip()


def test_fuzz_script_v2_switches_on_as_prod(repo_root: Path) -> None:
    """9 Dec nightly: Listing Health and sheet photo links on in the API's process env only, so
    their routes are fuzzed instead of answering a flag-off 501; the committed defaults stay off.
    The fuzz stack mirrors prod's switches: each value is read through the Settings validator
    (so `on` and `true` are the same), and the two must agree."""
    from app.core.config import V2SwitchValue
    from pydantic import TypeAdapter

    text = _text(repo_root)
    limits = text.split("<<'LIMITS'")[1].split("LIMITS")[0]
    prod = (repo_root / "scripts/deploy/gcp/prod.env").read_text(encoding="utf-8")
    for name, adapter in (
        ("LISTING_HEALTH_ENABLED", TypeAdapter(V2SwitchValue)),
        ("SHEET_PHOTOS_ENABLED", TypeAdapter(bool)),
    ):
        assert f"export {name}" not in text
        fuzz = adapter.validate_python(_switch(limits, name))
        live = adapter.validate_python(_switch(prod, name))
        assert fuzz in ("on", True), f"{name}: the fuzz stack must run it on (run.sh LIMITS)"
        assert fuzz == live, (
            f"{name}: the fuzz stack mirrors prod (scripts/deploy/gcp/prod.env); prod is now"
            f" {live!r}, so update scripts/fuzz/run.sh and the 501 allow-list together"
        )
    example = (repo_root / ".env.example").read_text(encoding="utf-8")
    assert "\nLISTING_HEALTH_ENABLED=off\n" in example
    assert "\nSHEET_PHOTOS_ENABLED=false\n" in example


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
    assert "MFA_ENFORCEMENT" not in text.split("<<'LIMITS'")[1].split("LIMITS")[0]
    stack = (repo_root / "scripts/e2e/lib/fresh_stack.sh").read_text(encoding="utf-8")
    assert '-e "s#@FAKE_URL@#$fake#g" -e "s#@BASE_URL@#$base#g"' in stack
    # the fake gets the same lines, so its Google client and redirect URI match the API's
    assert 'start fake "${proc_env[@]}" uv run --frozen python' in stack
    assert "\nGOOGLE_OAUTH_ENABLED=false\n" in (repo_root / ".env.example").read_text(
        encoding="utf-8"
    )
