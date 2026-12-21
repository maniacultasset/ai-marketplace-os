"""The ASGI app: `uvicorn app.main:app`, one process per instance (ADR-0005)."""

from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from importlib import metadata

from fastapi import FastAPI

from app.api import health
from app.api.body_limit import BodyLimitMiddleware
from app.api.cors import ApiCORSMiddleware
from app.api.errors import install_error_handlers
from app.api.origin_auth import OriginGuard
from app.api.security_headers import SecurityHeaders
from app.api.v1.router import router as v1_router
from app.api.v1.routers.listing_health import (
    FIXES_MAX_BODY_BYTES,
    FIXES_PATH,
    SCANS_MAX_BODY_BYTES,
    SCANS_PATH,
)
from app.api.v1.routers.rules import DRY_RUN_MAX_BODY_BYTES, DRY_RUN_PATH
from app.core.asgi import MkosApp
from app.core.config import get_settings
from app.core.logging import configure_logging
from app.core.observability import init_sentry, init_tracing, tag_request, tracer_from
from app.db.session import dispose_engine
from app.services.health import ReadinessCheck


@asynccontextmanager
async def lifespan(_: FastAPI) -> AsyncIterator[None]:
    yield
    await dispose_engine()


def create_app() -> FastAPI:
    settings = get_settings()
    configure_logging(settings)
    sentry_on = init_sentry(settings)
    # Production serves no docs: Swagger UI loads third-party CDN assets on the API origin.
    # app.openapi() still works, so the committed openapi.json export is unaffected.
    serve_docs = settings.app_env != "production"
    app = MkosApp(
        title="AI Marketplace OS API",
        # The contract version: openapi.json and @mkos/schemas share mkos-schemas' version.
        version=metadata.version("mkos-schemas"),
        docs_url="/docs" if serve_docs else None,
        openapi_url="/openapi.json" if serve_docs else None,
        redoc_url=None,
        swagger_ui_oauth2_redirect_url=None,
        # Behind Cloud Run a slash redirect would point at http://; a mismatch is a plain 404.
        redirect_slashes=False,
        lifespan=lifespan,
        # One component per model (no `-Input`/`-Output` pairs), so FE type names stay plain.
        separate_input_output_schemas=False,
    )
    app.tracer = tracer_from(init_tracing(settings))
    # S26 T8: nosniff, no-referrer, no-store on /api/v1 and HSTS off local, on every answer
    # (wrapped outside ServerErrorMiddleware, so a 500 carries them too).
    app.security_headers = SecurityHeaders(
        api_prefix=settings.api_v1_prefix, hsts=settings.app_env != "local"
    )
    # ADR-0025: always set, so the edge client-IP header is stripped in every mode; it answers
    # 403 only under ORIGIN_AUTH=enforce.
    app.origin_guard = OriginGuard(
        enforce=settings.origin_auth == "enforce", secrets=settings.edge_origin_secrets()
    )
    if sentry_on:
        app.on_request = tag_request
    app.state.readiness = ReadinessCheck()
    install_error_handlers(app)
    app.include_router(health.router)
    app.include_router(v1_router, prefix=settings.api_v1_prefix)
    # The staff admin (S14b; ENV.md:22): only when enabled and never in production, and the import
    # is local so a production process never loads sqladmin (A§14).
    if settings.admin_enabled and settings.app_env != "production":
        from app.admin import mount_admin

        mount_admin(app, settings)
    # The cap holds before any body parsing or auth dependency runs (CANON.md:83; S3 AC16).
    # The dry-run has its own, smaller cap (S14b C7): the engine is synchronous work per request.
    # The health scan and bulk fix posts have smaller caps too: their lists are bounded.
    prefix = settings.api_v1_prefix
    app.add_middleware(
        BodyLimitMiddleware,
        max_bytes=settings.request_max_body_bytes,
        path_caps={
            prefix + DRY_RUN_PATH: DRY_RUN_MAX_BODY_BYTES,
            prefix + SCANS_PATH: SCANS_MAX_BODY_BYTES,
            prefix + FIXES_PATH: FIXES_MAX_BODY_BYTES,
        },
    )
    # Added last, so CORS is the outermost user middleware: it reads headers only, and every
    # answer below it (a 413 from the cap, a 401, a 429) still carries the CORS grant.
    app.add_middleware(ApiCORSMiddleware, allowed_origins=settings.allowed_origins)
    return app


app = create_app()
