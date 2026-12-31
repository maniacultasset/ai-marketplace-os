"""The by-hand GCP deploy toolkit (scripts/deploy/gcp/, docs/runbooks/DEPLOY-GCP.md) and its
Cloud SQL bootstrap runner (scripts/db/run_bootstrap.py). Nothing here contacts Google Cloud: the
toolkit runs under --dry-run with a fake `gcloud` that records every call but a local `--help`."""

from __future__ import annotations

import os
import re
import shlex
import subprocess
from collections.abc import Callable, Iterator
from datetime import datetime
from pathlib import Path
from types import ModuleType
from typing import Any

import pytest
import yaml

DEPLOY = "scripts/deploy/gcp"
SHA = "0123456789ab"
ORIGIN = "https://app-staging.example.com"
API_URL = "https://api-staging.example.com"
SUBCOMMANDS = (
    "preflight",
    "setup",
    "build",
    "db-init",
    "migrate",
    "deploy",
    "release",
    "smoke",
    "tenant",
    "templates",
    "amazon-check",
    "amazon-preview",
    "images",
    "checks",
    "status",
    "edge",
)
# Dummy secret values a deployed process would get from Secret Manager (never real ones).
SECRET_VALUES = {
    "DATABASE_URL": "postgresql+psycopg://app_rw:" + "a" * 48 + "@/marketplace_os"
    "?host=/cloudsql/aimos-staging:asia-south1:aimos-db",
    "JWT_SECRET": "b" * 64,
    "ADMIN_SESSION_SECRET": "c" * 64,
    "S3_ACCESS_KEY": "GOOG1EXAMPLEACCESSID",
    "S3_SECRET_KEY": "d" * 40,
    "SENTRY_DSN": "https://key@o0.ingest.sentry.io/0",
    "OPENAI_API_KEY": "sk-test-" + "e" * 32,
    "DEEPSEEK_API_KEY": "sk-ds-test-" + "9" * 32,
    "OPENROUTER_API_KEY": "sk-or-test-" + "8" * 32,
    "GOOGLE_OAUTH_CLIENT_SECRET": "test-only-google-client-secret-" + "f" * 8,
    "AMAZON_CLIENT_SECRET": "test-only-amazon-client-secret-" + "7" * 8,
    # ADR-0019 amendment: prod.env runs EMAIL_ENABLED=true, which binds the Resend key
    "RESEND_API_KEY": "re_" + "testonly" + "5" * 24,
    # ADR-0025: prod.env runs EDGE_PROVIDER=cloudflare, which binds the Worker's origin secret
    "EDGE_ORIGIN_SECRET": "6" * 64,
}

FAKE_GCLOUD = """#!/bin/sh
case " $* " in
  *" --help "*) [ -n "$FAKE_WORKER_POOLS_DEPLOY" ] || case "$*" in "run worker-pools deploy"*) exit 1 ;; esac; exit 0 ;;
esac
echo "$*" >> "$FAKE_GCLOUD_LOG"
exit 99
"""


@pytest.fixture
def toolkit(repo_root: Path, tmp_path: Path) -> Iterator[Path]:
    """A copy of scripts/deploy/gcp with the origins and API URL filled in."""
    target = tmp_path / "repo" / DEPLOY
    target.mkdir(parents=True)
    for source in (repo_root / DEPLOY).iterdir():
        if not source.is_file():
            continue
        text = source.read_text(encoding="utf-8")
        if source.suffix == ".env":
            text = text.replace("__FILL_ME__", ORIGIN)
            # prod.env pins the cutover values (EDGE-CUTOVER step 6); the copy uses the test URL
            # and an unpinned issuer, as the tests expect.
            text = re.sub(r"^API_PUBLIC_URL=.*$", f"API_PUBLIC_URL={API_URL}", text, flags=re.M)
            text = re.sub(r"^JWT_ISSUER=.*$", "JWT_ISSUER=", text, flags=re.M)
            # Google sign-in starts off in the copy; the Google tests switch it on themselves.
            text = re.sub(
                r"^GOOGLE_OAUTH_ENABLED=.*$", "GOOGLE_OAUTH_ENABLED=false", text, flags=re.M
            )
            # The Amazon app starts off in the copy too; the Amazon tests set AMAZON_APP_ID.
            text = re.sub(r"^AMAZON_APP_ID=.*$", "AMAZON_APP_ID=", text, flags=re.M)
            text = re.sub(r"^AMAZON_CLIENT_ID=.*$", "AMAZON_CLIENT_ID=", text, flags=re.M)
            text = re.sub(r"^AMAZON_USE_SANDBOX=.*$", "AMAZON_USE_SANDBOX=true", text, flags=re.M)
            # prod.env enforces the origin guard; the copy starts off, as the tests expect.
            text = re.sub(r"^ORIGIN_AUTH=.*$", "ORIGIN_AUTH=off", text, flags=re.M)
            # prod.env pins the real pipeline with the worker on; the copy keeps the stub baseline
            # and the pipeline tests set PIPELINE_REF themselves.
            if source.name == "prod.env":
                text = re.sub(r"^PIPELINE_REF=.*$", "PIPELINE_REF=", text, flags=re.M)
                text = re.sub(r"^WORKER_ENABLED=.*$", "WORKER_ENABLED=false", text, flags=re.M)
        (target / source.name).write_text(text, encoding="utf-8")
    (target / "deploy.sh").chmod(0o755)
    yield target


def _run(
    toolkit: Path, tmp_path: Path, *args: str, worker_deploy: bool = False
) -> subprocess.CompletedProcess[str]:
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir(exist_ok=True)
    fake = bin_dir / "gcloud"
    fake.write_text(FAKE_GCLOUD, encoding="utf-8")
    fake.chmod(0o755)
    log = tmp_path / "gcloud.log"
    env = {
        "PATH": f"{bin_dir}{os.pathsep}{os.environ['PATH']}",
        "HOME": str(tmp_path),
        "TMPDIR": str(tmp_path),
        "FAKE_GCLOUD_LOG": str(log),
        "FAKE_WORKER_POOLS_DEPLOY": "1" if worker_deploy else "",
    }
    result = subprocess.run(
        ["bash", str(toolkit / "deploy.sh"), *args],
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
        env=env,
        cwd=tmp_path,
    )
    calls = log.read_text(encoding="utf-8") if log.exists() else ""
    assert calls == "", f"gcloud ran under --dry-run: {calls}"
    return result


def _blocks(output: str, header: str) -> list[str]:
    """The indented bodies deploy.sh prints after each `deploy: <header> <path>:` line."""
    blocks: list[str] = []
    lines = output.splitlines()
    for start, line in enumerate(lines):
        if not line.startswith(f"deploy: {header} "):
            continue
        body = []
        for inner in lines[start + 1 :]:
            if not inner.startswith("    "):
                break
            body.append(inner[4:])
        blocks.append("\n".join(body))
    assert blocks, header
    return blocks


def _api_env(output: str) -> dict[str, str]:
    loaded = yaml.safe_load(_blocks(output, "env file")[0])
    assert isinstance(loaded, dict)
    return {str(k): str(v) for k, v in loaded.items()}


def _worker_spec(output: str) -> dict[str, object]:
    spec = yaml.safe_load(_blocks(output, "worker pool spec")[0])
    assert isinstance(spec, dict)
    return spec


def _secret_names(command_line: str) -> list[str]:
    match = re.search(r"--set-secrets=(\S+)", command_line)
    assert match is not None, command_line
    return [ref.split("=", 1)[0] for ref in match.group(1).replace("\\,", ",").split(",")]


# ---- the script ----


def test_deploy_script_parses_and_fails_fast(repo_root: Path) -> None:
    script = repo_root / DEPLOY / "deploy.sh"
    assert os.access(script, os.X_OK)
    lines = script.read_text(encoding="utf-8").splitlines()
    assert lines[0] == "#!/usr/bin/env bash"
    assert "set -euo pipefail" in lines[:40]
    result = subprocess.run(
        ["bash", "-n", str(script)], capture_output=True, text=True, check=False
    )
    assert result.returncode == 0, result.stderr


def test_usage_lists_every_subcommand(toolkit: Path, tmp_path: Path) -> None:
    result = _run(toolkit, tmp_path, "staging", "nope", "--dry-run")
    assert result.returncode == 2
    for name in SUBCOMMANDS:
        assert re.search(rf"^  {re.escape(name)} ", result.stderr, re.MULTILINE), name


@pytest.mark.parametrize("env_name", ["staging", "prod"])
@pytest.mark.parametrize(
    "args",
    [
        ("preflight",),
        ("setup",),
        ("db-init",),
        ("migrate",),
        ("deploy",),
        ("smoke",),
        ("status",),
        (
            "tenant",
            "create",
            "--name",
            "Acme Co",
            "--slug",
            "acme",
            "--owner-email",
            "o@a.test",
            "--staff-email",
            "s@a.test",
        ),
        (
            "tenant",
            "add-member",
            "--slug",
            "acme",
            "--email",
            "r@a.test",
            "--role",
            "reviewer",
            "--staff-email",
            "s@a.test",
        ),
        ("tenant", "set-password", "--email", "o@a.test", "--staff-email", "s@a.test"),
    ],
)
def test_dry_run_runs_no_gcloud(
    toolkit: Path, tmp_path: Path, env_name: str, args: tuple[str, ...]
) -> None:
    result = _run(toolkit, tmp_path, env_name, *args, "--dry-run", "--sha", SHA)
    assert result.returncode == 0, result.stderr
    assert re.search(r"^\+ (gcloud|curl) ", result.stdout + result.stderr, re.MULTILINE)


def test_setup_refuses_unfilled_origins(repo_root: Path, tmp_path: Path) -> None:
    result = _run(repo_root / DEPLOY, tmp_path, "staging", "setup", "--dry-run", "--sha", SHA)
    assert result.returncode == 1
    assert "ALLOWED_ORIGINS is not filled" in result.stderr


def test_setup_generates_secrets_without_values(toolkit: Path, tmp_path: Path) -> None:
    out = _run(toolkit, tmp_path, "staging", "setup", "--dry-run", "--sha", SHA).stdout
    for name, size in (("JWT_SECRET", 32), ("ADMIN_SESSION_SECRET", 32), ("POSTGRES_PASSWORD", 24)):
        assert (
            f"+ openssl rand -hex {size} | gcloud secrets versions add {name} --data-file=-" in out
        )
    for name in ("APP_RW_PASSWORD", "APP_RO_PASSWORD", "MIGRATOR_PASSWORD"):
        assert f"gcloud secrets versions add {name} --data-file=-" in out
    assert (
        "postgresql+psycopg://app_rw:<APP_RW_PASSWORD>@/marketplace_os"
        "?host=/cloudsql/aimos-staging:asia-south1:aimos-db" in out
    )
    assert "--replication-policy=user-managed --locations=asia-south1" in out
    assert "--flags-file=<0600 temp file holding POSTGRES_PASSWORD>" in out
    # the user-provided secrets: a read -s command for the user's own terminal, then a stop
    for name in ("SENTRY_DSN", "OPENAI_API_KEY"):
        assert f'bash -c \'read -rsp "{name}: " v; echo; printf %s "$v" | ' in out
    # least privilege (ADR-0018): the api encrypts only, the worker encrypts and decrypts; no
    # other account touches the token key; secrets granted one by one
    kms = [
        line
        for line in out.splitlines()
        if "kms keys add-iam-policy-binding oauth-token-key " in line
    ]
    assert len(kms) == 2
    (api,) = [line for line in kms if "aimos-api@" in line]
    (worker,) = [line for line in kms if "aimos-worker@" in line]
    assert "--role=roles/cloudkms.cryptoKeyEncrypter " in api
    assert "--role=roles/cloudkms.cryptoKeyEncrypterDecrypter " in worker
    assert "roles/secretmanager.secretAccessor" not in "".join(
        line for line in out.splitlines() if "projects add-iam-policy-binding" in line
    )
    sql = next(line for line in out.splitlines() if "sql instances create" in line)
    for flag in (
        "--database-version=POSTGRES_17",
        "--edition=ENTERPRISE",
        "--tier=db-custom-1-3840",
        "--enable-point-in-time-recovery",
        "--retained-transaction-log-days=7",
        "--connector-enforcement=REQUIRED",
        "log_min_error_statement=panic",
        "pg_stat_statements.track_utility=off",
    ):
        assert flag in sql, flag


def test_prod_setup_sizes(toolkit: Path, tmp_path: Path) -> None:
    out = _run(toolkit, tmp_path, "prod", "setup", "--dry-run", "--sha", SHA).stdout
    sql = next(line for line in out.splitlines() if "sql instances create" in line)
    for flag in (
        "--tier=db-custom-1-3840",
        "--deletion-protection",
        "max_connections=100",
        "--retained-transaction-log-days=7",
        "--storage-size=30GB",
    ):
        assert flag in sql, flag
    # the prod worker waits for the AI package, so its model keys are not asked for yet
    for name in ("OPENAI_API_KEY", "DEEPSEEK_API_KEY", "OPENROUTER_API_KEY"):
        assert f"{name}: " not in out, name


def test_initial_password_secrets_never_collide(toolkit: Path, tmp_path: Path) -> None:
    """Two addresses that fold to the same readable id still get two secrets."""
    names = []
    for email in ("A.B@x.test", "a_b@x.test"):
        out = _run(
            toolkit,
            tmp_path,
            "staging",
            "tenant",
            "set-password",
            "--email",
            email,
            "--staff-email",
            "s@a.test",
            "--dry-run",
            "--sha",
            SHA,
        ).stdout
        match = re.search(r"secrets create (INITIAL_PASSWORD_a_b_x_test_[0-9a-f]{12}) ", out)
        assert match is not None, out
        names.append(match.group(1))
    assert names[0] != names[1]


def test_sha_flag_needs_a_value(toolkit: Path, tmp_path: Path) -> None:
    result = _run(toolkit, tmp_path, "staging", "status", "--dry-run", "--sha")
    assert result.returncode == 2 and "unbound variable" not in result.stderr


def test_build_refuses_a_dirty_tree(toolkit: Path, tmp_path: Path) -> None:
    repo = toolkit.parents[2]
    git = [
        "git",
        "-C",
        str(repo),
        "-c",
        "user.email=t@t",
        "-c",
        "user.name=t",
        "-c",
        "core.hooksPath=/dev/null",
        "-c",
        "commit.gpgsign=false",
    ]
    subprocess.run([*git, "init", "-q"], check=True)
    subprocess.run([*git, "add", "-A"], check=True)
    subprocess.run([*git, "commit", "-q", "-m", "x"], check=True)
    clean = _run(toolkit, tmp_path, "staging", "build", "--dry-run")
    assert clean.returncode == 0, clean.stderr
    assert "builds submit" in clean.stdout and "--config=" in clean.stdout
    assert re.search(
        r"_IMAGE=asia-south1-docker\.pkg\.dev/aimos-staging/aimos/backend:sha-[0-9a-f]{12}",
        clean.stdout,
    )
    with (toolkit / "staging.env").open("a", encoding="utf-8") as env_file:
        env_file.write("# edited\n")
    dirty = _run(toolkit, tmp_path, "staging", "build", "--dry-run")
    assert dirty.returncode == 1
    assert "uncommitted changes" in dirty.stderr


# ---- what a deployed process receives passes the boot checks (app/core/config.py) ----


def _boot(monkeypatch: pytest.MonkeyPatch, env: dict[str, str], secrets: list[str]) -> None:
    from app.core.config import get_settings

    for key, value in env.items():
        monkeypatch.setenv(key, value)
    for name in secrets:
        monkeypatch.setenv(name, SECRET_VALUES[name])
    get_settings.cache_clear()
    get_settings()


@pytest.mark.parametrize("env_name", ["staging", "prod"])
def test_api_env_boots(
    toolkit: Path, tmp_path: Path, clean_env: Path, monkeypatch: pytest.MonkeyPatch, env_name: str
) -> None:
    out = _run(toolkit, tmp_path, env_name, "deploy", "--dry-run", "--sha", SHA).stdout
    env = _api_env(out)
    assert env["JWT_ISSUER"] == API_URL
    assert env["AMAZON_OAUTH_REDIRECT_URI"] == f"{API_URL}/api/v1/marketplaces/amazon/callback"
    assert (
        env["STORAGE_BACKEND"] == "gcs"
        and env["S3_ENDPOINT_URL"] == "https://storage.googleapis.com"
    )
    assert env["APP_ENV"] == ("staging" if env_name == "staging" else "production")
    deploy = next(line for line in out.splitlines() if line.startswith("+ gcloud run deploy "))
    for flag in ("--allow-unauthenticated", "--set-cloudsql-instances=", "--concurrency=40"):
        assert flag in deploy, flag
    secrets = _secret_names(deploy)
    assert "OPENAI_API_KEY" not in secrets
    # The staff admin never mounts in production, so only staging gets its session secret (kept
    # there as a conservative choice; the admin is off in every environment). The secret-list
    # assert is the proof; the boot below is only a regression check, since the config validates
    # the secret only when the admin is enabled.
    assert ("ADMIN_SESSION_SECRET" in secrets) == (env_name == "staging")
    assert env["ADMIN_ENABLED"] == "false"
    _boot(monkeypatch, env, secrets)


def test_staging_worker_env_boots(
    toolkit: Path, tmp_path: Path, clean_env: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    out = _run(toolkit, tmp_path, "staging", "deploy", "--dry-run", "--sha", SHA).stdout
    spec: dict[str, Any] = _worker_spec(out)
    assert spec["kind"] == "WorkerPool"
    assert spec["metadata"]["annotations"]["run.googleapis.com/scalingMode"] == "manual"
    template = spec["spec"]["template"]
    conn = "aimos-staging:asia-south1:aimos-db"
    assert template["metadata"]["annotations"]["run.googleapis.com/cloudsql-instances"] == conn
    container = template["spec"]["containers"][0]
    env = {e["name"]: e["value"] for e in container["env"] if "value" in e}
    secrets = [e["name"] for e in container["env"] if "valueFrom" in e]
    assert env["APP_ROLE"] == "worker" and "OPENAI_API_KEY" in secrets
    assert "JWT_ISSUER" not in env
    _boot(monkeypatch, env, secrets)


def test_staging_worker_flags_path(toolkit: Path, tmp_path: Path) -> None:
    out = _run(
        toolkit, tmp_path, "staging", "deploy", "--dry-run", "--sha", SHA, worker_deploy=True
    ).stdout
    line = next(line for line in out.splitlines() if "run worker-pools deploy" in line)
    assert "--instances=1" in line and "--set-cloudsql-instances=" in line
    assert "OPENAI_API_KEY" in _secret_names(line)


def test_worker_gets_the_vision_provider_key(toolkit: Path, tmp_path: Path) -> None:
    """B2 (ai-deps C18): the worker boot refuses a missing vision key, so the toolkit asks for it
    and hands it to the worker pool, on both deploy paths."""
    from app.core.config import VISION_PROVIDER_KEY_ENV, Settings

    name = VISION_PROVIDER_KEY_ENV[Settings.model_fields["llm_provider_vision"].default]
    setup = _run(toolkit, tmp_path, "staging", "setup", "--dry-run", "--sha", SHA).stdout
    assert f'bash -c \'read -rsp "{name}: " v; echo; printf %s "$v" | ' in setup
    out = _run(toolkit, tmp_path, "staging", "deploy", "--dry-run", "--sha", SHA).stdout
    spec: dict[str, Any] = _worker_spec(out)
    container = spec["spec"]["template"]["spec"]["containers"][0]
    assert name in [e["name"] for e in container["env"] if "valueFrom" in e]
    flags = _run(
        toolkit, tmp_path, "staging", "deploy", "--dry-run", "--sha", SHA, worker_deploy=True
    ).stdout
    line = next(line for line in flags.splitlines() if "run worker-pools deploy" in line)
    assert name in _secret_names(line)


def test_prod_worker_is_off_because_the_stub_refuses(
    toolkit: Path, tmp_path: Path, clean_env: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    out = _run(toolkit, tmp_path, "prod", "deploy", "--dry-run", "--sha", SHA).stdout
    assert "worker pool skipped (WORKER_ENABLED=false in prod.env)" in out
    staging = _run(toolkit, tmp_path, "staging", "deploy", "--dry-run", "--sha", SHA).stdout
    spec: dict[str, Any] = _worker_spec(staging)
    container = spec["spec"]["template"]["spec"]["containers"][0]
    env = {e["name"]: e["value"] for e in container["env"] if "value" in e}
    env["APP_ENV"] = "production"
    with pytest.raises(SystemExit, match="refuses mkos-pipeline-stub"):
        _boot(monkeypatch, env, [e["name"] for e in container["env"] if "valueFrom" in e])


def test_every_variable_is_in_the_register(toolkit: Path, tmp_path: Path, repo_root: Path) -> None:
    """Every env var the toolkit sets on a deployed process is a Settings field and an ENV.md row."""
    from app.core.config import Settings

    register = (repo_root / "docs/canon/ENV.md").read_text(encoding="utf-8")
    fields = {name.upper() for name in Settings.model_fields}
    names: set[str] = set()
    for env_name in ("staging", "prod"):
        out = _run(
            toolkit, tmp_path, env_name, "deploy", "--dry-run", "--sha", SHA, worker_deploy=True
        ).stdout
        for block in _blocks(out, "env file"):
            names.update(yaml.safe_load(block))
        for line in out.splitlines():
            if "--set-secrets=" in line:
                names.update(_secret_names(line))
    assert {"OPENAI_API_KEY", "JWT_ISSUER", "KMS_KEY_URI"} <= names
    for name in names:
        assert name in fields, name
        assert f"| `{name}` |" in register, name


def test_socket_database_url_is_accepted(clean_env: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """ENV.md DATABASE_URL in its Cloud Run form (the /cloudsql socket) passes the settings
    pattern, and the queue's libpq conninfo keeps the socket host."""
    import psycopg
    from app.core.config import get_settings
    from app.db.queue import libpq_conninfo

    monkeypatch.setenv("APP_ENV", "local")
    monkeypatch.setenv("APP_ROLE", "shell")
    monkeypatch.setenv("DATABASE_URL", SECRET_VALUES["DATABASE_URL"])
    url = get_settings().database_url
    assert url is not None
    parts = psycopg.conninfo.conninfo_to_dict(libpq_conninfo(url))
    assert parts["host"] == "/cloudsql/aimos-staging:asia-south1:aimos-db"
    assert parts["dbname"] == "marketplace_os" and parts["user"] == "app_rw"


@pytest.mark.parametrize("env_name", ["staging", "prod"])
def test_env_files_hold_no_secret(repo_root: Path, env_name: str) -> None:
    text = (repo_root / DEPLOY / f"{env_name}.env").read_text(encoding="utf-8")
    keys = re.findall(r"^([A-Z_]+)=", text, re.MULTILINE)
    assert len(keys) == len(set(keys))
    for forbidden in (*SECRET_VALUES, "POSTGRES_PASSWORD", "APP_RW_PASSWORD", "MIGRATOR_PASSWORD"):
        assert forbidden not in keys, forbidden
    values = dict(re.findall(r"^([A-Z_]+)=(.*)$", text, re.MULTILINE))
    assert values["REGION"] == "asia-south1"
    assert values["KMS_KEYRING"] == "marketplace-os" and values["KMS_KEY"] == "oauth-token-key"
    # prod left the sandbox once the Amazon app cleared (2026-11-05); staging stays on it.
    sandbox = {"staging": "true", "prod": "false"}[env_name]
    assert values["FLIPKART_ENABLED"] == "false" and values["AMAZON_USE_SANDBOX"] == sandbox
    # The publish kill switch: the owner turned prod publishing on for the beta (2026-11-16);
    # staging talks to the sandbox and publishes.
    assert values["AMAZON_PUBLISH_ENABLED"] == "true"
    # The placeholder until the dashboard is hosted, then the committed https origins (runbook).
    for name in ("ALLOWED_ORIGINS", "DASHBOARD_BASE_URL"):
        for origin in values[name].split(","):
            assert origin == "__FILL_ME__" or re.fullmatch(r"https://[a-z0-9.-]+", origin), name
    assert values["PROJECT"] == {"staging": "aimos-staging", "prod": "aimos-prod"}[env_name]


def test_runbook_covers_the_toolkit(repo_root: Path) -> None:
    text = (repo_root / "docs/runbooks/DEPLOY-GCP.md").read_text(encoding="utf-8")
    for name in SUBCOMMANDS:
        assert f"`{name}`" in text, name
    assert "gcloud run services update-traffic" in text and "--to-revisions" in text
    assert "point-in-time" in text.lower()
    assert "mkos-pipeline-stub" in text


# ---- scripts/db/run_bootstrap.py, offline ----


@pytest.fixture(scope="module")
def runner(script: Callable[[str], ModuleType]) -> ModuleType:
    return script("scripts/db/run_bootstrap.py")


def test_runner_reads_the_password_files_own_queries(runner: ModuleType) -> None:
    text = runner.PASSWORDS_SQL.read_text(encoding="utf-8")
    settable = runner.psql_query(text, "lmes_settable")
    assert settable.startswith("SELECT current_setting('log_min_error_statement') <> 'panic'")
    safe = runner.psql_query(text, "pw_safe")
    assert safe.startswith("SELECT current_setting('log_statement') = 'none'")
    assert safe.endswith("AS pw_safe") and "\\" not in safe
    for setting in ("'pg_stat_statements.track_utility'", "'pgaudit.log'", "MEMBER WITH ADMIN"):
        assert setting in safe, setting
    with pytest.raises(ValueError, match="no missing query"):
        runner.psql_query(text, "missing")


def test_runner_secret_files(runner: ModuleType, tmp_path: Path) -> None:
    path = tmp_path / "pw"
    path.write_text("hunter2-not-real\n", encoding="ascii")
    assert runner.read_secret(path) == "hunter2-not-real"
    verifier = runner.verifiers({"app_rw": path, "app_ro": None})
    assert list(verifier) == ["app_rw"]
    assert verifier["app_rw"].startswith("SCRAM-SHA-256$4096:")


def test_runner_bad_file_exits_2_without_connecting(
    runner: ModuleType, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    bad = tmp_path / "pw"
    bad.write_bytes("caf\xe9-secret".encode("latin-1"))
    args = ["--host", "/nowhere", "--dbname", "d", "--user", "u"]
    assert runner.main([*args, "--password-file", str(tmp_path / "absent")]) == 2
    assert runner.main([*args, "--password-file", str(bad)]) == 2
    err = capsys.readouterr().err
    assert "a password file is unreadable" in err and "secret" not in err


# ---- DPP-1 (ADR-0021): the MFA key, the MFA switch, generated passwords, unlock and reset-mfa ----


def _set_env(toolkit: Path, env_name: str, **values: str) -> None:
    path = toolkit / f"{env_name}.env"
    text = path.read_text(encoding="utf-8")
    for key, value in values.items():
        text = re.sub(rf"^{key}=.*$", f"{key}={value}", text, flags=re.MULTILINE)
    path.write_text(text, encoding="utf-8")


def _kms_bindings(out: str, key: str) -> list[str]:
    return [line for line in out.splitlines() if f"kms keys add-iam-policy-binding {key} " in line]


def test_mfa_key_created_with_rotation(toolkit: Path, tmp_path: Path) -> None:
    out = _run(toolkit, tmp_path, "staging", "setup", "--dry-run", "--sha", SHA).stdout
    create = next(
        line for line in out.splitlines() if "kms keys create mfa-secret-key " in line
    ).replace("\\", "")
    for flag in ("--rotation-period=90d", "--purpose=encryption", "--next-rotation-time=",
                 "--labels=app=aimos,env=staging", "--keyring=marketplace-os"):  # fmt: skip
        assert flag in create, flag


def test_only_api_sa_has_mfa_key_role(toolkit: Path, tmp_path: Path) -> None:
    out = _run(toolkit, tmp_path, "staging", "setup", "--dry-run", "--sha", SHA).stdout
    (binding,) = _kms_bindings(out, "mfa-secret-key")
    assert "aimos-api@" in binding
    assert "--role=roles/cloudkms.cryptoKeyEncrypterDecrypter " in binding


def test_worker_has_no_mfa_binding(toolkit: Path, tmp_path: Path) -> None:
    out = _run(toolkit, tmp_path, "staging", "setup", "--dry-run", "--sha", SHA).stdout
    for line in _kms_bindings(out, "mfa-secret-key"):
        for account in ("aimos-worker@", "aimos-ops@", "aimos-migrate@", "aimos-build@"):
            assert account not in line, account


def test_oauth_key_bindings_unchanged(toolkit: Path, tmp_path: Path) -> None:
    out = _run(toolkit, tmp_path, "staging", "setup", "--dry-run", "--sha", SHA).stdout
    bindings = _kms_bindings(out, "oauth-token-key")
    assert len(bindings) == 2
    (api,) = [line for line in bindings if "aimos-api@" in line]
    assert "--role=roles/cloudkms.cryptoKeyEncrypter " in api  # still encrypt only


def test_mfa_key_uri_only_in_api_env(toolkit: Path, tmp_path: Path) -> None:
    out = _run(toolkit, tmp_path, "staging", "deploy", "--dry-run", "--sha", SHA).stdout
    env = _api_env(out)
    assert env["MFA_KMS_KEY_URI"] == (
        "projects/aimos-staging/locations/asia-south1/keyRings/marketplace-os/cryptoKeys/"
        "mfa-secret-key"
    )
    spec: dict[str, Any] = _worker_spec(out)
    container = spec["spec"]["template"]["spec"]["containers"][0]
    names = {e["name"] for e in container["env"]}
    assert not {"MFA_KMS_KEY_URI", "MFA_ENFORCEMENT", "MFA_GRACE_UNTIL"} & names
    tenant = _run(
        toolkit, tmp_path, "staging", "tenant", "unlock", "--email", "a@b.test",
        "--staff-email", "s@b.test", "--dry-run", "--sha", SHA,
    ).stdout  # fmt: skip
    assert "MFA_KMS_KEY_URI" not in tenant


@pytest.mark.parametrize("env_name", ["staging", "prod"])
def test_env_files_carry_mfa_keys(repo_root: Path, env_name: str) -> None:
    text = (repo_root / DEPLOY / f"{env_name}.env").read_text(encoding="utf-8")
    values = dict(re.findall(r"^([A-Z_]+)=(.*)$", text, re.MULTILINE))
    assert values["KMS_MFA_KEY"] == "mfa-secret-key"
    if env_name == "prod":
        # MFA-STAFF §3 step 5: prod enforces, with a grace date in ISO 8601 with an offset
        assert values["MFA_ENFORCEMENT"] == "all"
        grace = datetime.fromisoformat(values["MFA_GRACE_UNTIL"])
        assert grace.utcoffset() is not None
    else:
        assert values["MFA_ENFORCEMENT"] == "off"
        assert values["MFA_GRACE_UNTIL"] == ""


def test_api_env_carries_mfa_enforcement_and_grace(toolkit: Path, tmp_path: Path) -> None:
    grace = "2026-11-20T00:00:00+05:30"
    _set_env(toolkit, "staging", MFA_ENFORCEMENT="all", MFA_GRACE_UNTIL=grace)
    out = _run(toolkit, tmp_path, "staging", "deploy", "--dry-run", "--sha", SHA).stdout
    env = _api_env(out)
    assert env["MFA_ENFORCEMENT"] == "all" and env["MFA_GRACE_UNTIL"] == grace


@pytest.mark.parametrize("env_name", ["staging", "prod"])
def test_api_env_boots_under_all(
    toolkit: Path, tmp_path: Path, clean_env: Path, monkeypatch: pytest.MonkeyPatch, env_name: str
) -> None:
    _set_env(toolkit, env_name, MFA_ENFORCEMENT="all", MFA_GRACE_UNTIL="2026-11-20T00:00:00+05:30")
    out = _run(toolkit, tmp_path, env_name, "deploy", "--dry-run", "--sha", SHA).stdout
    env = _api_env(out)
    deploy = next(line for line in out.splitlines() if line.startswith("+ gcloud run deploy "))
    _boot(monkeypatch, env, _secret_names(deploy))


@pytest.mark.parametrize("command", ["release", "deploy", "tenant"])
def test_all_without_grace_refused(toolkit: Path, tmp_path: Path, command: str) -> None:
    _set_env(toolkit, "staging", MFA_ENFORCEMENT="all", MFA_GRACE_UNTIL="")
    result = _run(toolkit, tmp_path, "staging", command, "--dry-run", "--sha", SHA)
    assert result.returncode != 0
    assert "MFA_ENFORCEMENT=all needs MFA_GRACE_UNTIL" in result.stderr


@pytest.mark.parametrize(
    "grace", ["2026-11-20", "2026-11-20T00:00:00", "soon", "2026-13-01T00:00:00+05:30"]
)
def test_bad_grace_date_refused(toolkit: Path, tmp_path: Path, grace: str) -> None:
    _set_env(toolkit, "staging", MFA_ENFORCEMENT="all", MFA_GRACE_UNTIL=grace)
    for command in ("release", "deploy"):
        result = _run(toolkit, tmp_path, "staging", command, "--dry-run", "--sha", SHA)
        assert result.returncode != 0
        assert "MFA_GRACE_UNTIL must be ISO 8601 with an offset" in result.stderr


def test_bad_enforcement_value_refused(toolkit: Path, tmp_path: Path) -> None:
    _set_env(toolkit, "staging", MFA_ENFORCEMENT="admins")
    result = _run(toolkit, tmp_path, "staging", "deploy", "--dry-run", "--sha", SHA)
    assert result.returncode != 0 and "MFA_ENFORCEMENT must be off or all" in result.stderr


def _gen_passwords(toolkit: Path, n: int, email: str = "owner@acme.test") -> list[str]:
    script = toolkit / "deploy.sh"
    source = script.read_text(encoding="utf-8")
    start = source.index("gen_password() {")
    body = source[start : source.index("\n}\n", start) + 3]
    loop = f'for _ in $(seq {n}); do gen_password "{email}"; printf "\\n"; done'
    result = subprocess.run(
        ["bash", "-c", body + "\n" + loop], capture_output=True, text=True, timeout=120, check=True
    )
    return result.stdout.splitlines()


def test_generated_password_passes_policy(toolkit: Path) -> None:
    from app.core.password_policy import check

    passwords = _gen_passwords(toolkit, 500)
    assert len(passwords) == 500 and len(set(passwords)) == 500
    samples = [("asha.rao@x.in", "Asha Rao"), ("ab@x.in", None), ("owner@acme.test", "Owner")]
    for password in passwords:
        assert len(password) == 31 and re.fullmatch(
            r"([A-Z][a-z][0-9]-){7}[A-Z][a-z][0-9]", password
        )
        for email, name in samples:
            assert check(password, email=email, display_name=name) == [], (password, email)


def test_generated_password_avoids_the_email_local_part(toolkit: Path) -> None:
    """Review E2E-3: the whole local part (digits and '-' included) is a personal token. "1-a"
    sits in about 2.7% of raw values (500 samples: ~13 hits), so a generator that ignores the
    email fails here; gen_password draws again on a hit."""
    from app.core.password_policy import check

    for email in ("1-a@x.in", "ab1@x.in"):
        for password in _gen_passwords(toolkit, 500, email):
            assert check(password, email=email, display_name=None) == [], (password, email)


def test_ensure_password_no_longer_uses_hex(toolkit: Path, tmp_path: Path) -> None:
    out = _run(
        toolkit, tmp_path, "staging", "tenant", "set-password", "--email", "a@b.test",
        "--staff-email", "s@b.test", "--dry-run", "--sha", SHA,
    ).stdout  # fmt: skip
    note = next(
        line for line in out.splitlines() if "secrets versions add INITIAL_PASSWORD_" in line
    )
    assert note.startswith("+ gen_password | gcloud secrets versions add")
    assert "openssl rand -hex 16" not in out


def test_tenant_unlock_has_no_password_mount(toolkit: Path, tmp_path: Path) -> None:
    out = _run(
        toolkit, tmp_path, "staging", "tenant", "unlock", "--email", "a@b.test",
        "--staff-email", "s@b.test", "--dry-run", "--sha", SHA,
    ).stdout  # fmt: skip
    job = next(line for line in out.splitlines() if "run jobs deploy aimos-ops" in line)
    assert "/secrets/initial-password/value" not in job
    assert _secret_names(job) == ["ALEMBIC_DATABASE_URL"]
    args = job.replace("\\", "")  # the printed command is shell-quoted (printf %q)
    assert "--args=^|^-m|app.cli|user|unlock|--email=a@b.test|--staff-email=s@b.test" in args
    assert "INITIAL_PASSWORD_" not in out


def test_tenant_reset_mfa_mounts_fresh_password(toolkit: Path, tmp_path: Path) -> None:
    out = _run(
        toolkit, tmp_path, "staging", "tenant", "reset-mfa", "--email", "a@b.test",
        "--staff-email", "s@b.test", "--dry-run", "--sha", SHA,
    ).stdout  # fmt: skip
    assert "+ gen_password | gcloud secrets versions add INITIAL_PASSWORD_" in out
    job = next(line for line in out.splitlines() if "run jobs deploy aimos-ops" in line)
    assert "/secrets/initial-password/value=INITIAL_PASSWORD_" in job
    assert "|user|reset-mfa|--email=a@b.test|--staff-email=s@b.test" in job.replace("\\", "")


# ---- Amazon DPP: security logs, backup location, the KMS guard ----

# A gcloud that answers like a project whose MFA key was never created: no live service, the OAuth
# key present, the MFA key absent. Any other call is recorded and fails.
FAKE_GCLOUD_NO_MFA_KEY = """#!/bin/sh
case " $* " in
  *" --help "*) exit 0 ;;
  *"run services describe"*) echo "ERROR: NOT_FOUND" >&2; exit 1 ;;
  *"kms keys describe oauth-token-key "*) echo "projects/p/cryptoKeys/oauth-token-key"; exit 0 ;;
  *"kms keys describe mfa-secret-key "*) echo "ERROR: NOT_FOUND" >&2; exit 1 ;;
esac
echo "$*" >> "$FAKE_GCLOUD_LOG"
exit 98
"""


def test_setup_keeps_api_security_events_400_days(toolkit: Path, tmp_path: Path) -> None:
    """DPP 2.6.1: the api's sign-in events and refused requests go to the 400-day bucket."""
    out = _run(toolkit, tmp_path, "prod", "setup", "--dry-run", "--sha", SHA).stdout
    lines = out.splitlines()
    bucket = next(x for x in lines if "logging buckets create security-logs" in x)
    assert "--retention-days=400" in bucket and "--location=global" in bucket
    sink = shlex.split(next(x for x in lines if "logging sinks create app-security" in x))
    assert (
        "logging.googleapis.com/projects/aimos-prod/locations/global/buckets/security-logs" in sink
    )
    (log_filter,) = [a.split("=", 1)[1] for a in sink if a.startswith("--log-filter=")]
    assert 'resource.labels.service_name="aimos-api"' in log_filter
    assert 'jsonPayload.message=~"^auth\\\\."' in log_filter
    for status in ("401", "403", "429"):
        assert f"httpRequest.status={status}" in log_filter, status
    assert 'NOT httpRequest.requestUrl:"/callback"' in log_filter
    # the bucket comes before the sink that writes into it
    assert lines.index(bucket) < next(i for i, x in enumerate(lines) if "app-security" in x)


def test_backup_location_follows_the_env_file(toolkit: Path, tmp_path: Path) -> None:
    """DPP 2.7.4: SQL_BACKUP_LOCATION moves the backups; staging (no key) keeps its region."""

    def create_line(env_name: str) -> str:
        out = _run(toolkit, tmp_path, env_name, "setup", "--dry-run", "--sha", SHA).stdout
        return next(line for line in out.splitlines() if "sql instances create" in line)

    assert "--backup-location=asia-south1" in create_line("prod")
    assert "--backup-location=asia-south1" in create_line("staging")
    env = toolkit / "prod.env"
    text = env.read_text(encoding="utf-8")
    assert "SQL_BACKUP_LOCATION=asia-south1\n" in text
    env.write_text(
        text.replace("SQL_BACKUP_LOCATION=asia-south1\n", "SQL_BACKUP_LOCATION=asia-south2\n"),
        encoding="utf-8",
    )
    assert "--backup-location=asia-south2" in create_line("prod")


def test_existing_instance_backup_location_is_patched(repo_root: Path) -> None:
    """The live instance path compares the backups' location and patches only that flag."""
    script = (repo_root / DEPLOY / "deploy.sh").read_text(encoding="utf-8")
    body = script[
        script.index("setup_sql() {") : script.index("wait_sql_runnable\n  gq sql databases")
    ]
    assert "settings.backupConfiguration.location" in body
    assert 'gc sql instances patch "$SQL_INSTANCE" --backup-location="$SQL_BACKUP_LOCATION"' in body


def test_dry_run_deploy_reports_the_kms_guard(toolkit: Path, tmp_path: Path) -> None:
    out = _run(toolkit, tmp_path, "prod", "deploy", "--dry-run", "--sha", SHA).stdout
    lines = out.splitlines()
    guard = lines.index("deploy: kms guard: skipped (dry run)")
    assert guard < next(i for i, x in enumerate(lines) if "gcloud run deploy aimos-api" in x)


def test_release_runs_the_kms_guard_before_building(repo_root: Path) -> None:
    script = (repo_root / DEPLOY / "deploy.sh").read_text(encoding="utf-8")
    release = script[script.index("cmd_release() {") :]
    release = release[: release.index("\n}\n")]
    assert release.index("kms_guard") < release.index("cmd_build")


def test_deploy_refuses_when_the_mfa_key_is_missing(toolkit: Path, tmp_path: Path) -> None:
    """A release that skipped `setup` stops before `run deploy`, naming the key and the fix."""
    bin_dir = tmp_path / "bin-no-mfa"
    bin_dir.mkdir()
    fake = bin_dir / "gcloud"
    fake.write_text(FAKE_GCLOUD_NO_MFA_KEY, encoding="utf-8")
    fake.chmod(0o755)
    log = tmp_path / "gcloud-no-mfa.log"
    result = subprocess.run(
        ["bash", str(toolkit / "deploy.sh"), "prod", "deploy", "--sha", SHA],
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
        env={
            "PATH": f"{bin_dir}{os.pathsep}{os.environ['PATH']}",
            "HOME": str(tmp_path),
            "TMPDIR": str(tmp_path),
            "FAKE_GCLOUD_LOG": str(log),
        },
        cwd=tmp_path,
    )
    assert result.returncode == 1, result.stdout + result.stderr
    assert "KMS key mfa-secret-key is missing or unreadable in aimos-prod" in result.stderr
    assert "deploy.sh prod setup first" in result.stderr
    assert not log.exists(), log.read_text(encoding="utf-8")


# ---- DPP 1.7: the daily maintenance job and its scheduler ----

MAINT_SECRET_NAMES = {
    "DATABASE_URL",
    "ALEMBIC_DATABASE_URL",
    "S3_ACCESS_KEY",
    "S3_SECRET_KEY",
    "SENTRY_DSN",
}


def _secret_grants(out: str, account: str) -> set[str]:
    grants = set()
    for line in out.splitlines():
        if "secrets add-iam-policy-binding" in line and f"serviceAccount:{account}@" in line:
            grants.add(shlex.split(line)[4])
    return grants


@pytest.mark.parametrize("env_name", ["staging", "prod"])
def test_setup_prepares_the_maintenance_job(toolkit: Path, tmp_path: Path, env_name: str) -> None:
    """`setup` enables Cloud Scheduler and creates the two identities: the job's (Cloud SQL client
    and its four secrets only) and the scheduler's (no project role, no secret)."""
    out = _run(toolkit, tmp_path, env_name, "setup", "--dry-run", "--sha", SHA).stdout
    lines = out.splitlines()
    enable = next(x for x in lines if "gcloud services enable" in x)
    assert "cloudscheduler.googleapis.com" in enable
    for name in ("aimos-maint", "aimos-sched"):
        assert any(f"iam service-accounts create {name} " in x for x in lines), name
    project_roles = [x for x in lines if "projects add-iam-policy-binding" in x]
    maint_roles = [x for x in project_roles if "serviceAccount:aimos-maint@" in x]
    assert len(maint_roles) == 1 and "--role=roles/cloudsql.client" in maint_roles[0]
    assert not [x for x in project_roles if "serviceAccount:aimos-sched@" in x]
    assert _secret_grants(out, "aimos-maint") == MAINT_SECRET_NAMES
    assert _secret_grants(out, "aimos-sched") == set()


def test_deploy_ships_the_maintenance_job_and_its_trigger(toolkit: Path, tmp_path: Path) -> None:
    out = _run(toolkit, tmp_path, "prod", "deploy", "--dry-run", "--sha", SHA).stdout
    lines = out.splitlines()
    job_at = next(i for i, x in enumerate(lines) if "run jobs deploy aimos-maintenance " in x)
    job = shlex.split(lines[job_at])
    assert "--service-account=aimos-maint@aimos-prod.iam.gserviceaccount.com" in job
    assert "--args=-m,app.workers.maintenance" in job
    assert "--set-cloudsql-instances=aimos-prod:asia-south1:aimos-db" in job
    assert "--tasks=1" in job and "--parallelism=1" in job
    (secrets,) = [a for a in job if a.startswith("--set-secrets=")]
    assert set(_secret_names(secrets)) == MAINT_SECRET_NAMES
    env = yaml.safe_load(_blocks(out, "env file")[-1])
    assert env["APP_ROLE"] == "shell"  # no worker boot checks: the job needs no pipeline
    assert "MFA_KMS_KEY_URI" not in env and "JWT_ISSUER" not in env
    invoker_at = next(
        i for i, x in enumerate(lines) if "run jobs add-iam-policy-binding aimos-maintenance " in x
    )
    invoker = shlex.split(lines[invoker_at])
    assert "--member=serviceAccount:aimos-sched@aimos-prod.iam.gserviceaccount.com" in invoker
    assert "--role=roles/run.invoker" in invoker
    trigger_at = next(
        i for i, x in enumerate(lines) if "scheduler jobs create http aimos-maintenance-daily" in x
    )
    trigger = shlex.split(lines[trigger_at])
    assert "--schedule=0 3 * * *" in trigger and "--time-zone=Asia/Kolkata" in trigger
    assert (
        "--uri=https://run.googleapis.com/v2/projects/aimos-prod/locations/asia-south1/jobs/"
        "aimos-maintenance:run"
    ) in trigger
    assert "--http-method=POST" in trigger
    assert "--oauth-service-account-email=aimos-sched@aimos-prod.iam.gserviceaccount.com" in trigger
    assert job_at < invoker_at < trigger_at


def test_maintenance_job_runs_a_real_module(repo_root: Path) -> None:
    """The job's `-m` target exists and runs every retention step plus the account purge."""
    module = repo_root / "apps/api/app/workers/maintenance.py"
    text = module.read_text(encoding="utf-8")
    for step in (
        "prune_oauth_states",
        "prune_idempotency_keys",
        "retention_daily",
        "purge_disconnected_accounts",
    ):
        assert f"periodic.{step}" in text, step


@pytest.mark.parametrize("env_name", ["staging", "prod"])
def test_env_files_carry_the_maintenance_keys(repo_root: Path, env_name: str) -> None:
    text = (repo_root / DEPLOY / f"{env_name}.env").read_text(encoding="utf-8")
    values = dict(re.findall(r"^([A-Z_]+)=(.*)$", text, re.MULTILINE))
    assert values["MAINT_JOB"] == "aimos-maintenance"
    assert values["SA_MAINT"] == "aimos-maint" and values["SA_SCHED"] == "aimos-sched"
    assert values["MAINT_SCHEDULE"] == '"0 3 * * *"'


@pytest.mark.parametrize(("env_name", "want"), [("staging", "false"), ("prod", "true")])
def test_env_files_pin_the_listing_health_prune(repo_root: Path, env_name: str, want: str) -> None:
    """Readiness Q7: the listing-health retention prune is off in staging and on in prod (owner
    via chat 2026-12-18, V2-DECISIONS 45; default 400-day windows, the oldest V2 row is from
    2026-12-07, so the first deletes fall due in 2028)."""
    assert _env_values(repo_root, env_name)["LISTING_HEALTH_PRUNE_ENABLED"] == want


def test_listing_health_prune_switch_reaches_the_maintenance_job_only(
    toolkit: Path, tmp_path: Path
) -> None:
    """LISTING_HEALTH_PRUNE_ENABLED is off unless the env file turns it on, reaches the
    maintenance job (shell role) and never the api or the worker, and a bad value stops the
    deploy."""
    _set_env(
        toolkit,
        "prod",
        WORKER_ENABLED="true",
        PIPELINE_REF=PIPELINE_SHA,
        LISTING_HEALTH_PRUNE_ENABLED="false",
    )
    out = _run(toolkit, tmp_path, "prod", "deploy", "--dry-run", "--sha", SHA).stdout
    maint = yaml.safe_load(_blocks(out, "env file")[-1])
    assert maint["APP_ROLE"] == "shell"
    assert maint["LISTING_HEALTH_PRUNE_ENABLED"] == "false"
    assert "LISTING_HEALTH_PRUNE_ENABLED" not in _api_env(out)
    assert "LISTING_HEALTH_PRUNE_ENABLED" not in _worker_container(out)[0]
    _set_env(toolkit, "prod", LISTING_HEALTH_PRUNE_ENABLED="true")
    out = _run(toolkit, tmp_path, "prod", "deploy", "--dry-run", "--sha", SHA).stdout
    assert yaml.safe_load(_blocks(out, "env file")[-1])["LISTING_HEALTH_PRUNE_ENABLED"] == "true"
    _set_env(toolkit, "prod", LISTING_HEALTH_PRUNE_ENABLED="on")
    result = _run(toolkit, tmp_path, "prod", "deploy", "--dry-run", "--sha", SHA)
    assert result.returncode != 0
    assert "LISTING_HEALTH_PRUNE_ENABLED must be true or false" in result.stderr


# ---- the setup guard: a release refuses before the build when `setup` predates the job ----

FAKE_GCLOUD_OLD_SETUP = """#!/bin/sh
case " $* " in
  *" --help "*) exit 0 ;;
  *"run services describe"*) echo "ERROR: NOT_FOUND" >&2; exit 1 ;;
  *"kms keys describe"*) echo "projects/p/cryptoKeys/k"; exit 0 ;;
  *"iam service-accounts describe aimos-maint@"*) echo "aimos-maint@p"; exit 0 ;;
  *"iam service-accounts describe aimos-sched@"*) [ -n "$HAS_SCHED" ] && { echo "aimos-sched@p"; exit 0; }
    echo "ERROR: NOT_FOUND" >&2; exit 1 ;;
  *"services list"*) [ -n "$HAS_SCHEDULER_API" ] && echo "cloudscheduler.googleapis.com"; exit 0 ;;
esac
echo "$*" >> "$FAKE_GCLOUD_LOG"
exit 98
"""


def _run_old_setup(
    toolkit: Path, tmp_path: Path, *, sched: bool, api: bool
) -> tuple[subprocess.CompletedProcess[str], Path]:
    bin_dir = tmp_path / f"bin-old-{sched}-{api}"
    bin_dir.mkdir()
    fake = bin_dir / "gcloud"
    fake.write_text(FAKE_GCLOUD_OLD_SETUP, encoding="utf-8")
    fake.chmod(0o755)
    log = tmp_path / f"gcloud-old-{sched}-{api}.log"
    result = subprocess.run(
        ["bash", str(toolkit / "deploy.sh"), "prod", "deploy", "--sha", SHA],
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
        env={
            "PATH": f"{bin_dir}{os.pathsep}{os.environ['PATH']}",
            "HOME": str(tmp_path),
            "TMPDIR": str(tmp_path),
            "FAKE_GCLOUD_LOG": str(log),
            "HAS_SCHED": "1" if sched else "",
            "HAS_SCHEDULER_API": "1" if api else "",
        },
        cwd=tmp_path,
    )
    return result, log


def test_deploy_refuses_without_the_maintenance_accounts(toolkit: Path, tmp_path: Path) -> None:
    result, log = _run_old_setup(toolkit, tmp_path, sched=False, api=True)
    assert result.returncode == 1, result.stdout + result.stderr
    assert "service account aimos-sched is missing or unreadable in aimos-prod" in result.stderr
    assert "deploy.sh prod setup first" in result.stderr
    assert not log.exists(), log.read_text(encoding="utf-8")  # nothing deployed


def test_deploy_refuses_without_cloud_scheduler(toolkit: Path, tmp_path: Path) -> None:
    result, log = _run_old_setup(toolkit, tmp_path, sched=True, api=False)
    assert result.returncode == 1, result.stdout + result.stderr
    assert "cloudscheduler.googleapis.com is not enabled in aimos-prod" in result.stderr
    assert "deploy.sh prod setup first" in result.stderr
    assert not log.exists(), log.read_text(encoding="utf-8")


def test_dry_run_deploy_reports_the_setup_guard(toolkit: Path, tmp_path: Path) -> None:
    out = _run(toolkit, tmp_path, "prod", "deploy", "--dry-run", "--sha", SHA).stdout
    lines = out.splitlines()
    guard = lines.index("deploy: setup guard: skipped (dry run)")
    assert lines.index("deploy: kms guard: skipped (dry run)") < guard
    assert guard < next(i for i, x in enumerate(lines) if "gcloud run deploy aimos-api" in x)


def test_release_runs_the_setup_guard_before_building(repo_root: Path) -> None:
    script = (repo_root / DEPLOY / "deploy.sh").read_text(encoding="utf-8")
    release = script[script.index("cmd_release() {") :]
    release = release[: release.index("\n}\n")]
    assert release.index("kms_guard") < release.index("setup_guard") < release.index("cmd_build")


def test_runbook_names_the_setup_guard(repo_root: Path) -> None:
    text = (repo_root / "docs/runbooks/DEPLOY-GCP.md").read_text(encoding="utf-8")
    assert "setup guard" in text and "aimos-maint" in text and "run setup first" in text


# ---- ADR-0020: the Google sign-in switch ----

GOOGLE_CLIENT = "1039991710726-74ijetqns5m41m2m3c6piso02j3vub2p.apps.googleusercontent.com"


@pytest.mark.parametrize("env_name", ["staging", "prod"])
def test_env_files_ship_the_google_switch(repo_root: Path, env_name: str) -> None:
    text = (repo_root / DEPLOY / f"{env_name}.env").read_text(encoding="utf-8")
    values = dict(re.findall(r"^([A-Z_]+)=(.*)$", text, re.MULTILINE))
    # prod runs Sign in with Google; staging has no Google client yet
    assert values["GOOGLE_OAUTH_ENABLED"] == ("true" if env_name == "prod" else "false")
    if env_name == "prod":
        assert values["GOOGLE_OAUTH_CLIENT_ID"] == GOOGLE_CLIENT
    assert "GOOGLE_OAUTH_CLIENT_SECRET" not in values


@pytest.mark.parametrize("env_name", ["staging", "prod"])
def test_google_off_binds_no_secret(
    toolkit: Path, tmp_path: Path, clean_env: Path, monkeypatch: pytest.MonkeyPatch, env_name: str
) -> None:
    out = _run(toolkit, tmp_path, env_name, "deploy", "--dry-run", "--sha", SHA).stdout
    env = _api_env(out)
    assert env["GOOGLE_OAUTH_ENABLED"] == "false"
    assert "deploy: google guard: sign-in with Google is off" in out
    deploy = next(line for line in out.splitlines() if line.startswith("+ gcloud run deploy "))
    secrets = _secret_names(deploy)
    assert "GOOGLE_OAUTH_CLIENT_SECRET" not in secrets
    _boot(monkeypatch, env, secrets)
    setup = _run(toolkit, tmp_path, env_name, "setup", "--dry-run", "--sha", SHA).stdout
    assert "GOOGLE_OAUTH_CLIENT_SECRET" not in _secret_grants(setup, "aimos-api")
    assert 'read -rsp "GOOGLE_OAUTH_CLIENT_SECRET: "' not in setup


def test_google_on_binds_the_secret_and_boots(
    toolkit: Path, tmp_path: Path, clean_env: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _set_env(toolkit, "prod", GOOGLE_OAUTH_ENABLED="true")
    out = _run(toolkit, tmp_path, "prod", "deploy", "--dry-run", "--sha", SHA).stdout
    env = _api_env(out)
    assert env["GOOGLE_OAUTH_ENABLED"] == "true"
    assert env["GOOGLE_OAUTH_CLIENT_ID"] == GOOGLE_CLIENT
    assert "deploy: google guard: skipped (dry run)" in out
    deploy = next(line for line in out.splitlines() if line.startswith("+ gcloud run deploy "))
    secrets = _secret_names(deploy)
    assert "GOOGLE_OAUTH_CLIENT_SECRET" in secrets
    _boot(monkeypatch, env, secrets)
    from app.core.config import get_settings

    # derived from DASHBOARD_BASE_URL, so the callback host always matches the dashboard
    assert get_settings().google_redirect_uri == (
        f"{env['DASHBOARD_BASE_URL']}/api/v1/auth/google/callback"
    )
    setup = _run(toolkit, tmp_path, "prod", "setup", "--dry-run", "--sha", SHA).stdout
    assert "GOOGLE_OAUTH_CLIENT_SECRET" in _secret_grants(setup, "aimos-api")
    assert 'bash -c \'read -rsp "GOOGLE_OAUTH_CLIENT_SECRET: " v; echo; printf %s "$v" | ' in setup
    for account in ("aimos-worker", "aimos-ops", "aimos-maint", "aimos-migrate"):
        assert "GOOGLE_OAUTH_CLIENT_SECRET" not in _secret_grants(setup, account), account


def test_google_worker_and_jobs_never_get_the_switch(toolkit: Path, tmp_path: Path) -> None:
    _set_env(toolkit, "staging", GOOGLE_OAUTH_ENABLED="true", GOOGLE_OAUTH_CLIENT_ID=GOOGLE_CLIENT)
    out = _run(toolkit, tmp_path, "staging", "deploy", "--dry-run", "--sha", SHA).stdout
    for block in _blocks(out, "env file")[1:]:
        assert "GOOGLE_OAUTH" not in block
    spec: dict[str, Any] = _worker_spec(out)
    container = spec["spec"]["template"]["spec"]["containers"][0]
    assert not [e for e in container["env"] if e["name"].startswith("GOOGLE_")]


@pytest.mark.parametrize(
    ("values", "message"),
    [
        ({"GOOGLE_OAUTH_ENABLED": "yes"}, "GOOGLE_OAUTH_ENABLED must be true or false"),
        (
            {"GOOGLE_OAUTH_ENABLED": "true", "GOOGLE_OAUTH_CLIENT_ID": ""},
            "GOOGLE_OAUTH_ENABLED=true needs GOOGLE_OAUTH_CLIENT_ID",
        ),
        (
            {"GOOGLE_OAUTH_ENABLED": "true", "GOOGLE_OAUTH_CLIENT_ID": "not-a-google-client"},
            "GOOGLE_OAUTH_ENABLED=true needs GOOGLE_OAUTH_CLIENT_ID",
        ),
    ],
)
def test_bad_google_switch_refused(
    toolkit: Path, tmp_path: Path, values: dict[str, str], message: str
) -> None:
    _set_env(toolkit, "staging", **values)
    for command in ("release", "deploy", "setup"):
        result = _run(toolkit, tmp_path, "staging", command, "--dry-run", "--sha", SHA)
        assert result.returncode != 0, command
        assert message in result.stderr, command


def test_release_runs_the_google_guard_before_building(repo_root: Path) -> None:
    script = (repo_root / DEPLOY / "deploy.sh").read_text(encoding="utf-8")
    for name in ("cmd_release() {", "cmd_deploy() {"):
        body = script[script.index(name) :]
        body = body[: body.index("\n}\n")]
        assert "google_guard" in body, name
    release = script[script.index("cmd_release() {") :]
    release = release[: release.index("\n}\n")]
    assert release.index("google_guard") < release.index("cmd_build")


# ---- the Amazon SP-API app: AMAZON_APP_ID is the switch ----

AMAZON_APP = "amzn1.sp.solution.0f1e2d3c-4b5a-6978-8a9b-0c1d2e3f4a5b"
AMAZON_CLIENT = "amzn1.application-oa2-client.0123456789abcdef0123456789abcdef"
AMAZON_CONSENT = "https://sellercentral.amazon.in/apps/authorize/consent?version=beta"
AMAZON_KEYS = ("AMAZON_APP_ID", "AMAZON_CLIENT_ID", "AMAZON_AUTHORIZE_URL")


def _amazon_on(toolkit: Path, env_name: str) -> None:
    _set_env(toolkit, env_name, AMAZON_APP_ID=AMAZON_APP, AMAZON_CLIENT_ID=AMAZON_CLIENT)


def test_staging_env_ships_the_amazon_app_off(repo_root: Path) -> None:
    text = (repo_root / DEPLOY / "staging.env").read_text(encoding="utf-8")
    values = dict(re.findall(r"^([A-Z_]+)=(.*)$", text, re.MULTILINE))
    assert values["AMAZON_APP_ID"] == "" and values["AMAZON_CLIENT_ID"] == ""
    # a draft app consents only with version=beta (docs/EXTERNAL-SETUP.md)
    assert values["AMAZON_AUTHORIZE_URL"] == AMAZON_CONSENT
    assert values["AMAZON_USE_SANDBOX"] == "true"
    assert "AMAZON_CLIENT_SECRET" not in values


def test_prod_env_ships_the_registered_amazon_app(repo_root: Path) -> None:
    """The app cleared on 2026-11-05: prod names it, keeps the beta consent while it is a draft,
    talks to the production SP-API host, and never carries the client secret."""
    text = (repo_root / DEPLOY / "prod.env").read_text(encoding="utf-8")
    values = dict(re.findall(r"^([A-Z_]+)=(.*)$", text, re.MULTILINE))
    assert re.fullmatch(r"amzn1\.sp\.solution\.[0-9a-f-]{36}", values["AMAZON_APP_ID"])
    assert re.fullmatch(r"amzn1\.application-oa2-client\.[0-9a-f]{32}", values["AMAZON_CLIENT_ID"])
    assert values["AMAZON_AUTHORIZE_URL"] == AMAZON_CONSENT
    assert values["AMAZON_USE_SANDBOX"] == "false"
    assert "AMAZON_CLIENT_SECRET" not in values
    assert "amzn1.oa2-cs" not in text


@pytest.mark.parametrize("env_name", ["staging", "prod"])
def test_amazon_off_binds_no_secret(
    toolkit: Path, tmp_path: Path, clean_env: Path, monkeypatch: pytest.MonkeyPatch, env_name: str
) -> None:
    out = _run(toolkit, tmp_path, env_name, "deploy", "--dry-run", "--sha", SHA).stdout
    assert "deploy: amazon guard: the Amazon app is off (AMAZON_APP_ID blank)" in out
    env = _api_env(out)
    for key in AMAZON_KEYS:
        assert key not in env, key
    deploy = next(line for line in out.splitlines() if line.startswith("+ gcloud run deploy "))
    secrets = _secret_names(deploy)
    assert "AMAZON_CLIENT_SECRET" not in secrets
    _boot(monkeypatch, env, secrets)
    from app.adapters.oauth import get_oauth_client
    from app.core.config import get_settings

    # connect answers 501 without a client
    assert get_oauth_client("amazon", get_settings()) is None
    if env_name == "staging":
        worker_env, worker_secrets = _worker_container(out)
        assert "AMAZON_CLIENT_SECRET" not in worker_secrets
        assert not [k for k in worker_env if k in AMAZON_KEYS]
    setup = _run(toolkit, tmp_path, env_name, "setup", "--dry-run", "--sha", SHA).stdout
    # created empty, like the Google secret, but granted to no one and never asked for
    assert "gcloud secrets create AMAZON_CLIENT_SECRET " in setup
    for account in ("aimos-api", "aimos-worker"):
        assert "AMAZON_CLIENT_SECRET" not in _secret_grants(setup, account), account
    assert 'read -rsp "AMAZON_CLIENT_SECRET: "' not in setup


def test_amazon_on_binds_the_secret_to_api_and_worker_and_both_boot(
    toolkit: Path, tmp_path: Path, clean_env: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _amazon_on(toolkit, "staging")
    out = _run(toolkit, tmp_path, "staging", "deploy", "--dry-run", "--sha", SHA).stdout
    assert "deploy: amazon guard: skipped (dry run)" in out
    env = _api_env(out)
    assert env["AMAZON_APP_ID"] == AMAZON_APP
    assert env["AMAZON_CLIENT_ID"] == AMAZON_CLIENT
    assert env["AMAZON_AUTHORIZE_URL"] == AMAZON_CONSENT
    deploy = next(line for line in out.splitlines() if line.startswith("+ gcloud run deploy "))
    secrets = _secret_names(deploy)
    assert "AMAZON_CLIENT_SECRET" in secrets
    _boot(monkeypatch, env, secrets)
    from app.adapters.oauth import get_oauth_client
    from app.core.config import get_settings

    client = get_oauth_client("amazon", get_settings())
    assert client is not None
    url = client.authorize_url(state="s", code_challenge=None)
    assert url.startswith("https://sellercentral.amazon.in/apps/authorize/consent?")
    assert "version=beta" in url and f"application_id={AMAZON_APP}" in url
    worker_env, worker_secrets = _worker_container(out)
    assert "AMAZON_CLIENT_SECRET" in worker_secrets
    for key in AMAZON_KEYS:
        assert worker_env[key] == env[key], key
    for key in (*env, *secrets):  # the worker boots on its own env, not the api's
        monkeypatch.delenv(key, raising=False)
    _boot(monkeypatch, worker_env, worker_secrets)
    assert get_oauth_client("amazon", get_settings()) is not None
    flags = _run(
        toolkit, tmp_path, "staging", "deploy", "--dry-run", "--sha", SHA, worker_deploy=True
    ).stdout
    line = next(line for line in flags.splitlines() if "run worker-pools deploy" in line)
    assert "AMAZON_CLIENT_SECRET" in _secret_names(line)
    setup = _run(toolkit, tmp_path, "staging", "setup", "--dry-run", "--sha", SHA).stdout
    for account in ("aimos-api", "aimos-worker"):
        assert "AMAZON_CLIENT_SECRET" in _secret_grants(setup, account), account
    assert 'bash -c \'read -rsp "AMAZON_CLIENT_SECRET: " v; echo; printf %s "$v" | ' in setup


@pytest.mark.parametrize("env_name", ["staging", "prod"])
def test_amazon_jobs_never_get_the_app(toolkit: Path, tmp_path: Path, env_name: str) -> None:
    _amazon_on(toolkit, env_name)
    out = _run(toolkit, tmp_path, env_name, "deploy", "--dry-run", "--sha", SHA).stdout
    blocks = _blocks(out, "env file")
    assert "AMAZON_APP_ID" in blocks[0]
    # every env file after the api's belongs to a job (the worker uses its spec here)
    for block in blocks[1:]:
        for key in AMAZON_KEYS:
            assert key not in block, key
    jobs = [x for x in out.splitlines() if "run jobs deploy" in x and "--set-secrets=" in x]
    assert jobs
    for line in jobs:
        assert "AMAZON_CLIENT_SECRET" not in _secret_names(line), line
    setup = _run(toolkit, tmp_path, env_name, "setup", "--dry-run", "--sha", SHA).stdout
    for account in ("aimos-ops", "aimos-maint", "aimos-migrate", "aimos-build"):
        assert "AMAZON_CLIENT_SECRET" not in _secret_grants(setup, account), account


@pytest.mark.parametrize(
    ("values", "message"),
    [
        (
            {"AMAZON_APP_ID": "amzn1.sp.solution.REPLACE_ME", "AMAZON_CLIENT_ID": AMAZON_CLIENT},
            "AMAZON_APP_ID must look like amzn1.sp.solution.<uuid>",
        ),
        (
            {"AMAZON_APP_ID": AMAZON_APP, "AMAZON_CLIENT_ID": ""},
            "AMAZON_APP_ID set needs AMAZON_CLIENT_ID",
        ),
        (
            {
                "AMAZON_APP_ID": AMAZON_APP,
                "AMAZON_CLIENT_ID": AMAZON_CLIENT,
                "AMAZON_AUTHORIZE_URL": "",
            },
            "AMAZON_APP_ID set needs AMAZON_AUTHORIZE_URL as an https URL",
        ),
        (
            {
                "AMAZON_APP_ID": AMAZON_APP,
                "AMAZON_CLIENT_ID": AMAZON_CLIENT,
                "AMAZON_AUTHORIZE_URL": "http://sellercentral.amazon.in/apps/authorize/consent",
            },
            "AMAZON_APP_ID set needs AMAZON_AUTHORIZE_URL as an https URL",
        ),
        (
            {
                "AMAZON_APP_ID": AMAZON_APP,
                "AMAZON_CLIENT_ID": AMAZON_CLIENT,
                # quoted: the env file is sourced, so only a quoted space reaches the check
                "AMAZON_AUTHORIZE_URL": '"' + AMAZON_CONSENT.replace("?", " ?") + '"',
            },
            "AMAZON_APP_ID set needs AMAZON_AUTHORIZE_URL as an https URL",
        ),
        (
            {"AMAZON_APP_ID": AMAZON_APP + "x", "AMAZON_CLIENT_ID": AMAZON_CLIENT},
            "AMAZON_APP_ID must look like amzn1.sp.solution.<uuid>",
        ),
        (
            {"AMAZON_APP_ID": "x" + AMAZON_APP, "AMAZON_CLIENT_ID": AMAZON_CLIENT},
            "AMAZON_APP_ID must look like amzn1.sp.solution.<uuid>",
        ),
    ],
)
def test_bad_amazon_app_refused(
    toolkit: Path, tmp_path: Path, values: dict[str, str], message: str
) -> None:
    _set_env(toolkit, "staging", **values)
    for command in ("release", "deploy", "setup"):
        result = _run(toolkit, tmp_path, "staging", command, "--dry-run", "--sha", SHA)
        assert result.returncode != 0, command
        assert message in result.stderr, command


def test_release_runs_the_amazon_guard_before_building(repo_root: Path) -> None:
    script = (repo_root / DEPLOY / "deploy.sh").read_text(encoding="utf-8")
    for name in ("cmd_release() {", "cmd_deploy() {"):
        body = script[script.index(name) :]
        body = body[: body.index("\n}\n")]
        assert "amazon_guard" in body, name
    release = script[script.index("cmd_release() {") :]
    release = release[: release.index("\n}\n")]
    assert release.index("amazon_guard") < release.index("cmd_build")


@pytest.mark.parametrize("command", ["deploy", "release"])
def test_deploy_refuses_without_the_amazon_secret(
    toolkit: Path, tmp_path: Path, command: str
) -> None:
    """With the Amazon app on, an AMAZON_CLIENT_SECRET with no version stops the run before
    anything is built or deployed, naming the secret and the fix."""
    _amazon_on(toolkit, "staging")
    result, log = _run_model_key(
        toolkit, tmp_path, command, has_key=False, missing="AMAZON_CLIENT_SECRET"
    )
    assert result.returncode == 1, result.stdout + result.stderr
    assert "secret AMAZON_CLIENT_SECRET has no value in aimos-staging" in result.stderr
    assert "deploy.sh staging setup first" in result.stderr
    assert not log.exists(), log.read_text(encoding="utf-8")  # nothing built or deployed


def test_amazon_guard_passes_with_the_secret(toolkit: Path, tmp_path: Path) -> None:
    _amazon_on(toolkit, "staging")
    result, _ = _run_model_key(
        toolkit, tmp_path, "deploy", has_key=True, missing="AMAZON_CLIENT_SECRET"
    )
    assert "deploy: amazon guard: OK (AMAZON_CLIENT_SECRET)" in result.stdout, result.stderr


# ---- ADR-0024: the real pipeline build and the generation route ----

PIPELINE_SHA = "f61f48d" + "0" * 31 + "aa"
PIPELINE_KEY = "MKOS_PIPELINE_DEPLOY_KEY"
MODEL_KEYS = ("OPENAI_API_KEY", "DEEPSEEK_API_KEY", "OPENROUTER_API_KEY")
NO_ROUTER_MODEL = "LLM_GATEWAY=openrouter needs LLM_MODEL_DEFAULT as an OpenRouter model id"


def _commit_toolkit(toolkit: Path) -> None:
    """The toolkit copy as one clean commit, so `build` (which refuses a dirty tree) runs."""
    repo = toolkit.parents[2]
    git = ["git", "-C", str(repo), "-c", "user.email=t@t", "-c", "user.name=t"]
    git += ["-c", "core.hooksPath=/dev/null", "-c", "commit.gpgsign=false"]
    if not (repo / ".git").exists():
        subprocess.run([*git, "init", "-q"], check=True)
    subprocess.run([*git, "add", "-A"], check=True)
    subprocess.run([*git, "commit", "-q", "--allow-empty", "-m", "x"], check=True)


def _worker_container(out: str) -> tuple[dict[str, str], list[str]]:
    spec: dict[str, Any] = _worker_spec(out)
    container = spec["spec"]["template"]["spec"]["containers"][0]
    env = {e["name"]: e["value"] for e in container["env"] if "value" in e}
    return env, [e["name"] for e in container["env"] if "valueFrom" in e]


def test_env_files_carry_the_pipeline_and_the_gateway(repo_root: Path) -> None:
    """prod routes through OpenRouter with the worker on the pinned pipeline (v0.1.0, 2026-11-06);
    staging keeps the stub, origin's direct OpenAI route and the Settings defaults."""
    found = {}
    for env_name in ("staging", "prod"):
        text = (repo_root / DEPLOY / f"{env_name}.env").read_text(encoding="utf-8")
        found[env_name] = dict(re.findall(r"^([A-Z_]+)=(.*)$", text, re.MULTILINE))
        values = found[env_name]
        for name in (PIPELINE_KEY, "LLM_API_BASE", *MODEL_KEYS):
            assert name not in values, (env_name, name)
    prod, staging = found["prod"], found["staging"]
    assert (prod["LLM_GATEWAY"], prod["LLM_PROVIDER"]) == ("openrouter", "deepseek")
    assert prod["LLM_MODEL_DEFAULT"] == "deepseek/deepseek-v4-flash"
    assert (prod["LLM_DAILY_BUDGET_USD"], prod["LLM_TENANT_DAILY_BUDGET_USD"]) == ("20", "3")
    # SI5: 600 requests a minute per tenant on the api
    assert prod["RATE_LIMIT_PER_TENANT_PER_MIN"] == "600"
    assert staging["RATE_LIMIT_PER_TENANT_PER_MIN"] == ""
    # prod pins a full mkos-pipeline commit (ADR-0024), so its worker runs the real pipeline
    assert re.fullmatch(r"[0-9a-f]{40}", prod["PIPELINE_REF"])
    assert prod["WORKER_ENABLED"] == "true"
    assert staging["PIPELINE_REF"] == ""
    assert (staging["LLM_GATEWAY"], staging["LLM_PROVIDER"]) == ("direct", "openai")
    for name in ("LLM_MODEL_DEFAULT", "LLM_DAILY_BUDGET_USD", "LLM_TENANT_DAILY_BUDGET_USD"):
        assert staging[name] == "", name
    # SI12: the size-chart read keeps LLM_MODEL_VISION (gpt-4o in prod). It is on in prod since
    # pipeline v0.6.0 met every G-size bar live (an unverified unit comes back unknown) and off on staging
    assert prod["LLM_MODEL_VISION_SIZE_CHART"] == staging["LLM_MODEL_VISION_SIZE_CHART"] == ""
    assert (prod["SIZE_CHART_READ_ENABLED"], staging["SIZE_CHART_READ_ENABLED"]) == (
        "true",
        "false",
    )
    assert (prod["LLM_MODEL_VISION"], staging["LLM_MODEL_VISION"]) == ("gpt-4o", "")
    assert prod["PIPELINE_REF"] == "ff21bc2bfa8a91c2a64bc063cd8dbdf20addb213"
    assert staging["WORKER_ENABLED"] == "true"


def test_size_chart_model_goes_to_the_worker_only_when_set(toolkit: Path, tmp_path: Path) -> None:
    """SI12: blank (as committed) sends nothing, so the worker keeps LLM_MODEL_VISION."""
    out = _run(toolkit, tmp_path, "staging", "deploy", "--dry-run", "--sha", SHA).stdout
    assert "LLM_MODEL_VISION_SIZE_CHART" not in _worker_container(out)[0]
    assert "LLM_MODEL_VISION" not in _worker_container(out)[0]
    _set_env(toolkit, "staging", LLM_MODEL_VISION="gpt-4o", LLM_MODEL_VISION_SIZE_CHART="gpt-4o")
    out = _run(toolkit, tmp_path, "staging", "deploy", "--dry-run", "--sha", SHA).stdout
    worker = _worker_container(out)[0]
    assert worker["LLM_MODEL_VISION"] == worker["LLM_MODEL_VISION_SIZE_CHART"] == "gpt-4o"
    assert "LLM_MODEL_VISION_SIZE_CHART" not in _api_env(out)
    assert "LLM_MODEL_VISION" not in _api_env(out)


def test_size_chart_read_switch_reaches_both_roles(toolkit: Path, tmp_path: Path) -> None:
    """SI12: the api's ask and the worker's job read one switch; off as committed."""
    out = _run(toolkit, tmp_path, "staging", "deploy", "--dry-run", "--sha", SHA).stdout
    assert _api_env(out)["SIZE_CHART_READ_ENABLED"] == "false"
    assert _worker_container(out)[0]["SIZE_CHART_READ_ENABLED"] == "false"
    _set_env(toolkit, "staging", SIZE_CHART_READ_ENABLED="true")
    out = _run(toolkit, tmp_path, "staging", "deploy", "--dry-run", "--sha", SHA).stdout
    assert _api_env(out)["SIZE_CHART_READ_ENABLED"] == "true"
    assert _worker_container(out)[0]["SIZE_CHART_READ_ENABLED"] == "true"
    _set_env(toolkit, "staging", SIZE_CHART_READ_ENABLED="yes")
    result = _run(toolkit, tmp_path, "staging", "deploy", "--dry-run", "--sha", SHA)
    assert result.returncode != 0
    assert "SIZE_CHART_READ_ENABLED must be true or false" in result.stderr


def test_photo_views_switch_reaches_both_roles(toolkit: Path, tmp_path: Path) -> None:
    """Feedback 7 and 8: the read (api) and the generation gate (worker) read one switch; off
    unless the env file says so."""
    out = _run(toolkit, tmp_path, "staging", "deploy", "--dry-run", "--sha", SHA).stdout
    assert _api_env(out)["PHOTO_VIEWS_ENABLED"] == "false"
    assert _worker_container(out)[0]["PHOTO_VIEWS_ENABLED"] == "false"
    env = toolkit / "staging.env"  # the env files name no value yet: deploy.sh reads it as off
    env.write_text(env.read_text(encoding="utf-8") + "PHOTO_VIEWS_ENABLED=true\n", encoding="utf-8")
    out = _run(toolkit, tmp_path, "staging", "deploy", "--dry-run", "--sha", SHA).stdout
    assert _api_env(out)["PHOTO_VIEWS_ENABLED"] == "true"
    assert _worker_container(out)[0]["PHOTO_VIEWS_ENABLED"] == "true"
    _set_env(toolkit, "staging", PHOTO_VIEWS_ENABLED="yes")
    result = _run(toolkit, tmp_path, "staging", "deploy", "--dry-run", "--sha", SHA)
    assert result.returncode != 0
    assert "PHOTO_VIEWS_ENABLED must be true or false" in result.stderr


def test_prod_turns_amazon_publishing_on_for_the_beta(repo_root: Path) -> None:
    """The owner turned prod publishing on for the beta on 2026-11-16: prod.env ships the kill
    switch on, with the reason next to it."""
    text = (repo_root / DEPLOY / "prod.env").read_text(encoding="utf-8")
    assert re.findall(r"^AMAZON_PUBLISH_ENABLED=(.*)$", text, re.MULTILINE) == ["true"]
    assert "2026-11-16" in text.split("AMAZON_PUBLISH_ENABLED=")[0].rsplit("\n\n", 1)[-1]


def test_publish_switch_reaches_every_role(toolkit: Path, tmp_path: Path) -> None:
    """The api, the worker and the maintenance job read one switch, so no process that could
    reach Amazon runs with the code default (on)."""
    _set_env(toolkit, "staging", AMAZON_PUBLISH_ENABLED="false")
    out = _run(toolkit, tmp_path, "staging", "deploy", "--dry-run", "--sha", SHA).stdout
    blocks = [yaml.safe_load(block) for block in _blocks(out, "env file")]
    assert len(blocks) >= 2  # the api and the maintenance job
    for env in blocks:
        assert env["AMAZON_PUBLISH_ENABLED"] == "false"
    assert _api_env(out)["AMAZON_PUBLISH_ENABLED"] == "false"
    assert _worker_container(out)[0]["AMAZON_PUBLISH_ENABLED"] == "false"
    _set_env(toolkit, "staging", AMAZON_PUBLISH_ENABLED="true")
    out = _run(toolkit, tmp_path, "staging", "deploy", "--dry-run", "--sha", SHA).stdout
    assert _api_env(out)["AMAZON_PUBLISH_ENABLED"] == "true"
    assert _worker_container(out)[0]["AMAZON_PUBLISH_ENABLED"] == "true"


@pytest.mark.parametrize("value", ["", "no", "False", "0", "yes"])
def test_bad_publish_switch_refused(toolkit: Path, tmp_path: Path, value: str) -> None:
    """Anything but true or false never deploys: a missing or misspelt value is refused before
    any gcloud call, never read as the code default (on)."""
    _set_env(toolkit, "prod", AMAZON_PUBLISH_ENABLED=value)
    result = _run(toolkit, tmp_path, "prod", "deploy", "--dry-run", "--sha", SHA)
    assert result.returncode != 0
    assert "AMAZON_PUBLISH_ENABLED must be true or false" in result.stderr


def test_staging_worker_keeps_the_direct_route(toolkit: Path, tmp_path: Path) -> None:
    """Staging as committed: the OpenAI key, no router key, no model or caps in the env."""
    out = _run(toolkit, tmp_path, "staging", "deploy", "--dry-run", "--sha", SHA).stdout
    env, secrets = _worker_container(out)
    assert (env["LLM_GATEWAY"], env["LLM_PROVIDER"]) == ("direct", "openai")
    for name in ("LLM_MODEL_DEFAULT", "LLM_DAILY_BUDGET_USD", "LLM_API_BASE"):
        assert name not in env, name
    assert "OPENAI_API_KEY" in secrets
    assert "OPENROUTER_API_KEY" not in secrets and "DEEPSEEK_API_KEY" not in secrets
    setup = _run(toolkit, tmp_path, "staging", "setup", "--dry-run", "--sha", SHA).stdout
    for name in ("OPENROUTER_API_KEY", "DEEPSEEK_API_KEY"):
        assert f"secrets create {name} " not in setup and f"{name}: " not in setup, name
        assert name not in _secret_grants(setup, "aimos-worker"), name


def test_tenant_rate_reaches_the_api_only(toolkit: Path, tmp_path: Path) -> None:
    """SI5: a set per-tenant rate is in the api env and not the worker's (the worker serves no
    HTTP); blank (staging as committed) omits it. prod.env's 600 is pinned above."""
    plain = _run(toolkit, tmp_path, "staging", "deploy", "--dry-run", "--sha", SHA).stdout
    assert "RATE_LIMIT_PER_TENANT_PER_MIN" not in _api_env(plain)
    _set_env(toolkit, "staging", RATE_LIMIT_PER_TENANT_PER_MIN="600")
    out = _run(toolkit, tmp_path, "staging", "deploy", "--dry-run", "--sha", SHA).stdout
    assert _api_env(out)["RATE_LIMIT_PER_TENANT_PER_MIN"] == "600"
    worker, _ = _worker_container(out)
    assert worker["APP_ROLE"] == "worker"
    assert "RATE_LIMIT_PER_TENANT_PER_MIN" not in worker


@pytest.mark.parametrize("value", ["abc", "0", "-5", "1.5", "6e2"])
def test_tenant_rate_must_be_digits(toolkit: Path, tmp_path: Path, value: str) -> None:
    _set_env(toolkit, "staging", RATE_LIMIT_PER_TENANT_PER_MIN=value)
    failed = _run_fail(toolkit, tmp_path, "staging", "deploy", "--dry-run", "--sha", SHA)
    assert "RATE_LIMIT_PER_TENANT_PER_MIN" in failed.stderr + failed.stdout


def _openrouter_staging(toolkit: Path) -> None:
    _set_env(
        toolkit,
        "staging",
        LLM_GATEWAY="openrouter",
        LLM_PROVIDER="deepseek",
        LLM_MODEL_DEFAULT="deepseek/deepseek-chat",
        LLM_DAILY_BUDGET_USD="3",
        LLM_TENANT_DAILY_BUDGET_USD="1",
    )


def test_openrouter_worker_gets_the_gateway_and_one_key(
    toolkit: Path, tmp_path: Path, clean_env: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Under openrouter the worker env carries the gateway, provider, model and caps, and its
    only model secret is OPENROUTER_API_KEY (on both deploy paths); the env boots without the
    OpenAI key."""
    _openrouter_staging(toolkit)
    out = _run(toolkit, tmp_path, "staging", "deploy", "--dry-run", "--sha", SHA).stdout
    env, secrets = _worker_container(out)
    assert (env["LLM_GATEWAY"], env["LLM_PROVIDER"]) == ("openrouter", "deepseek")
    assert env["LLM_MODEL_DEFAULT"] == "deepseek/deepseek-chat"
    assert (env["LLM_DAILY_BUDGET_USD"], env["LLM_TENANT_DAILY_BUDGET_USD"]) == ("3", "1")
    assert "LLM_API_BASE" not in env and "openrouter.ai" not in "".join(env.values())
    assert [name for name in secrets if name in MODEL_KEYS] == ["OPENROUTER_API_KEY"]
    flags = _run(
        toolkit, tmp_path, "staging", "deploy", "--dry-run", "--sha", SHA, worker_deploy=True
    ).stdout
    line = next(line for line in flags.splitlines() if "run worker-pools deploy" in line)
    assert [name for name in _secret_names(line) if name in MODEL_KEYS] == ["OPENROUTER_API_KEY"]
    worker_env = yaml.safe_load(_blocks(flags, "env file")[1])
    assert worker_env["LLM_GATEWAY"] == "openrouter" and worker_env["APP_ROLE"] == "worker"
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    _boot(monkeypatch, env, secrets)
    from app.core.config import get_settings

    loaded = get_settings()
    assert (loaded.llm_gateway, loaded.llm_provider) == ("openrouter", "deepseek")
    assert loaded.openai_api_key is None
    assert (loaded.llm_daily_budget_usd, loaded.llm_tenant_daily_budget_usd) == (3.0, 1.0)


def test_api_gets_the_caps_but_no_model_route_or_key(toolkit: Path, tmp_path: Path) -> None:
    """The api's generate precheck and the worker refuse at the same caps; only the worker calls
    a model, so only it gets the gateway, the provider, the model and the key."""
    _openrouter_staging(toolkit)
    for env_name, caps in (("staging", ("3", "1")), ("prod", ("20", "3"))):
        out = _run(toolkit, tmp_path, env_name, "deploy", "--dry-run", "--sha", SHA).stdout
        env = _api_env(out)
        assert (env["LLM_DAILY_BUDGET_USD"], env["LLM_TENANT_DAILY_BUDGET_USD"]) == caps
        for name in ("LLM_GATEWAY", "LLM_PROVIDER", "LLM_MODEL_DEFAULT"):
            assert name not in env, (env_name, name)
        deploy = next(line for line in out.splitlines() if line.startswith("+ gcloud run deploy "))
        assert not set(_secret_names(deploy)) & set(MODEL_KEYS), env_name
        maintenance = _blocks(out, "env file")[-1]
        assert "LLM_" not in maintenance


def test_direct_deepseek_adds_its_own_key(toolkit: Path, tmp_path: Path) -> None:
    _set_env(toolkit, "staging", LLM_PROVIDER="deepseek")
    out = _run(toolkit, tmp_path, "staging", "deploy", "--dry-run", "--sha", SHA).stdout
    env, secrets = _worker_container(out)
    assert (env["LLM_GATEWAY"], env["LLM_PROVIDER"]) == ("direct", "deepseek")
    assert {"OPENAI_API_KEY", "DEEPSEEK_API_KEY"} <= set(secrets)
    assert "OPENROUTER_API_KEY" not in secrets
    setup = _run(toolkit, tmp_path, "staging", "setup", "--dry-run", "--sha", SHA).stdout
    assert 'bash -c \'read -rsp "DEEPSEEK_API_KEY: " v; echo; printf %s "$v" | ' in setup


def test_setup_asks_for_the_router_key_with_the_worker(toolkit: Path, tmp_path: Path) -> None:
    _openrouter_staging(toolkit)
    out = _run(toolkit, tmp_path, "staging", "setup", "--dry-run", "--sha", SHA).stdout
    assert 'bash -c \'read -rsp "OPENROUTER_API_KEY: " v; echo; printf %s "$v" | ' in out
    for name in ("OPENAI_API_KEY", "DEEPSEEK_API_KEY"):
        assert f"{name}: " not in out, name
    assert "secrets create OPENROUTER_API_KEY " in out
    assert "OPENROUTER_API_KEY" in _secret_grants(out, "aimos-worker")
    assert "OPENROUTER_API_KEY" not in _secret_grants(out, "aimos-api")
    assert not {"OPENAI_API_KEY", "DEEPSEEK_API_KEY"} & _secret_grants(out, "aimos-worker")


def test_prod_setup_with_the_worker_off_asks_for_no_model_key(
    toolkit: Path, tmp_path: Path
) -> None:
    """prod.env is openrouter with the worker off: setup creates the empty secret and grants it to
    the worker, but asks for no value, so setup does not stop on it."""
    out = _run(toolkit, tmp_path, "prod", "setup", "--dry-run", "--sha", SHA).stdout
    assert "secrets create OPENROUTER_API_KEY " in out
    assert "OPENROUTER_API_KEY" in _secret_grants(out, "aimos-worker")
    assert "OPENROUTER_API_KEY: " not in out
    assert "secret OPENROUTER_API_KEY has no value" not in out


def _secret_revokes(out: str, account: str) -> set[str]:
    revokes = set()
    for line in out.splitlines():
        if "secrets remove-iam-policy-binding" in line and f"serviceAccount:{account}@" in line:
            words = shlex.split(line)
            assert "--role=roles/secretmanager.secretAccessor" in words, line
            revokes.add(words[4])
    return revokes


@pytest.mark.parametrize(
    ("env_name", "values", "kept"),
    [
        ("staging", {}, {"OPENAI_API_KEY"}),
        ("staging", {"LLM_PROVIDER": "deepseek"}, {"OPENAI_API_KEY", "DEEPSEEK_API_KEY"}),
        (
            "staging",
            {"LLM_GATEWAY": "openrouter", "LLM_MODEL_DEFAULT": "deepseek/deepseek-chat"},
            {"OPENROUTER_API_KEY"},
        ),
        ("prod", {}, {"OPENROUTER_API_KEY"}),
        ("prod", {"WORKER_ENABLED": "true", "PIPELINE_REF": PIPELINE_SHA}, {"OPENROUTER_API_KEY"}),
    ],
)
def test_setup_removes_the_worker_access_to_the_other_gateway_keys(
    toolkit: Path, tmp_path: Path, env_name: str, values: dict[str, str], kept: set[str]
) -> None:
    """A gateway switch: an earlier setup granted the worker the other gateway's keys (every
    worker had OPENAI_API_KEY before ADR-0024, prod included), and --set-secrets only stops
    mounting them, so setup removes the worker's access to every model key it no longer uses,
    after the grants, and never touches another account."""
    _set_env(toolkit, env_name, **values)
    out = _run(toolkit, tmp_path, env_name, "setup", "--dry-run", "--sha", SHA).stdout
    model_grants = _secret_grants(out, "aimos-worker") & set(MODEL_KEYS)
    assert model_grants == kept
    assert _secret_revokes(out, "aimos-worker") == set(MODEL_KEYS) - kept
    revokes = [x for x in out.splitlines() if "secrets remove-iam-policy-binding" in x]
    assert len(revokes) == len(MODEL_KEYS) - len(kept)
    lines = out.splitlines()
    last_grant = max(i for i, x in enumerate(lines) if "aimos-worker@" in x and "add-iam" in x)
    assert last_grant < lines.index(revokes[0])


def _revoke_harness(toolkit: Path, tmp_path: Path, policy: str, model_keys: str) -> list[str]:
    """revoke_stale_model_keys and secret_grants_accessor out of deploy.sh, run for real (no dry
    run) against a stub `gq` that prints POLICY (csv role,member) for OPENAI_API_KEY and fails
    for any other secret, as gcloud does for a missing one; returns the `gc` calls."""
    script = (toolkit / "deploy.sh").read_text(encoding="utf-8")
    bodies = []
    for name in ("revoke_stale_model_keys() {", "secret_grants_accessor() {"):
        body = script[script.index(name) :]
        bodies.append(body[: body.index("\n}\n") + 3])
    harness = tmp_path / "revoke.sh"
    harness.write_text(
        "set -euo pipefail\n"
        "DRY_RUN=0 PROJECT=p SA_WORKER=aimos-worker\n"
        'ALL_MODEL_KEYS="OPENAI_API_KEY DEEPSEEK_API_KEY OPENROUTER_API_KEY"\n'
        f'MODEL_KEYS="{model_keys}"\n'
        'sa_email() { printf \'%s@%s.iam.gserviceaccount.com\' "$1" "$PROJECT"; }\n'
        'retry() { "$@"; }\n'
        'gc() { echo "gc $*"; }\n'
        'gq() { [ "$3" = OPENAI_API_KEY ] || return 1; printf "%s" "$POLICY"; }\n'
        + "".join(bodies)
        + "revoke_stale_model_keys\n",
        encoding="utf-8",
    )
    result = subprocess.run(
        ["bash", str(harness)],
        capture_output=True,
        text=True,
        timeout=30,
        check=True,
        env={"PATH": os.environ["PATH"], "POLICY": policy},
    )
    return result.stdout.splitlines()


WORKER = "serviceAccount:aimos-worker@p.iam.gserviceaccount.com"


def test_revoke_runs_only_where_the_worker_holds_the_binding(toolkit: Path, tmp_path: Path) -> None:
    """A real run removes the binding only on a secret that exists and grants the worker
    secretAccessor; a missing secret, another account or another role is left alone."""
    held = f"roles/secretmanager.secretAccessor,{WORKER}\nroles/x,serviceAccount:other@p\n"
    calls = _revoke_harness(toolkit, tmp_path, held, "OPENROUTER_API_KEY")
    assert calls == [
        f"gc secrets remove-iam-policy-binding OPENAI_API_KEY --member={WORKER} "
        "--role=roles/secretmanager.secretAccessor --format=none"
    ]
    for policy in (
        "",
        f"roles/secretmanager.viewer,{WORKER}\n",
        "roles/secretmanager.secretAccessor,serviceAccount:aimos-api@p.iam.gserviceaccount.com\n",
        f"roles/secretmanager.secretAccessor,{WORKER}x\n",
    ):
        assert _revoke_harness(toolkit, tmp_path, policy, "OPENROUTER_API_KEY") == [], policy
    # the gateway's own key is never removed
    assert _revoke_harness(toolkit, tmp_path, held, "OPENAI_API_KEY") == []


@pytest.mark.parametrize(
    ("env_name", "values", "message"),
    [
        (
            "prod",
            {"WORKER_ENABLED": "true"},
            "WORKER_ENABLED=true in production needs PIPELINE_REF",
        ),
        ("prod", {"PIPELINE_REF": "f61f48d"}, "PIPELINE_REF must be a full 40-character"),
        ("staging", {"PIPELINE_REF": "F" * 40}, "PIPELINE_REF must be a full 40-character"),
        ("staging", {"PIPELINE_REF": "v0.1.0"}, "PIPELINE_REF must be a full 40-character"),
        ("staging", {"LLM_PROVIDER": "openrouter"}, "LLM_PROVIDER must be openai or deepseek"),
        ("staging", {"LLM_GATEWAY": "https://x.test/v1"}, "LLM_GATEWAY must be direct or"),
        (
            "prod",
            {"LLM_GATEWAY": "OpenRouter", "IMAGE_EDIT_ENABLED": "false"},
            "LLM_GATEWAY must be direct or openrouter",
        ),
        ("prod", {"LLM_MODEL_DEFAULT": ""}, NO_ROUTER_MODEL),
        ("prod", {"LLM_MODEL_DEFAULT": "deepseek-chat"}, NO_ROUTER_MODEL),
        ("prod", {"LLM_MODEL_DEFAULT": "deepseek/"}, NO_ROUTER_MODEL),
        ("staging", {"LLM_GATEWAY": "openrouter"}, NO_ROUTER_MODEL),
    ],
)
def test_bad_pipeline_or_model_settings_refused_before_gcloud(
    toolkit: Path, tmp_path: Path, env_name: str, values: dict[str, str], message: str
) -> None:
    _set_env(toolkit, env_name, **values)
    for command in ("build", "release", "deploy", "setup"):
        result = _run(toolkit, tmp_path, env_name, command, "--dry-run", "--sha", SHA)
        assert result.returncode == 1, command
        assert message in result.stderr, command
        assert "+ gcloud" not in result.stdout, command


def test_prod_worker_with_a_pipeline_ref_deploys_and_boots(
    toolkit: Path, tmp_path: Path, clean_env: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """With PIPELINE_REF the guard lets the prod worker through, and its env (prod.env's gateway
    values, the router key alone) boots once the image holds mkos-pipeline instead of the stub."""
    _set_env(toolkit, "prod", WORKER_ENABLED="true", PIPELINE_REF=PIPELINE_SHA)
    out = _run(toolkit, tmp_path, "prod", "deploy", "--dry-run", "--sha", SHA).stdout
    env, secrets = _worker_container(out)
    assert env["APP_ENV"] == "production" and env["LLM_GATEWAY"] == "openrouter"
    assert "PIPELINE_REF" not in env and PIPELINE_KEY not in secrets
    assert [name for name in secrets if name in MODEL_KEYS] == ["OPENROUTER_API_KEY"]
    monkeypatch.setattr("app.core.config._pipeline_stub_installed", lambda: False)
    _boot(monkeypatch, env, secrets)


def test_build_without_a_pipeline_ref_is_the_stub_build(toolkit: Path, tmp_path: Path) -> None:
    _commit_toolkit(toolkit)
    out = _run(toolkit, tmp_path, "staging", "build", "--dry-run").stdout
    submit = next(line for line in out.splitlines() if "builds submit" in line)
    assert re.search(r"--config=\S+/cloudbuild\.yaml ", submit), submit
    assert "_PIPELINE_REF" not in submit and "pipeline guard" not in out


def test_build_with_a_pipeline_ref_uses_the_pipeline_config(toolkit: Path, tmp_path: Path) -> None:
    _set_env(toolkit, "staging", PIPELINE_REF=PIPELINE_SHA)
    _commit_toolkit(toolkit)
    out = _run(toolkit, tmp_path, "staging", "build", "--dry-run").stdout
    submit = next(line for line in out.splitlines() if "builds submit" in line)
    assert re.search(r"--config=\S+/cloudbuild-pipeline\.yaml ", submit), submit
    subs = re.search(r"--substitutions=(\S+)", submit)
    assert subs is not None
    keys = dict(pair.split("=", 1) for pair in subs.group(1).split(","))
    assert set(keys) == {"_IMAGE", "_GIT_SHA", "_PIPELINE_REF"}
    assert keys["_PIPELINE_REF"] == PIPELINE_SHA
    assert "deploy: pipeline guard: skipped (dry run)" in out
    assert "aimos-build@aimos-staging.iam.gserviceaccount.com" in submit


FAKE_GCLOUD_NO_KEY = """#!/bin/sh
case " $* " in
  *" config get-value account "*) echo "owner@example.test"; exit 0 ;;
  *" config get-value project "*) echo "aimos-staging"; exit 0 ;;
  *" billing projects describe "*) echo "True"; exit 0 ;;
  *" services list "*) exit 0 ;;
  *" artifacts docker images describe "*) echo "ERROR: NOT_FOUND" >&2; exit 1 ;;
  *" secrets versions list "*) exit 0 ;;
esac
echo "$*" >> "$FAKE_GCLOUD_LOG"
exit 98
"""


def test_build_refuses_without_the_deploy_key(toolkit: Path, tmp_path: Path) -> None:
    """A pipeline build stops before the upload when the deploy key has no value, and prints the
    owner's command (the key's value never passes through the script)."""
    _set_env(toolkit, "staging", PIPELINE_REF=PIPELINE_SHA)
    _commit_toolkit(toolkit)
    bin_dir = tmp_path / "bin-no-key"
    bin_dir.mkdir()
    (bin_dir / "gcloud").write_text(FAKE_GCLOUD_NO_KEY, encoding="utf-8")
    (bin_dir / "gcloud").chmod(0o755)
    log = tmp_path / "gcloud-no-key.log"
    result = subprocess.run(
        ["bash", str(toolkit / "deploy.sh"), "staging", "build"],
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
        env={
            "PATH": f"{bin_dir}{os.pathsep}{os.environ['PATH']}",
            "HOME": str(tmp_path),
            "TMPDIR": str(tmp_path),
            "FAKE_GCLOUD_LOG": str(log),
        },
        cwd=tmp_path,
    )
    assert result.returncode == 1, result.stdout + result.stderr
    assert f"secret {PIPELINE_KEY} has no value in aimos-staging" in result.stderr
    assert f"gcloud secrets versions add {PIPELINE_KEY} --data-file=" in result.stdout
    assert "gh repo deploy-key add" in result.stdout and "--allow-write" not in result.stdout
    assert not log.exists(), log.read_text(encoding="utf-8")  # nothing submitted


def test_setup_with_a_pipeline_ref_grants_the_key_to_the_build_account_only(
    toolkit: Path, tmp_path: Path
) -> None:
    _set_env(toolkit, "staging", PIPELINE_REF=PIPELINE_SHA)
    out = _run(toolkit, tmp_path, "staging", "setup", "--dry-run", "--sha", SHA).stdout
    assert f"secrets create {PIPELINE_KEY} --replication-policy=user-managed" in out
    grants = [
        line
        for line in out.splitlines()
        if f"secrets add-iam-policy-binding {PIPELINE_KEY} " in line
    ]
    assert len(grants) == 1
    assert "--member=serviceAccount:aimos-build@aimos-staging.iam.gserviceaccount.com" in grants[0]
    assert "--role=roles/secretmanager.secretAccessor" in grants[0]
    assert f"secrets versions add {PIPELINE_KEY} --data-file=" in out
    # no value is written by the script itself
    assert f"| gcloud secrets versions add {PIPELINE_KEY}" not in out


def test_setup_without_a_pipeline_ref_never_touches_the_key(toolkit: Path, tmp_path: Path) -> None:
    for env_name in ("staging", "prod"):
        out = _run(toolkit, tmp_path, env_name, "setup", "--dry-run", "--sha", SHA).stdout
        assert PIPELINE_KEY not in out, env_name


def _cloudbuild(repo_root: Path, name: str) -> tuple[str, dict[str, Any]]:
    text = (repo_root / DEPLOY / name).read_text(encoding="utf-8")
    loaded = yaml.safe_load(text)
    assert isinstance(loaded, dict)
    return text, loaded


def _substitutions(loaded: dict[str, Any]) -> set[str]:
    """Every `${NAME}` Cloud Build substitutes in the config (`$$` is a literal `$`)."""
    flat = yaml.safe_dump(loaded).replace("$$", "")
    return set(re.findall(r"\$\{([A-Z_]+)\}", flat))


def test_stub_cloudbuild_config_has_no_secret(repo_root: Path) -> None:
    text, loaded = _cloudbuild(repo_root, "cloudbuild.yaml")
    assert "availableSecrets" not in loaded and "secretEnv" not in text
    assert "PIPELINE" not in text
    assert _substitutions(loaded) == {"_IMAGE", "_GIT_SHA"}


def test_pipeline_cloudbuild_config_wires_the_key_as_a_buildkit_secret(repo_root: Path) -> None:
    _, loaded = _cloudbuild(repo_root, "cloudbuild-pipeline.yaml")
    # deploy.sh passes exactly these user substitutions (Cloud Build refuses a mismatch)
    assert _substitutions(loaded) == {"_IMAGE", "_GIT_SHA", "_PIPELINE_REF", "PROJECT_ID"}
    (secret,) = loaded["availableSecrets"]["secretManager"]
    assert secret == {
        "versionName": f"projects/${{PROJECT_ID}}/secrets/{PIPELINE_KEY}/versions/latest",
        "env": PIPELINE_KEY,
    }
    (step,) = loaded["steps"]
    assert step["name"] == "gcr.io/cloud-builders/docker" and step["entrypoint"] == "bash"
    assert step["secretEnv"] == [PIPELINE_KEY] and step["env"] == ["DOCKER_BUILDKIT=1"]
    assert loaded["images"] == ["${_IMAGE}"]
    script = step["args"][1]
    assert step["args"][0] == "-c" and script.startswith("set -euo pipefail\n")
    for flag in (
        "--file=apps/api/Dockerfile",
        "--tag=${_IMAGE}",
        "--build-arg=PIPELINE_REF=${_PIPELINE_REF}",
        '--secret=id=mkos_pipeline_key,src="$$key"',
    ):
        assert flag in script, flag
    # the key goes to a temp file in the step container, removed on exit, never echoed
    assert "trap 'rm -f \"$$key\"' EXIT" in script
    assert f'printf \'%s\\n\' "$${PIPELINE_KEY}" >"$$key"' in script
    assert "set -x" not in script and "echo" not in script and "/workspace" not in script
    assert PIPELINE_KEY not in script.split("docker build", 1)[1]


def test_pipeline_cloudbuild_script_renders_to_valid_bash(repo_root: Path, tmp_path: Path) -> None:
    """The step script after Cloud Build's substitution parses as bash and names the Dockerfile
    secret id."""
    _, loaded = _cloudbuild(repo_root, "cloudbuild-pipeline.yaml")
    script = loaded["steps"][0]["args"][1]
    rendered = (
        script.replace("${_IMAGE}", f"asia-south1-docker.pkg.dev/p/aimos/backend:sha-{SHA}")
        .replace("${_GIT_SHA}", SHA)
        .replace("${_PIPELINE_REF}", PIPELINE_SHA)
        .replace("$$", "$")
    )
    assert "${_" not in rendered
    path = tmp_path / "step.sh"
    path.write_text(rendered, encoding="utf-8")
    result = subprocess.run(["bash", "-n", str(path)], capture_output=True, text=True, check=False)
    assert result.returncode == 0, result.stderr
    dockerfile = (repo_root / "apps/api/Dockerfile").read_text(encoding="utf-8")
    assert "--mount=type=secret,id=mkos_pipeline_key," in dockerfile
    assert "--secret=id=mkos_pipeline_key," in rendered


def test_runbook_and_adr_cover_the_pipeline_build(repo_root: Path) -> None:
    runbook = (repo_root / "docs/runbooks/DEPLOY-GCP.md").read_text(encoding="utf-8")
    for needle in ("PIPELINE_REF", PIPELINE_KEY, "cloudbuild-pipeline.yaml", "LLM_GATEWAY"):
        assert needle in runbook, needle
    assert "OPENROUTER_API_KEY" in runbook and "LLM_API_BASE" not in runbook
    adr = (repo_root / "docs/adr/0024-real-pipeline-deploy-build-install.md").read_text(
        encoding="utf-8"
    )
    assert "T104" in adr and PIPELINE_KEY in adr and "LLM_GATEWAY" in adr


# ---- the model key guard: a deploy refuses before the api moves when the worker's key is empty ----

FAKE_GCLOUD_NO_MODEL_KEY = """#!/bin/sh
case " $* " in
  *" --help "*) exit 0 ;;
  *" config get-value account "*) echo "owner@example.test"; exit 0 ;;
  *" config get-value project "*) echo "aimos-staging"; exit 0 ;;
  *" billing projects describe "*) echo "True"; exit 0 ;;
  *"run services describe"*) echo "ERROR: NOT_FOUND" >&2; exit 1 ;;
  *"kms keys describe"*) echo "projects/p/cryptoKeys/k"; exit 0 ;;
  *"iam service-accounts describe"*) echo "sa@p"; exit 0 ;;
  *"services list"*) echo "cloudscheduler.googleapis.com"; exit 0 ;;
  *"secrets versions list $MISSING_KEY "*) [ -n "$HAS_MODEL_KEY" ] && echo "versions/1"; exit 0 ;;
  *"secrets versions list "*) echo "versions/1"; exit 0 ;;
esac
echo "$*" >> "$FAKE_GCLOUD_LOG"
exit 98
"""


def _run_model_key(
    toolkit: Path,
    tmp_path: Path,
    command: str,
    *,
    has_key: bool,
    missing: str = "OPENROUTER_API_KEY",
) -> tuple[subprocess.CompletedProcess[str], Path]:
    """Staging under openrouter, or as committed (direct) when `missing` is a direct key."""
    if missing == "OPENROUTER_API_KEY":
        _openrouter_staging(toolkit)
    elif missing == "DEEPSEEK_API_KEY":
        _set_env(toolkit, "staging", LLM_PROVIDER="deepseek")
    bin_dir = tmp_path / f"bin-model-{command}-{has_key}"
    bin_dir.mkdir()
    (bin_dir / "gcloud").write_text(FAKE_GCLOUD_NO_MODEL_KEY, encoding="utf-8")
    (bin_dir / "gcloud").chmod(0o755)
    log = tmp_path / f"gcloud-model-{command}-{has_key}.log"
    result = subprocess.run(
        ["bash", str(toolkit / "deploy.sh"), "staging", command, "--sha", SHA],
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
        env={
            "PATH": f"{bin_dir}{os.pathsep}{os.environ['PATH']}",
            "HOME": str(tmp_path),
            "TMPDIR": str(tmp_path),
            "FAKE_GCLOUD_LOG": str(log),
            "HAS_MODEL_KEY": "1" if has_key else "",
            "MISSING_KEY": missing,
        },
        cwd=tmp_path,
    )
    return result, log


@pytest.mark.parametrize("command", ["deploy", "release"])
def test_deploy_refuses_without_the_generation_key(
    toolkit: Path, tmp_path: Path, command: str
) -> None:
    """Staging switched to openrouter with the worker on: a project whose `setup` predates
    OPENROUTER_API_KEY stops before the build and before the api moves, naming the secret and
    the fix."""
    result, log = _run_model_key(toolkit, tmp_path, command, has_key=False)
    assert result.returncode == 1, result.stdout + result.stderr
    assert "secret OPENROUTER_API_KEY has no value in aimos-staging" in result.stderr
    assert "deploy.sh staging setup first" in result.stderr
    assert not log.exists(), log.read_text(encoding="utf-8")  # nothing built or deployed


@pytest.mark.parametrize("missing", ["OPENAI_API_KEY", "DEEPSEEK_API_KEY"])
def test_direct_deploy_refuses_without_its_model_key(
    toolkit: Path, tmp_path: Path, missing: str
) -> None:
    """Under direct with the worker on, an empty OpenAI key (or DeepSeek's, when it generates)
    stops the deploy before anything moves."""
    result, log = _run_model_key(toolkit, tmp_path, "deploy", has_key=False, missing=missing)
    assert result.returncode == 1, result.stdout + result.stderr
    assert f"secret {missing} has no value in aimos-staging" in result.stderr
    assert not log.exists(), log.read_text(encoding="utf-8")


def test_model_key_guard_passes_with_the_generation_key(toolkit: Path, tmp_path: Path) -> None:
    result, _ = _run_model_key(toolkit, tmp_path, "deploy", has_key=True)
    assert "deploy: model key guard: OK (OPENROUTER_API_KEY)" in result.stdout, result.stderr


def test_dry_run_deploy_reports_the_model_key_guard(toolkit: Path, tmp_path: Path) -> None:
    out = _run(toolkit, tmp_path, "staging", "deploy", "--dry-run", "--sha", SHA).stdout
    lines = out.splitlines()
    guard = lines.index("deploy: model key guard: skipped (dry run)")
    assert lines.index("deploy: google guard: sign-in with Google is off") < guard
    assert guard < next(i for i, x in enumerate(lines) if "gcloud run deploy aimos-api" in x)
    # prod keeps the worker off, so its deploy never needs the key
    out = _run(toolkit, tmp_path, "prod", "deploy", "--dry-run", "--sha", SHA).stdout
    assert (
        "deploy: model key guard: not needed (WORKER_ENABLED=false, LLM_GATEWAY=openrouter)" in out
    )


def test_release_runs_the_model_key_guard_before_building(repo_root: Path) -> None:
    script = (repo_root / DEPLOY / "deploy.sh").read_text(encoding="utf-8")
    for name in ("cmd_release() {", "cmd_deploy() {"):
        body = script[script.index(name) :]
        body = body[: body.index("\n}\n")]
        assert "model_key_guard" in body, name
    release = script[script.index("cmd_release() {") :]
    release = release[: release.index("\n}\n")]
    assert release.index("model_key_guard") < release.index("cmd_build")
    deploy = script[script.index("cmd_deploy() {") :]
    deploy = deploy[: deploy.index("\n}\n")]
    assert deploy.index("model_key_guard") < deploy.index("deploy_api")


# ---- DW2: the PTD job (Amazon product type definitions in prod) ----


def _run_fail(toolkit: Path, tmp_path: Path, *args: str) -> subprocess.CompletedProcess[str]:
    result = _run(toolkit, tmp_path, *args)
    assert result.returncode == 1, result.stdout + result.stderr
    return result


PTD_SECRET_NAMES = ["ALEMBIC_DATABASE_URL", "AMAZON_CLIENT_SECRET", "AMAZON_PLATFORM_REFRESH_TOKEN"]


def _ptd_deploy(out: str) -> str:
    return next(line for line in out.splitlines() if "run jobs deploy aimos-ptd" in line)


def _set_env_vars(command_line: str) -> dict[str, str]:
    match = re.search(r"--set-env-vars=\S*\^\|\^(\S+)", command_line.replace("\\", ""))
    assert match is not None, command_line
    return dict(pair.split("=", 1) for pair in match.group(1).split("|"))


def test_templates_refresh_runs_its_own_job_with_the_amazon_settings(
    toolkit: Path, tmp_path: Path, clean_env: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _amazon_on(toolkit, "prod")
    _set_env(toolkit, "prod", AMAZON_USE_SANDBOX="false")
    out = _run(
        toolkit, tmp_path, "prod", "templates", "refresh", "--product-type", "KURTA",
        "--staff-email", "s@b.test", "--reason", "first-load", "--dry-run", "--sha", SHA,
    ).stdout  # fmt: skip
    job = _ptd_deploy(out)
    # only this job mounts the platform token, next to the LWA secret and the migrator URL
    assert _secret_names(job) == PTD_SECRET_NAMES
    # its own identity: secret access is per identity, so the shared ops one never gets the token
    assert "--service-account=aimos-ptd@" in job
    env = _set_env_vars(job)
    assert env["APP_ROLE"] == "shell" and env["APP_ENV"] == "production"
    assert env["AMAZON_APP_ID"] == AMAZON_APP and env["AMAZON_CLIENT_ID"] == AMAZON_CLIENT
    assert env["AMAZON_USE_SANDBOX"] == "false"
    assert env["AMAZON_SPAPI_ENDPOINT"] == "https://sellingpartnerapi-eu.amazon.com"
    assert env["AMAZON_OAUTH_REDIRECT_URI"] == f"{API_URL}/api/v1/marketplaces/amazon/callback"
    args = job.replace("\\", "")
    assert (
        "--args=^|^-m|app.cli|templates|refresh|--product-type=KURTA|--staff-email=s@b.test"
        "|--reason=first-load" in args
    )
    # the PTD identity reads its three secrets; no other identity gets the platform token
    for name in PTD_SECRET_NAMES:
        assert any(
            f"secrets add-iam-policy-binding {name} " in line and "aimos-ptd@" in line
            for line in out.splitlines()
        ), name
    token_grants = [
        line
        for line in out.splitlines()
        if "secrets add-iam-policy-binding AMAZON_PLATFORM_REFRESH_TOKEN " in line
    ]
    assert token_grants and all("aimos-ptd@" in line for line in token_grants)
    # ADR-0033: the platform-token identity never decrypts tenant tokens or reads DATABASE_URL
    assert not _kms_bindings(out, "oauth-token-key")
    assert not any(
        "secrets add-iam-policy-binding DATABASE_URL " in line for line in out.splitlines()
    )
    assert "aimos-ptd-tenant" not in out
    assert "roles/cloudsql.client" in out
    assert "gcloud run jobs execute aimos-ptd" in out
    # the job's settings boot as the shell role in production
    for key, value in env.items():
        monkeypatch.setenv(key, value)
    monkeypatch.setenv("ALEMBIC_DATABASE_URL", SECRET_VALUES["DATABASE_URL"])
    monkeypatch.setenv("AMAZON_CLIENT_SECRET", SECRET_VALUES["AMAZON_CLIENT_SECRET"])
    monkeypatch.setenv("AMAZON_PLATFORM_REFRESH_TOKEN", "test-only-platform-refresh-" + "9" * 8)
    from app.core.config import get_settings

    get_settings.cache_clear()
    settings = get_settings()
    from app.cli import _missing_ptd_setting

    assert _missing_ptd_setting(settings) is None


def test_templates_promote_flattens_its_flags(toolkit: Path, tmp_path: Path) -> None:
    _amazon_on(toolkit, "prod")
    out = _run(
        toolkit, tmp_path, "prod", "templates", "promote-definition", "--product-type", "KURTA",
        "--version", "U1a2", "--digest", "abcd12", "--staff-email", "s@b.test", "--reason", "ok",
        "--dry-run", "--sha", SHA,
    ).stdout  # fmt: skip
    args = _ptd_deploy(out).replace("\\", "")
    assert (
        "|templates|promote-definition|--product-type=KURTA|--version=U1a2|--digest=abcd12"
        "|--staff-email=s@b.test|--reason=ok" in args
    )


def test_templates_refuses_when_the_amazon_app_is_off(toolkit: Path, tmp_path: Path) -> None:
    result = _run_fail(
        toolkit, tmp_path, "staging", "templates", "refresh", "--product-type", "KURTA",
        "--staff-email", "s@b.test", "--reason", "x", "--dry-run", "--sha", SHA,
    )  # fmt: skip
    assert "templates needs the Amazon app" in result.stderr
    assert "aimos-ptd" not in result.stdout


@pytest.mark.parametrize("action", ["load", "drop"])
def test_templates_refuses_other_actions(toolkit: Path, tmp_path: Path, action: str) -> None:
    _amazon_on(toolkit, "prod")
    result = _run_fail(toolkit, tmp_path, "prod", "templates", action, "--dry-run", "--sha", SHA)
    assert f"unknown templates action '{action}'" in result.stderr


def test_templates_refuses_a_separator_in_an_argument(toolkit: Path, tmp_path: Path) -> None:
    _amazon_on(toolkit, "prod")
    result = _run_fail(
        toolkit, tmp_path, "prod", "templates", "refresh", "--product-type", "KURTA",
        "--staff-email", "s@b.test", "--reason", "a|b", "--dry-run", "--sha", SHA,
    )  # fmt: skip
    assert "may not contain '|'" in result.stderr


def test_templates_keeps_a_comma_in_a_reason(toolkit: Path, tmp_path: Path) -> None:
    _amazon_on(toolkit, "prod")
    out = _run(
        toolkit, tmp_path, "prod", "templates", "refresh", "--product-type", "KURTA",
        "--staff-email", "s@b.test", "--reason", "first load, KURTA", "--dry-run", "--sha", SHA,
    ).stdout  # fmt: skip
    assert "|--reason=first load, KURTA" in _ptd_deploy(out).replace("\\", "")


def test_templates_refresh_keeps_the_stage_flag(toolkit: Path, tmp_path: Path) -> None:
    _amazon_on(toolkit, "prod")
    flags = ("--product-type", "SHIRT", "--staff-email", "s@b.test", "--reason", "r", "--stage")
    for extra, job in (((), "aimos-ptd "), (("--via-tenant", "test"), "aimos-ptd-tenant ")):
        out = _run(
            toolkit, tmp_path, "prod", "templates", "refresh", *flags, *extra,
            "--dry-run", "--sha", SHA,
        ).stdout  # fmt: skip
        line = next(x for x in out.splitlines() if f"run jobs deploy {job}" in x)
        assert re.search(r"\|--reason=r\|--stage(\||\s|')", line.replace("\\", "")), line


# ---- W3C-31: the read-only reports on stored definitions ----


@pytest.mark.parametrize(
    ("args", "cli"),
    [
        (
            ("align", "--product-type", "SHIRT", "--version=U1a2", "--digest", "abcd12"),
            "align|--product-type=SHIRT|--version=U1a2|--digest=abcd12",
        ),
        (("check", "--list-browse-nodes"), "check|--list-browse-nodes"),
        (
            ("check", "--product-type=SHIRT", "--version", "U1a2", "--digest=abcd12"),
            "check|--product-type=SHIRT|--version=U1a2|--digest=abcd12",
        ),
        (
            ("diff", "--product-type", "KURTA", "--requirements", "LISTING"),
            "diff|--product-type=KURTA|--requirements=LISTING",
        ),
    ],
)
def test_templates_reads_mount_the_app_url_only(
    toolkit: Path,
    tmp_path: Path,
    clean_env: Path,
    monkeypatch: pytest.MonkeyPatch,
    args: tuple[str, ...],
    cli: str,
) -> None:
    # the Amazon app is off in the copy: nothing is sent to Amazon, so it is not needed
    out = _run(toolkit, tmp_path, "prod", "templates", *args, "--dry-run", "--sha", SHA).stdout
    (job,) = [line for line in out.splitlines() if "run jobs deploy " in line]
    assert "run jobs deploy aimos-ptd-read " in job and "--max-retries=0" in job
    assert "--service-account=aimos-ptd-read@" in job
    assert _secret_names(job) == ["DATABASE_URL"]
    assert f"--args=^|^-m|app.cli|templates|{cli} " in job.replace("\\", "")
    # the whole run grants its own identity that one secret and the Cloud SQL client role
    grants = [line for line in out.splitlines() if "add-iam-policy-binding" in line]
    assert all("aimos-ptd-read@" in line for line in grants)
    assert _secret_grants(out, "aimos-ptd-read") == {"DATABASE_URL"}
    assert re.findall(r"--role=(\S+)", "\n".join(grants)) == [
        "roles/cloudsql.client",
        "roles/secretmanager.secretAccessor",
    ]
    for name in ("AMAZON_", "ALEMBIC_DATABASE_URL", "KMS"):
        assert name not in out, name
    # those settings are enough to boot, and hold no way to write
    match = re.search(r"--set-env-vars=(\S+)", job.replace("\\", ""))
    assert match is not None
    env = dict(pair.split("=", 1) for pair in match.group(1).split(","))
    assert env == {"APP_ENV": "production", "APP_ROLE": "shell", "LOG_FORMAT": "json"}
    for key, value in env.items():
        monkeypatch.setenv(key, value)
    monkeypatch.setenv("DATABASE_URL", SECRET_VALUES["DATABASE_URL"])
    from app.cli import build_parser
    from app.core.config import get_settings

    get_settings.cache_clear()
    try:
        settings = get_settings()
        assert settings.database_url and settings.alembic_database_url is None
    finally:
        get_settings.cache_clear()
    build_parser().parse_args(["templates", *cli.split("|")])


@pytest.mark.parametrize(
    ("args", "problem"),
    [
        (("align",), "needs --product-type"),
        (("diff",), "needs --product-type"),
        (("align", "--product-type", "SHIRT", "--from-file", "x"), "unknown flag --from-file"),
        (("align", "--product-type", "SHIRT", "--via-tenant", "test"), "unknown flag --via-tenant"),
        (("diff", "--product-type", "SHIRT", "--version", "U1"), "unknown flag --version"),
        (("diff", "--list-browse-nodes"), "unknown flag --list-browse-nodes"),
        (("align", "--product-type", "A|B"), "needs a value without '|'"),
        (("align", "--product-type"), "usage: templates align"),
    ],
)
def test_templates_reads_refuse_bad_flags(
    toolkit: Path, tmp_path: Path, args: tuple[str, ...], problem: str
) -> None:
    result = _run_fail(toolkit, tmp_path, "prod", "templates", *args, "--dry-run", "--sha", SHA)
    assert problem in result.stderr
    assert "aimos-ptd-read" not in result.stdout


# ---- the staff CLI's read-only reports, in the same job (W3C-39) ----


def _assert_read_only_job(out: str, cli: str) -> None:
    """One `aimos-ptd-read` job runs `cli` and can read the app URL, and nothing else."""
    (job,) = [line for line in out.splitlines() if "run jobs deploy " in line]
    assert "run jobs deploy aimos-ptd-read " in job and "--max-retries=0" in job
    assert "--service-account=aimos-ptd-read@" in job
    assert _secret_names(job) == ["DATABASE_URL"]
    assert _secret_grants(out, "aimos-ptd-read") == {"DATABASE_URL"}
    grants = [line for line in out.splitlines() if "add-iam-policy-binding" in line]
    assert all("aimos-ptd-read@" in line for line in grants)
    assert re.findall(r"--role=(\S+)", "\n".join(grants)) == [
        "roles/cloudsql.client",
        "roles/secretmanager.secretAccessor",
    ]
    for name in ("AMAZON_", "ALEMBIC_DATABASE_URL", "KMS"):
        assert name not in out, name
    plain = job.replace("\\", "")
    assert "--set-env-vars=APP_ENV=production,APP_ROLE=shell,LOG_FORMAT=json " in plain
    assert f"--args=^|^-m|app.cli|{cli} " in plain
    from app.cli import build_parser

    build_parser().parse_args(cli.split("|"))


@pytest.mark.parametrize(
    ("args", "cli"),
    [
        (("categories", "requests"), "categories|requests"),
        (("categories", "requests", "--since", "7"), "categories|requests|--since=7"),
        (("categories", "requests", "--since=365"), "categories|requests|--since=365"),
        (("ops", "v2-reads"), "ops|v2-reads"),
        (("ops", "v2-reads", "--days", "60"), "ops|v2-reads|--days=60"),
        (("ops", "fix-checks", "--days=30"), "ops|fix-checks|--days=30"),
        (
            ("ops", "cost-report", "--from", "2026-12-01", "--to=2026-12-23"),
            "ops|cost-report|--from=2026-12-01|--to=2026-12-23",
        ),
        # N10: what staff look for on a bad day
        (("ops", "failed-jobs"), "ops|failed-jobs"),
        (("ops", "failed-jobs", "--days", "1"), "ops|failed-jobs|--days=1"),
        (("ops", "unknown-codes"), "ops|unknown-codes"),
    ],
)
def test_read_only_reports_mount_the_app_url_only(
    toolkit: Path, tmp_path: Path, clean_env: Path, args: tuple[str, ...], cli: str
) -> None:
    out = _run(toolkit, tmp_path, "prod", *args, "--dry-run", "--sha", SHA).stdout
    _assert_read_only_job(out, cli)


@pytest.mark.parametrize(
    ("args", "problem"),
    [
        (("categories",), "usage: categories requests"),
        (("categories", "delete"), "usage: categories requests"),
        (("categories", "requests", "7"), "unexpected argument"),
        (("categories", "requests", "--since"), "--since needs a value"),
        (("categories", "requests", "--since="), "--since must be 1..365"),
        (("categories", "requests", "--since", "0"), "--since must be 1..365"),
        (("categories", "requests", "--since", "366"), "--since must be 1..365"),
        (("categories", "requests", "--since", "7|x"), "--since must be 1..365"),
        (("categories", "requests", "--since=7", "--since=8"), "--since is given twice"),
        (("categories", "requests", "--tenant", "x"), "unknown flag --tenant"),
        (("ops",), "usage: ops v2-reads"),
        # only the reports: the staff commands that name a brand have their own jobs
        (("ops", "health-export"), "usage: ops v2-reads"),
        (("ops", "amazon-check"), "usage: ops v2-reads"),
        (("ops", "v2-reads", "--days", "0"), "--days must be 1..365"),
        (("ops", "fix-checks", "--since", "7"), "unknown flag --since"),
        (("ops", "cost-report"), "needs --from and --to"),
        (("ops", "cost-report", "--from", "2026-12-01"), "needs --from and --to"),
        (("ops", "cost-report", "--from", "1 Dec", "--to", "2026-12-23"), "--from must be a"),
        (("ops", "cost-report", "--days", "7"), "unknown flag --days"),
        (("ops", "failed-jobs", "--days", "0"), "--days must be 1..365"),
        (("ops", "failed-jobs", "--tenant", "x"), "unknown flag --tenant"),
        (("ops", "unknown-codes", "--days", "7"), "unknown flag --days"),
        # a report only: the tool never starts a job again
        (("ops", "requeue"), "usage: ops v2-reads"),
    ],
)
def test_read_only_reports_refuse_bad_flags(
    toolkit: Path, tmp_path: Path, args: tuple[str, ...], problem: str
) -> None:
    result = _run_fail(toolkit, tmp_path, "prod", *args, "--dry-run", "--sha", SHA)
    assert problem in result.stderr
    assert "aimos-ptd-read" not in result.stdout


def test_the_incident_guide_never_sends_staff_to_requeue_a_send(repo_root: Path) -> None:
    """N10: the requeue command refuses every send (`on_publish_requeue`), so the guide names the
    seller's button, and the two reports by the command that runs them."""
    text = (repo_root / "docs/runbooks/INCIDENTS.md").read_text(encoding="utf-8")
    part = text.split("### Failed jobs and sends (`job_dead_lettered`)")[1].split("\n### ")[0]
    words = " ".join(part.split())
    assert "presses **Send again**" in words
    assert "never requeue a send" in words and "wait, then requeue. Code bug" not in words
    assert "deploy.sh prod ops failed-jobs" in words
    assert "deploy.sh prod ops unknown-codes" in words
    assert "deploy.sh` has no subcommand for them yet" not in text
    deploy = (repo_root / "docs/runbooks/DEPLOY-GCP.md").read_text(encoding="utf-8")
    assert "`ops failed-jobs [--days N]`" in deploy and "`ops unknown-codes`" in deploy


# ---- ADR-0033: the PTD fetch through an allow-listed tenant's connection ----


def _ptd_tenant_deploy(out: str) -> str:
    return next(line for line in out.splitlines() if "run jobs deploy aimos-ptd-tenant" in line)


def _via(
    toolkit: Path, tmp_path: Path, env_name: str, *extra: str
) -> subprocess.CompletedProcess[str]:
    return _run(
        toolkit, tmp_path, env_name, "templates", "refresh", "--product-type", "SHIRT",
        "--staff-email", "s@b.test", "--reason", "beta style", *extra, "--dry-run", "--sha", SHA,
    )  # fmt: skip


def test_prod_env_allow_lists_only_the_owner_brand(repo_root: Path) -> None:
    for name, expected in (("prod", "test"), ("staging", "")):
        text = (repo_root / DEPLOY / f"{name}.env").read_text(encoding="utf-8")
        values = dict(re.findall(r"^([A-Z_]+)=(.*)$", text, re.MULTILINE))
        assert values["AMAZON_PTD_TENANT_SLUGS"] == expected, name


def test_templates_via_tenant_runs_without_the_platform_token(
    toolkit: Path, tmp_path: Path, clean_env: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _amazon_on(toolkit, "prod")
    _set_env(toolkit, "prod", AMAZON_USE_SANDBOX="false")
    out = _via(toolkit, tmp_path, "prod", "--via-tenant", "test").stdout
    job = _ptd_tenant_deploy(out)
    # what reading the tenant connection needs, plus the migrator URL; never the platform token
    assert _secret_names(job) == ["DATABASE_URL", "ALEMBIC_DATABASE_URL", "AMAZON_CLIENT_SECRET"]
    assert "AMAZON_PLATFORM_REFRESH_TOKEN" not in out
    assert "run jobs deploy aimos-ptd " not in out
    assert "--service-account=aimos-ptd-tenant@" in job and "--max-retries=0" in job
    # its own identity: the platform-token identity aimos-ptd is never bound, deployed or granted
    assert not [line for line in out.splitlines() if "aimos-ptd@" in line]
    args = job.replace("\\", "")
    assert (
        "--args=^|^-m|app.cli|templates|refresh|--product-type=SHIRT|--staff-email=s@b.test"
        "|--reason=beta style|--via-tenant=test" in args
    )
    # the via-tenant identity may decrypt (never encrypt) with the token key, and reads its
    # secrets; never the platform token
    (kms,) = _kms_bindings(out, "oauth-token-key")
    assert "aimos-ptd-tenant@" in kms and "--role=roles/cloudkms.cryptoKeyDecrypter " in kms
    for name in ("ALEMBIC_DATABASE_URL", "DATABASE_URL", "AMAZON_CLIENT_SECRET"):
        assert any(
            f"secrets add-iam-policy-binding {name} " in line and "aimos-ptd-tenant@" in line
            for line in out.splitlines()
        ), name
    assert "gcloud run jobs execute aimos-ptd-tenant" in out
    loaded = yaml.safe_load(_blocks(out, "ptd-tenant env file")[0])
    env = {str(k): str(v) for k, v in loaded.items()}
    assert env["APP_ROLE"] == "shell" and env["APP_ENV"] == "production"
    assert env["AMAZON_PTD_TENANT_SLUGS"] == "test"
    assert env["AMAZON_APP_ID"] == AMAZON_APP and env["AMAZON_CLIENT_ID"] == AMAZON_CLIENT
    assert env["AMAZON_SPAPI_ENDPOINT"] == "https://sellingpartnerapi-eu.amazon.com"
    assert env["KMS_KEY_URI"].endswith("/cryptoKeys/oauth-token-key")
    # the job's settings boot as the shell role in production with the allow-list and the app
    for key, value in env.items():
        monkeypatch.setenv(key, value)
    monkeypatch.setenv("DATABASE_URL", SECRET_VALUES["DATABASE_URL"])
    monkeypatch.setenv("ALEMBIC_DATABASE_URL", SECRET_VALUES["DATABASE_URL"])
    monkeypatch.setenv("AMAZON_CLIENT_SECRET", SECRET_VALUES["AMAZON_CLIENT_SECRET"])
    from app.core.config import get_settings, ptd_tenant_slugs
    from app.workers.ptd_tenant import missing_setting

    get_settings.cache_clear()
    try:
        settings = get_settings()
        assert missing_setting(settings) is None and settings.alembic_database_url
        assert settings.amazon_platform_refresh_token is None
        assert ptd_tenant_slugs(settings.amazon_ptd_tenant_slugs) == {"test"}
    finally:
        get_settings.cache_clear()


def test_templates_via_tenant_takes_the_equals_form(toolkit: Path, tmp_path: Path) -> None:
    _amazon_on(toolkit, "prod")
    out = _via(toolkit, tmp_path, "prod", "--via-tenant=test").stdout
    assert "|--via-tenant=test" in _ptd_tenant_deploy(out).replace("\\", "")


def test_templates_via_tenant_refuses_a_slug_off_the_allow_list(
    toolkit: Path, tmp_path: Path
) -> None:
    _amazon_on(toolkit, "prod")
    result = _via(toolkit, tmp_path, "prod", "--via-tenant", "acme")
    assert result.returncode == 1, result.stdout + result.stderr
    assert "tenant acme is not on AMAZON_PTD_TENANT_SLUGS" in result.stderr
    assert "aimos-ptd" not in result.stdout


def test_templates_via_tenant_refuses_everything_when_the_list_is_blank(
    toolkit: Path, tmp_path: Path
) -> None:
    _amazon_on(toolkit, "staging")
    result = _via(toolkit, tmp_path, "staging", "--via-tenant", "test")
    assert result.returncode == 1, result.stdout + result.stderr
    assert "not on AMAZON_PTD_TENANT_SLUGS" in result.stderr
    assert "run jobs deploy" not in result.stdout


def test_templates_via_tenant_is_refresh_only(toolkit: Path, tmp_path: Path) -> None:
    _amazon_on(toolkit, "prod")
    result = _run_fail(
        toolkit, tmp_path, "prod", "templates", "promote-definition", "--product-type", "SHIRT",
        "--version", "U1", "--staff-email", "s@b.test", "--reason", "x", "--via-tenant", "test",
        "--dry-run", "--sha", SHA,
    )  # fmt: skip
    assert "--via-tenant works with refresh only" in result.stderr


def test_templates_refuses_a_bad_tenant_allow_list(toolkit: Path, tmp_path: Path) -> None:
    _amazon_on(toolkit, "prod")
    _set_env(toolkit, "prod", AMAZON_PTD_TENANT_SLUGS="test,Acme")
    result = _via(toolkit, tmp_path, "prod", "--via-tenant", "test")
    assert result.returncode == 1
    assert "AMAZON_PTD_TENANT_SLUGS must be comma separated tenant slugs" in result.stderr


# ---- the read-only Amazon connection check (app.workers.amazon_check) ----


def _check_deploy(out: str) -> str:
    return next(line for line in out.splitlines() if "run jobs deploy aimos-amazon-check" in line)


def test_amazon_check_runs_as_the_worker_with_two_secrets(
    toolkit: Path, tmp_path: Path, clean_env: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _amazon_on(toolkit, "prod")
    _set_env(toolkit, "prod", AMAZON_USE_SANDBOX="false")
    out = _run(
        toolkit, tmp_path, "prod", "amazon-check", "--slug", "acme", "--staff-email", "s@b.test",
        "--ean", "8901234567890", "--dry-run", "--sha", SHA,
    ).stdout  # fmt: skip
    job = _check_deploy(out)
    # the worker identity already opens tenant tokens; the job mounts only what the check reads
    assert "--service-account=aimos-worker@" in job
    assert _secret_names(job) == ["DATABASE_URL", "AMAZON_CLIENT_SECRET"]
    assert "--max-retries=0" in job
    args = job.replace("\\", "")
    assert (
        "--args=^|^-m|app.cli|ops|amazon-check|--tenant-slug=acme|--staff-email=s@b.test"
        "|--ean=8901234567890" in args
    )
    assert "gcloud run jobs execute aimos-amazon-check" in out
    loaded = yaml.safe_load(_blocks(out, "amazon-check env file")[0])
    env = {str(k): str(v) for k, v in loaded.items()}
    assert env["APP_ROLE"] == "shell" and env["APP_ENV"] == "production"
    assert env["AMAZON_APP_ID"] == AMAZON_APP and env["AMAZON_CLIENT_ID"] == AMAZON_CLIENT
    assert env["AMAZON_USE_SANDBOX"] == "false"
    assert env["AMAZON_SPAPI_ENDPOINT"] == "https://sellingpartnerapi-eu.amazon.com"
    assert env["KMS_KEY_URI"].endswith("/cryptoKeys/oauth-token-key")
    # the job's settings boot as the shell role in production, with the Amazon app configured
    for key, value in env.items():
        monkeypatch.setenv(key, value)
    monkeypatch.setenv("DATABASE_URL", SECRET_VALUES["DATABASE_URL"])
    monkeypatch.setenv("AMAZON_CLIENT_SECRET", SECRET_VALUES["AMAZON_CLIENT_SECRET"])
    from app.adapters.oauth import get_oauth_client
    from app.core.config import get_settings

    get_settings.cache_clear()
    try:
        assert get_oauth_client("amazon", get_settings()) is not None
    finally:
        get_settings.cache_clear()


def test_amazon_check_finds_the_tenant_by_seller_id(toolkit: Path, tmp_path: Path) -> None:
    _amazon_on(toolkit, "prod")
    out = _run(
        toolkit, tmp_path, "prod", "amazon-check", "--seller-id", "A1CHECKSELLER9",
        "--staff-email", "s@b.test", "--dry-run", "--sha", SHA,
    ).stdout  # fmt: skip
    args = _check_deploy(out).replace("\\", "")
    assert (
        "--args=^|^-m|app.cli|ops|amazon-check|--seller-id=A1CHECKSELLER9|--staff-email=s@b.test"
        in args
    )
    assert "--tenant-slug" not in args


def test_amazon_check_refuses_when_the_amazon_app_is_off(toolkit: Path, tmp_path: Path) -> None:
    result = _run_fail(
        toolkit, tmp_path, "staging", "amazon-check", "--slug", "acme", "--staff-email",
        "s@b.test", "--dry-run", "--sha", SHA,
    )  # fmt: skip
    assert "amazon-check needs the Amazon app" in result.stderr
    assert "aimos-amazon-check" not in result.stdout


@pytest.mark.parametrize(
    "args",
    [
        ("--slug", "acme"),
        ("--staff-email", "s@b.test"),
        ("--slug", "acme", "--staff-email", "s@b.test", "--reason", "x"),
        ("--slug", "a|b", "--staff-email", "s@b.test"),
        ("--slug",),
        ("--seller-id", "A1CHECKSELLER9"),
        ("--slug", "acme", "--seller-id", "A1CHECKSELLER9", "--staff-email", "s@b.test"),
    ],
)
def test_amazon_check_refuses_bad_flags(
    toolkit: Path, tmp_path: Path, args: tuple[str, ...]
) -> None:
    _amazon_on(toolkit, "prod")
    result = _run_fail(toolkit, tmp_path, "prod", "amazon-check", *args, "--dry-run", "--sha", SHA)
    assert "amazon-check" in result.stderr
    assert "run jobs deploy" not in result.stdout


# ---- the owner's one-off Amazon dry run (app.workers.amazon_preview, 2026-11-12) ----

LISTING_ID = "0b7e6c1a-2f3d-4c5b-9a8e-7d6c5b4a3f21"
PREVIEW_SWITCHES = (
    "AMAZON_VALIDATION_PREVIEW_ENABLED",
    "AMAZON_CATALOG_PRECHECK_ENABLED",
    "AMAZON_PREVIEW_ONEOFF",
)


def _preview_deploy(out: str) -> str:
    return next(line for line in out.splitlines() if "run jobs deploy aimos-amazon-preview" in line)


def _preview(toolkit: Path, tmp_path: Path, *extra: str) -> str:
    _amazon_on(toolkit, "prod")
    _set_env(toolkit, "prod", AMAZON_USE_SANDBOX="false")
    return _run(
        toolkit, tmp_path, "prod", "amazon-preview", "--slug", "acme", "--listing-id", LISTING_ID,
        "--staff-email", "s@b.test", *extra, "--dry-run", "--sha", SHA,
    ).stdout  # fmt: skip


def test_amazon_preview_runs_once_as_the_worker_then_the_job_is_deleted(
    toolkit: Path, tmp_path: Path, clean_env: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    out = _preview(toolkit, tmp_path)
    job = _preview_deploy(out)
    assert "--service-account=aimos-worker@" in job
    assert _secret_names(job) == ["DATABASE_URL", "AMAZON_CLIENT_SECRET"]
    assert "--max-retries=0" in job and "--tasks=1" in job
    assert (
        "--args=^|^-m|app.cli|ops|amazon-preview|--tenant-slug=acme"
        f"|--listing-id={LISTING_ID}|--staff-email=s@b.test" in job.replace("\\", "")
    )
    assert "--precheck" not in job
    lines = out.splitlines()
    deploy = lines.index(next(x for x in lines if "run jobs deploy aimos-amazon-preview" in x))
    execute = lines.index(next(x for x in lines if "run jobs execute aimos-amazon-preview" in x))
    delete = lines.index(next(x for x in lines if "run jobs delete aimos-amazon-preview" in x))
    assert deploy < execute < delete
    (block,) = _blocks(out, "amazon-preview env file")
    assert block.count("AMAZON_PUBLISH_ENABLED:") == 1
    env = {str(k): str(v) for k, v in yaml.safe_load(block).items()}
    assert env["APP_ROLE"] == "shell" and env["APP_ENV"] == "production"
    assert env["AMAZON_PUBLISH_ENABLED"] == "true"
    assert env["AMAZON_VALIDATION_PREVIEW_ENABLED"] == "true"
    assert env["AMAZON_CATALOG_PRECHECK_ENABLED"] == "false"
    assert env["AMAZON_PREVIEW_ONEOFF"] == "1"
    # the job boots as the shell role in production and passes the one-off's settings guard
    for key, value in env.items():
        monkeypatch.setenv(key, value)
    monkeypatch.setenv("DATABASE_URL", SECRET_VALUES["DATABASE_URL"])
    monkeypatch.setenv("AMAZON_CLIENT_SECRET", SECRET_VALUES["AMAZON_CLIENT_SECRET"])
    from app.core.config import get_settings
    from app.workers.amazon_preview import settings_refusal

    get_settings.cache_clear()
    try:
        assert settings_refusal(get_settings(), precheck=False) is None
        assert settings_refusal(get_settings(), precheck=True) is not None
    finally:
        get_settings.cache_clear()


def test_amazon_preview_reads_only_this_runs_log(toolkit: Path, tmp_path: Path) -> None:
    _amazon_on(toolkit, "prod")
    _set_env(toolkit, "prod", AMAZON_USE_SANDBOX="false")
    result = _run(
        toolkit, tmp_path, "prod", "amazon-preview", "--slug", "acme", "--listing-id", LISTING_ID,
        "--staff-email", "s@b.test", "--dry-run", "--sha", SHA,
    )  # fmt: skip
    read = next(
        line for line in result.stderr.splitlines() if "logging read" in line and "amazon" in line
    )
    # an earlier run's verdict or STOP is never printed as this run's
    assert re.search(r"timestamp>=.?\\?\"?\d{4}-\d\d-\d\dT", read.replace("\\", "")), read


def test_amazon_preview_deletes_its_job_on_any_exit_after_creating_it(
    toolkit: Path, tmp_path: Path
) -> None:
    """A failure after the job (AMAZON_PUBLISH_ENABLED=true in its env) is created still deletes it:
    here `date` fails right after the deploy, before the execute."""
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir(exist_ok=True)
    fake_date = bin_dir / "date"
    fake_date.write_text(
        '#!/usr/bin/env bash\ncase "$*" in *"%Y-%m-%dT%H:%M:%SZ"*) exit 1 ;; esac\n'
        'exec /bin/date "$@"\n',
        encoding="utf-8",
    )
    fake_date.chmod(0o755)
    _amazon_on(toolkit, "prod")
    _set_env(toolkit, "prod", AMAZON_USE_SANDBOX="false")
    result = _run_fail(
        toolkit, tmp_path, "prod", "amazon-preview", "--slug", "acme", "--listing-id", LISTING_ID,
        "--staff-email", "s@b.test", "--dry-run", "--sha", SHA,
    )  # fmt: skip
    lines = result.stdout.splitlines()
    deploy = lines.index(next(x for x in lines if "run jobs deploy aimos-amazon-preview" in x))
    delete = lines.index(next(x for x in lines if "run jobs delete aimos-amazon-preview" in x))
    assert deploy < delete
    assert not any("run jobs execute aimos-amazon-preview" in x for x in lines)
    assert "interrupted; deleting aimos-amazon-preview" in result.stdout + result.stderr


def test_amazon_preview_deletes_its_job_once_on_success(toolkit: Path, tmp_path: Path) -> None:
    out = _preview(toolkit, tmp_path)
    assert sum("run jobs delete aimos-amazon-preview" in x for x in out.splitlines()) == 1
    assert "interrupted" not in out


def test_amazon_preview_precheck_turns_on_the_catalog_check_for_the_job_only(
    toolkit: Path, tmp_path: Path
) -> None:
    out = _preview(toolkit, tmp_path, "--precheck")
    assert _preview_deploy(out).replace("\\", "").count("|--precheck") == 1
    env = yaml.safe_load(_blocks(out, "amazon-preview env file")[0])
    assert str(env["AMAZON_CATALOG_PRECHECK_ENABLED"]) == "true"


@pytest.mark.parametrize("env_name", ["staging", "prod"])
def test_the_api_and_the_worker_never_get_the_preview_switches(
    toolkit: Path, tmp_path: Path, repo_root: Path, env_name: str
) -> None:
    out = _run(
        toolkit, tmp_path, env_name, "deploy", "--dry-run", "--sha", SHA, worker_deploy=True
    ).stdout
    blocks = _blocks(out, "env file")
    assert blocks
    for block in blocks:
        env = yaml.safe_load(block)
        for name in PREVIEW_SWITCHES:
            assert name not in env, name
    prod = (repo_root / DEPLOY / "prod.env").read_text(encoding="utf-8")
    assert re.search(r"^AMAZON_PUBLISH_ENABLED=(true|false)$", prod, re.MULTILINE)
    for name in PREVIEW_SWITCHES:
        assert not re.search(rf"^{name}=", prod, re.MULTILINE), name


def test_amazon_preview_refuses_when_the_amazon_app_is_off(toolkit: Path, tmp_path: Path) -> None:
    result = _run_fail(
        toolkit, tmp_path, "staging", "amazon-preview", "--slug", "acme", "--listing-id",
        LISTING_ID, "--staff-email", "s@b.test", "--dry-run", "--sha", SHA,
    )  # fmt: skip
    assert "amazon-preview needs the Amazon app" in result.stderr
    assert "aimos-amazon-preview" not in result.stdout


@pytest.mark.parametrize(
    "args",
    [
        ("--slug", "acme", "--staff-email", "s@b.test"),
        ("--listing-id", LISTING_ID, "--staff-email", "s@b.test"),
        ("--slug", "acme", "--listing-id", LISTING_ID),
        ("--slug", "acme", "--listing-id", "not-a-uuid", "--staff-email", "s@b.test"),
        ("--slug", "a|b", "--listing-id", LISTING_ID, "--staff-email", "s@b.test"),
        ("--slug", "acme", "--listing-id", LISTING_ID, "--staff-email", "s@b.test", "--ean", "1"),
        ("--seller-id", "A1CHECKSELLER9", "--listing-id", LISTING_ID, "--staff-email", "s@b.test"),
        ("--slug",),
    ],
)
def test_amazon_preview_refuses_bad_flags(
    toolkit: Path, tmp_path: Path, args: tuple[str, ...]
) -> None:
    _amazon_on(toolkit, "prod")
    result = _run_fail(
        toolkit, tmp_path, "prod", "amazon-preview", *args, "--dry-run", "--sha", SHA
    )
    assert "amazon-preview" in result.stderr
    assert "run jobs deploy" not in result.stdout


# ---- images recheck (photo rules 2.1.0: re-queue the photos the old rules judged) ----

TENANT_ID = "6f1c2a9e-3b4d-4e5f-8a7b-9c0d1e2f3a4b"


def _recheck_deploy(out: str) -> str:
    return next(line for line in out.splitlines() if "run jobs deploy aimos-images-recheck" in line)


@pytest.mark.parametrize("env_name", ["staging", "prod"])
def test_images_recheck_runs_as_the_worker_with_the_app_url_only(
    toolkit: Path,
    tmp_path: Path,
    clean_env: Path,
    monkeypatch: pytest.MonkeyPatch,
    env_name: str,
) -> None:
    out = _run(
        toolkit, tmp_path, env_name, "images", "recheck", "--tenant", TENANT_ID,
        "--staff-email", "s@b.test", "--dry-run", "--sha", SHA,
    ).stdout  # fmt: skip
    job = _recheck_deploy(out)
    # the worker identity, and only the app_rw URL the recheck queues with
    assert "--service-account=aimos-worker@" in job
    assert _secret_names(job) == ["DATABASE_URL"]
    assert "--max-retries=0" in job and "--tasks=1" in job
    args = job.replace("\\", "")
    assert (
        f"--args=^|^-m|app.cli|images|recheck|--tenant={TENANT_ID}|--staff-email=s@b.test" in args
    )
    assert "gcloud run jobs execute aimos-images-recheck" in out
    assert "remaining=0" in out
    env = _api_env(out)
    assert env["APP_ROLE"] == "shell"
    assert env["APP_ENV"] == ("production" if env_name == "prod" else "staging")
    # no model route, key or Amazon app on the job
    assert not any(k.startswith(("LLM_", "AMAZON_APP", "AMAZON_CLIENT")) for k in env)
    for value in SECRET_VALUES.values():
        assert value not in out
    # the job's settings boot as the shell role with DATABASE_URL alone
    for key, value in env.items():
        monkeypatch.setenv(key, value)
    monkeypatch.setenv("DATABASE_URL", SECRET_VALUES["DATABASE_URL"])
    from app.core.config import get_settings

    get_settings.cache_clear()
    try:
        assert get_settings().app_role == "shell"
    finally:
        get_settings.cache_clear()


@pytest.mark.parametrize(
    ("flags", "cli_flag"),
    [
        (("--slug", "acme"), "--tenant-slug=acme"),
        (("--seller-id=A1CHECKSELLER9",), "--seller-id=A1CHECKSELLER9"),
    ],
)
def test_images_recheck_resolves_by_slug_or_seller_id(
    toolkit: Path, tmp_path: Path, flags: tuple[str, ...], cli_flag: str
) -> None:
    out = _run(
        toolkit, tmp_path, "prod", "images", "recheck", *flags, "--staff-email", "s@b.test",
        "--dry-run", "--sha", SHA,
    ).stdout  # fmt: skip
    args = _recheck_deploy(out).replace("\\", "")
    assert f"--args=^|^-m|app.cli|images|recheck|{cli_flag}|--staff-email=s@b.test" in args
    assert "--tenant=" not in args


@pytest.mark.parametrize(
    "args",
    [
        (),
        ("derive", "--tenant", TENANT_ID, "--staff-email", "s@b.test"),
        ("recheck",),
        ("recheck", "--tenant", TENANT_ID),
        ("recheck", "--staff-email", "s@b.test"),
        ("recheck", "--tenant", TENANT_ID, "--slug", "acme", "--staff-email", "s@b.test"),
        ("recheck", "--slug", "acme", "--seller-id", "A1CHECKSELLER9", "--staff-email", "s@b.test"),
        ("recheck", "--tenant", TENANT_ID, "--tenant", TENANT_ID, "--staff-email", "s@b.test"),
        ("recheck", "--slug", "a|b", "--staff-email", "s@b.test"),
        ("recheck", "--slug", "", "--staff-email", "s@b.test"),
        ("recheck", "--slug"),
        ("recheck", "--tenant", TENANT_ID, "--staff-email", "s@b.test", "--reason", "x"),
        ("recheck", "acme", "--staff-email", "s@b.test"),
    ],
)
def test_images_recheck_refuses_bad_flags(
    toolkit: Path, tmp_path: Path, args: tuple[str, ...]
) -> None:
    result = _run_fail(toolkit, tmp_path, "prod", "images", *args, "--dry-run", "--sha", SHA)
    assert "images" in result.stderr
    assert "run jobs deploy" not in result.stdout


def test_images_recheck_job_runs_a_real_cli_command(repo_root: Path) -> None:
    from app import cli

    parsed = cli.build_parser().parse_args(
        ["images", "recheck", f"--tenant={TENANT_ID}", "--staff-email=s@b.test"]
    )
    assert str(parsed.tenant) == TENANT_ID and parsed.staff_email == "s@b.test"
    for flag in ("--tenant-slug=acme", "--seller-id=A1CHECKSELLER9"):
        parsed = cli.build_parser().parse_args(
            ["images", "recheck", flag, "--staff-email=s@b.test"]
        )
        assert parsed.tenant is None


# ---- checks load (V2 M1-04: a new checks_version without a deploy) ----

SEED_CHECKS = "apps/api/app/db/seed_data/evaluation_checks.json"


def _checks_deploy(out: str) -> str:
    return next(line for line in out.splitlines() if "run jobs deploy aimos-checks-load" in line)


def _checks_file(tmp_path: Path, repo_root: Path, text: str | None = None) -> Path:
    path = tmp_path / "checks v2.json"
    source = (repo_root / SEED_CHECKS).read_text(encoding="utf-8")
    path.write_text(source if text is None else text, encoding="utf-8")
    return path


@pytest.mark.parametrize("env_name", ["staging", "prod"])
def test_checks_load_runs_the_cli_on_the_uploaded_file_without_a_build(
    toolkit: Path,
    tmp_path: Path,
    repo_root: Path,
    clean_env: Path,
    monkeypatch: pytest.MonkeyPatch,
    env_name: str,
) -> None:
    import hashlib

    file = _checks_file(tmp_path, repo_root)
    out = _run(
        toolkit, tmp_path, env_name, "checks", "load", "--file", str(file), "--dry-run",
        "--sha", SHA,
    ).stdout  # fmt: skip
    project = {"staging": "aimos-staging", "prod": "aimos-prod"}[env_name]
    bucket = f"{project}-checks"
    obj = f"checks-{hashlib.sha256(file.read_bytes()).hexdigest()[:16]}.json"
    lines = [line.replace("\\", "") for line in out.splitlines() if line.startswith("+ gcloud ")]
    # the running image by its sha: no build, no migrate, no api or worker deploy
    assert not any(
        word in line
        for line in lines
        for word in (
            "builds submit",
            "jobs deploy aimos-migrate",
            "services deploy",
            "worker-pools",
        )
    )
    # its own bucket (never an app bucket), read-only for the ops identity, the file copied in
    assert f"storage buckets create gs://{bucket} " in "\n".join(lines)
    grant = next(line for line in lines if "add-iam-policy-binding" in line)
    assert f"gs://{bucket} " in grant and "--role=roles/storage.objectViewer" in grant
    assert f"serviceAccount:aimos-ops@{project}.iam.gserviceaccount.com" in grant
    assert any(f"storage cp {file} gs://{bucket}/{obj} " in line for line in lines)
    job = _checks_deploy(out).replace("\\", "")
    assert f"--image=asia-south1-docker.pkg.dev/{project}/aimos/backend:sha-{SHA}" in job
    assert f"--service-account=aimos-ops@{project}." in job
    assert _secret_names(job) == ["ALEMBIC_DATABASE_URL"]
    assert "--tasks=1" in job and "--max-retries=0" in job
    assert "--clear-volumes --clear-volume-mounts" in job
    assert f"--add-volume=name=checks,type=cloud-storage,bucket={bucket},readonly=true" in job
    assert "--add-volume-mount=volume=checks,mount-path=/mnt/checks" in job
    assert f"--args=^|^-m|app.cli|checks|load|--file=/mnt/checks/{obj} " in job
    env = _set_env_vars_plain(job)
    assert env == {
        "APP_ENV": "production" if env_name == "prod" else "staging",
        "APP_ROLE": "shell",
        "LOG_FORMAT": "json",
    }
    assert "gcloud run jobs execute aimos-checks-load" in out
    assert "checks load: ok" in out
    for value in SECRET_VALUES.values():
        assert value not in out
    # the job's settings boot as the shell role with the migrator URL alone
    for key, value in env.items():
        monkeypatch.setenv(key, value)
    monkeypatch.setenv(
        "ALEMBIC_DATABASE_URL",
        SECRET_VALUES["DATABASE_URL"].replace("app_rw", "migrator"),
    )
    from app.core.config import get_settings

    get_settings.cache_clear()
    try:
        assert get_settings().app_role == "shell"
    finally:
        get_settings.cache_clear()


def _set_env_vars_plain(command_line: str) -> dict[str, str]:
    match = re.search(r"--set-env-vars=(\S+)", command_line.replace("\\", ""))
    assert match is not None, command_line
    return dict(pair.split("=", 1) for pair in match.group(1).split(","))


def test_checks_load_takes_the_equals_form_and_names_the_object_by_content(
    toolkit: Path, tmp_path: Path, repo_root: Path
) -> None:
    file = _checks_file(tmp_path, repo_root)
    first = _checks_deploy(
        _run(toolkit, tmp_path, "prod", "checks", "load", f"--file={file}", "--dry-run",
             "--sha", SHA).stdout
    )  # fmt: skip
    again = _checks_deploy(
        _run(toolkit, tmp_path, "prod", "checks", "load", "--file", str(file), "--dry-run",
             "--sha", SHA).stdout
    )  # fmt: skip
    assert first == again  # the same file is the same object, so a rerun loads the same bytes
    changed = _checks_file(tmp_path, repo_root, file.read_text(encoding="utf-8") + "\n")
    other = _checks_deploy(
        _run(toolkit, tmp_path, "prod", "checks", "load", "--file", str(changed), "--dry-run",
             "--sha", SHA).stdout
    )  # fmt: skip
    assert other != first


@pytest.mark.parametrize(
    "args",
    [
        (),
        ("apply", "--file", "x.json"),
        ("load",),
        ("load", "--file"),
        ("load", "--file", ""),
        ("load", "x.json"),
        ("load", "--file", "absent.json"),
        ("load", "--file", "bad.json"),
        ("load", "--file", "ok.json", "--file", "ok.json"),
        ("load", "--file", "ok.json", "--staff-email", "s@b.test"),
    ],
)
def test_checks_load_refuses_bad_flags_before_any_gcloud_write(
    toolkit: Path, tmp_path: Path, args: tuple[str, ...]
) -> None:
    (tmp_path / "bad.json").write_text("{not json", encoding="utf-8")
    (tmp_path / "ok.json").write_text("{}", encoding="utf-8")
    result = _run_fail(toolkit, tmp_path, "prod", "checks", *args, "--dry-run", "--sha", SHA)
    assert "checks" in result.stderr
    assert "+ gcloud" not in result.stdout + result.stderr


def test_checks_load_refuses_prod_without_sha_before_any_gcloud_call(
    toolkit: Path, tmp_path: Path, repo_root: Path
) -> None:
    """Prod loads with the image prod runs: without --sha HEAD's image may not exist or be newer."""
    file = _checks_file(tmp_path, repo_root)
    result = _run_fail(
        toolkit, tmp_path, "prod", "checks", "load", "--file", str(file), "--dry-run"
    )
    assert "prod needs --sha" in result.stderr
    assert "+ gcloud" not in result.stdout + result.stderr


def test_checks_load_prints_the_image_it_runs_and_the_rerun_hint(
    toolkit: Path, tmp_path: Path, repo_root: Path
) -> None:
    file = _checks_file(tmp_path, repo_root)
    out = _run(
        toolkit, tmp_path, "prod", "checks", "load", "--file", str(file), "--dry-run", "--sha", SHA
    ).stdout
    image_line = next(line for line in out.splitlines() if "checks load: image " in line)
    assert f"backend:sha-{SHA}" in image_line and f"(sha {SHA})" in image_line
    # the image line comes before any write
    assert out.index(image_line) < out.index("storage buckets create")
    hint = out.index("rerun the same command")
    assert hint < out.index("gcloud run jobs execute aimos-checks-load")


def test_checks_load_job_runs_a_real_cli_command(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The args the job passes parse as `checks load --file`, and the CLI loads that path."""
    from app import cli

    mounted = tmp_path / "checks-0123456789abcdef.json"
    mounted.write_text("{}", encoding="utf-8")
    seen: list[Path] = []

    async def fake(path: Path) -> int:
        seen.append(path)
        return 0

    monkeypatch.setattr(cli, "run_checks_load", fake)
    assert cli.main(["checks", "load", f"--file={mounted}"]) == 0
    assert seen == [mounted]


def test_usage_prints_every_subcommand_line(repo_root: Path) -> None:
    text = (repo_root / DEPLOY / "deploy.sh").read_text(encoding="utf-8")
    script = text.splitlines()
    # usage prints from line 5 down to the bare `#` before "Every subcommand describes"
    assert "sed -n '5,/^# Every subcommand describes/p'" in text
    end = next(
        i for i, line in enumerate(script) if line.startswith("# Every subcommand describes")
    )
    assert script[end - 1] == "#" and script[end - 2].startswith("#   ")


def test_cli_quiets_the_http_client_loggers() -> None:
    import logging

    from app.cli import quiet_http_clients
    from app.core.logging import _HTTP_CLIENT_LOGGERS

    for name in _HTTP_CLIENT_LOGGERS:
        logging.getLogger(name).setLevel(logging.NOTSET)
    quiet_http_clients()
    for name in _HTTP_CLIENT_LOGGERS:
        assert logging.getLogger(name).getEffectiveLevel() >= logging.WARNING, name


# ---- SI1 (ADR-0026): the public image settings pass through only as a pair ----


def _append_env(toolkit: Path, env_name: str, **values: str) -> None:
    path = toolkit / f"{env_name}.env"
    extra = "".join(f"{key}={value}\n" for key, value in values.items())
    path.write_text(path.read_text(encoding="utf-8") + extra, encoding="utf-8")


def test_public_image_settings_reach_every_env_file(toolkit: Path, tmp_path: Path) -> None:
    _append_env(
        toolkit,
        "staging",
        GCS_BUCKET_IMAGES_PUBLIC="aimos-images-public-staging",
        IMAGE_PUBLIC_BASE_URL="https://images-staging.kuinn.in",
    )
    out = _run(toolkit, tmp_path, "staging", "deploy", "--dry-run", "--sha", SHA).stdout
    blocks = [yaml.safe_load(block) for block in _blocks(out, "env file")]
    assert len(blocks) >= 2  # the api and the maintenance job (and the worker when on)
    for env in blocks:
        assert env["GCS_BUCKET_IMAGES_PUBLIC"] == "aimos-images-public-staging"
        assert env["IMAGE_PUBLIC_BASE_URL"] == "https://images-staging.kuinn.in"


@pytest.mark.parametrize(
    "values",
    [{}, {"GCS_BUCKET_IMAGES_PUBLIC": "aimos-images-public-staging"}],
)
def test_public_image_settings_absent_unless_both_set(
    toolkit: Path, tmp_path: Path, values: dict[str, str]
) -> None:
    _append_env(toolkit, "staging", **values)
    out = _run(toolkit, tmp_path, "staging", "deploy", "--dry-run", "--sha", SHA).stdout
    for block in _blocks(out, "env file"):
        env = yaml.safe_load(block)
        assert "GCS_BUCKET_IMAGES_PUBLIC" not in env and "IMAGE_PUBLIC_BASE_URL" not in env


def test_prod_pins_public_image_hosting() -> None:
    """prod.env carries both public image settings, on the images edge host (ADR-0026)."""
    env = dict(
        line.split("=", 1)
        for line in (Path(DEPLOY) / "prod.env").read_text(encoding="utf-8").splitlines()
        if line and not line.startswith("#") and "=" in line
    )
    assert env["GCS_BUCKET_IMAGES_PUBLIC"] == "aimos-images-public-prod"
    assert env["IMAGE_PUBLIC_BASE_URL"] == "https://images.kuinn.in"


def test_images_edge_worker_serves_only_exact_public_names() -> None:
    """The images edge Worker accepts only `<26 base32>.<jpg|png>` on GET/HEAD (ADR-0026)."""
    src = Path("scripts/deploy/cloudflare/images-edge-worker.js").read_text(encoding="utf-8")
    assert r"const NAME = /^\/([a-z2-7]{26})\.(jpg|png)$/;" in src
    assert 'request.method !== "GET" && request.method !== "HEAD"' in src
    assert "url.hostname !== env.EDGE_HOST" in src


# ---- SI7 (CP-D21): the image-edit switch and limits reach both roles through app_env ----

IMAGE_EDIT_ROUTER = {
    "LLM_GATEWAY": "openrouter",
    "LLM_MODEL_DEFAULT": "deepseek/deepseek-chat",
    "IMAGE_EDIT_ENABLED": "true",
}


def _worker_env(out: str) -> tuple[dict[str, str], list[str]]:
    spec: dict[str, Any] = _worker_spec(out)
    container = spec["spec"]["template"]["spec"]["containers"][0]
    env = {e["name"]: e["value"] for e in container["env"] if "value" in e}
    return env, [e["name"] for e in container["env"] if "valueFrom" in e]


@pytest.mark.parametrize("env_name", ["staging", "prod"])
def test_env_files_ship_image_edit_switch(repo_root: Path, env_name: str) -> None:
    text = (repo_root / DEPLOY / f"{env_name}.env").read_text(encoding="utf-8")
    values = dict(re.findall(r"^([A-Z_]+)=(.*)$", text, re.MULTILINE))
    # prod turned image editing on 2026-11-08 after the live check (DECISIONS D17); staging stays off.
    assert values["IMAGE_EDIT_ENABLED"] == ("true" if env_name == "prod" else "false")
    for key in (
        "LLM_MODEL_IMAGE_EDIT",
        "IMAGE_EDIT_TENANT_DAILY_LIMIT",
        "IMAGE_EDIT_PLATFORM_DAILY_SHARE",
    ):
        assert key in values, key


def test_image_edit_off_reaches_both_roles(toolkit: Path, tmp_path: Path) -> None:
    out = _run(toolkit, tmp_path, "staging", "deploy", "--dry-run", "--sha", SHA).stdout
    assert _api_env(out)["IMAGE_EDIT_ENABLED"] == "false"
    worker, _ = _worker_env(out)
    assert worker["IMAGE_EDIT_ENABLED"] == "false"
    for env in (_api_env(out), worker):
        assert "LLM_MODEL_IMAGE_EDIT" not in env
        assert "IMAGE_EDIT_TENANT_DAILY_LIMIT" not in env


def test_image_edit_switch_and_limits_reach_both_roles(
    toolkit: Path, tmp_path: Path, clean_env: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _set_env(
        toolkit,
        "staging",
        **IMAGE_EDIT_ROUTER,
        LLM_MODEL_IMAGE_EDIT="google/gemini-3.1-flash-image",
        IMAGE_EDIT_TENANT_DAILY_LIMIT="7",
        IMAGE_EDIT_PLATFORM_DAILY_SHARE="0.4",
    )
    out = _run(toolkit, tmp_path, "staging", "deploy", "--dry-run", "--sha", SHA).stdout
    api = _api_env(out)
    worker, secrets = _worker_env(out)
    for env in (api, worker):
        assert env["IMAGE_EDIT_ENABLED"] == "true"
        assert env["IMAGE_EDIT_TENANT_DAILY_LIMIT"] == "7"
        assert env["IMAGE_EDIT_PLATFORM_DAILY_SHARE"] == "0.4"
        # the api keys and labels candidates by the model the worker calls
        assert env["LLM_MODEL_IMAGE_EDIT"] == "google/gemini-3.1-flash-image"
    assert "OPENROUTER_API_KEY" in secrets
    _boot(monkeypatch, worker, secrets)
    deploy = next(line for line in out.splitlines() if line.startswith("+ gcloud run deploy "))
    _boot(monkeypatch, api, _secret_names(deploy))


@pytest.mark.parametrize("env_name", ["staging", "prod"])
def test_api_env_boots_with_image_edit_on(
    toolkit: Path, tmp_path: Path, clean_env: Path, monkeypatch: pytest.MonkeyPatch, env_name: str
) -> None:
    _set_env(toolkit, env_name, **IMAGE_EDIT_ROUTER)
    out = _run(toolkit, tmp_path, env_name, "deploy", "--dry-run", "--sha", SHA).stdout
    env = _api_env(out)
    assert env["IMAGE_EDIT_ENABLED"] == "true"
    deploy = next(line for line in out.splitlines() if line.startswith("+ gcloud run deploy "))
    _boot(monkeypatch, env, _secret_names(deploy))


def test_image_edit_on_without_the_gateway_refused(toolkit: Path, tmp_path: Path) -> None:
    _set_env(toolkit, "staging", IMAGE_EDIT_ENABLED="true")
    result = _run(toolkit, tmp_path, "staging", "deploy", "--dry-run", "--sha", SHA)
    assert result.returncode != 0
    assert "IMAGE_EDIT_ENABLED=true needs LLM_GATEWAY=openrouter" in result.stderr


def test_bad_image_edit_switch_refused(toolkit: Path, tmp_path: Path) -> None:
    _set_env(toolkit, "staging", IMAGE_EDIT_ENABLED="yes")
    result = _run(toolkit, tmp_path, "staging", "deploy", "--dry-run", "--sha", SHA)
    assert result.returncode != 0 and "IMAGE_EDIT_ENABLED must be true or false" in result.stderr


# ---- V1 hardening #2: the optional Slack webhook ----


@pytest.mark.parametrize("env_name", ["staging", "prod"])
def test_setup_prepares_the_optional_slack_webhook(
    toolkit: Path, tmp_path: Path, env_name: str
) -> None:
    """`setup` creates ALERT_SLACK_WEBHOOK and grants it to the worker, never sets a value and
    never stops for it; the api and the jobs never get it."""
    out = _run(toolkit, tmp_path, env_name, "setup", "--dry-run", "--sha", SHA).stdout
    assert "secrets create ALERT_SLACK_WEBHOOK " in out
    assert "ALERT_SLACK_WEBHOOK" in _secret_grants(out, "aimos-worker")
    assert "ALERT_SLACK_WEBHOOK" not in _secret_grants(out, "aimos-api")
    assert "ALERT_SLACK_WEBHOOK" not in _secret_grants(out, "aimos-maint")
    assert "ALERT_SLACK_WEBHOOK has no value (optional" in out
    assert "versions add ALERT_SLACK_WEBHOOK --data-file=- --project" in out  # the hint only


def test_worker_binds_the_slack_webhook_only_with_a_value(toolkit: Path, tmp_path: Path) -> None:
    """A dry run reads the webhook as empty: the worker deploys without it (an empty secret
    would fail the deploy) and says so."""
    result = _run(toolkit, tmp_path, "staging", "deploy", "--dry-run", "--sha", SHA)
    assert result.returncode == 0, result.stderr
    assert "ALERT_SLACK_WEBHOOK has no value: not bound (optional)" in result.stderr
    assert "ALERT_SLACK_WEBHOOK" not in "\n".join(
        x for x in result.stdout.splitlines() if "worker-pools" in x or "secretKeyRef" in x
    )


SI14_SWITCHES = (
    "CATEGORY_SUGGEST_ENABLED",
    "COLUMN_MAP_AI_ENABLED",
    "CATEGORY_LAMPS_ENABLED",
    "PHOTO_QA_ENABLED",
)


# The user switched these on in prod as a beta on 2026-11-09 (synthetic gate runs, recorded as an
# exception in prod.env). Lamps stays off until the prod lamps count is read.
PROD_SI14_ON = ("CATEGORY_SUGGEST_ENABLED", "COLUMN_MAP_AI_ENABLED", "PHOTO_QA_ENABLED")


def test_si14_switches_as_committed(repo_root: Path) -> None:
    """SI14 (D12): staging keeps every V1.1 assist switch off; prod has the three beta switches on
    and lamps off; no per-purpose gateway is set, so every model call keeps LLM_GATEWAY."""
    for env_name in ("staging", "prod"):
        text = (repo_root / DEPLOY / f"{env_name}.env").read_text(encoding="utf-8")
        values = dict(re.findall(r"^([A-Z_]+)=(.*)$", text, re.MULTILINE))
        for name in SI14_SWITCHES:
            want = "true" if env_name == "prod" and name in PROD_SI14_ON else "false"
            assert values[name] == want, (env_name, name)
        assert not [k for k in values if k.startswith("LLM_GATEWAY_")], env_name


def test_classify_model_as_committed_and_on_both_roles(
    repo_root: Path, toolkit: Path, tmp_path: Path
) -> None:
    """Prod runs the classifier on the measured text route, staging keeps the `vision` default,
    and one value reaches the api (its reservation) and the worker (its call)."""
    for env_name, want in (("staging", "vision"), ("prod", "text")):
        text = (repo_root / DEPLOY / f"{env_name}.env").read_text(encoding="utf-8")
        values = dict(re.findall(r"^([A-Z_]+)=(.*)$", text, re.MULTILINE))
        assert values["CATEGORY_SUGGEST_MODEL"] == want, env_name
    out = _run(toolkit, tmp_path, "staging", "deploy", "--dry-run", "--sha", SHA).stdout
    assert _api_env(out)["CATEGORY_SUGGEST_MODEL"] == "vision"
    assert _worker_container(out)[0]["CATEGORY_SUGGEST_MODEL"] == "vision"
    _set_env(toolkit, "staging", CATEGORY_SUGGEST_MODEL="text")
    out = _run(toolkit, tmp_path, "staging", "deploy", "--dry-run", "--sha", SHA).stdout
    assert _api_env(out)["CATEGORY_SUGGEST_MODEL"] == "text"
    assert _worker_container(out)[0]["CATEGORY_SUGGEST_MODEL"] == "text"
    _set_env(toolkit, "staging", CATEGORY_SUGGEST_MODEL="gpt-4o")
    result = _run(toolkit, tmp_path, "staging", "deploy", "--dry-run", "--sha", SHA)
    assert result.returncode != 0
    assert "CATEGORY_SUGGEST_MODEL must be vision or text" in result.stderr


def test_si14_switches_reach_both_roles(toolkit: Path, tmp_path: Path) -> None:
    out = _run(toolkit, tmp_path, "staging", "deploy", "--dry-run", "--sha", SHA).stdout
    for name in SI14_SWITCHES:
        assert _api_env(out)[name] == "false", name
        assert _worker_container(out)[0][name] == "false", name
    _set_env(toolkit, "staging", CATEGORY_SUGGEST_ENABLED="true")
    out = _run(toolkit, tmp_path, "staging", "deploy", "--dry-run", "--sha", SHA).stdout
    assert _api_env(out)["CATEGORY_SUGGEST_ENABLED"] == "true"
    assert _worker_container(out)[0]["CATEGORY_SUGGEST_ENABLED"] == "true"
    _set_env(toolkit, "staging", PHOTO_QA_ENABLED="yes")
    result = _run(toolkit, tmp_path, "staging", "deploy", "--dry-run", "--sha", SHA)
    assert result.returncode != 0
    assert "PHOTO_QA_ENABLED must be true or false" in result.stderr


def test_photo_match_switch_reaches_both_roles(toolkit: Path, tmp_path: Path) -> None:
    """V1.1 (client feedback item 9): PHOTO_MATCH_ENABLED is off unless the env file sets it, one
    value reaches the api (product read, approve gate) and the worker (the check), and a bad
    value stops the deploy."""
    out = _run(toolkit, tmp_path, "staging", "deploy", "--dry-run", "--sha", SHA).stdout
    assert _api_env(out)["PHOTO_MATCH_ENABLED"] == "false"
    assert _worker_container(out)[0]["PHOTO_MATCH_ENABLED"] == "false"
    env_file = toolkit / "staging.env"  # the committed env files do not name the switch yet
    env_file.write_text(env_file.read_text(encoding="utf-8") + "PHOTO_MATCH_ENABLED=true\n")
    out = _run(toolkit, tmp_path, "staging", "deploy", "--dry-run", "--sha", SHA).stdout
    assert _api_env(out)["PHOTO_MATCH_ENABLED"] == "true"
    assert _worker_container(out)[0]["PHOTO_MATCH_ENABLED"] == "true"
    _set_env(toolkit, "staging", PHOTO_MATCH_ENABLED="on")
    result = _run(toolkit, tmp_path, "staging", "deploy", "--dry-run", "--sha", SHA)
    assert result.returncode != 0
    assert "PHOTO_MATCH_ENABLED must be true or false" in result.stderr


def test_copy_v5_switch_reaches_the_worker_only(toolkit: Path, tmp_path: Path) -> None:
    """Client feedback 11 and 19: MKOS_CONTENT_V5 is the pipeline's own env name (mkos-pipeline
    settings `content_v5`). Off unless the env file sets it, it reaches the worker (the one role
    that generates) and never the api, and a bad value stops the deploy."""
    out = _run(toolkit, tmp_path, "staging", "deploy", "--dry-run", "--sha", SHA).stdout
    assert _worker_container(out)[0]["MKOS_CONTENT_V5"] == "false"
    assert "MKOS_CONTENT_V5" not in _api_env(out)
    env_file = toolkit / "staging.env"  # staging.env does not name the switch: off
    env_file.write_text(env_file.read_text(encoding="utf-8") + "MKOS_CONTENT_V5=true\n")
    out = _run(toolkit, tmp_path, "staging", "deploy", "--dry-run", "--sha", SHA).stdout
    assert _worker_container(out)[0]["MKOS_CONTENT_V5"] == "true"
    assert "MKOS_CONTENT_V5" not in _api_env(out)
    _set_env(toolkit, "staging", MKOS_CONTENT_V5="1")
    result = _run(toolkit, tmp_path, "staging", "deploy", "--dry-run", "--sha", SHA)
    assert result.returncode != 0
    assert "MKOS_CONTENT_V5 must be true or false" in result.stderr


@pytest.mark.parametrize(("env_name", "mode"), [("staging", "off"), ("prod", "score")])
def test_creation_gate_mode_is_committed(repo_root: Path, env_name: str, mode: str) -> None:
    """M4-03: `score` went on in prod with the 0.13.0 engine pin; `fix` waits for its own proof."""
    assert _env_values(repo_root, env_name)["CREATION_GATE_MODE"] == mode


def test_creation_gate_mode_reaches_the_worker_only(toolkit: Path, tmp_path: Path) -> None:
    for mode in ("off", "score", "fix"):
        _set_env(toolkit, "staging", CREATION_GATE_MODE=mode)
        out = _run(toolkit, tmp_path, "staging", "deploy", "--dry-run", "--sha", SHA).stdout
        assert _worker_container(out)[0]["CREATION_GATE_MODE"] == mode
        assert "CREATION_GATE_MODE" not in _api_env(out)
    for word in ("on", "true", "pilot"):
        _set_env(toolkit, "staging", CREATION_GATE_MODE=word)
        result = _run(toolkit, tmp_path, "staging", "deploy", "--dry-run", "--sha", SHA)
        assert result.returncode != 0
        assert "CREATION_GATE_MODE must be off, score or fix" in result.stderr


# The B/C release (client feedback 7, 8, 9, 11, 18, 19), on together with mkos-pipeline v0.8.1.
PROD_BC_ON = {
    "PHOTO_VIEWS_ENABLED": ("api", "worker"),
    "PHOTO_MATCH_ENABLED": ("api", "worker"),
    "MKOS_CONTENT_V5": ("worker",),
    "TENANT_CREATE_ENABLED": ("api",),
    "INBOX_GROUPS_ENABLED": ("api", "worker"),
    "SHEET_PHOTOS_ENABLED": ("api", "worker"),
}


def test_prod_bc_release_switches_as_committed(repo_root: Path) -> None:
    """prod.env turns every B/C switch on with the v0.8.4 pin, keeps the classifier on and Amazon
    publishing off."""
    text = (repo_root / DEPLOY / "prod.env").read_text(encoding="utf-8")
    values = dict(re.findall(r"^([A-Z0-9_]+)=(.*)$", text, re.MULTILINE))
    for name in PROD_BC_ON:
        assert values[name] == "true", name
    assert values["PIPELINE_REF"] == "ff21bc2bfa8a91c2a64bc063cd8dbdf20addb213"
    assert values["CATEGORY_SUGGEST_ENABLED"] == "true"
    assert values["AMAZON_PUBLISH_ENABLED"] == "true"


def test_prod_bc_release_switches_reach_their_roles(toolkit: Path, tmp_path: Path) -> None:
    """A prod dry run sends each B/C switch, on, to its roles and to no other."""
    _set_env(toolkit, "prod", WORKER_ENABLED="true", PIPELINE_REF=PIPELINE_SHA)
    out = _run(toolkit, tmp_path, "prod", "deploy", "--dry-run", "--sha", SHA).stdout
    by_role = {"api": _api_env(out), "worker": _worker_container(out)[0]}
    for name, roles in PROD_BC_ON.items():
        for role, env in by_role.items():
            if role in roles:
                assert env[name] == "true", (name, role)
            else:
                assert name not in env, (name, role)
    assert by_role["api"]["AMAZON_PUBLISH_ENABLED"] == "true"
    assert by_role["worker"]["AMAZON_PUBLISH_ENABLED"] == "true"


# ---- V2 (v2-0 M1-02): the V2 switches and their pilot scope ----

# Every V2 switch, off in staging and prod (`false`), and the roles it reaches.
V2_OFF = {
    "LISTING_HEALTH_ENABLED": ("api", "worker"),
    # Weeks 2-4, registered ahead of their steps (v2-1, v2-4, v2-5, v2-6, v2-7 twice, v2-8)
    "CATALOG_IMPORT_ENABLED": ("api", "worker"),
    "MONITORING_ENABLED": ("api", "worker"),
    "LISTING_HEALTH_ADOPT_ENABLED": ("api", "worker"),
    "KEYWORDS_ENABLED": ("api", "worker"),
    "NEW_CATEGORIES_ENABLED": ("api", "worker"),
    "CATEGORY_REQUESTS_ENABLED": ("api", "worker"),
    "AI_SPEND_VIEW_ENABLED": ("api", "worker"),
    # the Listing Health fixes (the fix requests and the fix check job)
    "LISTING_HEALTH_FIXES_ENABLED": ("api", "worker"),
    # Week 3 (W3CA-15): competitors (v2-6); on in prod with the owner's policy OK (V2_PROD_WEEK4)
    "COMPETITORS_ENABLED": ("api", "worker"),
    # Week 4 (W4-P1): profit and the fee tables (v2-6); false until the fee numbers exist
    "PROFIT_ENABLED": ("api", "worker"),
}
# The V2 switches prod.env commits as `pilot`, each with the owner's OK: new categories ("Other
# clothing"), for one brand, owner via chat 2026-12-26. The Week 2 pilot (catalog import,
# monitoring and Bring into Kuinn for the Staff test brand, owner via chat 2026-12-16, released in
# #262) moved to every brand on 2026-12-17 (V2_PROD_ON).
V2_PROD_PILOT: dict[str, tuple[str, ...]] = {"NEW_CATEGORIES_ENABLED": ("api", "worker")}
# The V2 switches prod.env commits as `true` (on for every tenant), each with the owner's OK:
# Listing Health and bulk drafting, owner via chat 2026-12-07 (all brands, V2-DECISIONS 35); the
# Week 2 switches, catalog import, monitoring and Bring into Kuinn, owner via chat 2026-12-17
# (delivered work is on by default for every brand, never held dark); the Listing Health fixes with
# engine v0.11.0 (propose_fix), owner via chat 2026-12-17 (V2-DECISIONS 44, "on for every brand").
# Keywords, the last Week 2 switch, owner via chat 2026-12-25, with engine v0.16.0. Engines since
# v0.13.0 send the keyword part: a rollback to one without it takes the switch out again.
V2_PROD_WEEK2: frozenset[str] = frozenset(
    {
        "CATALOG_IMPORT_ENABLED",
        "MONITORING_ENABLED",
        "LISTING_HEALTH_ADOPT_ENABLED",
        "KEYWORDS_ENABLED",
    }
)
# Week 3, owner via chat 2026-12-18 (V2-DECISIONS 45): category requests and the AI spend view.
V2_PROD_WEEK3: frozenset[str] = frozenset({"CATEGORY_REQUESTS_ENABLED", "AI_SPEND_VIEW_ENABLED"})
# Week 4, owner via chat 2026-12-23 (the policy OK of Q4, "every brand"): the competitor reads.
V2_PROD_WEEK4: frozenset[str] = frozenset({"COMPETITORS_ENABLED"})
V2_PROD_ON: frozenset[str] = (
    frozenset({"LISTING_HEALTH_ENABLED", "LISTING_HEALTH_FIXES_ENABLED"})
    | V2_PROD_WEEK2
    | V2_PROD_WEEK3
    | V2_PROD_WEEK4
)
# The allow-list of prod pilot tenants: tenant id -> the V2 switches the owner OKed for that
# tenant. One V2_PILOT_TENANT_IDS list turns every `pilot` switch on for every listed id, so each id
# records its own OK. The Staff test brand, 2e5814ae-8947-4a39-b069-5cae24a74e0d, was the Week 2
# pilot 2026-12-16 to 2026-12-17.
PILOT_BRAND = "aa92b4c4-52e0-406a-9c20-47f74feaaecc"
PROD_PILOT_TENANT_IDS: dict[str, frozenset[str]] = {
    # new categories only, owner via chat 2026-12-26
    PILOT_BRAND: frozenset({"NEW_CATEGORIES_ENABLED"}),
}
V2_TENANT_A = "6a0f1e2d-3c4b-4a59-8e7f-1a2b3c4d5e6f"
V2_TENANT_B = "7b1f2e3d-4c5b-4a6a-9f80-2b3c4d5e6f70"


def _env_values(repo_root: Path, env_name: str) -> dict[str, str]:
    text = (repo_root / DEPLOY / f"{env_name}.env").read_text(encoding="utf-8")
    return dict(re.findall(r"^([A-Z0-9_]+)=(.*)$", text, re.MULTILINE))


def _pilot_ids(value: str) -> list[str]:
    return [part for part in value.split(",") if part]


def _v2_switch_problems(staging: dict[str, str], prod: dict[str, str]) -> list[str]:
    """Staging keeps every V2 switch `false` and no pilot id; prod keeps each `false` unless it is
    in V2_PROD_ON (then exactly `true`) or V2_PROD_PILOT (then exactly `pilot`), never `on`."""
    problems: list[str] = []
    for name in V2_OFF:
        if staging.get(name) != "false":
            problems.append(f"staging {name}={staging.get(name)}")
        want = "true" if name in V2_PROD_ON else "pilot" if name in V2_PROD_PILOT else "false"
        if prod.get(name) != want:
            problems.append(f"prod {name}={prod.get(name)}, want {want}")
    if staging.get("V2_PILOT_TENANT_IDS") != "":
        problems.append("staging V2_PILOT_TENANT_IDS is not empty")
    return problems


def _pilot_id_problems(
    prod: dict[str, str],
    pilot_switches: dict[str, tuple[str, ...]],
    allow: dict[str, frozenset[str]],
) -> list[str]:
    """prod's pilot ids: none unless some switch is `pilot`; each one pinned in the allow-list;
    and every `pilot` switch OKed for every listed id."""
    ids = _pilot_ids(prod.get("V2_PILOT_TENANT_IDS", ""))
    at_pilot = [name for name in V2_OFF if prod.get(name) == "pilot"]
    problems: list[str] = []
    if ids and not at_pilot:
        problems.append("pilot ids listed while every V2 switch is false")
    for tenant in ids:
        if tenant not in allow:
            problems.append(f"{tenant} is not in PROD_PILOT_TENANT_IDS")
            continue
        problems += [
            f"{name} is not OKed for {tenant}" for name in at_pilot if name not in allow[tenant]
        ]
    problems += [
        f"{name} is pilot but not in V2_PROD_PILOT"
        for name in at_pilot
        if name not in pilot_switches
    ]
    return problems


def test_v2_switches_as_committed(repo_root: Path) -> None:
    staging = _env_values(repo_root, "staging")
    prod = _env_values(repo_root, "prod")
    assert _v2_switch_problems(staging, prod) == []


def test_v2_pilot_ids_pinned(repo_root: Path) -> None:
    prod = _env_values(repo_root, "prod")
    assert _pilot_id_problems(prod, V2_PROD_PILOT, PROD_PILOT_TENANT_IDS) == []
    assert set(_pilot_ids(prod["V2_PILOT_TENANT_IDS"])) <= set(PROD_PILOT_TENANT_IDS)


@pytest.mark.parametrize("value", ["false", "on", "pilot", "", "TRUE"])
@pytest.mark.parametrize("name", sorted(V2_PROD_ON))
def test_v2_switch_check_refuses_prod_on(repo_root: Path, name: str, value: str) -> None:
    """Guard-must-fail: a V2_PROD_ON switch at anything but `true` (`false`, `on`, an un-pinned
    `pilot`, blank, `TRUE`) is refused."""
    staging = _env_values(repo_root, "staging")
    prod = {**_env_values(repo_root, "prod"), name: value}
    assert _v2_switch_problems(staging, prod) != []


@pytest.mark.parametrize("value", ["true", "on", "pilot", "", "TRUE"])
@pytest.mark.parametrize("name", sorted(set(V2_OFF) - V2_PROD_ON - set(V2_PROD_PILOT)))
def test_v2_switch_check_refuses_prod_off_switch_on(repo_root: Path, name: str, value: str) -> None:
    """Guard-must-fail: a switch outside V2_PROD_ON and V2_PROD_PILOT at `true`, `on`, an
    un-pinned `pilot`, blank or `TRUE` in prod is refused."""
    staging = _env_values(repo_root, "staging")
    prod = {**_env_values(repo_root, "prod"), name: value}
    assert _v2_switch_problems(staging, prod) != []


@pytest.mark.parametrize("value", ["false", "true", "on", "", "TRUE"])
@pytest.mark.parametrize("name", sorted(V2_PROD_PILOT))
def test_v2_switch_check_refuses_prod_pilot_moved(repo_root: Path, name: str, value: str) -> None:
    """Guard-must-fail: a V2_PROD_PILOT switch at anything but `pilot` (`false`, `true`, `on`,
    blank, `TRUE`) in prod is refused, so widening a pilot to every brand takes its own edit."""
    staging = _env_values(repo_root, "staging")
    prod = {**_env_values(repo_root, "prod"), name: value}
    assert _v2_switch_problems(staging, prod) != []


def test_v2_prod_week2_on_for_every_brand(repo_root: Path) -> None:
    """Week 2 and the fixes are on for every brand (owner via chat 2026-12-17; the fixes with
    engine v0.11.0, V2-DECISIONS 44; keywords 2026-12-25, with engine v0.16.0). New categories
    are a pilot for one brand alone; Week 3 category requests and the AI spend view
    and the prune are on since 2026-12-18 (V2-DECISIONS 45), competitors since 2026-12-23."""
    prod = _env_values(repo_root, "prod")
    assert _pilot_ids(prod["V2_PILOT_TENANT_IDS"]) == [PILOT_BRAND]
    assert all(prod[name] == "true" for name in V2_PROD_WEEK2)
    assert prod["LISTING_HEALTH_FIXES_ENABLED"] == "true"
    assert prod["LISTING_HEALTH_PRUNE_ENABLED"] == "true"
    assert prod["NEW_CATEGORIES_ENABLED"] == "pilot"
    assert all(prod[name] == "true" for name in V2_PROD_WEEK3)
    assert all(prod[name] == "true" for name in V2_PROD_WEEK4)


@pytest.mark.parametrize("name", list(V2_OFF))
def test_v2_switch_check_refuses_staging_on(repo_root: Path, name: str) -> None:
    staging = {**_env_values(repo_root, "staging"), name: "pilot"}
    assert _v2_switch_problems(staging, _env_values(repo_root, "prod")) != []
    staging = {**_env_values(repo_root, "staging"), "V2_PILOT_TENANT_IDS": V2_TENANT_A}
    assert _v2_switch_problems(staging, _env_values(repo_root, "prod")) != []


@pytest.mark.parametrize(
    ("switch", "ids", "pilot_switches", "allow"),
    [
        # an id listed while every switch is false
        ("false", V2_TENANT_A, {}, {V2_TENANT_A: frozenset({"LISTING_HEALTH_ENABLED"})}),
        # an unpinned id
        ("pilot", V2_TENANT_A, {"LISTING_HEALTH_ENABLED": ("api", "worker")}, {}),
        # a switch at pilot that the listed id never OKed
        (
            "pilot",
            V2_TENANT_A,
            {"LISTING_HEALTH_ENABLED": ("api", "worker")},
            {V2_TENANT_A: frozenset()},
        ),
        # a second id whose set lacks the switch already at pilot
        (
            "pilot",
            f"{V2_TENANT_A},{V2_TENANT_B}",
            {"LISTING_HEALTH_ENABLED": ("api", "worker")},
            {V2_TENANT_A: frozenset({"LISTING_HEALTH_ENABLED"}), V2_TENANT_B: frozenset()},
        ),
        # a switch moved to pilot without its V2_PROD_PILOT row
        ("pilot", V2_TENANT_A, {}, {V2_TENANT_A: frozenset({"LISTING_HEALTH_ENABLED"})}),
    ],
)
def test_v2_pilot_id_check_refuses(
    switch: str,
    ids: str,
    pilot_switches: dict[str, tuple[str, ...]],
    allow: dict[str, frozenset[str]],
) -> None:
    prod = {"LISTING_HEALTH_ENABLED": switch, "V2_PILOT_TENANT_IDS": ids}
    assert _pilot_id_problems(prod, pilot_switches, allow) != []


def test_v2_pilot_id_check_accepts_an_oked_pilot() -> None:
    prod = {"LISTING_HEALTH_ENABLED": "pilot", "V2_PILOT_TENANT_IDS": V2_TENANT_A}
    pilot_switches: dict[str, tuple[str, ...]] = {"LISTING_HEALTH_ENABLED": ("api", "worker")}
    allow = {V2_TENANT_A: frozenset({"LISTING_HEALTH_ENABLED"})}
    assert _pilot_id_problems(prod, pilot_switches, allow) == []


@pytest.mark.parametrize("env_name", ["staging", "prod"])
def test_v2_switches_forwarded(toolkit: Path, tmp_path: Path, env_name: str) -> None:
    """A dry run sends each V2 switch and the pilot id list to the api and the worker."""
    if env_name == "prod":
        _set_env(toolkit, "prod", WORKER_ENABLED="true", PIPELINE_REF=PIPELINE_SHA)
    out = _run(toolkit, tmp_path, env_name, "deploy", "--dry-run", "--sha", SHA).stdout
    by_role = {"api": _api_env(out), "worker": _worker_container(out)[0]}
    prod = env_name == "prod"
    for name, roles in V2_OFF.items():
        want = "false"
        if prod and name in V2_PROD_ON:
            want = "true"
        elif prod and name in V2_PROD_PILOT:
            want = "pilot"
        for role, env in by_role.items():
            if role in roles:
                assert env[name] == want, (name, role)
            else:
                assert name not in env, (name, role)
    want_ids = ",".join(PROD_PILOT_TENANT_IDS) if prod else ""
    for env in by_role.values():
        assert env["V2_PILOT_TENANT_IDS"] == want_ids


@pytest.mark.parametrize("name", list(V2_OFF))
def test_v2_pilot_values_reach_both_roles(toolkit: Path, tmp_path: Path, name: str) -> None:
    ids = f"{V2_TENANT_A},{V2_TENANT_B}"
    _set_env(toolkit, "staging", **{name: "pilot"}, V2_PILOT_TENANT_IDS=ids)
    out = _run(toolkit, tmp_path, "staging", "deploy", "--dry-run", "--sha", SHA).stdout
    for env in (_api_env(out), _worker_container(out)[0]):
        assert env[name] == "pilot"
        assert {other: env[other] for other in V2_OFF if other != name} == dict.fromkeys(
            set(V2_OFF) - {name}, "false"
        )
        assert env["V2_PILOT_TENANT_IDS"] == ids


@pytest.mark.parametrize(
    ("values", "message"),
    [
        ({"LISTING_HEALTH_ENABLED": "on"}, "LISTING_HEALTH_ENABLED must be true, false or pilot"),
        ({"LISTING_HEALTH_ENABLED": "yes"}, "LISTING_HEALTH_ENABLED must be true, false or pilot"),
        ({"MONITORING_ENABLED": "on"}, "MONITORING_ENABLED must be true, false or pilot"),
        ({"AI_SPEND_VIEW_ENABLED": "off"}, "AI_SPEND_VIEW_ENABLED must be true, false or pilot"),
        ({"COMPETITORS_ENABLED": "on"}, "COMPETITORS_ENABLED must be true, false or pilot"),
        ({"PROFIT_ENABLED": "on"}, "PROFIT_ENABLED must be true, false or pilot"),
        ({"PROFIT_ENABLED": "off"}, "PROFIT_ENABLED must be true, false or pilot"),
        ({"CATALOG_IMPORT_ENABLED": "yes"}, "CATALOG_IMPORT_ENABLED must be true, false or pilot"),
        (
            {"LISTING_HEALTH_FIXES_ENABLED": "on"},
            "LISTING_HEALTH_FIXES_ENABLED must be true, false or pilot",
        ),
        ({"V2_PILOT_TENANT_IDS": "test"}, "V2_PILOT_TENANT_IDS must be"),
        # quoted: the env file is sourced by bash
        ({"V2_PILOT_TENANT_IDS": f'"{V2_TENANT_A};{V2_TENANT_B}"'}, "V2_PILOT_TENANT_IDS must be"),
        ({"V2_PILOT_TENANT_IDS": f'"{V2_TENANT_A}, {V2_TENANT_B}"'}, "V2_PILOT_TENANT_IDS must be"),
        ({"V2_PILOT_TENANT_IDS": f"{V2_TENANT_A},"}, "V2_PILOT_TENANT_IDS must be"),
        ({"V2_PILOT_TENANT_IDS": V2_TENANT_A.upper()}, "V2_PILOT_TENANT_IDS must be"),
    ],
)
def test_v2_values_validated(
    toolkit: Path, tmp_path: Path, values: dict[str, str], message: str
) -> None:
    _set_env(toolkit, "staging", **values)
    result = _run(toolkit, tmp_path, "staging", "deploy", "--dry-run", "--sha", SHA)
    assert result.returncode != 0
    assert message in result.stderr


# ---- V2 engine-pin freeze (V2-DECISIONS 38a, 39; tech-lead doc v1.1 2.13) ----

# Engine refs known to have no evaluate_listing or propose_fix: with one pinned, prod scans end
# unavailable and no fix is drafted, so prod may run any of them while V2 is on. 3ed2bf6 is
# v0.8.4 (the prod pin), 1b417e1 is v0.8.3 (its documented rollback in prod.env). A new V1-only
# release or hotfix sha joins this set with its evidence in V2-DECISIONS; it never needs the gate.
V2_PRE_ENGINE_PIPELINE_REFS = frozenset(
    {
        "3ed2bf6a6226b62d6e544f6abfadfd8d1657643e",
        "1b417e131cce3b62bb26d7ba87b261abcdb556a6",
    }
)
V2_ENGINE_NO_FIX_PIPELINE_REFS = frozenset(
    {
        "79fc22e77a069c2d4647a2b1ed84e20e65ffe0e7",
        "66db10cb0402e9f1d6ce154a15510596e7af8d77",
    }
)
"""Engine refs with evaluate_listing but no propose_fix, allowed while the gate marker is off:
a scan is scored, and a fix request answers 409 before anything moves (the request refuses when
propose_fix is missing, PR #238). 79fc22e is v0.9.0, the health engine core (M2-01, M3-06,
M4-01; V1 eval gates identical to v0.8.4), pinned with the owner's OK (V2-DECISIONS 43), and the
rollback of 66db10c. 66db10c is v0.10.0 (P0-1: compliance `unknown`, overall `insufficient_data`;
still no propose_fix), and the rollback of the v0.11.0 pin d63f838, only together with
LISTING_HEALTH_FIXES_ENABLED=false. An engine with propose_fix is never listed here; it needs
V2_ENGINE_GATE_PASSED."""
V2_ENGINE_GATE_PASSED = True
"""The recorded marker that lets prod's PIPELINE_REF move to an engine with evaluate_listing or
propose_fix while a V2 switch is on. Flip it to True only in the PR that makes that bump, and only
once (1) a fix fails closed without a trusted re-score (health_fix_job step 7) and (2) the four fix
checks of the tech-lead doc v1.1 2.13 (deterministic, marketplace, re-score, regression) are
built and the engine has passed Ashish's gate, (3) a failed fix never changes the status of an
approved or published listing, and (4) the spend of a fix that fails after its paid calls is
still metered. The PR records the gate evidence and the owner's OK in V2-DECISIONS. Never flip it
for a rollback or a V1-only release: list that sha above.

Flipped with the v0.11.0 pin (mkos-pipeline #30 merge d63f838, propose_fix), V2-DECISIONS 44:
(1) and (3) hold by code: health_fix_job's re-score fails closed, and the listing status moves
only in the passing terminal branch. (2) The four checks are built (health_fix_job, fix_checks).
Ashish's gate was not run (its golden sets were never built): the owner waived it on 2026-12-17
and gave the OK, on this evidence: three review rounds on #30, the engine suite and all 13 CI eval
replays green, and a probe of the real engine through the backend's check_report, check_fix and
_salvage (every judge call metered, propose_fix triggered as designed, a failed proposal carrying
its run records). (4) holds with "meter a fix's failed re-score spend" and _store_raised (PIN-3).
Its rollback, v0.10.0 66db10c, goes only with LISTING_HEALTH_FIXES_ENABLED=false."""


def _engine_pin_problems(prod: dict[str, str], *, gate_passed: bool) -> list[str]:
    """While any V2 switch is on in prod (`true` or `pilot`), PIPELINE_REF stays a known
    pre-engine ref unless the gate marker is flipped."""
    on = [name for name in V2_OFF if prod.get(name, "false") != "false"]
    ref = prod.get("PIPELINE_REF")
    allowed = V2_PRE_ENGINE_PIPELINE_REFS | V2_ENGINE_NO_FIX_PIPELINE_REFS
    if on and not gate_passed and ref not in allowed:
        return [f"PIPELINE_REF={ref} is not a known pre-engine ref while {', '.join(on)} is on"]
    return []


def test_v2_engine_pin_frozen_as_committed(repo_root: Path) -> None:
    prod = _env_values(repo_root, "prod")
    assert _engine_pin_problems(prod, gate_passed=V2_ENGINE_GATE_PASSED) == []


def test_v2_engine_with_propose_fix_pinned_only_past_the_gate(repo_root: Path) -> None:
    """The v0.16.2 pin (propose_fix) is in neither known-ref set, so it stands on the gate marker
    alone (V2-DECISIONS 44), and the fixes switch it opens is on."""
    prod = _env_values(repo_root, "prod")
    assert prod["PIPELINE_REF"] == "ff21bc2bfa8a91c2a64bc063cd8dbdf20addb213"
    assert prod["PIPELINE_REF"] not in V2_PRE_ENGINE_PIPELINE_REFS | V2_ENGINE_NO_FIX_PIPELINE_REFS
    assert V2_ENGINE_GATE_PASSED
    assert _engine_pin_problems(prod, gate_passed=False) != []


@pytest.mark.parametrize("switch", ["true", "pilot"])
def test_v2_engine_pin_check_refuses_a_bump(repo_root: Path, switch: str) -> None:
    """Guard-must-fail: a bumped PIPELINE_REF while a V2 switch is on, the marker unflipped."""
    prod = {
        **_env_values(repo_root, "prod"),
        "LISTING_HEALTH_ENABLED": switch,
        "PIPELINE_REF": PIPELINE_SHA,
    }
    assert PIPELINE_SHA not in V2_PRE_ENGINE_PIPELINE_REFS | V2_ENGINE_NO_FIX_PIPELINE_REFS
    assert _engine_pin_problems(prod, gate_passed=False) != []
    assert _engine_pin_problems(prod, gate_passed=True) == []


@pytest.mark.parametrize("switch", ["true", "pilot"])
def test_v2_engine_pin_check_allows_the_documented_rollback(repo_root: Path, switch: str) -> None:
    """The v0.8.3 rollback named in prod.env passes with V2 on and the marker off."""
    text = (repo_root / DEPLOY / "prod.env").read_text(encoding="utf-8")
    rollback = "1b417e131cce3b62bb26d7ba87b261abcdb556a6"
    assert f"Rollback: v0.8.3 = {rollback}" in text
    prod = {
        **_env_values(repo_root, "prod"),
        "LISTING_HEALTH_ENABLED": switch,
        "PIPELINE_REF": rollback,
    }
    assert _engine_pin_problems(prod, gate_passed=False) == []


def test_v2_engine_pin_check_allows_a_bump_with_v2_off(repo_root: Path) -> None:
    prod = {
        **_env_values(repo_root, "prod"),
        **dict.fromkeys(V2_OFF, "false"),
        "PIPELINE_REF": PIPELINE_SHA,
    }
    assert _engine_pin_problems(prod, gate_passed=False) == []


def test_prod_pipeline_ref_comment_names_the_freeze(repo_root: Path) -> None:
    text = (repo_root / DEPLOY / "prod.env").read_text(encoding="utf-8")
    above = text.split("\nPIPELINE_REF=", 1)[0].splitlines()[-5:]
    assert any("FROZEN" in line for line in above)
    assert any("V2_ENGINE_GATE_PASSED" in line for line in above)


# ---- V2 Week 2 (design 0047 6.1): the monitor inert-rule deploy guard ----

INERT_SHA = "0123456789abcdef0123456789abcdef01234567"
# The released backend shas that carry the inert monitor rule: equal to deploy.sh's
# MONITORING_INERT_RELEASES, so adding one takes an edit in both places (with the release evidence);
# test_every_listed_inert_release_carries_the_rule then checks the rule at each listed sha.
MONITORING_INERT_RELEASES: tuple[str, ...] = (
    # 423928aa: the Week 2 release R-W2 (#259), released with every Week 2 switch false
    "423928aa8a5dfe6ede0e5f0ee156c897747faf2b",
    # 58484cb8: the fixes switch (#260), released with it false
    "58484cb880a028108bcf301c733eeaf51686ab27",
    # 2591655720b1: sign-up emails (#261), released 2026-12-16 (smoke OK); the rollback target the
    # Week 2 pilot flip recorded in prod.env
    "2591655720b186f90882bffa9e35b9eece8e5a24",
    # b7a3a7776e6f: the Staff pilot (#262, config only on top of 2591655720b1), released
    # 2026-12-17 (smoke OK); the rollback target the Week 2 all-brands flip records in prod.env
    "b7a3a7776e6f5fde8e35f75c321f82773f7914d3",
)


def _inert_releases(repo_root: Path) -> list[str]:
    text = (repo_root / DEPLOY / "deploy.sh").read_text(encoding="utf-8")
    found = re.search(r"^MONITORING_INERT_RELEASES=\(([^)]*)\)", text, re.MULTILINE)
    assert found, "deploy.sh has no MONITORING_INERT_RELEASES=(...) array"
    return found.group(1).split()


def test_monitoring_inert_guard_as_committed(repo_root: Path) -> None:
    """Prod runs MONITORING_ENABLED other than false only with a listed rollback target, and the
    Week 2 flip records the current prod release; each listed sha is a full 40-hex sha."""
    prod = _env_values(repo_root, "prod")
    releases = _inert_releases(repo_root)
    assert all(re.fullmatch(r"[0-9a-f]{40}", sha) for sha in releases)
    assert tuple(releases) == MONITORING_INERT_RELEASES
    if prod["MONITORING_ENABLED"] != "false":
        assert prod["MONITORING_ROLLBACK_SHA"] in releases
    assert prod["MONITORING_ROLLBACK_SHA"] == "" or prod["MONITORING_ROLLBACK_SHA"] in releases


@pytest.mark.parametrize("value", ["true", "pilot"])
@pytest.mark.parametrize("rollback", ["", INERT_SHA])
def test_monitoring_refused_in_prod_without_an_inert_rollback(
    toolkit: Path, tmp_path: Path, value: str, rollback: str
) -> None:
    """Guard-must-fail: prod MONITORING_ENABLED on or pilot while the recorded rollback target is
    blank or not a released sha with the inert rule stops before any revision."""
    _set_env(
        toolkit,
        "prod",
        WORKER_ENABLED="true",
        PIPELINE_REF=PIPELINE_SHA,
        MONITORING_ENABLED=value,
        MONITORING_ROLLBACK_SHA=rollback,
        V2_PILOT_TENANT_IDS=V2_TENANT_A if value == "pilot" else "",
    )
    result = _run(toolkit, tmp_path, "prod", "deploy", "--dry-run", "--sha", SHA)
    assert result.returncode != 0
    assert "needs MONITORING_ROLLBACK_SHA set to a released sha with the inert monitor rule" in (
        result.stderr
    )
    assert "run deploy" not in result.stdout


def test_monitoring_allowed_in_prod_with_an_inert_rollback(toolkit: Path, tmp_path: Path) -> None:
    """The guard passes once the rollback target is a listed release (the list narrowed here
    to a test-only sha)."""
    script = toolkit / "deploy.sh"
    text = script.read_text(encoding="utf-8")
    script.write_text(_listing_only(text, "MONITORING_INERT_RELEASES"), encoding="utf-8")
    _set_env(
        toolkit,
        "prod",
        WORKER_ENABLED="true",
        PIPELINE_REF=PIPELINE_SHA,
        MONITORING_ENABLED="true",
        MONITORING_ROLLBACK_SHA=INERT_SHA,
    )
    out = _run(toolkit, tmp_path, "prod", "deploy", "--dry-run", "--sha", SHA).stdout
    for env in (_api_env(out), _worker_container(out)[0]):
        assert env["MONITORING_ENABLED"] == "true"
        assert "MONITORING_ROLLBACK_SHA" not in env


def _listing_only(text: str, array: str) -> str:
    """deploy.sh `text` with the `array` of released shas replaced by INERT_SHA alone (exactly one
    substitution), as a test-only stand-in release."""
    new, count = re.subn(rf"^{array}=\([^)]*\)", f"{array}=({INERT_SHA})", text, flags=re.MULTILINE)
    assert count == 1, array
    return new


def _with_inert_release(toolkit: Path) -> None:
    script = toolkit / "deploy.sh"
    text = script.read_text(encoding="utf-8")
    script.write_text(_listing_only(text, "MONITORING_INERT_RELEASES"), encoding="utf-8")


@pytest.mark.parametrize(
    "rollback",
    ["", "fedcba9876543210fedcba9876543210fedcba98", INERT_SHA[:12], INERT_SHA + "0"],
)
def test_monitoring_refused_with_a_listed_release_but_another_rollback(
    toolkit: Path, tmp_path: Path, rollback: str
) -> None:
    """Guard-must-fail with a non-empty list: a blank rollback target, another full sha, a
    prefix of the listed sha or a longer string is refused; only an exact match passes."""
    _with_inert_release(toolkit)
    _set_env(
        toolkit,
        "prod",
        WORKER_ENABLED="true",
        PIPELINE_REF=PIPELINE_SHA,
        MONITORING_ENABLED="true",
        MONITORING_ROLLBACK_SHA=rollback,
    )
    result = _run(toolkit, tmp_path, "prod", "deploy", "--dry-run", "--sha", SHA)
    assert result.returncode != 0
    assert "needs MONITORING_ROLLBACK_SHA set to a released sha with the inert monitor rule" in (
        result.stderr
    )
    assert "run deploy" not in result.stdout


# What a release must carry to be listed in MONITORING_INERT_RELEASES: every V1 reader that could
# count a monitor row as blocking, plan work for it or move a listing status on it leaves the inert
# sources out. Path (from the repo root) -> the checks on that file's text at the released sha.
INERT_RULE_FILES: dict[str, tuple[tuple[str, str], ...]] = {
    "apps/api/app/repositories/listing_issues.py": (
        (r"INERT_ISSUE_SOURCES: Final = frozenset\(\{[^}]*\"monitor\"[^}]*\}\)", "monitor inert"),
    ),
    "apps/api/app/services/resolution/plan.py": (
        (r"INERT_SOURCES: Final = frozenset\(\{[^}]*ErrorSource\.MONITOR\.value", "planner inert"),
    ),
    "apps/api/app/services/resolution/read.py": (
        (r"def blocking_errors\([^)]*\)[^:]*:(?:(?!\ndef ).)*not in INERT_SOURCES", "read inert"),
    ),
    "apps/api/app/repositories/resolution.py": (
        (
            r"def open_severities\((?:(?!\n    async def ).)*not_in\(INERT_ISSUE_SOURCES\)",
            "preview unblock inert",
        ),
    ),
    "apps/api/app/services/inbox_groups.py": (
        (
            r"blocking=issue\.severity == \"error\" and issue\.source not in INERT_ISSUE_SOURCES",
            "inbox",
        ),
    ),
}


def _inert_rule_gaps(read: Callable[[str], str]) -> list[str]:
    """The inert-rule checks a tree fails; `read(path)` gives a file's text in that tree."""
    gaps = []
    for path, checks in INERT_RULE_FILES.items():
        text = read(path)
        for pattern, label in checks:
            if not re.search(pattern, text, re.DOTALL):
                gaps.append(f"{path}: {label}")
    return gaps


def test_the_inert_rule_check_passes_on_this_tree_and_fails_without_monitor(
    repo_root: Path,
) -> None:
    """The checker is not vacuous: this tree carries the rule, and the same tree with `monitor`
    taken out of any one place fails."""

    def here(path: str) -> str:
        return (repo_root / path).read_text(encoding="utf-8")

    assert _inert_rule_gaps(here) == []
    breaks = {
        "apps/api/app/repositories/listing_issues.py": ('{"health", "monitor"}', '{"health"}'),
        "apps/api/app/services/resolution/plan.py": (", ErrorSource.MONITOR.value", ""),
        "apps/api/app/services/resolution/read.py": (
            "r.source not in INERT_SOURCES",
            "r.source != 'health'",
        ),
        "apps/api/app/repositories/resolution.py": (
            "i.source.not_in(INERT_ISSUE_SOURCES),",
            "",
        ),
        "apps/api/app/services/inbox_groups.py": (
            " and issue.source not in INERT_ISSUE_SOURCES",
            "",
        ),
    }
    for broken, (old, new) in breaks.items():
        assert old in here(broken), broken

        def mutated(path: str, broken: str = broken, old: str = old, new: str = new) -> str:
            text = here(path)
            return text.replace(old, new) if path == broken else text

        assert [g.split(":")[0] for g in _inert_rule_gaps(mutated)] == [broken]


def _require_release_sha(repo_root: Path, sha: str) -> None:
    """A listed release must be readable to be checked. The api-tests shards check out one commit
    (shallow), so there the check is skipped; ci-meta checks out the full history
    (fetch-depth: 0) and runs it, so a missing or rule-less sha still fails CI."""
    git = ["git", "-C", str(repo_root)]
    if subprocess.run(
        [*git, "cat-file", "-e", f"{sha}^{{commit}}"], capture_output=True
    ).returncode:
        shallow = subprocess.run(
            [*git, "rev-parse", "--is-shallow-repository"], capture_output=True, text=True
        ).stdout.strip()
        if shallow == "true":
            pytest.skip(f"{sha} is not in this shallow checkout (ci-meta checks it)")


def test_every_listed_inert_release_carries_the_rule(repo_root: Path) -> None:
    """Each sha in MONITORING_INERT_RELEASES is checked at that sha (`git show`), so a release
    without the inert rule can never be listed as a safe rollback target."""
    for sha in MONITORING_INERT_RELEASES:
        _require_release_sha(repo_root, sha)

        def at_sha(path: str, sha: str = sha) -> str:
            return subprocess.run(
                ["git", "-C", str(repo_root), "show", f"{sha}:{path}"],
                check=True,
                capture_output=True,
                text=True,
            ).stdout

        assert _inert_rule_gaps(at_sha) == [], sha


@pytest.mark.parametrize("value", ["true", "pilot"])
def test_monitoring_guard_leaves_staging_alone(toolkit: Path, tmp_path: Path, value: str) -> None:
    ids = V2_TENANT_A if value == "pilot" else ""
    _set_env(toolkit, "staging", MONITORING_ENABLED=value, V2_PILOT_TENANT_IDS=ids)
    out = _run(toolkit, tmp_path, "staging", "deploy", "--dry-run", "--sha", SHA).stdout
    for env in (_api_env(out), _worker_container(out)[0]):
        assert env["MONITORING_ENABLED"] == value


# ---- V2 Week 2 (Bring into Kuinn): the adopted-publish rollback guard ----

# The released backend shas that carry the adopted-publish rule (an import-rooted listing is only
# ever sent a PATCH of its approved text diff): equal to deploy.sh's ADOPT_INERT_RELEASES, so adding
# one takes an edit in both places; test_every_listed_adopt_release_carries_the_rule then checks
# the rule at each listed sha.
ADOPT_INERT_RELEASES: tuple[str, ...] = (
    # 423928aa: the Week 2 release R-W2 (#259), released with every Week 2 switch false
    "423928aa8a5dfe6ede0e5f0ee156c897747faf2b",
    # 58484cb8: the fixes switch (#260), released with it false
    "58484cb880a028108bcf301c733eeaf51686ab27",
    # 2591655720b1: sign-up emails (#261), released 2026-12-16 (smoke OK); the rollback target the
    # Week 2 pilot flip recorded in prod.env
    "2591655720b186f90882bffa9e35b9eece8e5a24",
    # b7a3a7776e6f: the Staff pilot (#262, config only on top of 2591655720b1), released
    # 2026-12-17 (smoke OK); the rollback target the Week 2 all-brands flip records in prod.env
    "b7a3a7776e6f5fde8e35f75c321f82773f7914d3",
)
ADOPT_REFUSAL = "needs ADOPT_ROLLBACK_SHA set to a released sha with the adopted-publish rule"


def _adopt_releases(repo_root: Path) -> list[str]:
    text = (repo_root / DEPLOY / "deploy.sh").read_text(encoding="utf-8")
    found = re.search(r"^ADOPT_INERT_RELEASES=\(([^)]*)\)", text, re.MULTILINE)
    assert found, "deploy.sh has no ADOPT_INERT_RELEASES=(...) array"
    return found.group(1).split()


def _with_adopt_release(toolkit: Path) -> None:
    script = toolkit / "deploy.sh"
    text = script.read_text(encoding="utf-8")
    script.write_text(_listing_only(text, "ADOPT_INERT_RELEASES"), encoding="utf-8")


def test_adopt_guard_as_committed(repo_root: Path) -> None:
    """Prod runs LISTING_HEALTH_ADOPT_ENABLED other than false only with a listed rollback target,
    and the Week 2 flip records the current prod release; each listed sha is a full 40-hex sha."""
    prod = _env_values(repo_root, "prod")
    releases = _adopt_releases(repo_root)
    assert all(re.fullmatch(r"[0-9a-f]{40}", sha) for sha in releases)
    assert tuple(releases) == ADOPT_INERT_RELEASES
    if prod["LISTING_HEALTH_ADOPT_ENABLED"] != "false":
        assert prod["ADOPT_ROLLBACK_SHA"] in releases
    assert prod["ADOPT_ROLLBACK_SHA"] == "" or prod["ADOPT_ROLLBACK_SHA"] in releases


@pytest.mark.parametrize("value", ["true", "pilot"])
@pytest.mark.parametrize("rollback", ["", INERT_SHA])
def test_adopt_refused_in_prod_without_a_safe_rollback(
    toolkit: Path, tmp_path: Path, value: str, rollback: str
) -> None:
    """Guard-must-fail: prod adopt on or pilot while the recorded rollback target is blank or
    not a released sha with the adopted-publish rule stops before any revision."""
    _set_env(
        toolkit,
        "prod",
        WORKER_ENABLED="true",
        PIPELINE_REF=PIPELINE_SHA,
        LISTING_HEALTH_ADOPT_ENABLED=value,
        ADOPT_ROLLBACK_SHA=rollback,
        V2_PILOT_TENANT_IDS=V2_TENANT_A if value == "pilot" else "",
    )
    result = _run(toolkit, tmp_path, "prod", "deploy", "--dry-run", "--sha", SHA)
    assert result.returncode != 0
    assert ADOPT_REFUSAL in result.stderr
    assert "run deploy" not in result.stdout


@pytest.mark.parametrize(
    "rollback",
    ["", "fedcba9876543210fedcba9876543210fedcba98", INERT_SHA[:12], INERT_SHA + "0"],
)
def test_adopt_refused_with_a_listed_release_but_another_rollback(
    toolkit: Path, tmp_path: Path, rollback: str
) -> None:
    _with_adopt_release(toolkit)
    _set_env(
        toolkit,
        "prod",
        WORKER_ENABLED="true",
        PIPELINE_REF=PIPELINE_SHA,
        LISTING_HEALTH_ADOPT_ENABLED="true",
        ADOPT_ROLLBACK_SHA=rollback,
    )
    result = _run(toolkit, tmp_path, "prod", "deploy", "--dry-run", "--sha", SHA)
    assert result.returncode != 0
    assert ADOPT_REFUSAL in result.stderr
    assert "run deploy" not in result.stdout


def test_adopt_allowed_in_prod_with_a_safe_rollback(toolkit: Path, tmp_path: Path) -> None:
    """The guard passes once the rollback target is a listed release; the target itself never
    reaches a container."""
    _with_adopt_release(toolkit)
    _set_env(
        toolkit,
        "prod",
        WORKER_ENABLED="true",
        PIPELINE_REF=PIPELINE_SHA,
        LISTING_HEALTH_ADOPT_ENABLED="true",
        ADOPT_ROLLBACK_SHA=INERT_SHA,
    )
    out = _run(toolkit, tmp_path, "prod", "deploy", "--dry-run", "--sha", SHA).stdout
    for env in (_api_env(out), _worker_container(out)[0]):
        assert env["LISTING_HEALTH_ADOPT_ENABLED"] == "true"
        assert "ADOPT_ROLLBACK_SHA" not in env


@pytest.mark.parametrize("value", ["true", "pilot"])
def test_adopt_guard_leaves_staging_alone(toolkit: Path, tmp_path: Path, value: str) -> None:
    ids = V2_TENANT_A if value == "pilot" else ""
    _set_env(toolkit, "staging", LISTING_HEALTH_ADOPT_ENABLED=value, V2_PILOT_TENANT_IDS=ids)
    out = _run(toolkit, tmp_path, "staging", "deploy", "--dry-run", "--sha", SHA).stdout
    for env in (_api_env(out), _worker_container(out)[0]):
        assert env["LISTING_HEALTH_ADOPT_ENABLED"] == value


# What a release must carry to be listed in ADOPT_INERT_RELEASES: the publish worker reads whether
# a listing is import-rooted and, for one that is, plans only the approved text diff.
ADOPT_RULE_FILES: dict[str, tuple[tuple[str, str], ...]] = {
    "apps/api/app/repositories/listings.py": (
        (r"def import_rooted_select\((?:(?!\n    def ).)*v\.origin == \"import\"", "import root"),
    ),
    "apps/api/app/services/listing_health/adopt.py": ((r"async def is_adopted\(", "adopted read"),),
    "apps/api/app/workers/publish.py": (
        (r"adopted = await is_adopted\(uow, listing\.id\)", "publish reads adopted"),
        (r"adopted_patch_paths\(published, approved\)", "publish patches the text diff"),
    ),
}


def _adopt_rule_gaps(read: Callable[[str], str]) -> list[str]:
    gaps = []
    for path, checks in ADOPT_RULE_FILES.items():
        text = read(path)
        for pattern, label in checks:
            if not re.search(pattern, text, re.DOTALL):
                gaps.append(f"{path}: {label}")
    return gaps


def test_the_adopt_rule_check_passes_on_this_tree_and_fails_without_it(repo_root: Path) -> None:
    def here(path: str) -> str:
        return (repo_root / path).read_text(encoding="utf-8")

    assert _adopt_rule_gaps(here) == []
    breaks = {
        "apps/api/app/repositories/listings.py": ('v.origin == "import"', 'v.origin == "x"'),
        "apps/api/app/workers/publish.py": ("adopted_patch_paths(published, approved)", "[]"),
    }
    for broken, (old, new) in breaks.items():
        assert old in here(broken), broken

        def mutated(path: str, broken: str = broken, old: str = old, new: str = new) -> str:
            text = here(path)
            return text.replace(old, new) if path == broken else text

        assert [g.split(":")[0] for g in _adopt_rule_gaps(mutated)] == [broken]


def test_every_listed_adopt_release_carries_the_rule(repo_root: Path) -> None:
    for sha in ADOPT_INERT_RELEASES:
        _require_release_sha(repo_root, sha)

        def at_sha(path: str, sha: str = sha) -> str:
            return subprocess.run(
                ["git", "-C", str(repo_root), "show", f"{sha}:{path}"],
                check=True,
                capture_output=True,
                text=True,
            ).stdout

        assert _adopt_rule_gaps(at_sha) == [], sha


# ---- V2 (v2-3 T31): the listing-health scan budget ----

SCAN_CAPS = {"HEALTH_SCAN_DAILY_BUDGET_USD": "2.00", "HEALTH_SCAN_TENANT_DAILY_BUDGET_USD": "0.50"}


@pytest.mark.parametrize("env_name", ["staging", "prod"])
def test_scan_budget_committed_and_forwarded(
    repo_root: Path, toolkit: Path, tmp_path: Path, env_name: str
) -> None:
    values = _env_values(repo_root, env_name)
    for name, value in SCAN_CAPS.items():
        assert values[name] == value, name
    if env_name == "prod":
        _set_env(toolkit, "prod", WORKER_ENABLED="true", PIPELINE_REF=PIPELINE_SHA)
    out = _run(toolkit, tmp_path, env_name, "deploy", "--dry-run", "--sha", SHA).stdout
    for env in (_api_env(out), _worker_container(out)[0]):
        for name, value in SCAN_CAPS.items():
            assert env[name] == value, name


def test_scan_budget_blank_keeps_the_defaults(toolkit: Path, tmp_path: Path) -> None:
    _set_env(toolkit, "staging", **dict.fromkeys(SCAN_CAPS, ""))
    out = _run(toolkit, tmp_path, "staging", "deploy", "--dry-run", "--sha", SHA).stdout
    for env in (_api_env(out), _worker_container(out)[0]):
        assert not set(SCAN_CAPS) & set(env)


@pytest.mark.parametrize("value", ["0", "0.00", "-1", "nan", "inf", "2,00", "abc"])
@pytest.mark.parametrize("name", sorted(SCAN_CAPS))
def test_scan_budget_validated(toolkit: Path, tmp_path: Path, name: str, value: str) -> None:
    _set_env(toolkit, "staging", **{name: value})
    result = _run(toolkit, tmp_path, "staging", "deploy", "--dry-run", "--sha", SHA)
    assert result.returncode != 0
    assert f"{name} must be a positive USD amount" in result.stderr


def test_switch_maps_share_no_name() -> None:
    assert not set(PROD_BC_ON) & set(V2_OFF)
    assert not set(PROD_BC_ON) & set(V2_PROD_PILOT)
    assert set(V2_PROD_PILOT) <= set(V2_OFF)
    assert set(V2_OFF) >= V2_PROD_ON
    assert not V2_PROD_ON & set(V2_PROD_PILOT)


def test_v2_switch_lists_name_the_same_switches(repo_root: Path) -> None:
    # A switch added to `V2Switch` but not to deploy.sh's `V2_SWITCHES` (or to `V2_OFF`) would
    # never reach staging or prod, and its pilot would silently not work.
    from app.core.flags import V2_SWITCHES as FLAG_SWITCHES

    text = (repo_root / DEPLOY / "deploy.sh").read_text(encoding="utf-8")
    found = re.search(r"^V2_SWITCHES=\(([^)]*)\)", text, re.MULTILINE)
    assert found, "deploy.sh has no V2_SWITCHES=(...) array"
    deploy_switches = found.group(1).split()
    assert len(deploy_switches) == len(set(deploy_switches))
    assert set(deploy_switches) == set(FLAG_SWITCHES)
    assert set(V2_OFF) == set(FLAG_SWITCHES)


# ---- V1 hardening #9: the worker's size and its parallel image check children ----


def test_prod_worker_size_and_image_children(
    toolkit: Path, tmp_path: Path, clean_env: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """prod.env sizes the worker at 2 vCPU / 4 GiB with two image children, and the worker env
    carries the limit and still boots."""
    _set_env(toolkit, "prod", WORKER_ENABLED="true", PIPELINE_REF=PIPELINE_SHA)
    out = _run(toolkit, tmp_path, "prod", "deploy", "--dry-run", "--sha", SHA).stdout
    spec: dict[str, Any] = _worker_spec(out)
    container = spec["spec"]["template"]["spec"]["containers"][0]
    assert container["resources"]["limits"] == {"cpu": "2", "memory": "4Gi"}
    env, secrets = _worker_container(out)
    assert env["IMAGE_CHECK_CONCURRENCY"] == "2"
    assert "IMAGE_CHECK_CONCURRENCY" not in _api_env(out)
    monkeypatch.setattr("app.core.config._pipeline_stub_installed", lambda: False)
    _boot(monkeypatch, env, secrets)
    flags = _run(
        toolkit, tmp_path, "prod", "deploy", "--dry-run", "--sha", SHA, worker_deploy=True
    ).stdout
    line = next(line for line in flags.splitlines() if "run worker-pools deploy" in line)
    assert "--cpu=2 " in line and "--memory=4Gi " in line


def test_staging_worker_keeps_one_image_child(toolkit: Path, tmp_path: Path) -> None:
    out = _run(toolkit, tmp_path, "staging", "deploy", "--dry-run", "--sha", SHA).stdout
    env, _secrets = _worker_container(out)
    assert "IMAGE_CHECK_CONCURRENCY" not in env


@pytest.mark.parametrize(
    ("values", "message"),
    [
        ({"IMAGE_CHECK_CONCURRENCY": "5"}, "IMAGE_CHECK_CONCURRENCY must be 1 to 4"),
        ({"IMAGE_CHECK_CONCURRENCY": "two"}, "IMAGE_CHECK_CONCURRENCY must be 1 to 4"),
        (
            {"IMAGE_CHECK_CONCURRENCY": "2", "WORKER_MEMORY": "2Gi"},
            "IMAGE_CHECK_CONCURRENCY=2 needs WORKER_MEMORY of at least 3Gi",
        ),
        (
            {"IMAGE_CHECK_CONCURRENCY": "2", "WORKER_MEMORY": "4096Mi"},
            "IMAGE_CHECK_CONCURRENCY=2 needs WORKER_MEMORY of at least 3Gi",
        ),
        (
            {"IMAGE_CHECK_CONCURRENCY": "2", "WORKER_CPU": "1"},
            "IMAGE_CHECK_CONCURRENCY=2 needs WORKER_CPU of at least 2",
        ),
    ],
)
def test_image_children_need_the_memory_and_cpu(
    toolkit: Path, tmp_path: Path, values: dict[str, str], message: str
) -> None:
    _set_env(toolkit, "prod", **values)
    result = _run(toolkit, tmp_path, "prod", "deploy", "--dry-run", "--sha", SHA)
    assert result.returncode != 0
    assert message in result.stderr


def test_v2_no_fix_engine_refs_are_not_pre_engine_refs() -> None:
    assert not V2_ENGINE_NO_FIX_PIPELINE_REFS & V2_PRE_ENGINE_PIPELINE_REFS


@pytest.mark.parametrize("switch", ["true", "pilot"])
def test_v2_engine_pin_check_allows_the_documented_engine_rollback(
    repo_root: Path, switch: str
) -> None:
    """The v0.8.4 rollback named for the engine pin passes with V2 on and the marker off."""
    text = (repo_root / DEPLOY / "prod.env").read_text(encoding="utf-8")
    rollback = "3ed2bf6a6226b62d6e544f6abfadfd8d1657643e"
    assert f"Rollback: v0.8.4 = {rollback}" in text
    prod = {
        **_env_values(repo_root, "prod"),
        "LISTING_HEALTH_ENABLED": switch,
        "PIPELINE_REF": rollback,
    }
    assert _engine_pin_problems(prod, gate_passed=False) == []


@pytest.mark.parametrize("switch", ["true", "pilot"])
def test_v2_engine_pin_check_allows_the_documented_v0_10_rollback(
    repo_root: Path, switch: str
) -> None:
    """The v0.10.0 rollback named for the v0.11.0 pin passes with V2 on and the marker off, and
    prod.env names it only together with the fixes switch off."""
    text = (repo_root / DEPLOY / "prod.env").read_text(encoding="utf-8")
    rollback = "66db10cb0402e9f1d6ce154a15510596e7af8d77"
    assert (
        f"Rollback: v0.10.0 = {rollback} (only together with LISTING_HEALTH_FIXES_ENABLED=false)"
        in text
    )
    assert rollback in V2_ENGINE_NO_FIX_PIPELINE_REFS
    prod = {
        **_env_values(repo_root, "prod"),
        "LISTING_HEALTH_ENABLED": switch,
        "LISTING_HEALTH_FIXES_ENABLED": "false",
        "PIPELINE_REF": rollback,
    }
    assert _engine_pin_problems(prod, gate_passed=False) == []


@pytest.mark.parametrize("switch", ["true", "pilot"])
def test_v2_engine_pin_check_allows_the_documented_v0_9_rollback(
    repo_root: Path, switch: str
) -> None:
    """The v0.9.0 rollback named for the v0.10.0 pin passes with V2 on and the marker off."""
    text = (repo_root / DEPLOY / "prod.env").read_text(encoding="utf-8")
    rollback = "79fc22e77a069c2d4647a2b1ed84e20e65ffe0e7"
    assert f"Rollback: v0.9.0 = {rollback}" in text
    prod = {
        **_env_values(repo_root, "prod"),
        "LISTING_HEALTH_ENABLED": switch,
        "PIPELINE_REF": rollback,
    }
    assert _engine_pin_problems(prod, gate_passed=False) == []


# ---- ADR-0019 amendment (16 Dec 2026): the sign-up mails through Resend ----

EMAIL_OWNER = "mukul@kuinn.in"


@pytest.mark.parametrize("env_name", ["staging", "prod"])
def test_env_files_ship_the_email_switch(repo_root: Path, env_name: str) -> None:
    """prod mails (owner decision 16 Dec 2026) with replies and the admin mail to the landing
    page address; staging does not. No file names the key or an angle-bracket sender."""
    values = _env_values(repo_root, env_name)
    on = env_name == "prod"
    assert values["EMAIL_ENABLED"] == ("true" if on else "false")
    assert (
        values["EMAIL_REPLY_TO"] == values["EMAIL_ADMIN_NOTIFY_TO"] == (EMAIL_OWNER if on else "")
    )
    assert "RESEND_API_KEY" not in values and "EMAIL_FROM" not in values
    text = (repo_root / DEPLOY / f"{env_name}.env").read_text(encoding="utf-8")
    assert "notify.kuinn.in domain" in text and "verified in Resend" in text


def test_email_on_binds_the_key_to_api_and_worker_and_boots(
    toolkit: Path, tmp_path: Path, clean_env: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _set_env(toolkit, "prod", WORKER_ENABLED="true", PIPELINE_REF=PIPELINE_SHA)
    out = _run(toolkit, tmp_path, "prod", "deploy", "--dry-run", "--sha", SHA).stdout
    assert "deploy: email guard: skipped (dry run)" in out
    env = _api_env(out)
    assert env["EMAIL_ENABLED"] == "true" and env["EMAIL_REPLY_TO"] == EMAIL_OWNER
    assert "EMAIL_ADMIN_NOTIFY_TO" not in env and "EMAIL_FROM" not in env
    deploy = next(line for line in out.splitlines() if line.startswith("+ gcloud run deploy "))
    secrets = _secret_names(deploy)
    assert "RESEND_API_KEY" in secrets
    worker_env, worker_secrets = _worker_container(out)
    assert worker_env["EMAIL_ENABLED"] == "true"
    assert worker_env["EMAIL_ADMIN_NOTIFY_TO"] == EMAIL_OWNER
    assert "RESEND_API_KEY" in worker_secrets
    assert SECRET_VALUES["RESEND_API_KEY"] not in out
    _boot(monkeypatch, env, secrets)
    from app.core.config import get_settings
    from app.core.email import sender_from_settings

    settings = get_settings()
    assert settings.email_from == "Kuinn <no-reply@notify.kuinn.in>"
    assert sender_from_settings().enabled
    setup = _run(toolkit, tmp_path, "prod", "setup", "--dry-run", "--sha", SHA).stdout
    for account in ("aimos-api", "aimos-worker"):
        assert "RESEND_API_KEY" in _secret_grants(setup, account), account
    for account in ("aimos-ops", "aimos-maint", "aimos-migrate"):
        assert "RESEND_API_KEY" not in _secret_grants(setup, account), account
    assert 'bash -c \'read -rsp "RESEND_API_KEY: " v; echo; printf %s "$v" | ' in setup


def test_email_on_without_an_admin_recipient_keeps_the_worker_unbound(
    toolkit: Path, tmp_path: Path
) -> None:
    _set_env(
        toolkit, "prod", WORKER_ENABLED="true", PIPELINE_REF=PIPELINE_SHA, EMAIL_ADMIN_NOTIFY_TO=""
    )
    out = _run(toolkit, tmp_path, "prod", "deploy", "--dry-run", "--sha", SHA).stdout
    deploy = next(line for line in out.splitlines() if line.startswith("+ gcloud run deploy "))
    assert "RESEND_API_KEY" in _secret_names(deploy)
    worker_env, worker_secrets = _worker_container(out)
    assert "RESEND_API_KEY" not in worker_secrets
    assert "EMAIL_ADMIN_NOTIFY_TO" not in worker_env


def test_email_off_binds_and_asks_nothing(
    toolkit: Path, tmp_path: Path, clean_env: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    out = _run(toolkit, tmp_path, "staging", "deploy", "--dry-run", "--sha", SHA).stdout
    assert "deploy: email guard: the sign-up mails are off" in out
    env = _api_env(out)
    assert env["EMAIL_ENABLED"] == "false" and "EMAIL_REPLY_TO" not in env
    deploy = next(line for line in out.splitlines() if line.startswith("+ gcloud run deploy "))
    secrets = _secret_names(deploy)
    assert "RESEND_API_KEY" not in secrets
    _boot(monkeypatch, env, secrets)
    setup = _run(toolkit, tmp_path, "staging", "setup", "--dry-run", "--sha", SHA).stdout
    for account in ("aimos-api", "aimos-worker"):
        assert "RESEND_API_KEY" not in _secret_grants(setup, account), account
    assert 'read -rsp "RESEND_API_KEY: "' not in setup


@pytest.mark.parametrize(
    ("values", "message"),
    [
        ({"EMAIL_ENABLED": "on"}, "EMAIL_ENABLED must be true or false"),
        ({"EMAIL_REPLY_TO": "mukul"}, "must be plain addresses"),
        ({"EMAIL_ADMIN_NOTIFY_TO": "'Mukul <mukul@kuinn.in>'"}, "must be plain addresses"),
    ],
)
def test_email_bad_values_stop_the_deploy(
    toolkit: Path, tmp_path: Path, values: dict[str, str], message: str
) -> None:
    _set_env(toolkit, "prod", **values)
    result = _run(toolkit, tmp_path, "prod", "deploy", "--dry-run", "--sha", SHA)
    assert result.returncode != 0
    assert message in result.stderr
