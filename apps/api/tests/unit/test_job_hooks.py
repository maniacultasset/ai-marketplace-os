"""S13 A14: the hook type aliases later steps cite (S16, S18, S21) stay exactly these."""

from __future__ import annotations

import typing
from collections.abc import Awaitable

from app.db.models.ops import JobRun
from app.services import job_hooks
from app.workers.registry import Outcome


def test_hook_type_aliases_literal() -> None:
    hook_args, hook_ret = typing.get_args(job_hooks.Hook)
    assert hook_args == [typing.Any, JobRun, Outcome | None]
    assert typing.get_origin(hook_ret) is Awaitable and typing.get_args(hook_ret) == (None,)
    requeue_args, requeue_ret = typing.get_args(job_hooks.RequeueHook)
    assert requeue_args == [typing.Any, JobRun, JobRun]
    assert typing.get_args(requeue_ret) == (None,)


def test_hook_maps_hold_only_the_owned_kinds() -> None:
    """Only the kinds a merged step owns have hooks: S13b's `bulk_import`, S16's
    `brand_embed`, and S18's `listing_generate` (regenerate is that same kind). S21 adds publish;
    SI7 adds `image_compliance` (a no-op for upload jobs, the candidate jobs' end and requeue);
    v2-3 adds `health_scan` (the `failed` row of a scan job that ended without one)."""
    from app.services.generation_hooks import on_generate_requeue, on_generate_terminal
    from app.services.health_scan_hooks import on_scan_requeue, on_scan_terminal
    from app.services.image_candidate_hooks import on_image_requeue, on_image_terminal
    from app.services.imports.hooks import import_requeue_hook, import_terminal_hook
    from app.services.job_hooks import on_embed_requeue, on_embed_terminal, on_sync_terminal
    from app.services.publish_outcome import on_publish_requeue, on_publish_terminal
    from app.services.status_sync_outcome import refuse_requeue
    from mkos_schemas.enums import JobKind

    assert {
        JobKind.BULK_IMPORT: import_terminal_hook,
        JobKind.BRAND_EMBED: on_embed_terminal,  # SI13: the diagnosis, else the brand hook
        JobKind.LISTING_GENERATE: on_generate_terminal,
        JobKind.LISTING_PUBLISH: on_publish_terminal,
        JobKind.LISTING_STATUS_SYNC: on_sync_terminal,  # SI11: the read or the dry run
        JobKind.IMAGE_COMPLIANCE: on_image_terminal,
        JobKind.HEALTH_SCAN: on_scan_terminal,
    } == job_hooks.TERMINAL_HOOKS
    assert {
        JobKind.BULK_IMPORT: import_requeue_hook,
        JobKind.BRAND_EMBED: on_embed_requeue,
        JobKind.LISTING_GENERATE: on_generate_requeue,
        JobKind.LISTING_PUBLISH: on_publish_requeue,
        JobKind.LISTING_STATUS_SYNC: refuse_requeue,
        JobKind.IMAGE_COMPLIANCE: on_image_requeue,
        JobKind.HEALTH_SCAN: on_scan_requeue,
    } == job_hooks.REQUEUE_HOOKS
