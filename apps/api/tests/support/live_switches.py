"""The feature switches as production sets them, for a test run on the fake marketplace.

`live_switches()` reads only the names in `FEATURE_SWITCHES` from `scripts/deploy/gcp/prod.env`,
and only a switch word (on, off, pilot or a named mode). Any other value is refused by name, so
no id, address or secret can leave the file. A switch the file does not set has its code default
in production, and gets it here too: a local `.env` turns some of them on.

`NOT_COPIED` names every other setting production sets, with the reason a test run cannot have it.
`tests/meta/test_live_switch_differences.py` keeps the two lists complete.

A whole run on the live set, with Amazon's own error list in place of a test's own rows:

    PYTHONPATH=apps/api PYTEST_ADDOPTS="-p tests.support.live_switches" pytest <files>

Without that option nothing here runs. A test that sets a switch itself still wins. One set-up
step differs from production: the test worlds make products without photos, so a photo or size
chart that is missing altogether does not stop their approval (`test_photo_views_gate.py` tests
that rule with real photo rows).
"""

from __future__ import annotations

import dataclasses
import functools
import re
from collections.abc import Iterator
from pathlib import Path
from typing import Any, Final

import pytest
from tests.support.paths import repo_root

DEPLOY: Final = repo_root(Path(__file__)) / "scripts" / "deploy" / "gcp"
PROD_ENV: Final = DEPLOY / "prod.env"

FEATURE_SWITCHES: Final[tuple[str, ...]] = (
    "TENANT_CREATE_ENABLED",
    "SIZE_CHART_READ_ENABLED",
    "CATEGORY_SUGGEST_ENABLED",
    "CATEGORY_SUGGEST_MODEL",
    "COLUMN_MAP_AI_ENABLED",
    "CATEGORY_LAMPS_ENABLED",
    "PHOTO_QA_ENABLED",
    "PHOTO_READ_ON_UPLOAD_ENABLED",
    "PHOTO_VIEWS_ENABLED",
    "PHOTO_MATCH_ENABLED",
    "INBOX_GROUPS_ENABLED",
    "SHEET_PHOTOS_ENABLED",
    "MKOS_CONTENT_V5",
    "LISTING_HEALTH_ENABLED",
    "CATALOG_IMPORT_ENABLED",
    "MONITORING_ENABLED",
    "LISTING_HEALTH_ADOPT_ENABLED",
    "KEYWORDS_ENABLED",
    "NEW_CATEGORIES_ENABLED",
    "CATEGORY_REQUESTS_ENABLED",
    "AI_SPEND_VIEW_ENABLED",
    "LISTING_HEALTH_FIXES_ENABLED",
    "COMPETITORS_ENABLED",
    "PROFIT_ENABLED",
    "IMAGE_EDIT_ENABLED",
    "CREATION_GATE_MODE",
    "HEALTH_SCAN_FRESH_READ_ENABLED",
    "LISTING_HEALTH_PRUNE_ENABLED",
    "AMAZON_VALIDATION_PREVIEW_ENABLED",
    "AMAZON_CATALOG_PRECHECK_ENABLED",
    "AMAZON_PUBLISH_ENABLED",
    "AMAZON_PREVIEW_ONEOFF",
    "FLIPKART_ENABLED",
    "MARKETPLACE_ERROR_DIAGNOSIS_ENABLED",
)

_WORDS: Final = frozenset(
    {"true", "false", "on", "off", "pilot", "score", "fix", "vision", "text"}
)  # fmt: skip

_ROLE = "names the deployment; a test run is local and picks its own role"
_SIGN_IN = "sign-in: needs the live identity provider or a second factor"
_EDGE = "the live web address or edge; a test calls the app directly"
_STORAGE = "the live bucket or key store; a test uses the local store"
_MODEL = "the live model route and its key; a test uses the pipeline stub"
_MAIL = "the live mail sender and its addresses; a test sends no mail"
_AMAZON = "the live Amazon app or address; a test talks to the fake marketplace"
_LIMIT = "a daily or rate limit, not a feature; a test sets the limit it checks"
_FIXED = "no deployment sets it: the code default runs in production and in tests"

NOT_COPIED: Final[dict[str, str]] = {
    "APP_ENV": _ROLE,
    "APP_ROLE": _ROLE,
    "APP_NAME": _ROLE,
    "GIT_SHA": _ROLE,
    "GCP_PROJECT_ID": _ROLE,
    "GCP_REGION": _ROLE,
    "LOG_FORMAT": _ROLE,
    "LOG_LEVEL": _ROLE,
    "OTEL_SERVICE_NAME": _ROLE,
    "ADMIN_ENABLED": "the staff panel never mounts in production; its own tests turn it on",
    "MFA_ENFORCEMENT": _SIGN_IN,
    "MFA_GRACE_UNTIL": _SIGN_IN,
    "GOOGLE_OAUTH_ENABLED": _SIGN_IN,
    "GOOGLE_OAUTH_CLIENT_ID": _SIGN_IN,
    "JWT_ISSUER": _SIGN_IN,
    "ALLOWED_ORIGINS": _EDGE,
    "DASHBOARD_BASE_URL": _EDGE,
    "ORIGIN_AUTH": _EDGE,
    "SECRET_MANAGER_ENABLED": _STORAGE,
    "STORAGE_BACKEND": _STORAGE,
    "S3_ENDPOINT_URL": _STORAGE,
    "GCS_BUCKET_CSV": _STORAGE,
    "GCS_BUCKET_IMAGES": _STORAGE,
    "GCS_BUCKET_IMAGES_PUBLIC": _STORAGE,
    "GCS_BUCKET_SUBMISSIONS": _STORAGE,
    "IMAGE_PUBLIC_BASE_URL": _STORAGE,
    "KMS_KEY_URI": _STORAGE,
    "MFA_KMS_KEY_URI": _STORAGE,
    "LLM_GATEWAY": _MODEL,
    "LLM_PROVIDER": _MODEL,
    "LLM_MODEL_DEFAULT": _MODEL,
    "LLM_MODEL_VISION": _MODEL,
    "LLM_MODEL_VISION_SIZE_CHART": _MODEL,
    "LLM_MODEL_IMAGE_EDIT": _MODEL,
    "EMAIL_ENABLED": _MAIL,
    "EMAIL_FROM": _MAIL,
    "EMAIL_REPLY_TO": _MAIL,
    "EMAIL_ADMIN_NOTIFY_TO": _MAIL,
    "AMAZON_APP_ID": _AMAZON,
    "AMAZON_CLIENT_ID": _AMAZON,
    "AMAZON_AUTHORIZE_URL": _AMAZON,
    "AMAZON_SPAPI_ENDPOINT": _AMAZON,
    "AMAZON_OAUTH_REDIRECT_URI": _AMAZON,
    "AMAZON_USE_SANDBOX": _AMAZON,
    "AMAZON_PTD_TENANT_SLUGS": "names live brands; a test names its own",
    "V2_PILOT_TENANT_IDS": "live brand ids; a `pilot` switch is therefore off for a test brand",
    "FLIPKART_OAUTH_REDIRECT_URI": "the live address of a marketplace that is off",
    "LLM_DAILY_BUDGET_USD": _LIMIT,
    "LLM_TENANT_DAILY_BUDGET_USD": _LIMIT,
    "HEALTH_SCAN_DAILY_BUDGET_USD": _LIMIT,
    "HEALTH_SCAN_TENANT_DAILY_BUDGET_USD": _LIMIT,
    "IMAGE_EDIT_TENANT_DAILY_LIMIT": _LIMIT,
    "IMAGE_EDIT_PLATFORM_DAILY_SHARE": _LIMIT,
    "IMAGE_CHECK_CONCURRENCY": _LIMIT,
    "RATE_LIMIT_PER_TENANT_PER_MIN": _LIMIT,
    "TENANT_CREATE_MAX_OWNED": _LIMIT,
    "ADMIN_READ_ONLY": _FIXED,
    "API_V1_PREFIX": _FIXED,
    "DATABASE_ECHO": _FIXED,
    "JWT_ALGORITHM": _FIXED,
    "LLM_PROVIDER_VISION": _FIXED,
    "OTEL_TRACES_SAMPLER": _FIXED,
    "PASSWORD_HASH_SCHEME": _FIXED,
}


def _code_default(name: str) -> str:
    from app.core.config import Settings

    value = Settings.model_fields[name.lower()].default
    return str(value).lower() if isinstance(value, bool) else str(value)


def live_switches(path: Path = PROD_ENV) -> dict[str, str]:
    """Each feature switch and its live value, in the order of `FEATURE_SWITCHES`."""
    found: dict[str, str] = {}
    for line in path.read_text(encoding="utf-8").splitlines():
        name, equals, value = line.partition("=")
        if equals and name in FEATURE_SWITCHES:
            word = value.strip().strip("\"'").lower()
            if word not in _WORDS:
                raise ValueError(f"{name} is not a switch word")
            found[name] = word
    return {name: found.get(name) or _code_default(name) for name in FEATURE_SWITCHES}


def live_setting_names() -> set[str]:
    """The names (never a value) of the app settings the production deploy sets: the lines of
    `prod.env` and what `deploy.sh` gives an api or a worker (`app_env`)."""
    from app.core.config import Settings

    fields = {name.upper() for name in Settings.model_fields}
    lines = PROD_ENV.read_text(encoding="utf-8").splitlines()
    names = {line.partition("=")[0] for line in lines if "=" in line and line[:1].isupper()}
    script = (DEPLOY / "deploy.sh").read_text(encoding="utf-8")
    body = script.split("\napp_env() {", 1)[1].split("\n}\n", 1)[0]
    code = "\n".join(line for line in body.splitlines() if not line.lstrip().startswith("#"))
    return fields & (names | set(re.findall(r"[A-Z][A-Z0-9_]+", code)))


def apply_live_switches(monkeypatch: pytest.MonkeyPatch) -> None:
    """The live set in the environment of one test."""
    from app.core.config import get_settings

    for name, value in live_switches().items():
        monkeypatch.setenv(name, value)
    get_settings.cache_clear()


# ---- the whole run (`-p tests.support.live_switches`) ----


@functools.cache
def amazon_error_rows() -> tuple[Any, ...]:
    """The committed Amazon error list as the adapter reads it."""
    from app.adapters.error_map import ErrorMapRow
    from app.cli import ERROR_MAP_AMAZON_PATH
    from app.db.platform_loads import load_error_map_file

    names = [f.name for f in dataclasses.fields(ErrorMapRow) if f.name != "marketplace"]
    return tuple(
        ErrorMapRow(marketplace=r.marketplace.value, **{n: getattr(r, n) for n in names})
        for r in load_error_map_file(ERROR_MAP_AMAZON_PATH)
    )


@pytest.fixture(autouse=True)
def _live_run(request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """The live switches, and Amazon's error list where a test world builds an adapter: the real
    adapter over the fake marketplace (which keeps its one made-up retry code) and `FakeAdapter`."""
    from app.adapters.error_map import ErrorMapper
    from app.adapters.fake import FakeAdapter
    from app.core.config import get_settings
    from app.services import photo_views
    from tests.integration import failure_support

    apply_live_switches(monkeypatch)
    own_rows = failure_support._error_map
    monkeypatch.setattr(failure_support, "_error_map", lambda: (*own_rows(), *amazon_error_rows()))
    build = FakeAdapter.__init__

    def with_amazon_rows(self: Any, *args: Any, **kwargs: Any) -> None:
        build(self, *args, **kwargs)
        if not kwargs.get("error_map_rows"):
            self._map = ErrorMapper(amazon_error_rows())

    monkeypatch.setattr(FakeAdapter, "__init__", with_amazon_rows)
    if "photo_views" not in request.node.nodeid:
        every_finding = photo_views.findings

        def without_missing_views(*args: Any, **kwargs: Any) -> tuple[Any, ...]:
            return tuple(
                f
                for f in every_finding(*args, **kwargs)
                if not (f.raw_code or "").startswith(photo_views.VIEW_RAW_PREFIX)
            )

        monkeypatch.setattr(photo_views, "findings", without_missing_views)
    yield
    get_settings.cache_clear()
