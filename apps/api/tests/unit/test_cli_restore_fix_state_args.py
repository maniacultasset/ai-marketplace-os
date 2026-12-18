"""`listings restore-fix-state` (0052): the tenant by id, slug or seller id, a staff email always,
and a count-only run unless `--apply`. Bad arguments exit 2 before any connection opens."""

from __future__ import annotations

import uuid
from typing import Any

import pytest
from app import cli

TENANT = uuid.uuid4()


@pytest.fixture
def seen(monkeypatch: pytest.MonkeyPatch) -> list[tuple[uuid.UUID, str, bool]]:
    calls: list[tuple[uuid.UUID, str, bool]] = []

    async def restore(tenant_id: uuid.UUID, staff_email: str, *, apply: bool) -> int:
        calls.append((tenant_id, staff_email, apply))
        return cli.EXIT_OK

    async def refuse(*_a: object, **_k: object) -> Any:
        raise AssertionError("no lookup may run")

    monkeypatch.setattr(cli, "run_restore_fix_state", restore)
    monkeypatch.setattr(cli, "_tenants_by_seller", refuse)
    return calls


@pytest.mark.parametrize(
    "argv",
    [
        ["listings", "restore-fix-state"],
        ["listings", "restore-fix-state", "--tenant", str(TENANT)],
        ["listings", "restore-fix-state", "--staff-email", "ops@x.test"],
        ["listings", "restore-fix-state", "--tenant", "nope", "--staff-email", "ops@x.test"],
        ["listings", "restore-fix-state", "--tenant", str(TENANT), "--staff-email", "x"],
        [
            "listings",
            "restore-fix-state",
            "--tenant",
            str(TENANT),
            "--tenant-slug",
            "acme",
            "--staff-email",
            "ops@x.test",
        ],
    ],
)
def test_bad_arguments_exit_2(argv: list[str], seen: list[Any]) -> None:
    with pytest.raises(SystemExit) as caught:
        cli.main(argv)
    assert caught.value.code == 2
    assert seen == []


def test_count_only_unless_apply(seen: list[tuple[uuid.UUID, str, bool]]) -> None:
    base = ["listings", "restore-fix-state", "--tenant", str(TENANT), "--staff-email", "o@x.test"]
    assert cli.main(base) == 0
    assert cli.main([*base, "--apply"]) == 0
    assert seen == [(TENANT, "o@x.test", False), (TENANT, "o@x.test", True)]


def test_slug_resolves_then_runs(
    monkeypatch: pytest.MonkeyPatch, seen: list[tuple[uuid.UUID, str, bool]]
) -> None:
    async def by_slug(slug: str) -> uuid.UUID | None:
        return TENANT if slug == "staff-test" else None

    monkeypatch.setattr(cli, "_tenant_by_slug", by_slug)
    argv = [
        "listings",
        "restore-fix-state",
        "--tenant-slug",
        "staff-test",
        "--staff-email=o@x.test",
    ]
    assert cli.main(argv) == 0
    assert seen == [(TENANT, "o@x.test", False)]
    argv[3] = "nope"
    assert cli.main(argv) == cli.EXIT_NOT_ELIGIBLE
    assert len(seen) == 1
