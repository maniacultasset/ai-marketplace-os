"""THE env register (docs/canon/ENV.md). Nothing else in the codebase reads the environment.

- One field per ENV.md row, in register order, and `extra="forbid"`: an unknown key in `.env`
  aborts the boot.
- `get_settings()` is the only place that constructs `Settings`. It aborts the process with a
  `SystemExit` whose message holds env-var names and error types only, never a value.
- Boot requirements depend on `APP_ROLE` (ADR-0013 §1): `api` needs DATABASE_URL and JWT_SECRET,
  `worker` needs DATABASE_URL, `migrate` needs ALEMBIC_DATABASE_URL, `shell` nothing more.
  Outside `APP_ENV=local`, `api` and `worker` also need SENTRY_DSN (CANON-ADDENDUM.md §14); a
  blank value counts as missing. They also need a KMS_KEY_URI naming the one token key
  (CANON.md:70), refuse KMS_LOCAL_DEV_KEY (any role), and refuse an http or loopback marketplace
  authorize/token URL or DASHBOARD_BASE_URL (S15). Off local, a JWT_SECRET (and, with the admin
  on, an ADMIN_SESSION_SECRET) must carry no whitespace and 32+ characters measured unstripped
  (audit PROD-1; a character-variety floor waits on TEAM-QUESTIONS T132). The api also needs
  https non-loopback ALLOWED_ORIGINS (exact origins, never `*`) and JWT_ISSUER (PROD-2).
  Numeric settings carry lower bounds in every env (PROD-3). A worker off local also needs the
  vision provider's key (B2): OpenAI, the only provider with a vision model, and the generation
  provider's key (`LLM_PROVIDER`; ADR-0024). Under `LLM_GATEWAY=openrouter` those three keys are
  replaced by one, OPENROUTER_API_KEY, every model call goes to the pinned OPENROUTER_BASE_URL,
  and LLM_MODEL_DEFAULT must be an OpenRouter `vendor/model` id.
- There is no module-level `settings`: call `get_settings()` where the value is needed.
"""

from __future__ import annotations

import ipaddress
import logging
import re
from collections.abc import Mapping
from decimal import Decimal
from functools import lru_cache
from importlib import metadata
from types import MappingProxyType
from typing import Annotated, Final, Literal
from urllib.parse import urlsplit
from uuid import UUID

from pydantic import (
    AwareDatetime,
    BeforeValidator,
    Field,
    SecretStr,
    ValidationError,
    field_validator,
)
from pydantic_settings import BaseSettings, NoDecode, SettingsConfigDict

from app.core.model_prices import EMBEDDING_PRICE_USD_PER_MTOK, is_usable_openai_key

EMBEDDING_DIMENSIONS: Final[int] = 1536

# B2 (ai-deps C18): the env var holding each vision provider's key. DeepSeek has no vision model,
# so `LLM_PROVIDER_VISION` is OpenAI only, whatever `LLM_PROVIDER` says.
VisionProvider = Literal["openai"]
VISION_PROVIDER_KEY_ENV: Final[Mapping[str, str]] = MappingProxyType({"openai": "OPENAI_API_KEY"})
# ADR-0024: the env var holding each generation provider's key under `LLM_GATEWAY=direct`.
GENERATION_PROVIDER_KEY_ENV: Final[Mapping[str, str]] = MappingProxyType(
    {"openai": "OPENAI_API_KEY", "deepseek": "DEEPSEEK_API_KEY"}
)
# ADR-0024: the model gateways. `direct` calls each provider's own API with its own key;
# `openrouter` sends generation, vision and embedding to OpenRouter with one key. The base URL is
# a constant, never a setting, so no env value can point a model call (and its key) elsewhere.
LlmGateway = Literal["direct", "openrouter"]
OPENROUTER_BASE_URL: Final = "https://openrouter.ai/api/v1"
# SI14 (the India-route seam, D13): each model purpose may take its own gateway; unset means
# `LLM_GATEWAY`. `classify` rides the vision route and `columns` the generation route.
LlmPurpose = Literal["generation", "vision", "embedding", "classify", "columns"]
_V2_SWITCH_SPELLINGS: Final[Mapping[str, str]] = MappingProxyType(
    {"off": "off", "pilot": "pilot", "on": "on", "false": "off", "true": "on"}
)


def _v2_spelling(value: object) -> object:
    """A V2 switch's spelling: trimmed and case-folded, `true`/`false` map to `on`/`off`, anything
    else is refused. deploy.sh and prod.env commit the switches as `true`/`false`."""
    if isinstance(value, bool):
        return "on" if value else "off"
    if isinstance(value, str):
        spelled = _V2_SWITCH_SPELLINGS.get(value.strip().lower())
        if spelled is None:
            raise ValueError("must be off, pilot or on (true and false also parse)")
        return spelled
    return value


# V2 (v2-0 M1-02): a V2 switch's value. `pilot` is on only for the tenants in
# `V2_PILOT_TENANT_IDS`; every gate asks `app.core.flags.v2_feature_on`, never the setting itself.
# The spelling rule rides on the type, so every switch field typed `V2SwitchValue` gets it.
V2SwitchValue = Annotated[Literal["off", "pilot", "on"], BeforeValidator(_v2_spelling)]
LLM_PURPOSES: Final[tuple[LlmPurpose, ...]] = (
    "generation",
    "vision",
    "embedding",
    "classify",
    "columns",
)

# Every JWT literal committed to the repo or the Canon: ENV.md's JWT_SECRET row (.env.example),
# CANON-ADDENDUM.md:290 (the CI env block) and CANON-ADDENDUM.md:319 (the schema export).
COMMITTED_JWT_SECRETS: Final[frozenset[str]] = frozenset(
    {
        "dev_only_change_me_at_least_32_characters_long",
        "ci_only_not_a_real_secret_at_least_32_chars",
        "local_only_schema_export_secret_32_chars",
    }
)
# Their prefixes, matched after .strip().casefold(), so a padded or re-cased copy is refused too.
COMMITTED_JWT_SECRET_PREFIXES: Final[tuple[str, ...]] = ("dev_only", "ci_only", "local_only")

_PSYCOPG_URL: Final[str] = r"^postgresql\+psycopg://"
# The in-repo pipeline stub's distribution (S14b CD2). A production worker refuses to run it; the
# check reads the installed metadata only, it never imports `mkos_pipeline`.
PIPELINE_STUB_DISTRIBUTION: Final[str] = "mkos-pipeline-stub"

# CANON.md:70: the one token key outside local (S15). The kickoff pack's `aimos` ring and
# `marketplace-tokens` key are forbidden by name (KNOWN-ISSUES.md:13).
KMS_KEY_URI_RE: Final = re.compile(
    r"^projects/[a-z][a-z0-9-]{4,28}[a-z0-9]/locations/asia-south1/"
    r"keyRings/marketplace-os/cryptoKeys/oauth-token-key$"
)
# DPP-1 (ADR-0021): the separate key for MFA secrets, which only the api may use.
MFA_KMS_KEY_URI_RE: Final = re.compile(
    r"^projects/[a-z][a-z0-9-]{4,28}[a-z0-9]/locations/asia-south1/"
    r"keyRings/marketplace-os/cryptoKeys/mfa-secret-key$"
)
FORBIDDEN_KMS_PARTS: Final[tuple[str, ...]] = ("keyRings/aimos", "cryptoKeys/marketplace-tokens")
# Settings field -> env-var name: the marketplace, OAuth redirect and dashboard URLs a deployed
# api/worker must serve over https on a non-loopback host (the redirect defaults are loopback).
DEPLOYED_HTTPS_URLS: Final[tuple[tuple[str, str], ...]] = (
    ("amazon_authorize_url", "AMAZON_AUTHORIZE_URL"),
    ("amazon_lwa_token_url", "AMAZON_LWA_TOKEN_URL"),
    ("flipkart_authorize_url", "FLIPKART_AUTHORIZE_URL"),
    ("flipkart_token_url", "FLIPKART_TOKEN_URL"),
    ("amazon_oauth_redirect_uri", "AMAZON_OAUTH_REDIRECT_URI"),
    ("flipkart_oauth_redirect_uri", "FLIPKART_OAUTH_REDIRECT_URI"),
    ("dashboard_base_url", "DASHBOARD_BASE_URL"),
)
# The same rule for the fields only the api reads: it signs tokens and answers browsers (PROD-2).
API_HTTPS_URLS: Final[tuple[tuple[str, str], ...]] = (("jwt_issuer", "JWT_ISSUER"),)
# A deployed secret (PROD-1): no whitespace anywhere and at least this many characters, measured
# on the raw value. A character-variety floor would also refuse CANON-ADDENDUM A§14's production
# fixture (`"x" * 32`), so it waits on TEAM-QUESTIONS T132.
SECRET_MIN_LENGTH: Final = 32

# Google sign-in (ADR-0020): Google's own endpoints. A deployed api refuses any other value (only
# APP_ENV=local may point them at the fake Google in tests and the e2e run).
GOOGLE_ENDPOINTS: Final[Mapping[str, tuple[str, str]]] = MappingProxyType(
    {
        "google_authorize_url": (
            "GOOGLE_AUTHORIZE_URL",
            "https://accounts.google.com/o/oauth2/v2/auth",
        ),
        "google_token_url": ("GOOGLE_TOKEN_URL", "https://oauth2.googleapis.com/token"),
        "google_jwks_url": ("GOOGLE_JWKS_URL", "https://www.googleapis.com/oauth2/v3/certs"),
        "google_issuer": ("GOOGLE_ISSUER", "https://accounts.google.com"),
    }
)
GOOGLE_CLIENT_ID_SUFFIX: Final = ".apps.googleusercontent.com"
# The sign-up mails' sender (owner decision 16 Dec 2026); its domain is verified in Resend.
DEFAULT_EMAIL_FROM: Final = "Kuinn <no-reply@notify.kuinn.in>"
GOOGLE_CALLBACK_PATH: Final = "/auth/google/callback"

OtelSampler = Literal[
    "always_on",
    "always_off",
    "traceidratio",
    "parentbased_always_on",
    "parentbased_always_off",
    "parentbased_traceidratio",
]
"""The OpenTelemetry SDK's built-in sampler names (OTEL_TRACES_SAMPLER)."""


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=".env", env_file_encoding="utf-8", extra="forbid", case_sensitive=False
    )

    # ---- app ----
    app_env: Literal["local", "staging", "production"]
    app_role: Literal["api", "worker", "migrate", "seed", "shell"] = "api"
    app_name: str = "marketplace-os-api"
    api_v1_prefix: Literal["/api/v1"] = "/api/v1"
    log_level: str = "INFO"
    log_format: Literal["json", "console"] = "json"
    allowed_origins: str = "http://localhost:3000"
    dashboard_base_url: str = "http://localhost:3000"  # an origin: the OAuth callback's 303 target
    request_max_body_bytes: int = Field(default=10_485_760, ge=1)  # Cloud Run hard cap: 32 MiB
    rate_limit_per_tenant_per_min: int = Field(default=120, ge=1)
    rate_limit_per_ip_per_min: int = Field(default=60, ge=1)
    auth_login_rate_limit_per_min: int = Field(default=5, ge=1)
    auth_login_email_rate_limit_per_min: int = Field(default=10, ge=1)
    oauth_state_ttl_seconds: int = Field(default=600, ge=1)
    admin_enabled: bool = False
    admin_base_url: str = "/internal/admin"
    admin_read_only: bool = True
    admin_session_secret: str = Field(
        default="dev_only_admin_session_secret_at_least_32_chars", min_length=32, repr=False
    )
    admin_staff_emails: str = ""
    admin_local_email: str = "dev@local"
    port: int = Field(default=8000, ge=1, le=65535)
    # ADR-0025: the Cloudflare Worker's origin secret; `enforce` answers 403 to any other caller
    origin_auth: Literal["off", "enforce"] = "off"
    edge_origin_secret: SecretStr | None = Field(default=None, repr=False)

    # ---- database (the pool is per process) ----
    database_url: str | None = Field(default=None, pattern=_PSYCOPG_URL, repr=False)
    alembic_database_url: str | None = Field(default=None, pattern=_PSYCOPG_URL, repr=False)
    database_pool_size: int = Field(default=5, ge=1)
    database_max_overflow: int = Field(default=5, ge=0)
    database_echo: bool = False
    database_pool_timeout: int = Field(default=10, ge=1)
    database_pool_recycle: int = 1800
    db_statement_timeout_ms: int = Field(default=15_000, ge=1)  # 0 would disable it

    # ---- storage ----
    storage_backend: Literal["minio", "gcs"] = "minio"
    gcs_bucket_images: str = "marketplace-images"
    gcs_bucket_csv: str = "marketplace-csv"
    gcs_bucket_submissions: str = "marketplace-submissions"  # S21 D5: snapshots, raw bodies
    # SI1 (ADR-0026, CP1): the public bucket of clean copies and the URL prefix marketplaces
    # fetch from. Both or neither; unset, a publish that would send images fails closed.
    gcs_bucket_images_public: str | None = None
    image_public_base_url: str | None = None
    s3_endpoint_url: str = "http://localhost:9000"
    s3_access_key: str = "local_only_minio_root_user"
    s3_secret_key: str = Field(default="local_only_minio_root_password_32_chars", repr=False)

    # ---- gcp ----
    gcp_project_id: str | None = None
    gcp_region: str = "asia-south1"
    kms_key_uri: str | None = None  # .../keyRings/marketplace-os/cryptoKeys/oauth-token-key
    mfa_kms_key_uri: str | None = None  # .../keyRings/marketplace-os/cryptoKeys/mfa-secret-key
    kms_local_dev_key: str = Field(
        default="bG9jYWxfZGV2X29ubHlfMzJfYnl0ZV9rZXlfMDAwMDA=",
        repr=False,  # LocalKmsStub only
    )
    secret_manager_enabled: bool = False
    git_sha: str = "dev"

    # ---- jwt ----
    jwt_secret: str | None = Field(default=None, min_length=32, repr=False)
    jwt_algorithm: Literal["HS256"] = "HS256"
    jwt_issuer: str = "http://localhost:8000"
    jwt_audience: str = "ai-marketplace-os"
    access_token_ttl_minutes: int = Field(default=30, ge=1)
    refresh_token_ttl_days: int = Field(default=14, ge=1)
    password_hash_scheme: Literal["argon2id"] = "argon2id"  # noqa: S105 - a scheme name
    mfa_enforcement: Literal["off", "all"] = "off"  # DPP-1: `off` keeps today's login and tokens
    mfa_grace_until: AwareDatetime | None = None  # ISO 8601 with an offset; naive is refused

    # ---- Google sign-in (ADR-0020): off by default; the secret comes from Secret Manager ----
    google_oauth_enabled: bool = False
    google_oauth_client_id: str | None = None
    google_oauth_client_secret: SecretStr | None = None
    google_authorize_url: str = GOOGLE_ENDPOINTS["google_authorize_url"][1]
    google_token_url: str = GOOGLE_ENDPOINTS["google_token_url"][1]
    google_jwks_url: str = GOOGLE_ENDPOINTS["google_jwks_url"][1]
    google_issuer: str = GOOGLE_ENDPOINTS["google_issuer"][1]
    auth_google_rate_limit_per_min: int = Field(default=10, ge=1)

    # ---- another brand (ADR-0032): an owner adds a brand without a new sign-up review ----
    tenant_create_enabled: bool = False
    tenant_create_max_owned: int = Field(default=10, ge=1, le=100)

    # ---- models: per-provider keys ----
    llm_gateway: LlmGateway = "direct"
    llm_provider: Literal["openai", "deepseek"] = "openai"
    openai_api_key: str | None = Field(default=None, repr=False)
    deepseek_api_key: str | None = Field(default=None, repr=False)
    openrouter_api_key: str | None = Field(default=None, repr=False)
    llm_model_default: str = "gpt-4o-mini"
    # Not read by any model call yet: the pipeline port has no `escalation` purpose (a new member
    # of the closed `get_model_credentials` Literal is a MAJOR contract change), and the pipeline
    # has no escalation step. Kept so the value is ready when both land (KNOWN-ISSUES).
    llm_model_escalation: str = "gpt-4o"
    llm_provider_vision: VisionProvider = "openai"
    llm_model_vision: str = Field(default="gpt-4o-mini", min_length=1, max_length=128)
    # SI12: the vision model of the seller-requested size-chart read only; unset or blank means
    # `llm_model_vision`, so the read can move to a stronger model without moving photo facts.
    llm_model_vision_size_chart: str | None = Field(default=None, min_length=1, max_length=128)
    # SI12: the seller-requested size-chart read. Off: the api answers `unavailable` with no job and
    # no spend, the worker settles a queued read `unavailable` with no call, and the product read
    # says `size_chart_read_enabled: false` so the dashboard can hide the button.
    size_chart_read_enabled: bool = False
    # SI14 (D12): the V1.1 assist switches, all off by default; each goes live only after its
    # eval gate (docs/runbooks/V1-1-SWITCHES.md). Off, the api answers `unavailable` (classify)
    # or maps without the AI (columns) with no spend, lamps take no new listing, and the photo QA
    # checks (fill ratio, text overlay, watermark) are skipped as today.
    category_suggest_enabled: bool = False
    # The classifier's model route. `vision` (the default, as SI14 shipped): LLM_MODEL_VISION with
    # up to 6 photos. `text`: LLM_MODEL_DEFAULT with the product text only and no photos, the
    # configuration the live G-classify record (2026-11-09) measured and the calibration map
    # `classify/v2` was fitted on, at about 1/40 of the cost. Switch only after reading
    # docs/runbooks/V1-1-SWITCHES.md.
    category_suggest_model: Literal["vision", "text"] = "vision"
    column_map_ai_enabled: bool = False
    category_lamps_enabled: bool = False
    photo_qa_enabled: bool = False
    # V1.1: read the product photos as soon as a front, back or close-up photo is checked, not
    # only at the next generation. Off: no read is queued on upload, a read already queued ends
    # `skipped` with no call, and photos are read at generation as before.
    photo_read_on_upload_enabled: bool = False
    # Client feedback 7 and 8: the photo view checklist per category and marketplace
    # (`services/photo_views.py`) and the size chart check. Off: the product read and
    # `GET /catalog/requirements` list no views (the dashboard shows its four fixed tiles), and no
    # missing view or size chart finding is raised at generation, validate or approval.
    photo_views_enabled: bool = False
    # V1.1 (client feedback item 9): after a product photo passes its upload checks, one vision
    # call checks that it shows this product in its colour (`photo_match`); a mismatch or an
    # unsure answer asks the seller on the photo, and an unresolved mismatch blocks approval.
    # Off: no check is queued, a queued check ends `skipped` with no call, and nothing blocks.
    photo_match_enabled: bool = False
    # G1 (prod bulk test, 15 Nov 2026): the Inbox grouped by repeated question or issue across
    # products (`GET /inbox/groups`) and one answer for many products (`POST /inbox/groups/answer`,
    # never overwriting a value). Off: the read answers `enabled: false` with no groups and the
    # answer 501 `NOT_IMPLEMENTED`; every other Inbox read and write is unchanged.
    inbox_groups_enabled: bool = False
    # G2: photos from spreadsheet links. On: a bulk import writes each row's `main_image` and
    # `additional_images` links as `photo_links` rows and queues one background download per
    # product; each photo is stored through the upload path (its checks, photo read and match).
    # Off: the links are kept on the product as before and nothing is downloaded or queued.
    sheet_photos_enabled: bool = False
    # G2: links fetched per import file at most; the rest are `skipped/import_cap` (retryable).
    sheet_photos_max_per_import: int = Field(default=1000, ge=1, le=10_000)
    # G2, local e2e only (refused unless APP_ENV=local): `host:port` pairs fetched over plain
    # http with no address check (the fake marketplace's fixture photos).
    sheet_photos_local_hosts: str | None = None
    # Client feedback 11 and 19: copy v5 (keywords first, prompt v5, brand voice, copy checks).
    # Read by mkos-pipeline itself (>= 0.8.0, its `content_v5` setting) from the worker's process
    # env; the backend never reads it, the field only registers the name. Off: v4 copy as before.
    mkos_content_v5: bool = False
    # V2 (v2-0 M1-02, TL:480): Listing Health. `off` (the default) answers the
    # `/listing-health/*` routes 501 and queues nothing; `pilot` opens them only for the tenants in
    # `V2_PILOT_TENANT_IDS`; `on` for every tenant. `true`/`false` still parse as `on`/`off`. Read
    # only through `app.core.flags.v2_feature_on` (tests/meta/test_v2_switch_reads.py).
    listing_health_enabled: V2SwitchValue = "off"
    # V2 Weeks 2-4 switches, registered ahead of their steps; the same `off|pilot|on` type and
    # rule, each read only through `v2_feature_on` and, until its step lands, only by the tenant
    # capabilities. Off (the default and the committed staging/prod value) hides the feature.
    # v2-1 (T36): the catalog import of a seller's existing listings.
    catalog_import_enabled: V2SwitchValue = "off"
    # v2-4 (T31): the monitor pass, its scheduler and the `/monitoring/*` routes.
    monitoring_enabled: V2SwitchValue = "off"
    # v2-5 (T42): adopt an imported listing into Kuinn (the adopt route only).
    listing_health_adopt_enabled: V2SwitchValue = "off"
    # v2-6 (T42): keyword sets and the keywords apply.
    keywords_enabled: V2SwitchValue = "off"
    # v2-7 (T18): the registry's new category rows (picker, offers, generation).
    new_categories_enabled: V2SwitchValue = "off"
    # v2-7 (T18): the seller's category request route.
    category_requests_enabled: V2SwitchValue = "off"
    # v2-8 (T10a): the tenant's AI spend view.
    ai_spend_view_enabled: V2SwitchValue = "off"
    # Listing Health fixes: the single and bulk fix requests, the capability and the fix check
    # job, on top of `LISTING_HEALTH_ENABLED` and the engine's `propose_fix`.
    listing_health_fixes_enabled: V2SwitchValue = "off"
    # v2-6 (W3CA-15): the competitor reads (refresh job and the `/competitors/*` routes).
    competitors_enabled: V2SwitchValue = "off"
    # v2-6 (W4-P1): profit and the fee tables (the `/profit/*` routes), alone (Q46).
    profit_enabled: V2SwitchValue = "off"
    # V2: the pilot tenants of every `pilot` switch, comma-separated tenant UUIDs (default none);
    # a malformed id refuses boot.
    v2_pilot_tenant_ids: Annotated[frozenset[UUID], NoDecode] = frozenset()
    # SI14 (D13): per-purpose gateways; unset means `llm_gateway` (`effective_gateway`).
    llm_gateway_generation: LlmGateway | None = None
    llm_gateway_vision: LlmGateway | None = None
    llm_gateway_embedding: LlmGateway | None = None
    llm_gateway_classify: LlmGateway | None = None
    llm_gateway_columns: LlmGateway | None = None
    embedding_model: str = "text-embedding-3-small"
    embedding_dimensions: int = EMBEDDING_DIMENSIONS  # pinned: the vector(1536) column type
    # The per-call model timeout the AI spec sets (30-40 s, so 3 correction rounds fit in the
    # 300 s generation job); the pipeline also caps each call at 40 s. Embeddings use it too.
    llm_timeout_seconds: int = Field(default=40, ge=1, le=120)
    # SI7: the white-background edit's own call budget (an image-output call is slower than a text
    # one; the pipeline caps it at 120 s and the worker adds its seam grace). 60 s is the budget the
    # edit had before LLM_TIMEOUT_SECONDS moved to 40.
    image_edit_timeout_seconds: int = Field(default=60, ge=1, le=120)
    # A listing-health scan's own model budget. The engine runs a scan's 12 judges 6 at a time,
    # caps each call at 30 s and cuts every judge still running when this budget ends (measured
    # from the start of the judge phase, so waiting for a slot counts). Two full waves need more
    # than 60 s; at 40 s a slow first wave leaves the second wave `no_data`. 75 s covers two waves
    # with room for jitter. A fix job keeps LLM_TIMEOUT_SECONDS (its 3 rounds fit 300 s).
    health_scan_timeout_seconds: int = Field(default=75, ge=1, le=120)
    llm_max_correction_attempts: int = 3
    llm_daily_budget_usd: float = Field(default=12.0, allow_inf_nan=False)
    llm_tenant_daily_budget_usd: float = Field(default=2.5, allow_inf_nan=False)
    # the most `listing_generate` jobs one tenant may hold on the queue or running; past it a
    # generation waits in the tenant's backlog (B19, `services/generation_backlog.py`)
    generation_live_jobs_per_tenant: int = Field(default=10, ge=1, le=200)
    # V1 hardening #9: the image check and derive children one worker process runs at once (each
    # may map up to 1 GiB; `deploy.sh` refuses a worker with less than this many GiB plus 1).
    image_check_concurrency: int = Field(default=1, ge=1, le=4)
    # SI7 (ADR-0030 proposed): the AI white-background edit. Off until the user's live call;
    # the model id is an OpenRouter `vendor/model`; the two limits keep edits from starving
    # listing generation (AI candidates per tenant per UTC day, and the platform's share of
    # LLM_DAILY_BUDGET_USD spent on edits).
    image_edit_enabled: bool = False
    llm_model_image_edit: str = Field(
        default="google/gemini-2.5-flash-image", min_length=1, max_length=128
    )
    image_edit_tenant_daily_limit: int = Field(default=10, ge=0, le=1000)
    image_edit_platform_daily_share: Decimal = Field(
        default=Decimal("0.5"), ge=0, le=1, allow_inf_nan=False
    )
    # V2 (v2-3 T12; V20:42): the listing-health scan budget, USD per UTC day: the whole platform's
    # scans and one tenant's. Both also count toward the LLM caps above. Positive, finite.
    health_scan_daily_budget_usd: Decimal = Field(
        default=Decimal("2.00"), gt=0, le=1000, allow_inf_nan=False
    )
    health_scan_tenant_daily_budget_usd: Decimal = Field(
        default=Decimal("0.50"), gt=0, le=1000, allow_inf_nan=False
    )
    # M4-03, M5-01: the creation gate of a whole generation (`app.workers.creation_gate`), read by
    # the worker. `score`: the finished draft is scored and the scan stored with it. `fix`: the
    # fields that fail are also rewritten once first (needs LISTING_HEALTH_FIXES_ENABLED too, else
    # it is `score`). Never blocks a draft; needs Listing Health for the tenant.
    creation_gate_mode: Literal["off", "score", "fix"] = "off"
    # P0-3: a manual or bulk scan of a published Kuinn listing reads the live listing first
    # (`app.workers.scan_refresh`). Off: the scan evaluates the stored row, as before P0-3.
    health_scan_fresh_read_enabled: bool = True
    # Readiness Q7: the listing-health retention prune (`app.repositories.health_retention`, the
    # maintenance job's migrator step). Off (the default and the committed staging/prod value):
    # the step logs a skip and reads or deletes nothing.
    listing_health_prune_enabled: bool = False
    # Days a row is kept at least; floor 90 (DATABASE.md retention table), default 400 (13 months,
    # as `agent_runs`).
    listing_snapshot_retention_days: int = Field(default=400, ge=90, le=3650)
    health_scan_retention_days: int = Field(default=400, ge=90, le=3650)
    listing_keyword_set_retention_days: int = Field(default=400, ge=90, le=3650)

    # ---- amazon: the redirect URI is the exact string filed in the application ----
    amazon_app_id: str | None = None
    amazon_client_id: str | None = None
    amazon_client_secret: str | None = Field(default=None, repr=False)
    amazon_authorize_url: str | None = None  # the consent page; unset: connect answers 501
    amazon_lwa_token_url: str = "https://api.amazon.com/auth/o2/token"  # noqa: S105 - a URL
    amazon_spapi_endpoint: str = "https://sellingpartnerapi-eu.amazon.com"
    amazon_marketplace_id: str = "A21TJRUUN4KGV"
    amazon_oauth_redirect_uri: str = "http://localhost:8000/api/v1/marketplaces/amazon/callback"
    amazon_use_sandbox: bool = True
    # DW2 (T53, decision 4): the platform-owned SP-API authorization for the staff PTD refresh.
    # Read only by `app.cli` (the migrate/shell job); an api or worker outside local refuses it.
    amazon_platform_refresh_token: SecretStr | None = Field(default=None, repr=False)
    # DW2 (C7): the hosts a PTD schema link may name, comma separated; ".x.y" is a suffix match.
    amazon_ptd_link_hosts: str = ".amazonaws.com"
    # ADR-0033: the tenants whose stored Amazon connection `templates refresh --via-tenant` may
    # borrow for the definitions GET, comma separated slugs. Empty (the default) refuses every one.
    amazon_ptd_tenant_slugs: str = ""
    # SI11 (ADR-0028): ask Amazon's dry run (VALIDATION_PREVIEW) about a listing before approval.
    # Off unless set: production turns it on only after the deliberate-error runbook passes on
    # Amazon India (its preview support is unconfirmed, F:61).
    amazon_validation_preview_enabled: bool = False
    # SI13: inside that dry-run job, also search Amazon's catalog by EAN and read the brand
    # restrictions of a matched ASIN (needs the preview flag too). Off unless set: production
    # turns it on only after the deliberate-error runbook (T9-T10) passes.
    amazon_catalog_precheck_enabled: bool = False
    # The Amazon publish kill switch (`app.core.flags.publish_enabled`). Off: no write call
    # (listing PUT, PATCH, the VALIDATION_PREVIEW dry run) reaches Amazon and no publish job is
    # enqueued; reads stay allowed. On in code for dev and tests; production pins it in prod.env.
    amazon_publish_enabled: bool = True
    # The owner's one-off dry run (2026-11-12; docs/runbooks/AMAZON-PREVIEW-ONEOFF.md): only the
    # staff job `deploy.sh amazon-preview` sets it, as the shell role. `app.workers.amazon_preview`
    # refuses to run without it; any other role refuses to boot with it set.
    amazon_preview_oneoff: bool = False

    # ---- flipkart ----
    flipkart_client_id: str | None = None
    flipkart_client_secret: str | None = Field(default=None, repr=False)
    flipkart_authorize_url: str | None = None
    flipkart_token_url: str = "https://api.flipkart.net/oauth-service/oauth/token"  # noqa: S105
    flipkart_api_base: str = "https://api.flipkart.net/sellers"
    flipkart_oauth_redirect_uri: str = "http://localhost:8000/api/v1/marketplaces/flipkart/callback"
    flipkart_enabled: bool = False  # S22 D1: Flipkart connect, refresh and adapter stay off

    # ---- SI13: AI drafts for marketplace codes with no error-map row ----
    # The periodic scheduler drafts a staff-review proposal per unmapped code (one model call
    # each, through the SI10 budget). Proposals never act. Off unless set.
    marketplace_error_diagnosis_enabled: bool = False

    # ---- observability ----
    sentry_dsn: str | None = Field(default=None, repr=False)
    sentry_traces_sample_rate: float = Field(default=0.1, ge=0, le=1, allow_inf_nan=False)
    otel_service_name: str = "marketplace-os-api"
    otel_exporter_otlp_endpoint: str | None = None
    otel_traces_sampler: OtelSampler = "parentbased_traceidratio"
    otel_traces_sampler_arg: float = Field(default=0.1, ge=0, le=1, allow_inf_nan=False)
    alert_slack_webhook: str | None = Field(default=None, repr=False)

    # ---- transactional email (ADR-0019 amendment, 16 Dec 2026) ----
    # The sign-up mails through Resend: the applicant's approved / needs more info / rejected
    # mail (api) and the platform admin's new sign-up digest (worker). Off unless EMAIL_ENABLED
    # and RESEND_API_KEY are both set; a blank key sends nothing.
    email_enabled: bool = False
    email_from: str = DEFAULT_EMAIL_FROM
    email_reply_to: str | None = None
    email_admin_notify_to: str | None = None
    resend_api_key: SecretStr | None = Field(default=None, repr=False)

    @field_validator(
        "sentry_dsn",
        "gcp_project_id",
        "kms_key_uri",
        "mfa_kms_key_uri",
        "mfa_grace_until",
        "amazon_app_id",
        "amazon_authorize_url",
        "amazon_platform_refresh_token",
        "flipkart_authorize_url",
        "google_oauth_client_id",
        "google_oauth_client_secret",
        "edge_origin_secret",
        "gcs_bucket_images_public",
        "image_public_base_url",
        "llm_model_vision_size_chart",
        "llm_gateway_generation",
        "llm_gateway_vision",
        "llm_gateway_embedding",
        "llm_gateway_classify",
        "llm_gateway_columns",
        "sheet_photos_local_hosts",
        "email_reply_to",
        "email_admin_notify_to",
        "resend_api_key",
        mode="before",
    )
    @classmethod
    def _blank_is_none(cls, value: object) -> object:
        # `.env.example` ships `SENTRY_DSN=`, `GCP_PROJECT_ID=`, `KMS_KEY_URI=` and
        # `AMAZON_APP_ID=`: blank means unset.
        if isinstance(value, str) and not value.strip():
            return None
        return value

    @field_validator("email_from", mode="before")
    @classmethod
    def _blank_email_from(cls, value: object) -> object:
        # `.env.example` and the deploy env files leave EMAIL_FROM blank: the default sender
        if isinstance(value, str) and not value.strip():
            return DEFAULT_EMAIL_FROM
        return value

    @field_validator("v2_pilot_tenant_ids", mode="before")
    @classmethod
    def _pilot_tenant_ids(cls, value: object) -> object:
        if isinstance(value, str):
            ids: set[UUID] = set()
            for part in value.split(","):
                if not part.strip():
                    continue
                try:
                    ids.add(UUID(part.strip()))
                except ValueError:
                    raise ValueError("must be comma-separated tenant UUIDs") from None
            return frozenset(ids)
        return value

    @field_validator("dashboard_base_url")
    @classmethod
    def _origin_only(cls, value: str) -> str:
        # The callback builds `{origin}/marketplaces/connected?pending=…`: scheme, host and port
        # only (a trailing `/` is dropped), never a path, query, fragment or userinfo.
        parts = urlsplit(value.strip())
        if parts.scheme not in ("http", "https") or not parts.hostname:
            raise ValueError("must be an http(s) origin")
        if parts.username is not None or parts.password is not None or "@" in parts.netloc:
            raise ValueError("must not carry userinfo")
        if parts.path not in ("", "/") or parts.query or parts.fragment or "#" in value:
            raise ValueError("must be an origin: no path, query or fragment")
        return f"{parts.scheme}://{parts.netloc}"

    @property
    def google_redirect_uri(self) -> str:
        """The one Google redirect URI (ADR-0020): derived from DASHBOARD_BASE_URL, so it can
        never drift from the origin the browser is on (the dashboard proxies `/api/*`). It is the
        exact string registered on the OAuth client in the Google Cloud console."""
        return f"{self.dashboard_base_url}{self.api_v1_prefix}{GOOGLE_CALLBACK_PATH}"

    def edge_origin_secrets(self) -> tuple[bytes, ...]:
        """The accepted Worker origin secrets (ADR-0025): the current value, then the previous one
        during a rotation, separated by one space. Empty when unset or malformed, so a value the
        boot guard refuses (in both modes) never vouches for a caller, even without that guard."""
        if self.edge_origin_secret is None:
            return ()
        raw = self.edge_origin_secret.get_secret_value()
        if _edge_secret_errors(raw):
            return ()
        return tuple(part.encode("ascii") for part in raw.split(" "))

    @field_validator("embedding_dimensions", mode="before")
    @classmethod
    def _pin_embedding_dimensions(cls, value: object) -> int:
        # The env string "1536" must load (the scaffold's Literal[1536] refused it), and nothing else may.
        if isinstance(value, int) and not isinstance(value, bool) and value == EMBEDDING_DIMENSIONS:
            return EMBEDDING_DIMENSIONS
        if isinstance(value, str) and value.strip() == str(EMBEDDING_DIMENSIONS):
            return EMBEDDING_DIMENSIONS
        raise ValueError("must be exactly 1536")


# The committed admin session literal (ENV.md ADMIN_SESSION_SECRET row, `.env.example`).
COMMITTED_ADMIN_SECRETS: Final[frozenset[str]] = frozenset(
    {"dev_only_admin_session_secret_at_least_32_chars"}
)
ADMIN_MOUNT_PATH: Final[str] = "/internal/admin"


def _is_committed_secret(secret: str, committed: frozenset[str]) -> bool:
    folded = secret.strip().casefold()
    return secret.strip() in committed or folded.startswith(COMMITTED_JWT_SECRET_PREFIXES)


def _is_committed_jwt_secret(secret: str) -> bool:
    return _is_committed_secret(secret, COMMITTED_JWT_SECRETS)


def _is_weak_secret(secret: str) -> bool:
    """Whitespace anywhere (a blank, padded or mangled Secret Manager value) or too short.
    Measured on the raw value: `min_length` counts the padding, `.strip()` would hide it."""
    return any(char.isspace() for char in secret) or len(secret) < SECRET_MIN_LENGTH


EDGE_SECRET_MAX_VALUES: Final = 2  # current, then previous during a rotation (ADR-0025 D6)


def _edge_secret_errors(raw: str) -> list[str]:
    """EDGE_ORIGIN_SECRET's shape: one or two values split by exactly one space, each printable
    ASCII (it rides an HTTP header), free of whitespace and 32+ characters (`setup` generates 64
    hex characters). Names only, never a value."""
    parts = raw.split(" ")
    if len(parts) > EDGE_SECRET_MAX_VALUES or any(not part for part in parts):
        return ["EDGE_ORIGIN_SECRET holds one value, or two separated by one space"]
    errors: list[str] = []
    if any(_is_weak_secret(part) for part in parts):
        errors.append(
            "refuses a weak EDGE_ORIGIN_SECRET "
            f"(whitespace, or under {SECRET_MIN_LENGTH} characters)"
        )
    if not all(part.isascii() and part.isprintable() for part in parts):
        errors.append("EDGE_ORIGIN_SECRET must be ASCII (it is sent as an HTTP header)")
    return errors


def _edge_errors(s: Settings) -> list[str]:
    """ADR-0025: an api under `ORIGIN_AUTH=enforce` needs a well-formed Worker origin secret, in
    every APP_ENV (a weak value would let anyone past the guard). A set value must be well formed
    under `off` too: a malformed one vouches for no caller, so every user behind the Worker would
    share one limiter bucket; refusing the boot keeps the previous revision serving. Names only,
    never a value."""
    if s.app_role != "api":
        return []
    if s.edge_origin_secret is not None:
        return _edge_secret_errors(s.edge_origin_secret.get_secret_value())
    if s.origin_auth == "enforce":
        return ["ORIGIN_AUTH=enforce requires EDGE_ORIGIN_SECRET"]
    return []


def _is_loopback_host(host: str) -> bool:
    if host == "localhost" or host.endswith(".localhost"):
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


def _not_deployable_url(value: str) -> bool:
    parts = urlsplit(value.strip())
    host = (parts.hostname or "").lower()
    return parts.scheme != "https" or not host or _is_loopback_host(host)


def _kms_errors(s: Settings) -> list[str]:
    """CANON.md:68-70 and ENV.md:60-61: a deployed api or worker seals tokens with Cloud KMS,
    never the LocalKmsStub key."""
    errors: list[str] = []
    if s.app_env == "local":
        return errors
    if "kms_local_dev_key" in s.model_fields_set:
        errors.append(f"APP_ENV={s.app_env} refuses KMS_LOCAL_DEV_KEY (LocalKmsStub only)")
    if s.sheet_photos_local_hosts:  # G2: the e2e fixture hosts skip the address check
        errors.append(f"APP_ENV={s.app_env} refuses SHEET_PHOTOS_LOCAL_HOSTS (local e2e only)")
    if s.app_role not in ("api", "worker"):
        return errors
    uri = s.kms_key_uri
    if uri is None:
        errors.append(f"APP_ENV={s.app_env} requires KMS_KEY_URI for APP_ROLE={s.app_role}")
    elif any(part in uri for part in FORBIDDEN_KMS_PARTS):
        errors.append("KMS_KEY_URI names a forbidden key ring or key (use marketplace-os)")
    elif not KMS_KEY_URI_RE.fullmatch(uri):
        errors.append(
            "KMS_KEY_URI must be projects/<project>/locations/asia-south1/keyRings/"
            "marketplace-os/cryptoKeys/oauth-token-key"
        )
    return errors


def _mfa_errors(s: Settings) -> list[str]:
    """DPP-1 (ADR-0021): a deployed api under `MFA_ENFORCEMENT=all` seals MFA secrets with its own
    key, never the token key; the worker has no grant on it and refuses the variable."""
    if s.app_env == "local":
        return []
    uri = s.mfa_kms_key_uri
    if s.app_role == "worker":
        return (
            ["APP_ROLE=worker refuses MFA_KMS_KEY_URI (the api alone holds that key)"]
            if uri
            else []
        )
    if s.app_role != "api":
        return []
    if uri is None:
        if s.mfa_enforcement == "all":
            return [f"APP_ENV={s.app_env} requires MFA_KMS_KEY_URI for MFA_ENFORCEMENT=all"]
        return []
    if not MFA_KMS_KEY_URI_RE.fullmatch(uri):
        return [
            "MFA_KMS_KEY_URI must be projects/<project>/locations/asia-south1/keyRings/"
            "marketplace-os/cryptoKeys/mfa-secret-key"
        ]
    if uri == s.kms_key_uri:
        return ["MFA_KMS_KEY_URI must differ from KMS_KEY_URI"]
    return []


def _storage_errors(s: Settings) -> list[str]:
    """KNOWN-ISSUES.md D: outside local, an api or worker refuses the committed `local_only_` MinIO
    credentials and a non-https or loopback object-store endpoint (S13b, the step adding S3)."""
    if s.app_env == "local" or s.app_role not in ("api", "worker"):
        return []
    errors: list[str] = []
    for name, value in (("S3_ACCESS_KEY", s.s3_access_key), ("S3_SECRET_KEY", s.s3_secret_key)):
        if _is_committed_secret(value, frozenset()):
            errors.append(f"APP_ENV={s.app_env} refuses a committed or dev-prefixed {name}")
    if _not_deployable_url(s.s3_endpoint_url):
        errors.append(f"APP_ENV={s.app_env} refuses http or loopback S3_ENDPOINT_URL")
    return errors


def _image_public_errors(s: Settings) -> list[str]:
    """CP1 (ADR-0026): `GCS_BUCKET_IMAGES_PUBLIC` and `IMAGE_PUBLIC_BASE_URL` are set together.
    Outside local the base URL is `https://`, has no query, fragment or trailing `/`, and its
    host is not the object-store endpoint's (the public copies have their own domain)."""
    bucket, base = s.gcs_bucket_images_public, s.image_public_base_url
    if (bucket is None) != (base is None):
        return ["GCS_BUCKET_IMAGES_PUBLIC and IMAGE_PUBLIC_BASE_URL are set together or not at all"]
    if base is None or s.app_env == "local":
        return []
    errors: list[str] = []
    parts = urlsplit(base)
    if parts.scheme != "https" or not parts.hostname:
        errors.append(f"APP_ENV={s.app_env} requires an https IMAGE_PUBLIC_BASE_URL")
    if parts.query or parts.fragment or "?" in base or "#" in base:
        errors.append("IMAGE_PUBLIC_BASE_URL must not carry a query or fragment")
    if base.endswith("/"):
        errors.append("IMAGE_PUBLIC_BASE_URL must not end with '/'")
    if parts.username is not None or parts.password is not None or "@" in parts.netloc:
        errors.append("IMAGE_PUBLIC_BASE_URL must not carry userinfo")
    endpoint = urlsplit(s.s3_endpoint_url).hostname
    if parts.hostname and endpoint and parts.hostname.lower() == endpoint.lower():
        errors.append("IMAGE_PUBLIC_BASE_URL must be on another host than S3_ENDPOINT_URL")
    return errors


def _url_errors(s: Settings) -> list[str]:
    if s.app_env == "local" or s.app_role not in ("api", "worker"):
        return []
    fields = DEPLOYED_HTTPS_URLS + (API_HTTPS_URLS if s.app_role == "api" else ())
    bad = []
    for field, name in fields:
        value = getattr(s, field)
        if value is not None and _not_deployable_url(value):
            bad.append(name)
    errors = [f"APP_ENV={s.app_env} refuses http or loopback {', '.join(bad)}"] if bad else []
    if s.app_role == "api" and not _deployable_origins(s.allowed_origins):
        errors.append(
            f"APP_ENV={s.app_env} refuses ALLOWED_ORIGINS that are not https non-loopback "
            "origins (no '*', path, query, userinfo or trailing '/')"
        )
    return errors


def _deployable_origins(raw: str) -> bool:
    """Every comma-separated entry an exact browser Origin (`https://host[:port]`), at least one
    (PROD-2): a `*`, an http or loopback host, or a trailing `/` (no browser sends one, so it
    silently grants nothing) is refused."""
    # the split `app.api.cors.parse_origins` applies (app.core never imports app.api)
    origins = [origin.strip() for origin in raw.split(",") if origin.strip()]
    if not origins:
        return False
    for origin in origins:
        if origin == "*" or _not_deployable_url(origin):
            return False
        parts = urlsplit(origin)
        if parts.username is not None or parts.password is not None or "@" in parts.netloc:
            return False
        if f"{parts.scheme}://{parts.netloc}" != origin:
            return False
    return True


def _pipeline_stub_installed() -> bool:
    try:
        metadata.distribution(PIPELINE_STUB_DISTRIBUTION)
    except metadata.PackageNotFoundError:
        return False
    return True


def _boot_errors(s: Settings) -> list[str]:
    """Role and deployment checks, run after construction. Messages are built from env-var
    names and the APP_ROLE/APP_ENV literals only, never from a field value."""
    present = {
        "DATABASE_URL": s.database_url is not None,
        "JWT_SECRET": s.jwt_secret is not None,
        "ALEMBIC_DATABASE_URL": s.alembic_database_url is not None,
    }
    required = {
        "api": ("DATABASE_URL", "JWT_SECRET"),
        "worker": ("DATABASE_URL",),
        "migrate": ("ALEMBIC_DATABASE_URL",),
        "seed": ("DATABASE_URL", "ALEMBIC_DATABASE_URL"),
        "shell": (),
    }[s.app_role]
    errors: list[str] = []
    missing = [name for name in required if not present[name]]
    if missing:
        errors.append(f"APP_ROLE={s.app_role} requires {', '.join(missing)}")
    if s.app_env != "local" and s.jwt_secret is not None and _is_committed_jwt_secret(s.jwt_secret):
        errors.append(f"APP_ENV={s.app_env} refuses a committed or dev-prefixed JWT_SECRET")
    elif s.app_env != "local" and s.jwt_secret is not None and _is_weak_secret(s.jwt_secret):
        errors.append(
            f"APP_ENV={s.app_env} refuses a weak JWT_SECRET "
            f"(whitespace, or under {SECRET_MIN_LENGTH} characters)"
        )
    if s.app_env != "local" and s.app_role in ("api", "worker") and s.sentry_dsn is None:
        errors.append(f"APP_ENV={s.app_env} requires SENTRY_DSN for APP_ROLE={s.app_role}")
    # S23 (D9; ENV.md GIT_SHA): a deployed api or worker reports a real Sentry release
    if (
        s.app_env != "local"
        and s.app_role in ("api", "worker")
        and s.git_sha.strip() in ("", "dev")
    ):
        errors.append(
            f'APP_ENV={s.app_env} requires GIT_SHA (not empty, not "dev") for APP_ROLE={s.app_role}'
        )
    errors += _admin_errors(s)
    if s.app_env == "production" and s.app_role == "worker" and _pipeline_stub_installed():
        errors.append("APP_ENV=production APP_ROLE=worker refuses mkos-pipeline-stub")
    if s.log_level.upper() not in logging.getLevelNamesMapping():
        errors.append("LOG_LEVEL is not a logging level")
    errors += _kms_errors(s)
    errors += _mfa_errors(s)
    errors += _url_errors(s)
    errors += _storage_errors(s)
    errors += _image_public_errors(s)
    errors += _embedding_errors(s)
    errors += _vision_errors(s)
    errors += _generation_errors(s)
    errors += _gateway_errors(s)
    errors += _image_edit_errors(s)
    errors += _spapi_errors(s)
    errors += _ptd_errors(s)
    errors += _flipkart_errors(s)
    errors += _google_errors(s)
    errors += _edge_errors(s)
    return errors


def effective_gateway(s: Settings, purpose: LlmPurpose) -> LlmGateway:
    """The gateway of one model purpose: its own `LLM_GATEWAY_<PURPOSE>` when set, else
    `LLM_GATEWAY` (SI14 D13)."""
    own: LlmGateway | None = getattr(s, f"llm_gateway_{purpose}")
    return own if own is not None else s.llm_gateway


def _purposes_on(s: Settings, gateway: LlmGateway) -> set[LlmPurpose]:
    return {purpose for purpose in LLM_PURPOSES if effective_gateway(s, purpose) == gateway}


def _embedding_errors(s: Settings) -> list[str]:
    """S16 PLAN D4/D5 (ADR-0013 §1: OpenAI at S16): a worker embeds, so outside local it needs a
    real key (never hash vectors under the real model name), and every worker needs a price for
    its embedding model. Names only, never the key or the model value."""
    if s.app_role != "worker":
        return []
    errors: list[str] = []
    direct = effective_gateway(s, "embedding") == "direct"
    if direct and s.app_env != "local" and not is_usable_openai_key(s.openai_api_key):
        errors.append("APP_ROLE=worker requires OPENAI_API_KEY outside APP_ENV=local")
    if s.embedding_model not in EMBEDDING_PRICE_USD_PER_MTOK:
        errors.append("EMBEDDING_MODEL has no price entry")
    return errors


def classify_on_vision(s: Settings) -> bool:
    """Whether the classifier rides the vision route (`CATEGORY_SUGGEST_MODEL=vision`) or the
    generation route (`text`)."""
    return s.category_suggest_model == "vision"


def _vision_like(s: Settings) -> set[LlmPurpose]:
    return {"vision", "classify"} if classify_on_vision(s) else {"vision"}


def _generation_like(s: Settings) -> set[LlmPurpose]:
    return (
        {"generation", "columns"}
        if classify_on_vision(s)
        else {"generation", "columns", "classify"}
    )


def _vision_errors(s: Settings) -> list[str]:
    """B2 (ai-deps C18): a worker sends product images to `LLM_PROVIDER_VISION`, so outside local
    it needs that provider's key; the placeholder counts as none. Local uses the port's
    placeholder key. Under `LLM_GATEWAY=openrouter` the gateway's key stands in (`_gateway_errors`).
    Names only, never the key or the model value."""
    # the classifier rides the vision route (SI14) unless CATEGORY_SUGGEST_MODEL=text
    if (
        s.app_role != "worker"
        or s.app_env == "local"
        or not _purposes_on(s, "direct") & _vision_like(s)
    ):
        return []
    name = VISION_PROVIDER_KEY_ENV[s.llm_provider_vision]
    if is_usable_openai_key(getattr(s, name.lower())):
        return []
    return [
        f"LLM_PROVIDER_VISION={s.llm_provider_vision} requires {name} "
        "for APP_ROLE=worker outside APP_ENV=local"
    ]


def _generation_errors(s: Settings) -> list[str]:
    """ADR-0024: under `LLM_GATEWAY=direct` a worker sends listing generation to `LLM_PROVIDER`,
    so outside local it needs that provider's key; the placeholder counts as none. Names only,
    never the key or the model value."""
    # the column mapper rides the generation route (SI14)
    if (
        s.app_role != "worker"
        or s.app_env == "local"
        or not _purposes_on(s, "direct") & _generation_like(s)
    ):
        return []
    name = GENERATION_PROVIDER_KEY_ENV[s.llm_provider]
    if is_usable_openai_key(getattr(s, name.lower())):
        return []
    return [
        f"LLM_PROVIDER={s.llm_provider} requires {name} for APP_ROLE=worker outside APP_ENV=local"
    ]


def _gateway_errors(s: Settings) -> list[str]:
    """ADR-0024: under `LLM_GATEWAY=openrouter` every model call a worker makes (generation,
    vision, embedding) carries OPENROUTER_API_KEY, so outside local it is the one key the worker
    needs; the placeholder counts as none. OpenRouter names a model `vendor/model`: the generation
    model is sent as set, so it must be one (the default `gpt-4o-mini` is not), and the vision
    model gets `openai/` added, so it must not already have a vendor. Names only, never the key
    or a model value."""
    # SI14: any purpose on OpenRouter needs the key; only those purposes' models are checked.
    routed = _purposes_on(s, "openrouter")
    if s.app_role != "worker" or s.app_env == "local" or not routed:
        return []
    errors: list[str] = []
    if not is_usable_openai_key(s.openrouter_api_key):
        errors.append(
            "LLM_GATEWAY=openrouter requires OPENROUTER_API_KEY "
            "for APP_ROLE=worker outside APP_ENV=local"
        )
    if routed & _generation_like(s) and not _is_vendor_model_id(s.llm_model_default):
        errors.append("LLM_GATEWAY=openrouter requires LLM_MODEL_DEFAULT as vendor/model")
    vision = bool(routed & _vision_like(s))
    if vision and "/" in s.llm_model_vision:
        errors.append("LLM_GATEWAY=openrouter requires LLM_MODEL_VISION as an OpenAI model id")
    if (
        "vision" in routed
        and s.llm_model_vision_size_chart is not None
        and "/" in s.llm_model_vision_size_chart
    ):
        errors.append(
            "LLM_GATEWAY=openrouter requires LLM_MODEL_VISION_SIZE_CHART as an OpenAI model id"
        )
    return errors


def _image_edit_errors(s: Settings) -> list[str]:
    """SI7: the worker makes the image-edit call, only through OpenRouter, so outside local an
    enabled edit needs `LLM_GATEWAY=openrouter` and a `vendor/model` id. The api never calls the
    model (it keeps the default `direct`), so the check is the worker's only. Names only."""
    if s.app_role != "worker" or s.app_env == "local" or not s.image_edit_enabled:
        return []
    errors: list[str] = []
    if s.llm_gateway != "openrouter":
        errors.append(
            "IMAGE_EDIT_ENABLED requires LLM_GATEWAY=openrouter "
            "for APP_ROLE=worker outside APP_ENV=local"
        )
    if not _is_vendor_model_id(s.llm_model_image_edit):
        errors.append("IMAGE_EDIT_ENABLED requires LLM_MODEL_IMAGE_EDIT as vendor/model")
    return errors


def _is_vendor_model_id(model: str) -> bool:
    vendor, slash, name = model.partition("/")
    return bool(slash and vendor.strip() and name.strip())


def gateway_openai_model(model: str) -> str:
    """The OpenRouter id of an OpenAI model (`openai/<model>`): the vision and embedding models
    are OpenAI's, named by their OpenAI ids in Settings."""
    return f"openai/{model}"


def _spapi_errors(s: Settings) -> list[str]:
    """S20 C17 (ENV.md:101-104): the sandbox flag is false only in production, and off local the
    SP-API host is pinned to the flag (the api and the worker, the roles that reach it)."""
    from app.adapters.amazon.endpoint import spapi_endpoint_errors

    errors: list[str] = []
    if not s.amazon_use_sandbox and s.app_env != "production":
        errors.append(f"APP_ENV={s.app_env} refuses AMAZON_USE_SANDBOX=false")
    if s.app_env != "local" and s.app_role in ("api", "worker"):
        errors += spapi_endpoint_errors(
            s.amazon_spapi_endpoint, use_sandbox=s.amazon_use_sandbox, app_env=s.app_env
        )
    return errors


PTD_HOST_LABEL_RE: Final = re.compile(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?")


def ptd_link_host_errors(value: str) -> list[str]:
    """DW2 (C7): every `AMAZON_PTD_LINK_HOSTS` entry is a DNS name with at least two labels (a
    leading `.` marks a suffix), never an IP literal, `localhost`, a scheme or an empty entry, so
    a suffix can never be a bare public TLD. Names only, never a value."""
    entries = [part.strip().lower() for part in value.split(",")]
    for entry in entries:
        name = entry[1:] if entry.startswith(".") else entry
        labels = name.split(".")
        if (
            not name
            or len(labels) < 2
            or not all(PTD_HOST_LABEL_RE.fullmatch(label) for label in labels)
            or name == "localhost"
            or name.endswith(".localhost")
            or labels[-1].isdigit()
        ):
            return ["AMAZON_PTD_LINK_HOSTS must list DNS names of two or more labels"]
    return []


# ADR-0033: what the via-tenant fetch child never needs. It writes its audit row through
# `DATABASE_URL` under RLS and uses the tenant's connection, so the migrator URL and the platform
# authorization stay in the parent.
PTD_CHILD_DROPPED_ENV: Final = frozenset({"ALEMBIC_DATABASE_URL", "AMAZON_PLATFORM_REFRESH_TOKEN"})


def ptd_child_env(environ: Mapping[str, str] | None = None) -> dict[str, str]:
    """The environment of `app.workers.ptd_tenant`: this process's, less `PTD_CHILD_DROPPED_ENV`
    (names compared case-insensitively, as the settings read them)."""
    import os

    source = os.environ if environ is None else environ
    return {k: v for k, v in source.items() if k.upper() not in PTD_CHILD_DROPPED_ENV}


def ptd_tenant_slugs(value: str) -> frozenset[str]:
    """The slugs of `AMAZON_PTD_TENANT_SLUGS` (ADR-0033), trimmed and lower-cased."""
    return frozenset(part.strip().lower() for part in value.split(",") if part.strip())


def _ptd_errors(s: Settings) -> list[str]:
    """DW2 decision 4 (AC7): the platform refresh token belongs to the staff CLI job only; outside
    local an api or a worker refuses to boot with it set (the `_mfa_errors` pattern)."""
    errors = ptd_link_host_errors(s.amazon_ptd_link_hosts)
    if (
        s.app_env != "local"
        and s.app_role in ("api", "worker")
        and s.amazon_platform_refresh_token is not None
    ):
        errors.append(
            f"APP_ROLE={s.app_role} refuses AMAZON_PLATFORM_REFRESH_TOKEN (the CLI job alone uses it)"
        )
    if s.amazon_preview_oneoff and s.app_role != "shell":
        # the one-off dry run is a staff job: an api, worker, migrate or seed process never runs it
        errors.append(
            f"APP_ROLE={s.app_role} refuses AMAZON_PREVIEW_ONEOFF (the one-off staff job alone)"
        )
    return errors


PLACEHOLDER_VALUES: Final = frozenset({"", "replace_me"})


def _unset(value: str | None) -> bool:
    """S22 C11: unset, blank or the `.env.example` placeholder."""
    return value is None or value.strip().casefold() in PLACEHOLDER_VALUES


def _flipkart_errors(s: Settings) -> list[str]:
    """S22 D1, D8 (C10, C11): with `FLIPKART_ENABLED=true` off local, the api and the worker need
    real Flipkart credentials and the pinned API base and OAuth URLs. The flag off adds nothing.
    Names only, never a value."""
    if not s.flipkart_enabled or s.app_env == "local" or s.app_role not in ("api", "worker"):
        return []
    from app.adapters.flipkart.endpoint import (
        flipkart_endpoint_errors,
        flipkart_oauth_endpoint_errors,
    )

    errors: list[str] = []
    for name, value in (
        ("FLIPKART_CLIENT_ID", s.flipkart_client_id),
        ("FLIPKART_CLIENT_SECRET", s.flipkart_client_secret),
        ("FLIPKART_AUTHORIZE_URL", s.flipkart_authorize_url),
    ):
        if _unset(value):
            errors.append(f"FLIPKART_ENABLED=true requires {name}")
    errors += flipkart_endpoint_errors(s.flipkart_api_base, app_env=s.app_env)
    authorize = None if _unset(s.flipkart_authorize_url) else s.flipkart_authorize_url
    errors += flipkart_oauth_endpoint_errors(s.flipkart_token_url, authorize, app_env=s.app_env)
    return errors


def _google_errors(s: Settings) -> list[str]:
    """ADR-0020: Google's endpoints are fixed outside local (an override would let a fake
    issuer sign users in), and an api with `GOOGLE_OAUTH_ENABLED=true` needs the client id (a
    `*.apps.googleusercontent.com` id) and the secret (strong outside local). The flag off adds
    nothing, so a hotfix never needs the secret. Names only, never a value."""
    errors: list[str] = []
    if s.app_env != "local":
        changed = [env for field, (env, default) in GOOGLE_ENDPOINTS.items()
                   if getattr(s, field) != default]  # fmt: skip
        if changed:
            errors.append(f"APP_ENV={s.app_env} refuses overriding {', '.join(changed)}")
    if not s.google_oauth_enabled or s.app_role != "api":
        return errors
    client_id = s.google_oauth_client_id
    if _unset(client_id):
        errors.append("GOOGLE_OAUTH_ENABLED=true requires GOOGLE_OAUTH_CLIENT_ID")
    elif not (client_id or "").endswith(GOOGLE_CLIENT_ID_SUFFIX) and s.app_env != "local":
        errors.append(f"GOOGLE_OAUTH_CLIENT_ID must end with {GOOGLE_CLIENT_ID_SUFFIX}")
    held = s.google_oauth_client_secret
    secret = held.get_secret_value() if held is not None else None
    if _unset(secret):
        errors.append("GOOGLE_OAUTH_ENABLED=true requires GOOGLE_OAUTH_CLIENT_SECRET")
    elif s.app_env != "local" and _is_weak_secret(secret or ""):
        errors.append(
            f"APP_ENV={s.app_env} refuses a weak GOOGLE_OAUTH_CLIENT_SECRET "
            f"(whitespace, or under {SECRET_MIN_LENGTH} characters)"
        )
    return errors


def _admin_errors(s: Settings) -> list[str]:
    """The `/internal/admin` guards (ENV.md:22-27; ADR-0013 §1; S14b D10): never in production, a
    real session secret outside local, read-only in v1 (requeue is the staff CLI), one mount path.
    """
    errors: list[str] = []
    if s.app_env == "production" and s.admin_enabled:
        errors.append("APP_ENV=production refuses ADMIN_ENABLED=true")
    if (
        s.app_env != "local"
        and s.admin_enabled
        and _is_committed_secret(s.admin_session_secret, COMMITTED_ADMIN_SECRETS)
    ):
        errors.append(
            f"APP_ENV={s.app_env} refuses a committed or dev-prefixed ADMIN_SESSION_SECRET"
        )
    elif s.app_env != "local" and s.admin_enabled and _is_weak_secret(s.admin_session_secret):
        errors.append(
            f"APP_ENV={s.app_env} refuses a weak ADMIN_SESSION_SECRET "
            f"(whitespace, or under {SECRET_MIN_LENGTH} characters)"
        )
    if not s.admin_read_only:
        errors.append("ADMIN_READ_ONLY=false is refused in v1")
    if s.admin_base_url != ADMIN_MOUNT_PATH:
        errors.append(f"ADMIN_BASE_URL must be {ADMIN_MOUNT_PATH}")
    return errors


def _summarise(exc: ValidationError) -> str:
    """Names and error types only: never `input`, `msg` or `str(exc)`, which echo values."""
    parts = []
    for error in exc.errors(include_url=False, include_context=False, include_input=False):
        name = ".".join(str(part) for part in error["loc"]).upper() or "SETTINGS"
        parts.append(f"{name} ({error['type']})")
    return ", ".join(parts)


def _load() -> Settings | str:
    try:
        return Settings()
    except ValidationError as exc:
        return _summarise(exc)


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    # _load() returns the summary instead of raising, so the SystemExit below is raised outside
    # any `except` block: its __context__ and __cause__ stay None, and the ValidationError (whose
    # `input` holds values) is unreachable from it.
    loaded = _load()
    if isinstance(loaded, str):
        raise SystemExit(f"FATAL: refusing to boot. Bad or missing env: {loaded}")
    errors = _boot_errors(loaded)
    if errors:
        raise SystemExit("FATAL: refusing to boot. " + "; ".join(errors))
    return loaded


# The process variables a child process may inherit (S17b: the image check child). Only these
# names are ever read, so no DSN, token, key or secret reaches the child.
CHILD_PROCESS_ENV: Final = ("PATH", "PYTHONPATH", "VIRTUAL_ENV")


def child_process_env() -> dict[str, str]:
    """The allow-listed process variables that are set (R1: env access stays in this module)."""
    import os

    return {name: os.environ[name] for name in CHILD_PROCESS_ENV if name in os.environ}
