"""The job body registry: one async body per `JobKind`, run by the wrapper (`wrapper.py`).

A body gets a `JobContext` (ids and the payload only; the tenant is already bound) and returns an
`Outcome` (`succeeded` or `partial`, with an optional `result_json`); any failure is an exception
(`app.workers.errors`). S18 (T8): an `Outcome` (or a `JobFailed`) may carry `persist`, the body's
writes that must land in the one fenced terminal transaction, `zero_reservation` (the terminal
write zeroes the budget reservation) and, on an `Outcome`, `error` (an `ErrorReport` stored on a
`succeeded` row, e.g. a `blocked` listing's findings). Bodies are registered by the step that owns the kind (S13b `bulk_import`,
S18 generation, S21 publish); a kind with no body ends `failed` + `INTERNAL_ERROR`.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, Literal
from uuid import UUID

from mkos_schemas.enums import JobKind
from mkos_schemas.errors import ErrorReport

if TYPE_CHECKING:
    from app.repositories.uow import TenantUnitOfWork

OutcomeStatus = Literal["succeeded", "partial"]


@dataclass(frozen=True, slots=True)
class JobContext:
    job_run_id: UUID
    tenant_id: UUID
    kind: JobKind
    request_id: str
    payload: dict[str, Any] = field(default_factory=dict)
    attempt: int = 1


Persist = Callable[["TenantUnitOfWork"], Awaitable[None]]


@dataclass(frozen=True, slots=True)
class Outcome:
    status: OutcomeStatus
    result: dict[str, Any] | None = None
    persist: Persist | None = None
    zero_reservation: bool = False
    error: ErrorReport | None = None
    # runs in the same terminal transaction after the terminal write (the job no longer live),
    # before the kind's terminal hook; a raise rolls back `persist` and the write with it
    after: Persist | None = None

    def __post_init__(self) -> None:
        if self.status not in ("succeeded", "partial"):
            raise ValueError("an Outcome is succeeded or partial; failures are exceptions")


Body = Callable[[JobContext], Awaitable[Outcome]]
REGISTRY: dict[JobKind, Body] = {}


def register(kind: JobKind, body: Body) -> None:
    try:
        known = JobKind(kind)
    except ValueError:
        raise ValueError(f"unknown job kind {kind!r}") from None
    REGISTRY[known] = body


def body_for(kind: JobKind) -> Body | None:
    return REGISTRY.get(kind)
