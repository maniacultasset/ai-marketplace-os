"""W4-R07: what the V2 migrations (0042 up to the head) create, read from their SQL files.

Shared by tests/unit/test_v2_purge_coverage.py (the files alone) and
tests/integration/test_v2_purge_coverage.py (the migrated database). A revision's SQL lives in
`alembic/sql/<number>/`, and its `.up.sql` files run in name order."""

from __future__ import annotations

import re
from dataclasses import dataclass
from pathlib import Path
from typing import Final

ALEMBIC: Final = Path(__file__).resolve().parents[2] / "alembic"
LAST_V1: Final = "0041_category_suggestion_flags"
"""The V1 head the first V2 revision (0042) chains on."""

PURGE_TARGETS: Final = frozenset({"listings", "marketplace_accounts"})
"""The rows an account purge removes: a V2 table with an FK to one of these must be covered."""

ACCOUNT_PURGE_EXCEPTIONS: Final = {
    "category_requests": "a request names a product, never an account or a listing",
    "fee_tables": (
        "a fee table has no account or listing FK (only its tenant and membership FKs)"
        " and stays when an account goes"
    ),
}
"""V2 tenant tables the account purge leaves on purpose. Neither has an account or listing FK."""

CLEARED_BY_FK: Final = {
    "batch_items": "the listing FK is ON DELETE SET NULL (listing_id): the item stays in its batch",
}
"""V2 tables with a listing or account FK that the account purge does not DELETE, because the FK
itself clears the reference when the listing goes."""


@dataclass(frozen=True)
class ForeignKey:
    name: str
    table: str
    target: str
    on_delete: str
    """`NO ACTION` when the clause is absent, else the words after ON DELETE (`CASCADE`, ...)."""


def _no_comments(text: str) -> str:
    return "\n".join(line.split("--", 1)[0] for line in text.splitlines())


def v2_revisions() -> list[str]:
    """The V2 revisions in chain order (oldest first), from 0042 up to the single head."""
    from alembic.script import ScriptDirectory
    from app.db.migrations import alembic_config

    script = ScriptDirectory.from_config(alembic_config())
    (head,) = script.get_heads()
    found: list[str] = []
    for rev in script.walk_revisions(base=LAST_V1, head=head):
        if rev.revision == LAST_V1:
            break
        found.append(rev.revision)
    return found[::-1]


def up_files(revision: str) -> list[Path]:
    return sorted((ALEMBIC / "sql" / revision.split("_", 1)[0]).glob("*.up.sql"))


def _statements() -> list[str]:
    out: list[str] = []
    for revision in v2_revisions():
        for path in up_files(revision):
            out += _no_comments(path.read_text(encoding="utf-8")).split(";")
    return out


def v2_tables() -> dict[str, bool]:
    """Every table a V2 revision creates -> whether it has a `tenant_id` column."""
    tables: dict[str, bool] = {}
    for stmt in _statements():
        m = re.match(r"\s*CREATE TABLE public\.(\w+) \((.*)", stmt, re.S)
        if m:
            tables[m.group(1)] = bool(re.search(r"^\s*tenant_id uuid", m.group(2), re.M))
    return tables


_FK = re.compile(
    r"CONSTRAINT (fk_\w+)\s+FOREIGN KEY \([^)]*\)\s+REFERENCES public\.(\w+) \([^)]*\)"
    r"(?:\s+ON DELETE ((?:SET NULL|SET DEFAULT|CASCADE|RESTRICT|NO ACTION)))?"
)


def v2_foreign_keys() -> list[ForeignKey]:
    """Every FK a V2 revision adds, in a CREATE TABLE or an ALTER TABLE ... ADD CONSTRAINT, minus
    those a later V2 statement drops."""
    found: dict[str, ForeignKey] = {}
    for stmt in _statements():
        head = re.match(r"\s*(?:CREATE|ALTER) TABLE (?:ONLY )?public\.(\w+)", stmt)
        if not head:
            continue
        for name in re.findall(r"DROP CONSTRAINT (?:IF EXISTS )?(fk_\w+)", stmt):
            found.pop(name, None)
        for name, target, action in _FK.findall(stmt):
            found[name] = ForeignKey(name, head.group(1), target, action or "NO ACTION")
    return list(found.values())


def head_body(function: str) -> str:
    """The SQL of the last V2 `.up.sql` that (re)creates `public.<function>`, comments removed."""
    body = ""
    for revision in v2_revisions():
        for path in up_files(revision):
            text = path.read_text(encoding="utf-8")
            if f"FUNCTION public.{function}(" in text:
                body = _no_comments(text)
    assert body, function
    return body


def purge_order(body: str) -> list[str]:
    array = re.search(r"RETURN ARRAY\[(.*?)\];", body, re.S)
    assert array
    return re.findall(r"'(\w+)'", array.group(1))


def deleted_by(body: str) -> set[str]:
    return set(re.findall(r"DELETE FROM public\.(\w+)", body))
